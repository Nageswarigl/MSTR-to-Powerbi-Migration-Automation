"""Filesystem policy for the agent, enforced inside the backend.

Deep Agents' ``FilesystemPermission`` globs are case- and normalisation-sensitive, while
the default macOS (APFS) and Windows filesystems are not, so ``/01_DOSSIER.json`` or an
NFD-spelled name would slip past them. Here every path is resolved by the backend (``.``,
``//``, symlinks), taken relative to the run dir, then NFC-normalised and casefolded
before it is compared with the protected names. The check applies to every backend
operation (read, write, edit, delete, upload, download, ls, glob, grep), so it holds no
matter which tool or middleware calls the backend.

Policy (top-level names in the run directory, compared after normalisation):

* write-denied: the code-owned files (01_dossier.json, 02_schemas.json, 03_mapping.json,
  04_spec.json, REPORT.md), any ``validation*`` entry, and the ``pbip``, ``sources`` and
  ``skills`` entries and everything below them.
* the run directory itself (``/``, ``.``, ``//`` ...) can never be written or deleted,
  nor can a folder that contains a code-owned or hidden entry at any depth.
* read- and write-denied, and hidden from ls/glob/grep: credential-like names at any
  depth (``*creds*``, ``*credential*``, ``*secret*``, ``*password*``, ``.env``,
  ``*.env``, ``*.pem``, ``*.key``) and the compiler's private build folders
  (``.mstr2pbi-build*``).
"""
from __future__ import annotations

import asyncio
import os
import posixpath
import unicodedata
from pathlib import Path

from deepagents.backends.filesystem import FilesystemBackend
from deepagents.backends.protocol import (
    DeleteResult, EditResult, FileDownloadResponse, FileUploadResponse, GlobResult,
    GrepResult, LsResult, ReadResult, WriteResult,
)

BUILD_PREFIX = ".mstr2pbi-build"
CODE_OWNED_FILES = frozenset({"01_dossier.json", "02_schemas.json", "03_mapping.json",
                              "04_spec.json", "report.md"})
CODE_OWNED_DIRS = frozenset({"pbip", "sources", "skills"})
CODE_OWNED_PREFIXES = ("validation",)
_SECRET_SUBSTRINGS = ("creds", "credential", "secret", "password")
_SECRET_SUFFIXES = (".env", ".pem", ".key")


def norm(path: str) -> str:
    """Canonical comparison form: NFC, casefolded, '/'-separated, no leading '/'."""
    p = posixpath.normpath("/" + path.replace("\\", "/")).lstrip("/")
    p = "" if p == "." else p
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", p).casefold())


def _parts(rel: str) -> list[str]:
    return [x for x in rel.split("/") if x]


def is_hidden(rel: str) -> bool:
    """Credential-like or private build path: no read, no write, not listed."""
    for part in _parts(norm(rel)):
        if part.startswith(BUILD_PREFIX):
            return True
        if any(s in part for s in _SECRET_SUBSTRINGS):
            return True
        if part.endswith(_SECRET_SUFFIXES):
            return True
    return False


def is_code_owned(rel: str) -> bool:
    """Path the agent may read but never create, change or delete."""
    parts = _parts(norm(rel))
    if not parts:
        return False
    top = parts[0]
    if top in CODE_OWNED_DIRS or top.startswith(CODE_OWNED_PREFIXES):
        return True
    return len(parts) == 1 and top in CODE_OWNED_FILES


_DENIED = "permission denied: {path} is {why}"


class GuardedFilesystemBackend(FilesystemBackend):
    """``FilesystemBackend`` (virtual mode) that enforces the run-dir policy above."""

    def __init__(self, root_dir: str | Path, max_file_size_mb: int = 10) -> None:
        super().__init__(root_dir=root_dir, virtual_mode=True, max_file_size_mb=max_file_size_mb)

    # ---------------------------------------------------------------- checks
    def _rels(self, key: str) -> list[str]:
        """The requested path and its resolved target, relative to the root."""
        rels = [norm(key)]
        try:
            full = self._resolve_path(key)
            rels.append(norm(full.relative_to(self.cwd).as_posix()))
        except (ValueError, OSError):
            pass  # the base method reports traversal / loop errors itself
        return rels

    def _deny(self, key: str, write: bool) -> str | None:
        rels = self._rels(key)
        if any(is_hidden(r) for r in rels):
            return _DENIED.format(path=key, why="protected (credentials or private build data)")
        if write and any(r == "" for r in rels):
            return _DENIED.format(path=key, why="the run directory itself (it can never be "
                                  "written, overwritten or deleted)")
        if write and any(is_code_owned(r) for r in rels):
            return _DENIED.format(path=key, why="written only by mstr2pbi tools (read-only "
                                  "for the agent; write a draft file instead)")
        return None

    def _holds_code_owned(self, key: str) -> bool:
        """True if ``key`` resolves to a directory that contains a code-owned or hidden
        entry at any depth (deleting it would remove them recursively)."""
        try:
            full = self._resolve_path(key)
            if full.is_symlink() or not full.is_dir():
                return False
            for dirpath, dirnames, filenames in os.walk(full, followlinks=False):
                for name in dirnames + filenames:
                    rel = (Path(dirpath) / name).relative_to(self.cwd).as_posix()
                    if is_code_owned(rel) or is_hidden(rel):
                        return True
        except (ValueError, OSError):
            return True  # cannot inspect it: do not delete it
        return False

    def _visible(self, path: str) -> bool:
        return not is_hidden(path)

    # ---------------------------------------------------------------- reads
    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        if err := self._deny(file_path, write=False):
            return ReadResult(error=err)
        return super().read(file_path, offset, limit)

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        allowed = [p for p in paths if not self._deny(p, write=False)]
        got = iter(super().download_files(allowed)) if allowed else iter(())
        return [next(got) if p in allowed else
                FileDownloadResponse(path=p, content=None, error="permission_denied")
                for p in paths]

    def ls(self, path: str) -> LsResult:
        if err := self._deny(path, write=False):
            return LsResult(error=err)
        res = super().ls(path)
        if isinstance(res, LsResult) and res.entries is not None:
            res.entries = [e for e in res.entries if self._visible(e.get("path", ""))]
        return res

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        if path is not None and (err := self._deny(path, write=False)):
            return GlobResult(error=err)
        res = super().glob(pattern, path)
        if getattr(res, "matches", None) is not None:
            res.matches = [m for m in res.matches if self._visible(m.get("path", ""))]
        return res

    def grep(self, pattern: str, path: str | None = None, glob: str | None = None, *,
             max_count: int | None = None, context_lines: int = 0) -> GrepResult:
        if path is not None and (err := self._deny(path, write=False)):
            return GrepResult(error=err)
        res = super().grep(pattern, path, glob, max_count=max_count, context_lines=context_lines)
        if getattr(res, "matches", None) is not None:
            res.matches = [m for m in res.matches if self._visible(m.get("path", ""))]
        return res

    async def agrep(self, pattern: str, path: str | None = None, glob: str | None = None, *,
                    max_count: int | None = None, context_lines: int = 0) -> GrepResult:
        return await asyncio.to_thread(self.grep, pattern, path, glob, max_count=max_count,
                                       context_lines=context_lines)

    # ---------------------------------------------------------------- writes
    def write(self, file_path: str, content: str) -> WriteResult:
        if err := self._deny(file_path, write=True):
            return WriteResult(error=err)
        return super().write(file_path, content)

    def edit(self, file_path: str, old_string: str, new_string: str,
             replace_all: bool = False) -> EditResult:  # noqa: FBT001, FBT002
        if err := self._deny(file_path, write=True):
            return EditResult(error=err)
        return super().edit(file_path, old_string, new_string, replace_all)

    def delete(self, file_path: str) -> DeleteResult:
        if err := self._deny(file_path, write=True):
            return DeleteResult(error=err)
        if self._holds_code_owned(file_path):
            return DeleteResult(error=_DENIED.format(
                path=file_path, why="a folder that contains files written only by mstr2pbi "
                "tools or protected files"))
        return super().delete(file_path)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        allowed = [f for f in files if not self._deny(f[0], write=True)]
        got = iter(super().upload_files(allowed)) if allowed else iter(())
        return [next(got) if f in allowed else
                FileUploadResponse(path=f[0], error="permission_denied") for f in files]


class ReadOnlyFilesystemBackend(FilesystemBackend):
    """Virtual-mode filesystem backend that refuses every mutation (packaged skills)."""

    _ERR = "permission denied: skills are read-only"

    def __init__(self, root_dir: str | Path) -> None:
        super().__init__(root_dir=root_dir, virtual_mode=True)

    def write(self, file_path: str, content: str) -> WriteResult:
        return WriteResult(error=self._ERR)

    def edit(self, file_path: str, old_string: str, new_string: str,
             replace_all: bool = False) -> EditResult:  # noqa: FBT001, FBT002
        return EditResult(error=self._ERR)

    def delete(self, file_path: str) -> DeleteResult:
        return DeleteResult(error=self._ERR)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return [FileUploadResponse(path=p, error="permission_denied") for p, _ in files]
