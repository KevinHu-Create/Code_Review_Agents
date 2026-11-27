"""Read-only, bounded evidence from explicit Git commit objects.

Symbol results describe Python syntax, never a resolved call graph. No target
module is imported, no working-tree source is read, and Git transports are
disabled (including lazy retrieval of missing partial-clone objects).
"""

from __future__ import annotations

import ast
import hashlib
import os
from pathlib import Path, PureWindowsPath
import re
import subprocess
from typing import Any


class SourceToolError(Exception):
    """An expected source-tool failure safe to expose as a structured error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class SnapshotRepository:
    """Inspect only the configured head/base commits of one local Git repo.

    ``path_prefix`` names a complete file or directory, not a Git pathspec.
    All limits are applied locally even if a caller supplies no response budget.
    ``coverage.complete`` concerns the declared scan scope, not semantic recall.
    """

    MAX_SCAN_FILES = 2000
    MAX_SCAN_BYTES = 20_000_000
    MAX_TREE_ENTRIES = 50_000
    MAX_RESULTS = 200
    MAX_DEFINITION_LINES = 120
    GIT_TIMEOUT_SECONDS = 15

    def __init__(
        self,
        repo_path: str | Path,
        *,
        repo_id: str,
        head_sha: str,
        base_sha: str | None = None,
        max_file_bytes: int = 1_000_000,
    ) -> None:
        if not isinstance(repo_id, str) or not repo_id.strip() or len(repo_id) > 512:
            raise SourceToolError("invalid_repository", "repo_id must contain 1 through 512 characters")
        self.repo_id = repo_id
        self._repo_path = Path(repo_path).resolve()
        if not self._repo_path.is_dir():
            raise SourceToolError("invalid_repository", "The configured repository directory does not exist")
        self.max_file_bytes = self._positive_int(max_file_bytes, "max_file_bytes")
        self.head_sha = self._validate_commit(head_sha)
        self.base_sha = self._validate_commit(base_sha) if base_sha is not None else None
        self._trees: dict[str, tuple[list[dict[str, Any]], int]] = {}

    def read_source(
        self, path: str, start_line: int = 1, end_line: int | None = None,
        revision: str = "head",
    ) -> dict[str, Any]:
        sha = self._revision(revision)
        path = self._path(path)
        start_line = self._positive_int(start_line, "start_line")
        if end_line is not None:
            end_line = self._positive_int(end_line, "end_line")
            if end_line < start_line:
                raise SourceToolError("invalid_range", "end_line must be at least start_line")
        entries, omitted = self._tree(sha)
        entry = next((item for item in entries if item["path"] == path), None)
        if entry is None:
            code = "path_not_indexed" if omitted else "path_not_found"
            raise SourceToolError(code, "Path is not an indexed file in the selected commit")
        reason = self._skip_reason(entry)
        if reason:
            raise SourceToolError(reason, "Selected file cannot be read: " + reason)
        raw = self._git("cat-file", "blob", entry["object_sha"])
        text = self._decode(raw)
        if text is None:
            raise SourceToolError("binary_or_non_utf8", "Selected file is binary or not UTF-8 text")
        lines = self._lines(text)
        if not lines:
            raise SourceToolError("empty_file", "Selected file is empty and has no source lines")
        if start_line > max(1, len(lines)):
            raise SourceToolError("invalid_range", "start_line is beyond the end of the selected file")
        requested_end = end_line
        last = min(end_line or len(lines), len(lines))
        match = self._match(entry, raw, lines, start_line, last)
        match["total_lines"] = len(lines)
        result = self._result(revision, sha, "file", path)
        result["matches"] = [match]
        result["coverage"].update(files_in_scope=1, files_scanned=1, bytes_scanned=len(raw))
        if requested_end is not None and requested_end > len(lines):
            result["truncated"] = True
            result["warnings"].append("Requested end_line exceeds the file; returned available lines")
        return result

    def search_repository(
        self, query: str, revision: str = "head", path_prefix: str = "",
        max_results: int = 20, context_lines: int = 3,
    ) -> dict[str, Any]:
        if not isinstance(query, str) or not query or "\n" in query or "\r" in query or "\0" in query:
            raise SourceToolError("invalid_query", "query must be a nonempty, single-line literal")
        max_results = self._result_limit(max_results)
        if type(context_lines) is not int or not 0 <= context_lines <= 20:
            raise SourceToolError("invalid_argument", "context_lines must be an integer from 0 through 20")
        result, files = self._scan(revision, path_prefix, python_only=False)
        result["coverage"]["matching"] = "literal_case_sensitive"
        count = 0
        for entry, raw, text in files:
            lines = self._lines(text)
            for number, line in enumerate(lines, 1):
                if query not in line:
                    continue
                count += 1
                if len(result["matches"]) < max_results:
                    match = self._match(entry, raw, lines, max(1, number - context_lines),
                                        min(len(lines), number + context_lines))
                    match.update(match_kind="literal", matched_line=number)
                    result["matches"].append(match)
        self._finish_matches(result, count, max_results)
        return result

    def query_symbol(
        self, symbol: str, kind: str = "definitions", revision: str = "head",
        path_prefix: str = "", max_results: int = 20,
    ) -> dict[str, Any]:
        if not isinstance(symbol, str) or not symbol or not all(part.isidentifier() for part in symbol.split(".")):
            raise SourceToolError("invalid_symbol", "symbol must contain Python identifiers separated by dots")
        if kind not in {"definitions", "references", "calls"}:
            raise SourceToolError("invalid_kind", "kind must be definitions, references, or calls")
        max_results = self._result_limit(max_results)
        result, files = self._scan(revision, path_prefix, python_only=True)
        coverage = result["coverage"]
        coverage.update(matching="python_ast_syntactic", semantic_resolution=False,
                        files_parsed=0, syntax_error_count=0, unresolved_call_sites=0)
        result["warnings"].append("Python AST matches are syntactic candidates; imports, aliases and dynamic dispatch are not resolved")
        if "." in symbol and kind != "definitions":
            result["warnings"].append("Qualified reference/call query matches the final name only; receiver identity is not verified")
        count = 0
        clipped = 0
        for entry, raw, text in files:
            if re.search(r"\r(?!\n)", text):
                self._record_skip(result, entry["path"], "unsupported_line_endings")
                result["warnings"].append("Skipped Python file with standalone CR line endings: " + entry["path"])
                continue
            try:
                tree = ast.parse(text.removeprefix("\ufeff"), filename=entry["path"])
            except (SyntaxError, ValueError, RecursionError) as exc:
                coverage["syntax_error_count"] += 1
                self._record_skip(result, entry["path"], "python_parse_error", detail=str(exc)[:240])
                continue
            coverage["files_parsed"] += 1
            lines = self._lines(text)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and not isinstance(node.func, (ast.Name, ast.Attribute)):
                    coverage["unresolved_call_sites"] += 1
            candidates = self._symbol_nodes(tree, symbol, kind, entry["path"])
            for node, extra in candidates:
                count += 1
                if len(result["matches"]) >= max_results:
                    continue
                if kind == "definitions":
                    first = min([node.lineno] + [item.lineno for item in node.decorator_list])
                    natural_end = node.end_lineno or node.lineno
                    last = min(natural_end, first + self.MAX_DEFINITION_LINES - 1)
                    extra.update(definition_line=node.lineno, symbol_end_line=natural_end,
                                 code_truncated=last < natural_end)
                    clipped += int(last < natural_end)
                else:
                    first = max(1, node.lineno - 3)
                    last = min(len(lines), node.lineno + 3)
                match = self._match(entry, raw, lines, first, last)
                match.update(extra, matched_line=node.lineno, match_kind=kind,
                             resolution="syntactic", node_type=type(node).__name__)
                result["matches"].append(match)
        if coverage["syntax_error_count"]:
            result["warnings"].append(f"Could not parse {coverage['syntax_error_count']} Python file(s); see coverage.skipped_files")
        if clipped:
            result["truncated"] = True
            result["warnings"].append(f"Clipped {clipped} definition(s) to {self.MAX_DEFINITION_LINES} lines")
        self._finish_matches(result, count, max_results)
        return result

    def _git(self, *args: str, input_bytes: bytes | None = None) -> bytes:
        # Clear inherited Git paths/config, so only this configured repo is read.
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1",
                   GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0",
                   GIT_PAGER="cat", GIT_OPTIONAL_LOCKS="0")
        command = ["git", "--no-pager", "--no-replace-objects", "-c", "core.fsmonitor=false",
                   "-c", "core.pager=cat", "-c", "protocol.allow=never", "-C", str(self._repo_path), *args]
        try:
            completed = subprocess.run(command, input=input_bytes, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, env=env, timeout=self.GIT_TIMEOUT_SECONDS,
                                       check=False, shell=False)
        except subprocess.TimeoutExpired as exc:
            raise SourceToolError("git_timeout", "Local Git object read timed out") from exc
        except OSError as exc:
            raise SourceToolError("git_unavailable", "Unable to run the local Git executable") from exc
        if completed.returncode:
            # Do not expose host paths, configured remotes, or arbitrary Git stderr.
            raise SourceToolError("git_read_failed", "Local Git object is unavailable or the configured repository is invalid")
        return completed.stdout

    def _validate_commit(self, sha: str) -> str:
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
            raise SourceToolError("invalid_commit", "Commit identity must be a complete 40-character hexadecimal SHA")
        sha = sha.lower()
        if self._git("cat-file", "-t", sha).strip() != b"commit":
            raise SourceToolError("invalid_commit", "Configured SHA must identify a commit object directly")
        return sha

    def _revision(self, revision: str) -> str:
        if revision == "head":
            return self.head_sha
        if revision == "base" and self.base_sha:
            return self.base_sha
        raise SourceToolError("invalid_revision", "revision must be head, or base when a base snapshot is configured")

    @staticmethod
    def _path(path: str, *, prefix: bool = False) -> str:
        if not isinstance(path, str):
            raise SourceToolError("invalid_path", "Path must be a repository-relative string")
        if prefix and path == "":
            return ""
        if not path or path.startswith("/") or "\\" in path or PureWindowsPath(path).drive or any(ord(c) < 32 for c in path):
            raise SourceToolError("invalid_path", "Absolute paths and control characters are not allowed")
        if prefix:
            path = path.rstrip("/")
        if any(part in {"", ".", "..", ".git"} for part in path.split("/")):
            raise SourceToolError("invalid_path", "Path traversal and noncanonical paths are not allowed")
        return path

    def _tree(self, sha: str) -> tuple[list[dict[str, Any]], int]:
        if sha not in self._trees:
            output = self._git("ls-tree", "-r", "-z", "-l", "--full-tree", sha)
            entries: list[dict[str, Any]] = []
            omitted = 0
            for record in output.split(b"\0"):
                if not record:
                    continue
                if len(entries) >= self.MAX_TREE_ENTRIES:
                    omitted += 1
                    continue
                header, path = record.split(b"\t", 1)
                mode, object_type, object_sha, size = header.split()
                entries.append({"path": path.decode("utf-8", errors="surrogateescape"),
                                "mode": mode.decode(), "type": object_type.decode(),
                                "object_sha": object_sha.decode(), "size": int(size) if size != b"-" else 0})
            self._trees[sha] = (entries, omitted)
        return self._trees[sha]

    def _skip_reason(self, entry: dict[str, Any]) -> str | None:
        if entry["mode"] not in {"100644", "100755"} or entry["type"] != "blob":
            return "unsupported_file_type"
        if entry["size"] > self.max_file_bytes:
            return "file_size_limit"
        return None

    @staticmethod
    def _decode(raw: bytes) -> str | None:
        if b"\0" in raw:
            return None
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return None

    @staticmethod
    def _lines(text: str) -> list[str]:
        # Git anchors lines on LF. str.splitlines also splits valid string data
        # such as U+2028 and Python form-feed indentation, corrupting AST spans.
        parts = text.split("\n")
        return [part + "\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])

    def _scan(self, revision: str, path_prefix: str, *, python_only: bool) -> tuple[dict[str, Any], list[tuple[dict[str, Any], bytes, str]]]:
        sha = self._revision(revision)
        prefix = self._path(path_prefix, prefix=True)
        result = self._result(revision, sha, "python_files" if python_only else "text_files", prefix)
        coverage = result["coverage"]
        entries, tree_omitted = self._tree(sha)
        coverage["tree_entries_omitted"] = tree_omitted
        coverage["excluded_non_python_files"] = 0
        if tree_omitted:
            coverage["complete"] = False
            result["truncated"] = True
            result["warnings"].append(f"Tree inventory limit omitted {tree_omitted} entries; selected scope may be incomplete")
        selected = []
        selected_bytes = 0
        for entry in entries:
            path = entry["path"]
            if prefix and path != prefix and not path.startswith(prefix + "/"):
                continue
            if python_only and not path.endswith(".py"):
                coverage["excluded_non_python_files"] += 1
                continue
            coverage["files_in_scope"] += 1
            reason = self._skip_reason(entry)
            if not reason and len(selected) >= self.MAX_SCAN_FILES:
                reason = "scan_file_limit"
            if not reason and selected_bytes + entry["size"] > self.MAX_SCAN_BYTES:
                reason = "scan_byte_limit"
            if reason:
                self._record_skip(result, path, reason)
                continue
            selected.append(entry)
            selected_bytes += entry["size"]
        files = []
        # A single cat-file batch avoids launching one process for every file.
        output = self._git("cat-file", "--batch", input_bytes="".join(item["object_sha"] + "\n" for item in selected).encode()) if selected else b""
        cursor = 0
        for entry in selected:
            end = output.find(b"\n", cursor)
            header = output[cursor:end].split()
            if end < 0 or header != [entry["object_sha"].encode(), b"blob", str(entry["size"]).encode()]:
                raise SourceToolError("git_read_failed", "Git returned an unavailable or inconsistent blob")
            cursor = end + 1
            raw = output[cursor:cursor + entry["size"]]
            cursor += entry["size"] + 1
            if len(raw) != entry["size"] or output[cursor - 1:cursor] != b"\n":
                raise SourceToolError("git_read_failed", "Git returned an incomplete blob")
            coverage["bytes_scanned"] += len(raw)
            text = self._decode(raw)
            if text is None:
                self._record_skip(result, entry["path"], "binary_or_non_utf8")
                continue
            coverage["files_scanned"] += 1
            files.append((entry, raw, text))
        if coverage["files_skipped"]:
            result["warnings"].append(f"Skipped {coverage['files_skipped']} file(s); see coverage.skipped_files and skipped_reasons")
        return result, files

    def _result(self, revision: str, sha: str, scope: str, prefix: str) -> dict[str, Any]:
        return {"repo": self.repo_id, "sha": sha, "revision": revision, "matches": [],
                "truncated": False, "warnings": [],
                "coverage": {"scope": scope, "path_prefix": prefix, "complete": True,
                             "files_in_scope": 0, "files_scanned": 0, "files_skipped": 0,
                             "bytes_scanned": 0, "skipped_files": [], "skipped_reasons": {},
                             "skipped_details_omitted": 0,
                             "limits": {"max_file_bytes": self.max_file_bytes, "max_scan_files": self.MAX_SCAN_FILES,
                                        "max_scan_bytes": self.MAX_SCAN_BYTES, "max_tree_entries": self.MAX_TREE_ENTRIES}}}

    @staticmethod
    def _record_skip(result: dict[str, Any], path: str, reason: str, **extra: Any) -> None:
        coverage = result["coverage"]
        coverage["complete"] = False
        coverage["files_skipped"] += 1
        reasons = coverage["skipped_reasons"]
        reasons[reason] = reasons.get(reason, 0) + 1
        result["truncated"] = True
        if len(coverage["skipped_files"]) < 50:
            coverage["skipped_files"].append({"path": path, "reason": reason, **extra})
        else:
            coverage["skipped_details_omitted"] += 1

    @staticmethod
    def _match(entry: dict[str, Any], raw: bytes, lines: list[str], first: int, last: int) -> dict[str, Any]:
        return {"path": entry["path"], "start_line": first, "end_line": last,
                "code": "".join(lines[first - 1:last]), "blob_sha": entry["object_sha"],
                "content_sha256": hashlib.sha256(raw).hexdigest()}

    @staticmethod
    def _positive_int(value: int, name: str) -> int:
        if type(value) is not int or value < 1:
            raise SourceToolError("invalid_argument", name + " must be a positive integer")
        return value

    def _result_limit(self, value: int) -> int:
        value = self._positive_int(value, "max_results")
        if value > self.MAX_RESULTS:
            raise SourceToolError("invalid_argument", f"max_results must not exceed {self.MAX_RESULTS}")
        return value

    @staticmethod
    def _finish_matches(result: dict[str, Any], count: int, limit: int) -> None:
        result["coverage"].update(matches_found=count, matches_returned=len(result["matches"]))
        if count > limit:
            result["truncated"] = True
            result["warnings"].append(f"Result limit returned {limit} of {count} syntactic/literal matches in scanned files")

    @staticmethod
    def _symbol_nodes(tree: ast.AST, symbol: str, kind: str, path: str) -> list[tuple[Any, dict[str, Any]]]:
        found: list[tuple[Any, dict[str, Any]]] = []
        tail = symbol.rsplit(".", 1)[-1]
        if kind == "definitions":
            module = path[:-3].replace("/", ".")

            pending: list[tuple[ast.AST, list[str]]] = [(tree, [])]
            while pending:
                node, parents = pending.pop()
                is_definition = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                nested = parents + [node.name] if is_definition else parents
                if is_definition:
                    qualified = ".".join(nested)
                    if ("." not in symbol and node.name == symbol) or qualified == symbol or qualified.endswith("." + symbol) or module + "." + qualified == symbol:
                        found.append((node, {"symbol": node.name, "qualified_name": qualified,
                                             "module_qualified_name": module + "." + qualified}))
                for child in ast.iter_child_nodes(node):
                    pending.append((child, nested))
        else:
            for node in ast.walk(tree):
                target = node.func if kind == "calls" and isinstance(node, ast.Call) else node if kind == "references" else None
                name = target.id if isinstance(target, ast.Name) else target.attr if isinstance(target, ast.Attribute) else None
                if name == tail:
                    extra = {"symbol": name, "name_only": True}
                    if kind == "references":
                        extra["reference_context"] = type(target.ctx).__name__
                    found.append((node, extra))
        return sorted(found, key=lambda item: (item[0].lineno, item[0].col_offset))
