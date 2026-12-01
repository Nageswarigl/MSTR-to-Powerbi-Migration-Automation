"""Assemble the Deep Agents migration agent (deepagents 0.7.x ``create_deep_agent``).

Filesystem: a ``CompositeBackend`` whose default is a ``GuardedFilesystemBackend`` rooted
at the run directory in ``virtual_mode`` (``..``/``~``/absolute escapes are refused, so the
agent sees only ``runs/<dossier>/`` as ``/``), plus a read-only route ``/skills/`` onto the
packaged skills folder. The guard (``fsguard``) is the authoritative policy: it
normalises every path (resolve, NFC, casefold) and denies writing the code-owned
artifacts, ``/pbip``, ``/sources``, ``/skills`` and ``/validation*``, and denies reading
credential-like files and the compiler's private build folders. The
``FilesystemPermission`` rules below are only a first, case-sensitive layer that gives
clearer messages for the exact spellings.

Interactive mode (``interactive=True``): the tools ``ask_user`` and ``confirm_mapping``
are registered and gated with Deep Agents/LangChain human-in-the-loop (``interrupt_on``);
an in-memory checkpointer is attached (required for interrupts). A run then stops with
``state["__interrupt__"]``; resume with
``agent.invoke(Command(resume={"decisions": [...]}), config)`` on the same
``thread_id`` -- see :func:`run_agent` and the Task 10 report. Decisions:

* ``ask_user``        -> ``{"type": "respond", "message": "<answer>"}``
* ``confirm_mapping`` -> ``{"type": "approve"}`` (tool runs, override saved),
  ``{"type": "edit", "edited_action": {"name": "confirm_mapping", "args": {...}}}`` or
  ``{"type": "reject", "message": "<why>"}`` (nothing saved).
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from deepagents import FilesystemPermission, create_deep_agent
from deepagents.backends.composite import CompositeBackend
from langchain_core.language_models.chat_models import BaseChatModel
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from mstr2pbi.agent.fsguard import GuardedFilesystemBackend, ReadOnlyFilesystemBackend
from mstr2pbi.agent.subagents import SUBAGENTS
from mstr2pbi.agent.tools import (
    ALL_TOOL_NAMES, DOSSIER_FILE, INTERACTIVE_TOOLS, MAPPING_FILE, MAX_COMPILE_ATTEMPTS,
    NOTES_FILE, PBIP_DIR,
    SCHEMAS_FILE, SOURCES_DIR, SPEC_FILE, VALIDATION_JSON, VALIDATION_TXT, RunContext,
    build_tools, subagent_compile_tool,
)
from mstr2pbi.config import Settings

SKILLS_DIR = Path(__file__).resolve().parent / "skills"
SKILLS_ROUTE = "/skills/"
AGENT_NAME = "mstr2pbi"
MAX_RESUMES = 200

INTERRUPT_ON: dict[str, dict] = {
    "ask_user": {"allowed_decisions": ["respond"],
                 "description": "The migration agent has a question for you."},
    "confirm_mapping": {"allowed_decisions": ["approve", "edit", "reject"],
                        "description": "Confirm this mapping (it will be saved as an override)."},
}

_PROTECTED_WRITES = [f"/{DOSSIER_FILE}", f"/{SCHEMAS_FILE}", f"/{MAPPING_FILE}", f"/{SPEC_FILE}",
                     f"/{VALIDATION_JSON}", f"/{VALIDATION_TXT}", "/REPORT.md",
                     f"/{PBIP_DIR}", f"/{PBIP_DIR}/**", f"/{SOURCES_DIR}/**",
                     "/skills", "/skills/**"]
_SECRET_PATTERNS = ["/**/*creds*", "/**/*.env", "/**/.env", "/**/*.pem", "/**/*.key",
                    "/**/*secret*", "/**/*password*"]

PERMISSIONS = [
    FilesystemPermission(operations=["read", "write"], paths=_SECRET_PATTERNS, mode="deny"),
    FilesystemPermission(operations=["write"], paths=_PROTECTED_WRITES, mode="deny"),
]

SYSTEM_PROMPT = f"""You are the orchestrator of a MicroStrategy (MSTR) dossier -> Power BI
migration. One dossier per run. Output: a Power BI Project (PBIP) compiled by code from a
report spec, plus the artifacts and notes a human reviewer needs.

Principle: the LLM decides meaning (field -> column mapping, DAX, visual choice, page
layout); deterministic code does every API call and writes every file in TMDL/PBIR. You
never write TMDL or PBIR yourself. Never fabricate columns: never invent a MySQL table or
column, never guess a name you have not seen in a tool result. When something cannot be
mapped or translated, flag it instead: it becomes a placeholder visual or a flagged
measure plus an entry in the spec flags, and it is listed in report_notes.md.

Hard rules:
- NEVER rename a table: every TableSpec.name equals the MySQL source table name exactly.
- Text, shape, image and rich-text dossier fields become placeholder visuals (the spec has
  no body-text field); unsupported or custom visuals become placeholders too.
- Visual bindings in the spec draft are objects ({{"table","column"}} or {{"measure"}}),
  never hand-escaped strings.
- If the dossier has no pages the compiler adds one blank page and returns a report note
  (from pbir.report_notes); copy that note into report_notes.md.
- Never write credentials, tokens or connection strings anywhere.

Run directory layout (all paths start at '/'; you cannot reach anything outside it):
  /{DOSSIER_FILE}        normalised dossier inventory (written by mstr_get_dossier)
  /{SCHEMAS_FILE}        Snowflake + MySQL metadata (written automatically by schema tools)
  /{MAPPING_FILE}        mappings with confidence + evidence (written by finalize_mapping
                         from /03_mapping.draft.json)
  /{SPEC_FILE}           validated report spec (written by compile_pbip_from_spec from
                         /04_spec.draft.json)
  /{PBIP_DIR}/                compiled PBIP;  /{VALIDATION_TXT} validator output
  /{NOTES_FILE}       YOUR narrative for REPORT.md (write it yourself)
  /sources/            large raw tool results;  /skills/  read-only skills

Workflow (delegate with the task tool; give each subagent the dossier ID and the paths):
1. dossier-analyst  -> /{DOSSIER_FILE}, /01_inventory.md
2. schema-mapper    -> /{SCHEMAS_FILE}, /{MAPPING_FILE}
3. metric-translator -> /measures.draft.json
4. report-designer  -> /04_spec.draft.json, then compile_pbip_from_spec
5. Write /{NOTES_FILE} following the report-template skill (summary, data gathered,
   assumptions, mapping decisions with confidence, DAX translations, flagged and unmapped
   items, report notes from the compiler, manual verification hints). The reviewer
   checks it, so it must exist before step 6.
6. reviewer         -> validate_pbip_tool + coverage + notes check; send its fixes back
                       to the right subagent (at most 2 review rounds).
7. Finally call compile_pbip_from_spec('/04_spec.draft.json') and
   validate_pbip_tool('/{PBIP_DIR}') yourself. The tool keeps one compile attempt in
   reserve for you (subagents can use at most {MAX_COMPILE_ATTEMPTS - 1} of the
   {MAX_COMPILE_ATTEMPTS} per run). Leftover problems are flagged, not hidden.
8. Update /{NOTES_FILE} with the final compile/validation result and any late changes.
Keep your own messages short; large content lives in files.
"""


def build_backend(run_dir: Path) -> CompositeBackend:
    """Run-dir rooted, policy-enforcing filesystem plus the packaged skills mounted
    read-only at /skills/ (see ``fsguard`` for the policy)."""
    return CompositeBackend(
        default=GuardedFilesystemBackend(root_dir=Path(run_dir)),
        routes={SKILLS_ROUTE: ReadOnlyFilesystemBackend(root_dir=SKILLS_DIR)},
    )


GENERAL_PURPOSE_NAME = "general-purpose"
# read-only source tools; the compile tool is added as the capped subagent variant
GENERAL_PURPOSE_TOOLS = ("mstr_get_dossier", "mstr_get_object", "mstr_get_lineage",
                         "snowflake_describe", "snowflake_view_ddl", "mysql_list_tables",
                         "mysql_describe", "mysql_profile", "get_overrides",
                         "validate_pbip_tool")
GENERAL_PURPOSE_PROMPT = """You are a general-purpose helper of an MSTR -> Power BI
migration. Research the question you are given with the read-only source tools and the
run-directory files, and answer briefly; large content goes into a draft file. Never
fabricate MySQL tables or columns, never write credentials, and never edit files written
by the mstr2pbi tools. compile_pbip_from_spec here keeps one attempt in reserve for the
orchestrator: use it only when asked to compile."""
GENERAL_PURPOSE_DESCRIPTION = (
    "General-purpose helper for multi-step research over the dossier, the source schemas "
    "and the run-directory files (read-only source tools; capped compile attempts).")


def _general_purpose_spec(tools_by_name: dict[str, Any], subagent_compile: Any) -> dict:
    """Explicit ``general-purpose`` subagent. Without it Deep Agents adds a default one
    that inherits every main tool, including the full-budget compile tool, and could
    use the orchestrator's reserved compile attempt."""
    tools = [tools_by_name[n] for n in GENERAL_PURPOSE_TOOLS if n in tools_by_name]
    return {"name": GENERAL_PURPOSE_NAME, "description": GENERAL_PURPOSE_DESCRIPTION,
            "system_prompt": GENERAL_PURPOSE_PROMPT, "tools": tools + [subagent_compile],
            "skills": [SKILLS_ROUTE]}


def _subagent_specs(tools_by_name: dict[str, Any], subagent_compile: Any = None) -> list[dict]:
    specs = []
    for sub in SUBAGENTS:
        unknown = [n for n in sub["tools"] if n not in ALL_TOOL_NAMES]
        if unknown:
            raise ValueError(f"subagent {sub['name']!r} lists unknown tools {unknown}")
        tools = [tools_by_name[n] for n in sub["tools"] if n in tools_by_name]
        if subagent_compile is not None:
            tools = [subagent_compile if t.name == subagent_compile.name else t for t in tools]
        specs.append({**sub, "tools": tools, "skills": [SKILLS_ROUTE]})
    if subagent_compile is not None:
        specs.append(_general_purpose_spec(tools_by_name, subagent_compile))
    return specs


def build_agent(settings: Settings, ctx: RunContext, interactive: bool, *,
                model: BaseChatModel | None = None, checkpointer: Any = None):
    """Return the compiled Deep Agents graph for one run.

    ``model`` defaults to ``get_llm(settings)`` (tests pass a scripted fake). Interactive
    runs get ``interrupt_on`` and a checkpointer (``InMemorySaver`` unless given)."""
    if model is None:
        from mstr2pbi.llm.client import get_llm

        model = get_llm(settings)
    tools = build_tools(ctx, interactive=interactive)
    by_name = {t.name: t for t in tools}
    if interactive and checkpointer is None:
        checkpointer = InMemorySaver()
    return create_deep_agent(
        model=model,
        tools=tools,
        system_prompt=SYSTEM_PROMPT,
        subagents=_subagent_specs(by_name, subagent_compile_tool(ctx)),
        skills=[SKILLS_ROUTE],
        backend=build_backend(ctx.run_dir),
        permissions=PERMISSIONS,
        interrupt_on={k: v for k, v in INTERRUPT_ON.items() if k in by_name} if interactive else None,
        checkpointer=checkpointer,
        name=AGENT_NAME,
    )


def task_prompt(dossier_id: str, *, dossier_name: str | None = None, notes: str | None = None,
                mode: str = "import", interactive: bool = False) -> str:
    """The first user message for a migration run (used by the CLI)."""
    lines = [f"Migrate MSTR dossier {dossier_id}"
             + (f" ({dossier_name!r})" if dossier_name else "") + " to Power BI.",
             f"Storage mode: {mode}.",
             "Interactive run: ask the user about low-confidence mappings and untranslatable "
             "metrics." if interactive else
             "Autonomous run: never wait for a human; decide, flag and continue."]
    if notes:
        lines.append(f"Business notes from the user: {notes}")
    return "\n".join(lines)


def run_agent(agent, message: str, *, thread_id: str,
              on_interrupt: Callable[[dict], list[dict]] | None = None,
              max_resumes: int = MAX_RESUMES) -> dict:
    """Invoke ``agent`` and drive human-in-the-loop pauses until it finishes.

    ``on_interrupt(request)`` receives each HITL request (``{"action_requests": [{name,
    args, description}], "review_configs": [...]}``) and returns one decision per action
    request, in order. Without a handler an interrupt raises ``RuntimeError``."""
    config = {"configurable": {"thread_id": thread_id}}
    state = agent.invoke({"messages": [{"role": "user", "content": message}]}, config)
    for _ in range(max_resumes):
        interrupts = state.get("__interrupt__") if isinstance(state, dict) else None
        if not interrupts:
            return state
        if on_interrupt is None:
            raise RuntimeError("agent asked for human input but no handler was given")
        resume: dict[str, Any] = {}
        for intr in interrupts:
            resume[intr.id] = {"decisions": on_interrupt(intr.value)}
        payload = next(iter(resume.values())) if len(resume) == 1 else resume
        state = agent.invoke(Command(resume=payload), config)
    raise RuntimeError(f"agent still waiting for input after {max_resumes} answers")


__all__ = ["AGENT_NAME", "INTERACTIVE_TOOLS", "INTERRUPT_ON", "PERMISSIONS", "SKILLS_DIR",
           "SKILLS_ROUTE", "SYSTEM_PROMPT", "build_agent", "build_backend", "run_agent",
           "task_prompt"]
