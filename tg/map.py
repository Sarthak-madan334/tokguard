"""Repository mapping, symbol extraction, search, and targeted read for tokguard."""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import json
import os
import re
import shlex
import time
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import regex as timeout_re

from tg.budget import estimate_tokens, load_config, truncate_output

DEFAULT_IGNORES = {
    ".git",
    ".tokguard",
    "__pycache__",
    "node_modules",
    "dist",
    "build",
    ".venv",
    "venv",
    "*.pyc",
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.log",
    "*.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
}

MAX_SCAN_FILE_BYTES = 1_000_000
DEFAULT_SCAN_FILES = 1_000
DEFAULT_SCAN_BYTES = 50_000_000
DEFAULT_SCAN_SECONDS = 10.0
REGEX_MATCH_TIMEOUT_SECONDS = 0.05
SYMBOL_SOURCE_SUFFIXES = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".go", ".rs", ".java"}


class RegexSearchTimeout(ValueError):
    """Raised when a search pattern exceeds its per-line execution budget."""

REGEX_PATTERNS = {
    # JS/TS
    r"\.(js|jsx|ts|tsx|mjs)$": [
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([a-zA-Z0-9_$]+)"),
        re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([a-zA-Z0-9_$]+)\s*=\s*(?:async\s*)?\("),
        re.compile(r"^\s*(?:export\s+)?class\s+([a-zA-Z0-9_$]+)"),
    ],
    # Go
    r"\.go$": [
        re.compile(r"^\s*func\s+(?:\([^\)]+\)\s+)?([a-zA-Z0-9_]+)\("),
        re.compile(r"^\s*type\s+([a-zA-Z0-9_]+)\s+struct"),
    ],
    # Rust
    r"\.rs$": [
        re.compile(r"^\s*(?:pub(?:\([^\)]+\))?\s+)?fn\s+([a-zA-Z0-9_]+)"),
        re.compile(r"^\s*(?:pub(?:\([^\)]+\))?\s+)?(?:struct|enum|trait)\s+([a-zA-Z0-9_]+)"),
    ],
    # Java
    r"\.java$": [
        re.compile(r"^\s*(?:public|protected|private)?\s*(?:static\s+)?(?:final\s+)?class\s+([a-zA-Z0-9_]+)"),
        re.compile(r"^\s*(?:public|protected|private)?\s*(?:static\s+)?[a-zA-Z0-9_<>\[\]]+\s+([a-zA-Z0-9_]+)\s*\([^\)]*\)\s*(?:throws\s+[^{]+)?\{"),
    ],
}


def load_ignore_patterns(root: Path) -> Set[str]:
    """Load ignore patterns from .gitignore, .tgignore and defaults."""
    patterns = set(DEFAULT_IGNORES)
    for fname in [".gitignore", ".tgignore"]:
        fpath = root / fname
        if fpath.exists():
            for line in fpath.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip().rstrip("/\\")
                if line and not line.startswith("#"):
                    patterns.add(line)
    return patterns


def is_ignored(rel_path: str, patterns: Set[str]) -> bool:
    """Check if a relative path matches any ignore pattern."""
    parts = Path(rel_path).parts
    for part in parts:
        if part in patterns:
            return True
        for pat in patterns:
            if fnmatch.fnmatch(part, pat) or fnmatch.fnmatch(rel_path, pat):
                return True
    return False


def _read_scan_text(fpath: Path) -> Optional[str]:
    """Read a small text file for scanning; skip oversized and binary files."""
    try:
        if fpath.stat().st_size > MAX_SCAN_FILE_BYTES:
            return None
        content = fpath.read_bytes()
    except OSError:
        return None
    if b"\0" in content:
        return None
    return content.decode("utf-8", errors="ignore")


def _resolve_repo_path(fpath: Path, root: Path) -> Optional[Path]:
    """Resolve a path and return it only when its target remains inside the repo."""
    try:
        resolved = fpath.resolve()
        resolved.relative_to(root)
        return resolved
    except (OSError, RuntimeError, ValueError):
        return None


def _iter_scan_files(root: Path, scan_root: Path, patterns: Set[str], deadline: float):
    """Yield eligible files incrementally so directory traversal observes the time limit."""
    try:
        stack = [os.scandir(scan_root)]
    except OSError:
        return
    try:
        while stack:
            if time.monotonic() >= deadline:
                return
            try:
                entry = next(stack[-1])
            except StopIteration:
                stack.pop().close()
                continue
            except OSError:
                stack.pop().close()
                continue

            fpath = Path(entry.path)
            rel_file = fpath.relative_to(root).as_posix()
            if is_ignored(rel_file, patterns):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if _resolve_repo_path(fpath, root) is not None:
                        stack.append(os.scandir(fpath))
                elif entry.is_file(follow_symlinks=True) and _resolve_repo_path(fpath, root) is not None:
                    yield fpath
            except OSError:
                continue
    finally:
        for entries in stack:
            entries.close()


def _scan_limit_message(reason: str, files: int, scanned_bytes: int) -> str:
    return (
f"[Partial results: scan {reason} reached after {files} files / {scanned_bytes} bytes. "
"Narrow with focus (map) or a more specific query (find), or increase the scan limits.]"
    )


def extract_python_symbols(source: str) -> List[str]:
    """Extract classes and functions from Python source using AST."""
    try:
        tree = ast.parse(source)
    except Exception:
        # Fallback to simple regex if syntax error
        funcs = re.findall(r"^\s*def\s+([a-zA-Z0-9_]+)", source, re.M)
        classes = re.findall(r"^\s*class\s+([a-zA-Z0-9_]+)", source, re.M)
        return [f"class {c}" for c in classes] + [f"{f}()" for f in funcs]

    symbols: List[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.append(f"{node.name}()")
        elif isinstance(node, ast.ClassDef):
            methods = [
                n.name
                for n in node.body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                and not n.name.startswith("__")
            ]
            if methods:
                symbols.append(f"class {node.name}[{', '.join(methods[:4])}{'...' if len(methods) > 4 else ''}]")
            else:
                symbols.append(f"class {node.name}")
    return symbols


def extract_regex_symbols(source: str, filename: str) -> List[str]:
    """Extract symbols from non-Python files using regex."""
    for pattern, regex_list in REGEX_PATTERNS.items():
        if re.search(pattern, filename, re.IGNORECASE):
            symbols: List[str] = []
            for line in source.splitlines():
                for r in regex_list:
                    m = r.search(line)
                    if m:
                        name = m.group(1)
                        if "class" in r.pattern or "struct" in r.pattern:
                            symbols.append(f"class {name}")
                        else:
                            symbols.append(f"{name}()")
                        break
            return symbols
    return []


def _extract_symbols_from_text(fpath: Path, content: Optional[str]) -> List[str]:
    """Extract symbols from already-read source text."""
    suffix = fpath.suffix.lower()
    if suffix not in SYMBOL_SOURCE_SUFFIXES or content is None:
        return []

    if suffix == ".py":
        return extract_python_symbols(content)
    return extract_regex_symbols(content, fpath.name)


def extract_symbols(fpath: Path, source_path: Optional[Path] = None) -> List[str]:
    """Extract top symbols from a given file."""
    suffix = fpath.suffix.lower()
    if suffix not in SYMBOL_SOURCE_SUFFIXES:
        return []
    return _extract_symbols_from_text(fpath, _read_scan_text(source_path or fpath))


def generate_repo_map(
    root: Path = Path("."),
    focus: str = "",
    max_scan_files: int = DEFAULT_SCAN_FILES,
    max_scan_bytes: int = DEFAULT_SCAN_BYTES,
    max_scan_seconds: float = DEFAULT_SCAN_SECONDS,
) -> str:
    """Generate compact repo tree with symbol outlines, capped at ~1500 tokens (6000 chars)."""
    root = root.resolve()
    scan_root = (root / focus).resolve() if focus else root
    if not scan_root.is_relative_to(root) or not scan_root.is_dir():
        return "Map focus must be an existing directory inside the repository."
    patterns = load_ignore_patterns(root)
    cache_name = "map.json" if scan_root == root else "map-" + hashlib.sha256(scan_root.relative_to(root).as_posix().encode()).hexdigest()[:16] + ".json"
    cache_path = root / ".tokguard" / cache_name
    cache: dict = {"files": {}}

    if cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:
            cache = {"files": {}}

    updated_cache: dict = {"files": {}}
    map_lines: List[str] = []
    max_scan_files = max(1, int(max_scan_files))
    max_scan_bytes = max(1, int(max_scan_bytes))
    deadline = time.monotonic() + max(0.001, float(max_scan_seconds))
    scanned_files = 0
    scanned_bytes = 0
    partial_reason: Optional[str] = None

    for fpath in _iter_scan_files(root, scan_root, patterns, deadline):
        if scanned_files >= max_scan_files:
            partial_reason = "file limit"
            break
        if time.monotonic() >= deadline:
            partial_reason = "time limit"
            break
        rel_str = fpath.relative_to(root).as_posix()
        resolved_fpath = _resolve_repo_path(fpath, root)
        if resolved_fpath is None:
            continue
        try:
            stat = resolved_fpath.stat()
            mtime = stat.st_mtime
            file_size = stat.st_size
        except Exception:
            scanned_files += 1
            continue
        if scanned_bytes + file_size > max_scan_bytes:
            partial_reason = "byte limit"
            break
        scanned_files += 1
        scanned_bytes += file_size

        is_source = fpath.suffix.lower() in SYMBOL_SOURCE_SUFFIXES
        source_text = _read_scan_text(resolved_fpath) if is_source else None
        content_hash = (
            hashlib.sha256(source_text.encode("utf-8")).hexdigest()
            if source_text is not None
            else None
        )
        cached_entry = cache.get("files", {}).get(rel_str)
        cache_matches = (
            cached_entry
            and cached_entry.get("mtime") == mtime
            and cached_entry.get("size") == file_size
            and (not is_source or cached_entry.get("content_hash") == content_hash)
        )
        if cache_matches:
            symbols = cached_entry.get("symbols", [])
        else:
            symbols = _extract_symbols_from_text(fpath, source_text) if is_source else []

        updated_cache["files"][rel_str] = {
            "mtime": mtime,
            "size": file_size,
            "content_hash": content_hash,
            "symbols": symbols,
        }

        if symbols:
            map_lines.append(f"{rel_str}: {', '.join(symbols)}")
        else:
            map_lines.append(rel_str)

        if time.monotonic() >= deadline:
            partial_reason = "time limit"
            break

    if partial_reason is None and time.monotonic() >= deadline:
        partial_reason = "time limit"
    if partial_reason:
        updated_cache["files"] = {
            **cache.get("files", {}),
            **updated_cache["files"],
        }

    # Save incremental cache
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(updated_cache, indent=2), encoding="utf-8")

    # Check budget (~6000 chars / ~1500 tokens)
    full_text = "\n".join(map_lines)
    partial_message = (
        _scan_limit_message(partial_reason, scanned_files, scanned_bytes)
        if partial_reason
        else ""
    )
    if partial_reason:
        full_text = "\n".join(part for part in (full_text, partial_message) if part)
    if len(full_text) <= 6000:
        return full_text

    # Cap intelligently: keep file paths, drop symbol details if needed
    compacted: List[str] = []
    cur_len = 0
    compact_limit = 5800 - len(partial_message) - bool(partial_message)
    for line in map_lines:
        if cur_len + len(line) > compact_limit:
            compacted.append(f"... [{len(map_lines) - len(compacted)} more files omitted; use 'tg find <symbol>']")
            break
        compacted.append(line)
        cur_len += len(line) + 1
    if partial_message:
        compacted.append(partial_message)

    return "\n".join(compacted)


def find_symbol(
    query: str,
    root: Path = Path("."),
    max_results: int = 5,
    context: int = 0,
    offset: int = 0,
    max_scan_files: int = DEFAULT_SCAN_FILES,
    max_scan_bytes: int = DEFAULT_SCAN_BYTES,
    max_scan_seconds: float = DEFAULT_SCAN_SECONDS,
) -> str:
    """Search with compact matches; request surrounding lines when needed."""
    root = Path(root).resolve()
    max_results = max(1, max_results)
    context = max(0, context)
    offset = max(0, offset)
    patterns = load_ignore_patterns(root)
    try:
        compiled_regex = timeout_re.compile(query, flags=timeout_re.IGNORECASE)
    except timeout_re.error:
        compiled_regex = timeout_re.compile(timeout_re.escape(query), flags=timeout_re.IGNORECASE)

    matches: List[str] = []
    seen_matches = 0
    skipped_large = 0
    stopped_early = False
    max_scan_files = max(1, int(max_scan_files))
    max_scan_bytes = max(1, int(max_scan_bytes))
    deadline = time.monotonic() + max(0.001, float(max_scan_seconds))
    scanned_files = 0
    scanned_bytes = 0
    partial_reason: Optional[str] = None

    for fpath in _iter_scan_files(root, root, patterns, deadline):
        if scanned_files >= max_scan_files:
            partial_reason = "file limit"
            break
        if time.monotonic() >= deadline:
            partial_reason = "time limit"
            break
        rel_file = fpath.relative_to(root).as_posix()
        resolved_fpath = _resolve_repo_path(fpath, root)
        if resolved_fpath is None:
            continue
        try:
            file_size = resolved_fpath.stat().st_size
        except OSError:
            scanned_files += 1
            continue
        if scanned_bytes + file_size > max_scan_bytes:
            partial_reason = "byte limit"
            break
        scanned_files += 1
        scanned_bytes += file_size
        if file_size > MAX_SCAN_FILE_BYTES:
            skipped_large += 1
            continue
        content = _read_scan_text(resolved_fpath)
        if content is None:
            continue

        lines = content.splitlines()
        for idx, line in enumerate(lines):
            try:
                matched = compiled_regex.search(line, timeout=REGEX_MATCH_TIMEOUT_SECONDS)
            except TimeoutError as exc:
                raise RegexSearchTimeout(
                    f"Regex search timed out after {REGEX_MATCH_TIMEOUT_SECONDS:.2f}s; simplify the pattern or search for literal text."
                ) from exc
            if matched:
                if seen_matches < offset:
                    seen_matches += 1
                    continue
                if len(matches) < max_results:
                    line_num = idx + 1
                    ctx: List[str] = []
                    if context:
                        for nearby in range(max(0, idx - context), min(len(lines), idx + context + 1)):
                            marker = ">" if nearby == idx else " "
                            ctx.append(f"{marker} {nearby + 1:4d} | {lines[nearby]}")
                        matches.append(f"{rel_file}:{line_num}\n" + "\n".join(ctx))
                    else:
                        matches.append(f"{rel_file}:{line_num}: {line.strip()}")
                    seen_matches += 1
                    if len(matches) >= max_results:
                        stopped_early = True
                        break
        if stopped_early:
            break
        if time.monotonic() >= deadline:
            partial_reason = "time limit"
            break

    if partial_reason is None and time.monotonic() >= deadline:
        partial_reason = "time limit"
    if not matches:
        result = f"No matches found for '{query}'."
        if skipped_large:
            result += f"\n[Skipped {skipped_large} files larger than {MAX_SCAN_FILE_BYTES // 1_000_000} MB.]"
        if partial_reason:
            result += "\n" + _scan_limit_message(partial_reason, scanned_files, scanned_bytes)
        return truncate_output(
            result,
            load_config(root).get("max_file_read_tokens", 2500),
            "[truncated; refine the query or request a smaller context to continue]",
        )

    res = "\n\n".join(matches)
    if stopped_early:
        res += f"\n\n[Result limit {max_results} reached; increase max_results / --max or refine query.]"
    if skipped_large:
        res += f"\n\n[Skipped {skipped_large} files larger than {MAX_SCAN_FILE_BYTES // 1_000_000} MB.]"
    if partial_reason:
        res += "\n\n" + _scan_limit_message(partial_reason, scanned_files, scanned_bytes)
    limit = load_config(root).get("max_file_read_tokens", 2500)
    if estimate_tokens(res) <= limit:
        return res

    for included in range(len(matches), -1, -1):
        next_offset = offset + included
        marker = (
            f"[truncated; next chunk: tg find --offset {next_offset} "
            f"--max {max_results} --context {context} -- {shlex.quote(query)}]"
        )
        candidate = "\n\n".join([*matches[:included], marker])
        if estimate_tokens(candidate) <= limit:
            return candidate
    return truncate_output(
        res,
        limit,
        "[truncated; reduce context or max_results to continue]",
    )


def file_hash(content: str) -> str:
    """Calculate sha256 hash of content."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def track_session_read(
    filepath: str,
    content: str,
    root: Path = Path("."),
    request_key: str = "file",
    total_lines: Optional[int] = None,
) -> Tuple[bool, int]:
    """
    Track file reads in .tokguard/session.json.
    Returns (is_unchanged, total_lines).
    """
    session_path = root / ".tokguard" / "session.json"
    session: dict = {"read_ranges": {}, "cumulative_tokens": 0, "history": []}
    if session_path.exists():
        try:
            session = json.loads(session_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    read_ranges = session.setdefault("read_ranges", {})
    file_ranges = read_ranges.setdefault(filepath, {})
    curr_hash = file_hash(content)
    if total_lines is None:
        total_lines = len(content.splitlines())

    if file_ranges.get(request_key) == curr_hash:
        return True, total_lines

    file_ranges[request_key] = curr_hash
    session_path.parent.mkdir(parents=True, exist_ok=True)
    session_path.write_text(json.dumps(session, indent=2), encoding="utf-8")
    return False, total_lines


def read_range(filepath: str, start: int, end: int, root: Path = Path(".")) -> str:
    """Read a specific 1-indexed line range from a file with line numbers."""
    root = Path(root).resolve()
    fpath = root / filepath
    if not fpath.exists():
        return f"Error: File not found '{filepath}'"

    resolved_fpath = _resolve_repo_path(fpath, root)
    if resolved_fpath is None:
        return f"Error: File path outside repository root '{filepath}'"

    content = resolved_fpath.read_text(encoding="utf-8", errors="replace")
    rel_path = fpath.relative_to(root).as_posix()
    lines = content.splitlines()
    start_idx = max(0, start - 1)
    end_idx = min(len(lines), end)
    requested_content = "\n".join(lines[start_idx:end_idx])
    unchanged, total_lines = track_session_read(
        rel_path,
        requested_content,
        root=root,
        request_key=f"{start}-{end}",
        total_lines=len(lines),
    )
    limit = load_config(root).get("max_file_read_tokens", 2500)

    if unchanged:
        return truncate_output(
            f"[unchanged since last read: lines {start}-{end} of {total_lines} in {rel_path}]",
            limit,
            f"[truncated; next chunk: tg read {filepath} --range {start}-{end}]",
        )

    output_lines: List[str] = [f"--- {rel_path} ({start}-{end}/{total_lines}) ---"]
    for i in range(start_idx, end_idx):
        output_lines.append(f"{i + 1:4d} | {lines[i]}")
    result = "\n".join(output_lines)

    def continuation(prefix: str) -> str:
        next_line = start
        for line in reversed(prefix.splitlines()):
            match = re.match(r"\s*(\d+)\s+\|", line)
            if match:
                next_line = int(match.group(1)) + 1
                break
        return (
            f"[truncated; next chunk: tg read {shlex.quote(filepath)} "
            f"--range {next_line}-{end}]"
        )

    return truncate_output(result, limit, continuation, line_boundary=True)


def read_symbol(filepath: str, symbol_name: str, root: Path = Path(".")) -> str:
    """Read full body of a symbol (class or function) from a file."""
    root = Path(root).resolve()
    fpath = root / filepath
    if not fpath.exists():
        return f"Error: File not found '{filepath}'"

    resolved_fpath = _resolve_repo_path(fpath, root)
    if resolved_fpath is None:
        return f"Error: File path outside repository root '{filepath}'"

    content = resolved_fpath.read_text(encoding="utf-8", errors="replace")
    start_line: Optional[int] = None
    end_line: Optional[int] = None

    if fpath.suffix == ".py":
        try:
            tree = ast.parse(content)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if node.name == symbol_name:
                        start_line = node.lineno
                        end_line = getattr(node, "end_lineno", start_line)
                        break
        except Exception:
            pass

    if start_line is None:
        lines = content.splitlines()
        for idx, l in enumerate(lines):
            if re.search(rf"\b(def|class|fn|func)\s+{re.escape(symbol_name)}\b", l):
                start_line = idx + 1
                end_line = min(len(lines), start_line + 50)
                break

    if start_line is None:
        return f"Symbol '{symbol_name}' not found in '{filepath}'."

    return read_range(filepath, start_line, end_line or start_line, root=root)
