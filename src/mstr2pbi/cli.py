"""``mstr2pbi`` command line: ``preflight`` and ``migrate``.

``migrate`` order (see README "Exit codes"):

1. load settings (config YAML + ``*_creds.json`` + env)                  -> 1 on error
2. LLM preflight: token + one tool-calling request, before any source     -> 6 on error
3. MSTR login + resolve the dossier: ambiguous name -> 2 (candidates on stderr),
   not found -> 3, other MSTR/connection failure -> 7
4. create the run dir ``runs/<sanitised dossier name>/`` (or ``--out``)    -> 1 if unusable
5. build the RunContext (MSTR, Snowflake, MySQL sources; overrides file) and the agent,
   run it (interactive: answer HITL pauses on the terminal)
6. deterministic post-steps, independent of what the agent claims: validate the PBIP
   (write ``validation.*`` if missing), tool notes, ``render_report``      -> 0 / 4 / 5
MSTR logout and DB connection close always run (try/finally).

Unexpected exceptions are reported as ``Unexpected error (<class name>)`` only (no message,
no traceback; Typer's pretty exceptions with locals are disabled): exit 1 before the run
dir exists, exit 5 after it (the post-steps still run). A crash of ``validate_pbip`` (exit
4) or ``render_report`` inside the post-steps is reported by class name and does not skip
the other post-steps.

Secrets: never printed or logged. Every log record passes a redaction filter holding the
explicit secret values from the settings (plus a Bearer/Authorization pattern) as a
safety net; credentials files are only read through ``load_settings``.
"""
from __future__ import annotations

import enum
import json
import logging
import re
import sys
import unicodedata
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import typer

from mstr2pbi.agent.build import build_agent, run_agent, task_prompt
from mstr2pbi.agent.tools import RunContext, secret_values
from mstr2pbi.config import Settings, load_settings
from mstr2pbi.llm.client import PreflightError, get_llm, preflight
from mstr2pbi.models import ReportSpec, read_json
from mstr2pbi.report import render_report
from mstr2pbi.sources.mstr import (
    AmbiguousDossierError, DossierNotFoundError, MstrClient, MstrError,
)
from mstr2pbi.sources.mysql import MysqlMetadata
from mstr2pbi.sources.snowflake import SnowflakeMetadata
from mstr2pbi.validate import Issue, format_issues, validate_pbip

log = logging.getLogger("mstr2pbi.cli")

# ---------------------------------------------------------------- exit codes
EXIT_OK = 0
EXIT_ERROR = 1            # configuration / usage problem (bad config, unusable --out)
EXIT_AMBIGUOUS = 2        # dossier name matches several dossiers (Typer usage errors also use 2)
EXIT_NOT_FOUND = 3        # no such dossier
EXIT_VALIDATION = 4       # PBIP produced but the validator reports errors
EXIT_NO_PBIP = 5          # agent failed / did not produce a PBIP (REPORT.md still rendered)
EXIT_LLM = 6              # LLM preflight failed (nothing else was touched)
EXIT_SOURCE = 7           # MSTR login / lookup failed

RUNS_DIR = "runs"
MAX_DIRNAME = 80
NOTES_FILE = "report_notes.md"
SPEC_FILE = "04_spec.json"
VALIDATION_JSON = "validation.json"
VALIDATION_TXT = "validation.txt"
TOOL_NOTE_HEADER = "Tool notes (written by the mstr2pbi CLI, not by the agent):"
DIRECTQUERY_NOTE = (
    "Storage mode requested: DirectQuery (--mode directquery). DirectQuery is untested in "
    "this version: the generated semantic model uses Import-mode partitions, and Import is "
    "the only fully supported mode. If DirectQuery is required, switch the tables' storage "
    "mode in Power BI Desktop and verify the report.")
DIRECTQUERY_FLAG = (
    "Storage mode 'directquery' was requested on the command line; DirectQuery is untested "
    "and the model was compiled in Import mode (flag added by the mstr2pbi CLI).")

HINT_LLM = ("check PLATFORM_LOGIN_ID / PLATFORM_LOGIN_SECRET and the llm: section of the "
            "config (platform_url, llm_service_url, account_id, app_name)")
HINT_MSTR = ("check the MSTR url, username/password, login_mode and project_id, and "
             "network/VPN access to the server")
HINT_SNOWFLAKE = ("check the Snowflake account, user, key pair/passphrase, role, warehouse "
                  "and schema, and network access")
HINT_MYSQL = ("check network/VPN/IP allow-list (the MySQL server must accept connections "
              "from this machine), host/port/database/user, and mysql.connect_timeout")

_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                     *(f"LPT{i}" for i in range(1, 10))}
_UNSAFE_CHARS = re.compile(r"[^\w.\- ]")
_CTRL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f​-‏‪-‮⁦-⁩﻿]")
_BEARER = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]+")
# credential-bearing keys: header (``Key: value``), ``key=value`` and JSON / dict-repr
# (``"key": "value"``, also JSON-escaped ``\"key\": \"value\"``) forms
_CRED_KEYS = r"authorization|x-mstr-authtoken|access_token|id_token|refresh_token"
_CRED_KEY = rf"(?<!\w)(?:{_CRED_KEYS})\\?[\"']?\s*[:=]\s*"
_CRED_QUOTED = re.compile(  # whole quoted value, up to the closing (possibly escaped) quote
    rf"(?i)({_CRED_KEY}\\?[\"'])(?:[^\"'\\\n\r]|\\(?![\"']))*")
_CRED_PLAIN = re.compile(  # unquoted: optional auth scheme + credential (Digest: whole line)
    rf"(?i)({_CRED_KEY})(?![\\\"'])(?:digest\s+[^\n\r\"']*"
    r"|(?:basic|bearer|negotiate|ntlm|token|aws4-hmac-sha256)\s+[^\s\"',;&}]+"
    r"|[^\s\"',;&}]+)")


class StorageMode(str, enum.Enum):
    IMPORT = "import"
    DIRECTQUERY = "directquery"


app = typer.Typer(
    name="mstr2pbi", no_args_is_help=True, add_completion=False,
    # never render tracebacks with local variables (they hold settings and secrets)
    pretty_exceptions_enable=False, pretty_exceptions_show_locals=False,
    help="Migrate a MicroStrategy dossier to a Power BI Project (PBIP) folder.")


# ---------------------------------------------------------------- logging / redaction
class RedactingFilter(logging.Filter):
    """Replace explicit secret values, Authorization credentials (any scheme), Bearer
    tokens and X-MSTR-AuthToken / access_token / id_token / refresh_token values in
    every record."""

    def __init__(self, secrets: list[str] | None = None):
        super().__init__()
        self.secrets: list[str] = []
        self.set_secrets(secrets or [])

    def set_secrets(self, secrets: list[str]) -> None:
        self.secrets = sorted({s for s in secrets if s}, key=len, reverse=True)

    def scrub(self, text: str) -> str:
        for s in self.secrets:
            if s in text:
                text = text.replace(s, "***")
        text = _CRED_QUOTED.sub(r"\1***", text)
        text = _CRED_PLAIN.sub(r"\1***", text)
        return _BEARER.sub(r"\1***", text)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001 - malformed args: keep the template only
            msg = str(record.msg)
        record.msg, record.args = self.scrub(msg), None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = self.scrub(record.exc_text)
        if record.stack_info:
            record.stack_info = self.scrub(record.stack_info)
        return True


@contextmanager
def _logging(verbose: bool) -> Iterator[RedactingFilter]:
    """stderr logging for the ``mstr2pbi`` loggers (INFO, DEBUG with --verbose); the
    redaction filter is attached to every root handler for the duration of the command."""
    flt = RedactingFilter()
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    pkg = logging.getLogger("mstr2pbi")
    old_level = pkg.level
    root.addHandler(handler)
    pkg.setLevel(logging.DEBUG if verbose else logging.INFO)
    filtered = list(root.handlers)
    for h in filtered:
        h.addFilter(flt)
    try:
        yield flt
    finally:
        for h in filtered:
            h.removeFilter(flt)
        root.removeHandler(handler)
        pkg.setLevel(old_level)


def clean_text(text: Any, secrets: list[str], limit: int = 4000) -> str:
    """Terminal-safe text: no control/bidi characters, secrets redacted, length capped."""
    s = _CTRL.sub("", str(text))
    for sec in sorted({x for x in secrets if x}, key=len, reverse=True):
        s = s.replace(sec, "***")
    return s if len(s) <= limit else s[:limit] + " ..."


def _err(msg: str) -> None:
    typer.echo(msg, err=True)


def _exc_label(exc: BaseException) -> str:
    """Exception class (plus the class of the original cause), never the message."""
    name = type(exc).__name__
    inner = exc.__cause__ or exc.__context__
    if inner is not None and type(inner).__name__ != name:
        return f"{name}: {type(inner).__name__}"
    return name


def _unexpected(exc: BaseException) -> str:
    """Short message for an unexpected failure: the class name only (no message, no
    traceback: either may contain host names, paths or credentials)."""
    return f"Unexpected error ({type(exc).__name__})"


class _Fail(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _load(config: Path, creds_dir: Path | None) -> Settings:
    try:
        return load_settings(config, creds_dir)
    except FileNotFoundError as exc:
        raise _Fail(EXIT_ERROR, f"Configuration error: {exc}") from None
    except Exception as exc:  # noqa: BLE001 - load_settings messages never contain values
        raise _Fail(EXIT_ERROR, f"Configuration error ({type(exc).__name__}): {exc}") from None


# ---------------------------------------------------------------- run directory
def safe_dirname(name: str | None, fallback: str) -> str:
    """A single, safe path component for ``runs/``: no separators, NUL, controls, leading
    dots ('..'), Windows reserved names or trailing dots/spaces; at most 80 characters."""
    def clean(raw: str | None) -> str:
        s = unicodedata.normalize("NFKC", raw or "")
        s = _UNSAFE_CHARS.sub("_", s)
        s = re.sub(r"\s+", " ", s).strip(" .")
        s = s[:MAX_DIRNAME].rstrip(" .")
        if s and s.split(".")[0].upper() in _WINDOWS_RESERVED:
            s = "_" + s[:MAX_DIRNAME - 1]
        return s

    return clean(name) or clean(fallback) or "dossier"


def _archive_name(path: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    cand = path.with_name(f"{path.name}.prev-{stamp}")
    n = 1
    while cand.exists():
        n += 1
        cand = path.with_name(f"{path.name}.prev-{stamp}-{n}")
    return cand


def prepare_run_dir(out: Path | None, label: str, fallback: str) -> Path:
    """``--out`` must be new or empty. The default ``runs/<name>/`` is archived to
    ``runs/<name>.prev-<UTC stamp>/`` when it already holds a previous run, so stale
    outputs can never be mistaken for this run's results."""
    if out is not None:
        out = Path(out)
        if out.exists() and (not out.is_dir() or any(out.iterdir())):
            raise _Fail(EXIT_ERROR, f"--out {out} must be a new or empty directory")
        out.mkdir(parents=True, exist_ok=True)
        return out.resolve()
    base = Path(RUNS_DIR).resolve()
    base.mkdir(parents=True, exist_ok=True)
    run_dir = base / safe_dirname(label, fallback)
    if run_dir.resolve().parent != base:  # defence in depth (e.g. a planted symlink)
        raise _Fail(EXIT_ERROR, f"refusing run directory outside {base}")
    if run_dir.is_symlink() or run_dir.is_file():
        raise _Fail(EXIT_ERROR, f"{run_dir} exists and is not a directory")
    if run_dir.is_dir() and any(run_dir.iterdir()):
        archived = _archive_name(run_dir)
        run_dir.rename(archived)
        log.info("Previous run moved to %s", archived)
    run_dir.mkdir(exist_ok=True)
    return run_dir


# ---------------------------------------------------------------- interactive handler
def make_interrupt_handler(secrets: list[str]) -> Callable[[dict], list[dict]]:
    """Terminal handler for HITL pauses: one decision per action request, in order."""

    def show(text: Any) -> str:
        return clean_text(text, secrets)

    def ask_user(args: dict) -> dict:
        typer.echo("")
        typer.echo("Question from the migration agent:")
        typer.echo("  " + show(args.get("question", "")).replace("\n", "\n  "))
        answer = typer.prompt("Your answer")
        return {"type": "respond", "message": answer}

    def confirm_mapping(args: dict, allowed: list[str]) -> dict:
        typer.echo("")
        typer.echo("The migration agent proposes a mapping (saved as an override if approved):")
        typer.echo(f"  MSTR object:  {show(args.get('mstr_name', ''))} "
                   f"({show(args.get('mstr_id', ''))})")
        typer.echo(f"  MySQL column: {show(args.get('mysql_table', ''))}."
                   f"{show(args.get('mysql_column', ''))}")
        if args.get("note"):
            typer.echo(f"  Note:         {show(args['note'])}")
        choices = {"a": "approve", "approve": "approve", "e": "edit", "edit": "edit",
                   "r": "reject", "reject": "reject"}
        allowed = allowed or ["approve", "edit", "reject"]
        while True:
            choice = choices.get(str(typer.prompt("[a]pprove / [e]dit / [r]eject")).strip().lower())
            if choice in allowed:
                break
            typer.echo("Please answer a, e or r.")
        if choice == "approve":
            return {"type": "approve"}
        if choice == "edit":
            table = typer.prompt("MySQL table", default=args.get("mysql_table") or None)
            column = typer.prompt("MySQL column", default=args.get("mysql_column") or None)
            note = typer.prompt("Note (optional)", default=args.get("note") or "")
            new_args = {**args, "mysql_table": table, "mysql_column": column,
                        "note": note or None}
            return {"type": "edit", "edited_action": {"name": "confirm_mapping", "args": new_args}}
        reason = typer.prompt("Reason (sent to the agent)", default="Rejected by the user.")
        return {"type": "reject", "message": reason}

    def handler(request: dict) -> list[dict]:
        configs = {c.get("action_name"): list(c.get("allowed_decisions") or [])
                   for c in (request.get("review_configs") or [])}
        decisions = []
        for action in request.get("action_requests") or []:
            name = action.get("name")
            args = dict(action.get("args") or {})
            allowed = configs.get(name, [])
            if name == "ask_user":
                decisions.append(ask_user(args))
            elif name == "confirm_mapping":
                decisions.append(confirm_mapping(args, allowed))
            else:
                typer.echo(f"The agent requested an unsupported action ({show(name)}); declined.")
                msg = "This action cannot be confirmed from the CLI."
                decisions.append({"type": "respond", "message": msg}
                                 if "respond" in allowed and "reject" not in allowed
                                 else {"type": "reject", "message": msg})
        return decisions

    return handler


# ---------------------------------------------------------------- post-steps
def _find_pbip(run_dir: Path) -> Path | None:
    pbip_dir = run_dir / "pbip"
    if not pbip_dir.is_dir() or pbip_dir.is_symlink():
        return None
    found = sorted(p for p in pbip_dir.glob("*.pbip")
                   if p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(run_dir))
    return found[0] if found else None


def _write_validation_if_missing(run_dir: Path, pbip: Path, issues: list[Issue],
                                 secrets: list[str]) -> None:
    errors = sum(1 for i in issues if i.severity == "error")
    vpath = "/" + pbip.relative_to(run_dir).as_posix()
    outputs = {
        VALIDATION_JSON: json.dumps({"pbip": vpath, "errors": errors,
                                     "warnings": len(issues) - errors,
                                     "issues": [i.to_dict() for i in issues]},
                                    indent=2, ensure_ascii=False),
        VALIDATION_TXT: format_issues(issues),
    }
    for name, text in outputs.items():
        path = run_dir / name
        if not path.exists():
            path.write_text(clean_text(text, secrets, limit=10_000_000) + "\n", encoding="utf-8")
            log.info("Wrote %s (missing after the agent run)", name)


def _append_tool_notes(run_dir: Path, notes: list[str]) -> None:
    path = run_dir / NOTES_FILE
    existing = ""
    if path.is_symlink():
        path.unlink()
    elif path.is_file():
        existing = path.read_text(encoding="utf-8", errors="replace").rstrip("\n")
    block = "\n".join([TOOL_NOTE_HEADER, ""] + [f"- [mstr2pbi] {n}" for n in notes])
    text = (existing + "\n\n---\n\n" if existing else "") + block + "\n"
    path.write_text(text, encoding="utf-8")


def _flag_spec(run_dir: Path, flag: str) -> None:
    path = run_dir / SPEC_FILE
    if not path.is_file():
        return
    try:
        spec = read_json(ReportSpec, path)
        if flag not in spec.flags:
            spec.flags.append(flag)
            path.write_text(spec.model_dump_json(indent=2), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not record the storage mode in %s (%s)", SPEC_FILE, type(exc).__name__)


def _count_flagged(run_dir: Path) -> int | None:
    try:
        from mstr2pbi import report as rpt
        from mstr2pbi.models import Dossier

        spec, _ = rpt._load_model(run_dir / SPEC_FILE, ReportSpec)
        maps, _ = rpt._load_mappings(run_dir / rpt.MAPPING_FILE)
        dossier, _ = rpt._load_model(run_dir / rpt.DOSSIER_FILE, Dossier)
        return len(rpt._flag_items(spec, maps, dossier))
    except Exception:  # noqa: BLE001 - the summary line is informative only
        return None


def finish_run(run_dir: Path, *, mode: str, agent_error: str | None,
               secrets: list[str]) -> int:
    """Deterministic post-steps; returns the exit code (0 / 4 / 5)."""
    run_dir = Path(run_dir).resolve()
    notes: list[str] = []
    if agent_error:
        notes.append(f"The agent run did not complete ({agent_error}); the outputs may be "
                     "partial and were not reviewed by the agent.")
    if mode == StorageMode.DIRECTQUERY.value:
        notes.append(DIRECTQUERY_NOTE)
        _flag_spec(run_dir, DIRECTQUERY_FLAG)
    pbip = _find_pbip(run_dir)
    issues: list[Issue] | None = None
    validation_error: str | None = None
    if pbip is not None:
        try:
            issues = validate_pbip(pbip)
            _write_validation_if_missing(run_dir, pbip, issues, secrets)
        except Exception as exc:  # noqa: BLE001 - report the class, keep the other post-steps
            validation_error = f"Validation failed ({type(exc).__name__})"
            log.error("%s", validation_error)
            notes.append(f"{validation_error}; the PBIP was not validated by the CLI.")
    else:
        notes.append("No PBIP was produced by this run (exit code 5). The sections below "
                     "show what was gathered; fix the problems listed and re-run.")
    if notes:
        try:
            _append_tool_notes(run_dir, notes)
        except Exception as exc:  # noqa: BLE001
            log.error("Could not write the tool notes (%s)", type(exc).__name__)
    report: Path | None = None
    report_error: str | None = None
    try:
        report = render_report(run_dir, secrets=secrets)
    except Exception as exc:  # noqa: BLE001 - report the class, keep the other post-steps
        report_error = f"REPORT.md could not be written ({type(exc).__name__})"
        _err(report_error)

    errors = sum(1 for i in issues or [] if i.severity == "error")
    warnings = len(issues or []) - errors
    flagged = _count_flagged(run_dir)
    if agent_error or pbip is None:
        code = EXIT_NO_PBIP
    elif errors or validation_error:
        code = EXIT_VALIDATION
    else:
        code = EXIT_OK

    def show(value: Any) -> str:
        return clean_text(value, secrets)

    typer.echo("")
    typer.echo(f"Run folder:    {show(run_dir)}")
    typer.echo(f"PBIP:          {show(pbip.resolve()) if pbip else 'not produced'}")
    if validation_error:
        typer.echo(f"Validation:    {validation_error}")
    else:
        typer.echo(f"Validation:    {errors} error(s), {warnings} warning(s)"
                   if issues is not None else "Validation:    not run (no PBIP)")
    typer.echo(f"Flagged items: {flagged if flagged is not None else 'unknown'} (see REPORT.md)")
    typer.echo(f"Report:        {show(report.resolve()) if report else report_error}")
    verdict = {EXIT_OK: "OK",
               EXIT_VALIDATION: ("PBIP could not be validated" if validation_error
                                 else "PBIP has validation errors"),
               EXIT_NO_PBIP: "no usable PBIP"}[code]
    typer.echo(f"Result:        {verdict} (exit code {code})")
    return code


# ---------------------------------------------------------------- migrate
def _close_sources(mstr: Any, snowflake: Any, mysql: Any) -> None:
    for name, obj, method in (("MSTR", mstr, "logout"), ("Snowflake", snowflake, "close"),
                              ("MySQL", mysql, "close")):
        if obj is None:
            continue
        try:
            getattr(obj, method)()
        except Exception as exc:  # noqa: BLE001
            log.warning("%s %s failed (%s)", name, method, type(exc).__name__)


def _resolve(mstr: Any, dossier: str, secrets: list[str]) -> str:
    try:
        mstr.login()
        return mstr.find_dossier(dossier)
    except AmbiguousDossierError as exc:
        lines = [f"Dossier name {clean_text(dossier, secrets)!r} is ambiguous: it matches "
                 f"{len(exc.candidates)} dossiers. Re-run with one of these IDs:"]
        lines += [f"  {clean_text(i, secrets)}  {clean_text(n, secrets)}" for i, n in exc.candidates]
        raise _Fail(EXIT_AMBIGUOUS, "\n".join(lines)) from None
    except DossierNotFoundError as exc:
        raise _Fail(EXIT_NOT_FOUND, clean_text(str(exc), secrets)) from None
    except MstrError as exc:
        raise _Fail(EXIT_SOURCE, f"MSTR error: {clean_text(str(exc), secrets)} ({HINT_MSTR})") \
            from None
    except Exception as exc:  # noqa: BLE001 - e.g. connection errors carry host names
        raise _Fail(EXIT_SOURCE, f"MSTR connection failed ({_exc_label(exc)}); {HINT_MSTR}") \
            from None


def _dossier_name(mstr: Any, dossier_id: str) -> str | None:
    try:
        obj = mstr.get_object("dossier", dossier_id)
    except Exception as exc:  # noqa: BLE001
        log.debug("Could not read the dossier name (%s)", type(exc).__name__)
        return None
    name = obj.get("name") if isinstance(obj, dict) else None
    return name if isinstance(name, str) and name.strip() else None


def _final_message(state: Any) -> str:
    try:
        content = state["messages"][-1].content
    except Exception:  # noqa: BLE001
        return ""
    return content if isinstance(content, str) else json.dumps(content, default=str)


def _migrate(dossier: str, *, interactive: bool, out: Path | None, mode: str, config: Path,
             overrides: Path | None, notes: str | None, creds_dir: Path | None,
             flt: RedactingFilter) -> int:
    settings = _load(config, creds_dir)
    secrets = secret_values(settings)
    flt.set_secrets(secrets)

    log.info("LLM preflight")
    try:
        llm = get_llm(settings)
        preflight(llm)
    except PreflightError as exc:
        raise _Fail(EXIT_LLM, f"LLM preflight failed: {clean_text(str(exc), secrets)}\n"
                              f"Hint: {HINT_LLM}") from None
    except Exception as exc:  # noqa: BLE001
        raise _Fail(EXIT_LLM, f"LLM preflight failed ({_exc_label(exc)}); {HINT_LLM}") from None

    mstr = None
    opened: list[Any] = [None, None]  # Snowflake, MySQL (created once the run dir exists)
    try:
        try:
            mstr = MstrClient(settings.mstr)
        except Exception as exc:  # noqa: BLE001
            raise _Fail(EXIT_SOURCE, f"MSTR client setup failed ({_exc_label(exc)}); "
                                     f"{HINT_MSTR}") from None
        dossier_id = _resolve(mstr, dossier, secrets)
        name = _dossier_name(mstr, dossier_id)
        log.info("Dossier %s resolved%s", clean_text(dossier_id, secrets),
                 " (" + clean_text(name, secrets, limit=200) + ")" if name else "")
        run_dir = prepare_run_dir(out, name or dossier_id, dossier_id)
        log.info("Run folder: %s", clean_text(run_dir, secrets))
        try:
            return _run_in_dir(run_dir, settings, secrets, llm, mstr, dossier_id, name,
                               interactive=interactive, mode=mode, config=config,
                               overrides=overrides, notes=notes, opened=opened)
        except Exception as exc:  # noqa: BLE001 - the run dir exists: still run the post-steps
            label = _unexpected(exc)
            _err(label)
            try:
                return finish_run(run_dir, mode=mode, agent_error=label, secrets=secrets)
            except Exception as exc2:  # noqa: BLE001
                _err(_unexpected(exc2))
                return EXIT_NO_PBIP
    finally:
        _close_sources(mstr, *opened)


def _run_in_dir(run_dir: Path, settings: Settings, secrets: list[str], llm: Any, mstr: Any,
                dossier_id: str, name: str | None, *, interactive: bool, mode: str,
                config: Path, overrides: Path | None, notes: str | None,
                opened: list[Any]) -> int:
    """Steps 5-6 of ``migrate`` once the run dir exists. ``opened`` receives the Snowflake
    and MySQL sources (closed by the caller)."""
    ovr = Path(overrides) if overrides else Path(config).resolve().parent / "overrides.yaml"
    snowflake = SnowflakeMetadata(settings)
    opened[0] = snowflake
    mysql = MysqlMetadata(settings)
    opened[1] = mysql
    ctx = RunContext(settings=settings, run_dir=run_dir, mstr=mstr, snowflake=snowflake,
                     mysql=mysql, overrides_path=ovr)
    agent_error: str | None = None
    try:
        agent = build_agent(settings, ctx, interactive, model=llm)
        prompt = task_prompt(dossier_id, dossier_name=name, notes=notes, mode=mode,
                             interactive=interactive)
        log.info("Running the migration agent (%s mode%s)", mode,
                 ", interactive" if interactive else "")
        state = run_agent(agent, prompt, thread_id=f"{run_dir.name}-{uuid.uuid4().hex[:8]}",
                          on_interrupt=make_interrupt_handler(secrets) if interactive else None)
        log.info("Agent finished: %s", clean_text(_final_message(state), secrets, limit=500))
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - report, keep going
        agent_error = ("aborted by the user"
                       if isinstance(exc, (KeyboardInterrupt, typer.Abort))
                       else _exc_label(exc))
        log.error("Agent run failed (%s)", agent_error)
        log.debug("Agent failure details", exc_info=True)
    return finish_run(run_dir, mode=mode, agent_error=agent_error, secrets=secrets)


CONFIG_OPT = typer.Option(Path("config.yaml"), "--config", envvar="MSTR2PBI_CONFIG",
                          help="Config YAML (see config.example.yaml).")
CREDS_OPT = typer.Option(None, "--creds-dir", envvar="MSTR2PBI_CREDS_DIR",
                         help="Folder with mstr/snowflake/mysql_creds.json "
                              "(default: the config file's folder).")
VERBOSE_OPT = typer.Option(False, "--verbose", "-v", help="Debug logging (secrets are redacted).")


@app.command()
def migrate(
    dossier: str = typer.Argument(..., help="Dossier ID (32 hex characters) or exact name."),
    interactive: bool = typer.Option(False, "--interactive", "-i",
                                     help="Pause to ask about low-confidence mappings; "
                                          "confirmed mappings are saved to the overrides file."),
    out: Path | None = typer.Option(None, "--out",
                                    help="Run folder (new or empty). Default: runs/<dossier name>/."),
    mode: StorageMode = typer.Option(StorageMode.IMPORT, "--mode", case_sensitive=False,
                                     help="Storage mode. import is the only fully supported "
                                          "mode; directquery is recorded and flagged as untested."),
    config: Path = CONFIG_OPT,
    overrides: Path | None = typer.Option(None, "--overrides",
                                          help="Mapping overrides YAML. Default: overrides.yaml "
                                               "beside the config file."),
    notes: str | None = typer.Option(None, "--notes", help="Free-text business notes for the agent."),
    creds_dir: Path | None = CREDS_OPT,
    verbose: bool = VERBOSE_OPT,
) -> None:
    """Migrate one dossier to a PBIP folder and write REPORT.md."""
    with _logging(verbose) as flt:
        try:
            code = _migrate(dossier, interactive=interactive, out=out, mode=mode.value,
                            config=config, overrides=overrides, notes=notes,
                            creds_dir=creds_dir, flt=flt)
        except _Fail as fail:
            _err(fail.message)
            code = fail.code
        except Exception as exc:  # noqa: BLE001 - never a traceback or exception message
            _err(_unexpected(exc))
            code = EXIT_ERROR
    raise typer.Exit(code)


# ---------------------------------------------------------------- preflight
def _check_llm(settings: Settings) -> tuple[bool, str, str]:
    """(ok, failure label, hint). PreflightError messages are safe by construction."""
    try:
        preflight(get_llm(settings))
        return True, "", ""
    except PreflightError as exc:
        return False, f"PreflightError: {exc}", HINT_LLM
    except Exception as exc:  # noqa: BLE001
        return False, _exc_label(exc), HINT_LLM


def _check_source(make: Callable[[], Any], probe: str, close: str,
                  hint: str) -> tuple[bool, str, str]:
    """(ok, exception class label, hint): never the message, which may hold host names."""
    obj = None
    try:
        obj = make()
        getattr(obj, probe)()
        return True, "", ""
    except Exception as exc:  # noqa: BLE001
        return False, _exc_label(exc), hint
    finally:
        if obj is not None:
            try:
                getattr(obj, close)()
            except Exception:  # noqa: BLE001
                pass


@app.command("preflight")
def preflight_cmd(
    config: Path = CONFIG_OPT,
    creds_dir: Path | None = CREDS_OPT,
    check_sources: bool = typer.Option(False, "--check-sources",
                                       help="Also check MSTR login/logout and Snowflake/MySQL "
                                            "list-tables (read-only)."),
    verbose: bool = VERBOSE_OPT,
) -> None:
    """Check the LLM (token + one tool-calling request) and optionally the data sources."""
    with _logging(verbose) as flt:
        try:
            code = _preflight(config, creds_dir, check_sources, flt)
        except _Fail as fail:
            _err(fail.message)
            code = fail.code
        except Exception as exc:  # noqa: BLE001 - never a traceback or exception message
            _err(_unexpected(exc))
            code = EXIT_ERROR
    raise typer.Exit(code)


def _preflight(config: Path, creds_dir: Path | None, check_sources: bool,
               flt: RedactingFilter) -> int:
    settings = _load(config, creds_dir)
    flt.set_secrets(secret_values(settings))
    results: list[tuple[str, bool, str, str]] = [("LLM", *_check_llm(settings))]
    if check_sources:
        results.append(("MSTR", *_check_source(lambda: _LoginProbe(settings), "probe",
                                               "close", HINT_MSTR)))
        results.append(("Snowflake", *_check_source(lambda: SnowflakeMetadata(settings),
                                                    "list_objects", "close", HINT_SNOWFLAKE)))
        results.append(("MySQL", *_check_source(lambda: MysqlMetadata(settings),
                                                "list_tables", "close", HINT_MYSQL)))
    secrets = flt.secrets
    for system, ok, label, hint in results:
        if ok:
            typer.echo(f"{system}: PASS")
        else:
            typer.echo(f"{system}: FAIL ({clean_text(label, secrets)}) - {hint}")
    failed = [r for r in results if not r[1]]
    if failed:
        _err(f"{len(failed)} check(s) failed.")
        return EXIT_ERROR
    typer.echo("OK")
    return EXIT_OK


class _LoginProbe:
    """MSTR login for ``preflight --check-sources``; ``close`` logs out."""

    def __init__(self, settings: Settings):
        self.client = MstrClient(settings.mstr)

    def probe(self) -> None:
        self.client.login()

    def close(self) -> None:
        self.client.logout()


__all__ = ["app", "finish_run", "make_interrupt_handler", "prepare_run_dir", "safe_dirname",
           "RedactingFilter", "StorageMode"]
