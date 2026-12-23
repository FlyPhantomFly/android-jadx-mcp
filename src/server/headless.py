"""
Headless fallback backend for the JADX MCP server.

The upstream architecture requires jadx-GUI running with the jadx-ai-mcp
plugin (HTTP on port 8650). When that endpoint refuses connections, this
module lets the same server keep working: it decompiles the APK once with
the headless jadx CLI and serves the class/resource/search tools straight
from the decompiled tree on disk.

Enabled two ways — no per-APK configuration required:
    * the MCP tool ``headless_set_apk(apk_path)`` — points the backend at
      any APK for this session and starts its decompile in the background
      (the general path; also used to retry or refresh);
    * the static default ``JADX_MCP_HEADLESS_APK`` env var — for pinned
      workflows that always analyze the same APK.

    JADX_MCP_JADX_BIN       — optional jadx binary (default: "jadx" on PATH)
    JADX_MCP_HEADLESS_REFRESH=1 — force a fresh decompile of the cached APK

The decompile is cached under ~/.cache/jadx-mcp-headless/<apk-stem>-<hash>/
(hash covers the resolved path, size and mtime, so two different APKs with
the same filename never collide and a replaced APK is decompiled again) and
reused across sessions. Endpoints that genuinely need the live GUI
(current-class, selected-text, smali-of-class, rename, debug, comments)
return a clear gui_required error instead of pretending.

Honest limits, also surfaced per-result as ``"headless": true``:
    * classes/methods/fields are parsed from the Java source text (best-effort)
    * xrefs and class lists come from jadx's usage data (see callgraph.py); without a
      JDK, xrefs match names and argument counts in the text instead
    * smali is not produced by the jadx CLI — use apktool
"""

from __future__ import annotations

import asyncio
import atexit
import glob
import hashlib
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from src.server import callgraph, javasource
from src.server.callgraph import CallGraph
from src.server.javasource import JavaType, Method
from src.server.slim import slim_source

log = logging.getLogger("jadx-mcp-server.headless")

APK_ENV = "JADX_MCP_HEADLESS_APK"
BIN_ENV = "JADX_MCP_JADX_BIN"
REFRESH_ENV = "JADX_MCP_HEADLESS_REFRESH"

CACHE_ROOT = Path(os.environ.get("JADX_MCP_HOME") or Path.home() / ".cache").expanduser() / "jadx-mcp-headless"

MAX_MATCHES = 500
MAX_SEARCH_HITS = 5000
SEARCH_SECONDS = 60
ANDROID_NS = "{http://schemas.android.com/apk/res/android}"
_CACHE_MARKER = ".headless-complete"

# jadx exits 3 when it finished but some methods could not be decompiled. The
# output is usable: the affected methods carry a JADX error comment instead of code.
_JADX_EXIT_PARTIAL = 3
_ERROR_COUNT_RX = re.compile(r"finished with errors, count: (\d+)")

# Endpoints that only the live JADX-GUI plugin can serve.
GUI_REQUIRED_ENDPOINTS = {
    "current-class", "selected-text", "smali-of-class",
    "rename-class", "rename-method", "rename-field", "rename-package", "rename-variable",
    "debug/stack-frames", "debug/threads", "debug/variables",
    "debug-get-stack-frames", "debug-get-threads", "debug-get-variables",
    "add-comment", "list-comments",
}

# Reported by the jadx_mode tool.
last_mode: Dict[str, Any] = {"mode": "unknown", "detail": "no call made yet"}

# Runtime APK override (set by the headless_set_apk tool) and its lifecycle.
# Priority: runtime override > JADX_MCP_HEADLESS_APK env. The decompile runs
# in a background thread: headless_set_apk returns immediately and tools
# called before it finishes report "decompilation in progress" honestly.
_state_lock = threading.RLock()
_decompile_lock = threading.Lock()
# APKs already refreshed because of JADX_MCP_HEADLESS_REFRESH=1, so the variable
# forces one fresh decompile per server process rather than one per tool call.
_env_refreshed: set = set()
# The running jadx, stopped when the server exits so it does not keep working for nobody.
_jadx_process: Optional[subprocess.Popen] = None
_runtime: Dict[str, Any] = {"apk": None}
_status: Dict[str, Any] = {"state": "idle", "apk": None, "detail": "", "generation": 0}


def record_mode(mode: str, detail: str) -> None:
    """Record which backend served the most recent tool request."""
    with _state_lock:
        last_mode.update({"mode": mode, "detail": detail})


def active_apk() -> Optional[str]:
    with _state_lock:
        return _runtime["apk"] or os.environ.get(APK_ENV) or None


def configured() -> bool:
    return bool(active_apk())


def _cache_key(apk: Optional[str]) -> str:
    if not apk:
        return "apk"
    path = Path(apk).expanduser()
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", path.stem or "apk")
    try:
        resolved = path.resolve()
        stat = resolved.stat()
        signature = f"{resolved}|{stat.st_size}|{stat.st_mtime_ns}"
    except OSError:
        resolved = path
        signature = str(path)
    digest = hashlib.sha1(signature.encode("utf-8", "replace")).hexdigest()[:10]
    return f"{stem}-{digest}"


def _cache_dir_for(apk: Optional[str]) -> Path:
    return CACHE_ROOT / _cache_key(apk)


def _cache_dir() -> Path:
    return _cache_dir_for(active_apk())


def _sources_dir() -> Path:
    return _cache_dir() / "sources"


def _resources_dir() -> Path:
    return _cache_dir() / "resources"


def set_apk(apk_path: str, refresh: bool = False) -> Dict[str, Any]:
    """Point the headless backend at any APK and start its decompile.

    Returns immediately; the decompile runs in a daemon thread. Call
    jadx_mode to check state (idle → decompiling → ready | failed).
    """
    path = Path(apk_path).expanduser()
    if not path.is_file():
        return {"error": f"APK not found: {apk_path}", "headless": True}
    apk = str(path.resolve())
    callgraph.forget_failures()
    with _state_lock:
        if _status.get("state") == "decompiling" and _status.get("apk") == apk and not refresh:
            return {"status": "already_running", "apk": apk, "headless": True,
                    "note": "a decompile of this APK is already in progress — check jadx_mode"}
        generation = int(_status.get("generation", 0) or 0) + 1
        _runtime["apk"] = apk
        _status.update({
            "state": "decompiling",
            "apk": apk,
            "detail": "headless decompile started" if not refresh else "refreshing decompile",
            "generation": generation,
        })
        cache_dir = str(_cache_dir())
    thread = threading.Thread(
        target=_bg_decompile, args=(apk, refresh, generation), daemon=True
    )
    thread.start()
    return {
        "status": "started",
        "apk": apk,
        "cache_dir": cache_dir,
        "headless": True,
        "note": ("decompiling in the background — check jadx_mode; tools "
                 "report 'decompilation in progress' until it is ready"),
    }


def _bg_decompile(apk: str, refresh: bool, generation: int) -> None:
    try:
        with _decompile_lock:
            with _state_lock:
                current = (
                    _runtime.get("apk") == apk
                    and _status.get("generation") == generation
                )
            if not current:
                return
            info = _decompile_for(apk, refresh=refresh)
        with _state_lock:
            if _runtime.get("apk") == apk and _status.get("generation") == generation:
                _status.update({"state": "ready", "detail": info})
        log.info("headless decompile ready: %s", info)
    except Exception as exc:  # noqa: BLE001 — worker thread must never die silently
        detail = str(exc) if isinstance(exc, HeadlessUnavailable) else f"{type(exc).__name__}: {exc}"
        with _state_lock:
            if _runtime.get("apk") == apk and _status.get("generation") == generation:
                _status.update({"state": "failed", "detail": detail})
        log.error("headless decompile failed: %s", detail)


class HeadlessUnavailable(Exception):
    """Headless mode cannot answer: no APK, no jadx, a failed decompile or an unknown name.

    Keyword arguments are added to the error result.
    """

    def __init__(self, message: str, **details: Any):
        super().__init__(message)
        self.details = details


def gui_required(endpoint: str) -> Dict[str, Any]:
    return {
        "error": (
            f"'{endpoint}' needs the live JADX-GUI plugin (headless mode is active). "
            "Open the APK in JADX-GUI with the AI MCP plugin, or use a tool that "
            "works headless."
        ),
        "headless": True,
        "gui_required": True,
    }


def _cached_error_count(out: Path) -> int:
    """How many decompile errors jadx reported for a cached tree (0 = clean)."""
    try:
        text = (out / _CACHE_MARKER).read_text(encoding="utf-8")
    except OSError:
        return 0
    m = re.search(r"errors=(\d+)", text)
    return int(m.group(1)) if m else 0


def _cached_jadx(out: Path) -> str:
    """The jadx build that made a cached tree, or '' when it was not recorded."""
    try:
        text = (out / _CACHE_MARKER).read_text(encoding="utf-8")
    except OSError:
        return ""
    m = re.search(r"^jadx=(.+)$", text, re.MULTILINE)
    return m.group(1) if m else ""


def _has_cached_sources(out: Path) -> bool:
    sources = out / "sources"
    if (out / _CACHE_MARKER).is_file():
        return True
    # Legacy caches written before the completion marker existed.
    return sources.is_dir() and any(sources.rglob("*.java"))


def _run_jadx(cmd: List[str], timeout: float = 1800) -> "subprocess.CompletedProcess[str]":
    """subprocess.run, but the process can be stopped when the server exits."""
    global _jadx_process
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          encoding="utf-8", errors="replace") as proc:
        _jadx_process = proc
        try:
            out, err = proc.communicate(timeout=timeout)
        except BaseException:
            proc.kill()
            raise
        finally:
            _jadx_process = None
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


@atexit.register
def _stop_jadx() -> None:
    proc = _jadx_process
    if proc and proc.poll() is None:
        proc.kill()


def _remove_abandoned(out: Path) -> None:
    """Delete half-finished decompiles of this APK left by servers that were killed."""
    for folder in out.parent.glob(f".{glob.escape(out.name)}.tmp-*"):
        pid = folder.name.rpartition(".tmp-")[2].partition("-")[0]
        if os.name != "posix" or not pid.isdigit() or int(pid) == os.getpid():
            continue
        try:
            os.kill(int(pid), 0)        # only asks whether the process exists
        except ProcessLookupError:
            shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            continue


def _decompile_for(apk: Optional[str], refresh: bool = False) -> Dict[str, Any]:
    """Synchronous decompile-or-reuse for one APK; caller holds _decompile_lock."""
    if not apk:
        raise HeadlessUnavailable(
            "JADX-GUI is not running and no headless APK is set. "
            "Call the headless_set_apk tool with the target APK path "
            f"(or set {APK_ENV} as a static default)."
        )
    apk_path = Path(apk).expanduser()
    if not apk_path.is_file():
        raise HeadlessUnavailable(f"APK file not found: {apk}")

    active = active_apk()
    # _cache_dir() is monkeypatched by tests; use it for the active APK.
    out = _cache_dir() if active == apk else _cache_dir_for(apk)
    env_refresh = os.environ.get(REFRESH_ENV) == "1" and apk not in _env_refreshed
    fresh = bool(refresh) or env_refresh
    jadx_bin = os.environ.get(BIN_ENV, "jadx")
    jadx_id = callgraph.jadx_id(jadx_bin)
    # Another jadx build decompiles differently, so its cache is not reused. When the
    # installed build cannot be identified, the cache is all there is to go by.
    same_jadx = not jadx_id or _cached_jadx(out) == jadx_id
    if not fresh and same_jadx and _has_cached_sources(out):
        java_files = list((out / "sources").rglob("*.java")) if (out / "sources").is_dir() else []
        return {
            "apk": apk,
            "cache_dir": str(out),
            "classes": len(java_files),
            "decompile_errors": _cached_error_count(out),
            "call_graph": callgraph.ensure(out, apk, jadx_bin),
            "fresh": fresh,
        }

    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.parent / f".{out.name}.tmp-{os.getpid()}-{threading.get_ident()}"
    _remove_abandoned(out)
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)

    cmd = [jadx_bin, "-d", str(tmp), "--no-imports", apk]
    try:
        try:
            proc = _run_jadx(cmd)
        except FileNotFoundError as exc:
            raise HeadlessUnavailable(
                f"jadx binary not found ('{jadx_bin}'). Install jadx or set {BIN_ENV}."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise HeadlessUnavailable("headless jadx decompile timed out after 1800s") from exc
        except OSError as exc:
            raise HeadlessUnavailable(
                f"failed to run jadx ('{jadx_bin}'): {type(exc).__name__}: {exc}"
            ) from exc
        errors = 0
        if proc.returncode == _JADX_EXIT_PARTIAL and any((tmp / "sources").rglob("*.java")):
            m = _ERROR_COUNT_RX.search(f"{proc.stdout}\n{proc.stderr}")
            errors = int(m.group(1)) if m else 1
            log.warning("jadx could not decompile everything in %s (%d errors)", apk, errors)
        elif proc.returncode != 0:
            raise HeadlessUnavailable(
                f"headless jadx decompile failed (exit {proc.returncode}): "
                f"{(proc.stderr or proc.stdout).strip()[-500:]}"
            )

        (tmp / _CACHE_MARKER).write_text(
            (f"errors={errors}\n" if errors else "ok\n")
            + (f"jadx={jadx_id}\n" if jadx_id else ""), encoding="utf-8")
        if out.exists():
            shutil.rmtree(out, ignore_errors=True)
        tmp.rename(out)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise

    _env_refreshed.add(apk)
    log.info("headless decompile complete: %s", out)
    java_files = list((out / "sources").rglob("*.java")) if (out / "sources").is_dir() else []
    return {
        "apk": apk,
        "cache_dir": str(out),
        "classes": len(java_files),
        "decompile_errors": errors,
        "call_graph": callgraph.ensure(out, apk, jadx_bin),
        "fresh": fresh,
    }


def _decompile_locked() -> Dict[str, Any]:
    """Synchronous decompile-or-reuse; called from a worker thread."""
    apk = active_apk()
    with _decompile_lock:
        return _decompile_for(apk)


def ensure_decompiled() -> Dict[str, Any]:
    """Run the (cached) decompile synchronously under the decompile lock."""
    return _decompile_locked()


def _inside(base: Path, candidate: Path) -> bool:
    try:
        return candidate.resolve().is_relative_to(base.resolve())
    except (OSError, ValueError):
        return False


def _class_path(class_name: str) -> Optional[Path]:
    """The .java file of a top-level class, or None."""
    if not class_name or "/" in class_name or "\\" in class_name:
        return None
    sources = _sources_dir()
    candidate = sources / f"{class_name.replace('.', '/')}.java"
    if _inside(sources.resolve(), candidate) and candidate.resolve().is_file():
        return candidate.resolve()
    return None


def _all_java_files() -> List[Path]:
    """Every source file, as resolved paths."""
    found = []
    for folder, _, names in os.walk(_sources_dir().resolve()):
        found += [os.path.join(folder, name) for name in names if name.endswith(".java")]
    return [Path(name) for name in sorted(found)]


def _class_name_of(path: Path, root: Path) -> str:
    return ".".join(path.relative_to(root).with_suffix("").parts)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


@lru_cache(maxsize=50_000)
def _parse_cached(path: Path, package: str, mtime_ns: int, size: int) -> tuple[JavaType, ...]:
    return tuple(javasource.parse(_read(path), package))


def _types_of(path: Path, root: Optional[Path] = None) -> tuple[JavaType, ...]:
    """The parsed classes of one file; parsed once per process while it is unchanged."""
    stat = path.stat()
    package = ".".join(path.relative_to(root or _sources_dir().resolve()).parts[:-1])
    return _parse_cached(path, package, stat.st_mtime_ns, stat.st_size)


def _all_types() -> Iterator[tuple[Path, JavaType]]:
    """Every class with its file, nested classes included."""
    root = _sources_dir().resolve()
    for path in _all_java_files():
        try:
            types = _types_of(path, root)
        except OSError:
            continue
        for top in types:
            for java_type in top.walk():
                yield path, java_type


def _graph() -> Optional[CallGraph]:
    """jadx's usage data for the current app, or None when it could not be built."""
    return callgraph.load(_cache_dir())


def _class_names() -> List[str]:
    """All classes, including those jadx knows but writes no source for."""
    names = {java_type.full_name for _, java_type in _all_types()}
    graph = _graph()
    return sorted(names | set(graph.by_name) if graph else names)


def _find_class(class_name: str) -> tuple[Path, str, JavaType]:
    """Find a class by the names either backend uses for it.

    Nested classes may be written Outer.Inner or Outer$Inner. Classes without a
    package are listed under 'defpackage', which may be left out.
    """
    names = [class_name, class_name.replace("$", ".")]
    names += [f"defpackage.{name}" for name in names]
    outer_found = None
    for name in names:
        parts = name.split(".")
        for cut in range(len(parts), 0, -1):
            path = _class_path(".".join(parts[:cut]))
            if path is None:
                continue
            types = _types_of(path)
            found = next((t for t in types if t.name == parts[cut - 1]), None)
            for part in parts[cut:]:
                found = found and next((t for t in found.inner if t.name == part), None)
            if found:
                return path, _read(path), found
            outer_found = ".".join(parts[:cut])
            break
    graph = _graph()
    known = graph and graph.find(class_name)
    if known:
        users = ", ".join(dict.fromkeys(name for name, _ in graph.users_of_class(known)[:5]))
        raise HeadlessUnavailable(
            f"'{known.name}' is in the app, but jadx writes no source for it, usually because "
            f"it merged the class into the code that uses it: {users or 'no user found'}.")
    hint = (f"'{outer_found}' exists but has no such nested class; jadx may have merged it "
            "into the outer class." if outer_found
            else "use get_all_classes to list what exists.")
    raise HeadlessUnavailable(
        f"class '{class_name}' not found in the headless decompile — {hint}")


def _named(items: list, name: str) -> list:
    """Members with this name. Case only gets ignored when nothing matches exactly,
    because obfuscated classes hold both a() and A()."""
    return ([i for i in items if i.name == name]
            or [i for i in items if i.name.lower() == name.lower()])


def _find_methods(java_type: JavaType, method_name: str) -> List[Method]:
    base = method_name.split("(", 1)[0].strip()
    if base == "<init>":
        return [m for m in java_type.methods if m.is_constructor]
    found = _named(java_type.methods, base)
    if not found:
        raise HeadlessUnavailable(
            f"method '{base}' is not declared in '{java_type.full_name}' — it may be "
            "inherited; use get_methods_of_class to list what the class declares.")
    return found


def _by_signature(items: list, params: Dict[str, Any], matches, text_of) -> list:
    """Keep the overloads that fit method_signature, or a signature in method_name."""
    method_name = params.get("method_name") or ""
    signature = params.get("method_signature") or ""
    if not signature and "(" in method_name:
        signature = method_name[method_name.index("("):]
    if not signature:
        return items
    wanted = javasource.parse_signature(signature)
    if wanted is None:
        raise HeadlessUnavailable(f"cannot read method_signature '{signature}'; write it like "
                                  "'(I)V' or '(int, java.lang.String)'")
    found = [item for item in items if matches(item, wanted)]
    if not found:
        raise HeadlessUnavailable(
            f"no overload of '{method_name.split('(', 1)[0]}' matches '{signature}'. "
            f"Overloads: {'; '.join(text_of(item) for item in items)}",
            overloads=[text_of(item) for item in items])
    return found


def _source_overloads(java_type: JavaType, methods: List[Method], params: Dict[str, Any]) -> List[Method]:
    return _by_signature(
        methods, params, lambda m, wanted: javasource.matches_signature(m, wanted, java_type.type_vars),
        lambda m: m.declaration)


def _graph_overloads(methods: list, params: Dict[str, Any]) -> list:
    return _by_signature(
        methods, params, lambda m, wanted: javasource.signature_matches(m.signature, wanted),
        lambda m: m.signature)


def _signed_int(value: Any, default: int = 0) -> int:
    try:
        return int(value if value not in (None, "") else default)
    except (TypeError, ValueError):
        return default


def _page_params(params: Dict[str, Any]) -> tuple[int, int]:
    offset = max(0, _signed_int(params.get("offset"), 0))
    # The JVM plugin accepts both limit (current) and count (legacy); the
    # Python tools send limit via PaginationUtils.
    raw = params.get("limit")
    if raw in (None, ""):
        raw = params.get("count", 0)
    limit = max(0, _signed_int(raw, 0))
    return offset, limit


def _slice_page(items: list, params: Dict[str, Any]) -> list:
    offset, limit = _page_params(params)
    return items[offset:] if limit <= 0 else items[offset:offset + limit]


def _paged(items: list, params: Dict[str, Any], data_type: str, items_key: str) -> Dict[str, Any]:
    """Build a plugin-compatible paginated response."""
    offset, limit = _page_params(params)
    page = items[offset:] if limit <= 0 else items[offset:offset + limit]
    total = len(items)
    effective_limit = limit if limit > 0 else max(len(page), 0)
    has_more = offset + len(page) < total
    pagination: Dict[str, Any] = {
        "total": total,
        "offset": offset,
        "limit": effective_limit,
        "count": len(page),
        "has_more": has_more,
    }
    if has_more:
        pagination["next_offset"] = offset + len(page)
    if offset > 0:
        pagination["prev_offset"] = max(0, offset - (effective_limit or len(page)))
    if effective_limit > 0:
        pagination["current_page"] = (offset // effective_limit) + 1
        pagination["total_pages"] = (total + effective_limit - 1) // effective_limit
        pagination["page_size"] = effective_limit
    return {
        "type": data_type,
        items_key: page,
        "total": total,
        "requested_count": limit,
        "pagination": pagination,
    }


# ── endpoint handlers (sync; run in worker threads) ───────────────────────

def _h_class_source(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    class_name = params.get("class_name", "")
    path, source, java_type = _find_class(class_name)
    result = {
        "response": source,
        "class_name": java_type.full_name,
        "source_path": str(path),
        "note": "served from the headless jadx decompile",
    }
    if all(java_type is not top for top in _types_of(path)):
        starts = javasource.line_starts(source)
        first = javasource.line_of(starts, java_type.start)
        result["response"] = source[starts[first - 1]:java_type.end]
        result["note"] += f"; nested class, from line {first} of its file"
    return result


def _h_all_classes(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    return _paged(_class_names(), params, "class-list", "classes")


def _h_methods_of_class(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    graph = _graph()
    known = graph.find(params.get("class_name", "")) if graph else None
    try:
        _, source, java_type = _find_class(params.get("class_name", ""))
    except HeadlessUnavailable:
        if not known:
            raise
        methods = [{"name": m.name, "signature": m.name + m.signature}
                   for m in (graph.methods[i] for i in known.methods)]
        return {
            "response": "\n".join(f"{m['signature']} {known.name}.{m['name']}" for m in methods),
            "class_name": known.name,
            "methods": methods,
            "total": len(methods),
            "note": "from the bytecode; jadx writes no source for this class",
        }
    starts = javasource.line_starts(source)
    methods = [{"name": m.name, "signature": m.declaration,
                "line": javasource.line_of(starts, m.name_at)} for m in java_type.methods]
    if known and any(graph.methods[i].name == "<clinit>" for i in known.methods):
        methods.append({"name": "<clinit>", "signature": "static {}"})
    return {
        "response": "\n".join(
            f"{m['signature']} {java_type.full_name}.{m['name']}" for m in methods),
        "class_name": java_type.full_name,
        "methods": methods,
        "total": len(methods),
        "note": "parsed from Java source text (best-effort)",
    }


def _h_fields_of_class(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    _, source, java_type = _find_class(params.get("class_name", ""))
    starts = javasource.line_starts(source)
    fields = [{"declaration": f.declaration, "name": f.name,
               "line": javasource.line_of(starts, f.name_at)} for f in java_type.fields]
    return {
        "response": "\n".join(f["declaration"] for f in fields),
        "class_name": java_type.full_name,
        "fields": fields,
        "total": len(fields),
        "note": "parsed from Java source text (best-effort)",
    }


def _h_method_by_name(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    _, source, java_type = _find_class(params.get("class_name", ""))
    found = _source_overloads(
        java_type, _find_methods(java_type, params.get("method_name", "")), params)
    method = found[0]
    starts = javasource.line_starts(source)
    first = javasource.line_of(starts, method.start)
    result = {
        "class_name": java_type.full_name,
        "method_name": method.name,
        "decl": method.declaration,
        "code": source[starts[first - 1]:method.end],
        "note": "extracted from the decompiled Java source",
    }
    if len(found) > 1:
        result["overloads"] = [m.declaration for m in found]
        result["note"] += (f"; {len(found)} overloads match and this is the first, pass "
                           "method_signature to choose")
    return result


def _mark_truncated(result: Dict[str, Any], truncated: bool) -> None:
    if truncated:
        result["truncated"] = True
        result["truncated_note"] = (
            f"stopped after {MAX_MATCHES} matches; more exist, so 'total' is a "
            "minimum. Use a more specific term."
        )


def _line_at(source: str, start: int) -> str:
    """The line starting at an offset, trimmed for display."""
    end = source.find("\n", start)
    return source[start:end if end >= 0 else None].strip()[:240]


def _method_hit(java_type: JavaType, needle: str) -> Optional[Method]:
    """First method whose name contains the text. A constructor carries the class name."""
    return next((m for m in java_type.methods if needle in m.name.lower()), None)


def _h_search_method(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    name = params.get("method_name", "")
    if not name:
        return {"error": "Missing 'method_name' parameter.", "headless": True}
    needle = name.split("(", 1)[0].strip().lower()
    matches: List[Dict[str, Any]] = []
    truncated = False
    for path, java_type in _all_types():
        hit = _method_hit(java_type, needle)
        if hit is None:
            continue
        if len(matches) >= MAX_MATCHES:
            truncated = True
            break
        matches.append({"class_name": java_type.full_name, "first_seen": hit.declaration,
                        "file": str(path)})
    result = {
        "response": "\n".join(m["class_name"] for m in matches),
        "method_name": name,
        "matches": matches,
        "total": len(matches),
        "note": "classes declaring a matching method, from the headless decompile",
    }
    _mark_truncated(result, truncated)
    return result


_SEARCH_SCOPES = {"class": "class", "class_name": "class", "method": "method",
                  "method_name": "method", "field": "field", "field_name": "field",
                  "code": "code", "comment": "comment"}


def _search_hit(java_type: JavaType, source: str, scopes: set, needle: str,
                top_level: bool) -> Optional[Dict[str, Any]]:
    """The first scope in which a class matches. Text scopes cover the whole file, so
    they are reported once, for its top-level class."""
    if "class" in scopes:
        # A dotted term can only be meant for the full name.
        name = java_type.full_name if "." in needle else java_type.name
        if needle in name.lower():
            return {"scope": "class", "snippet": java_type.full_name}
    if "method" in scopes and (method := _method_hit(java_type, needle)):
        return {"scope": "method", "snippet": method.declaration[:240]}
    if "field" in scopes:
        hit = next((f for f in java_type.fields if needle in f.name.lower()), None)
        if hit:
            return {"scope": "field", "snippet": hit.declaration[:240]}
    if top_level and "code" in scopes and needle in source.lower():
        for i, line in enumerate(source.splitlines(), 1):
            if needle in line.lower():
                return {"scope": "code", "line": i, "snippet": line.strip()[:240]}
    if top_level and "comment" in scopes and needle in source.lower():
        for comment in javasource.comments(source):
            at = comment.group().lower().find(needle)
            if at >= 0:
                at += comment.start()
                begin = source.rfind("\n", 0, at) + 1
                return {"scope": "comment", "line": source.count("\n", 0, at) + 1,
                        "snippet": _line_at(source, begin)}
    return None


def _h_search_classes(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    term = params.get("search_term", "")
    if not term:
        return {"error": "Missing 'search_term' parameter.", "headless": True}
    package = params.get("package", "") or ""
    asked = [s.strip().lower() for s in (params.get("search_in") or "code").split(",") if s.strip()]
    unknown = [s for s in asked if s not in _SEARCH_SCOPES]
    if unknown:
        return {"error": f"unknown search_in scope: {', '.join(unknown)}. "
                         "Use class, method, field, code or comment.", "headless": True}
    scopes = {_SEARCH_SCOPES[s] for s in asked} or {"code"}
    classes = []
    in_source = set()
    source, read_path = "", None
    for path, java_type in _all_types():
        cname = java_type.full_name
        in_source.add(cname)
        if package and cname != package and not cname.startswith(package + "."):
            continue
        top_level = path != read_path
        if top_level:
            read_path = path
            if scopes & {"code", "comment"}:
                try:
                    source = _read(path)
                except OSError:
                    source = ""
        hit = _search_hit(java_type, source, scopes, term.lower(), top_level)
        if hit:
            classes.append({"class_name": cname, **hit})
    graph = _graph()
    if graph and "class" in scopes:
        for cname in sorted(set(graph.by_name) - in_source):
            name = cname if "." in term else cname.rpartition(".")[2]
            if term.lower() in name.lower() and (not package or cname.startswith(package + ".")):
                classes.append({"class_name": cname, "scope": "class", "snippet": cname})
    result = _paged(classes, params, "class-list", "classes")
    result["note"] = "searched the headless decompile"
    return result


# ── cross-references ──────────────────────────────────────────────────────

def _full_name_rx(java_type: JavaType) -> str:
    """The class's full name, but not as the prefix of one of its nested classes.

    The decompile is made with --no-imports, so other classes are always written in full.
    """
    nested = "|".join(re.escape(t.name) for t in java_type.inner)
    not_nested = rf"(?!\.(?:{nested})(?![\w$]))" if nested else ""
    return rf"(?<![\w$.]){re.escape(java_type.full_name)}(?![\w$]){not_nested}"


def _argument_count(text: str, paren: int) -> Optional[int]:
    """Number of call arguments, or None when the text is not simple enough to tell."""
    depth, start = 0, paren + 1
    for i in range(paren, len(text)):
        if text[i] in "([{":
            depth += 1
        elif text[i] in ")]}":
            depth -= 1
            if depth == 0:
                inner = text[start:i]
                # '<' may open generic arguments or be a comparison.
                return None if "<" in inner else len(javasource.split_top_level(inner))
    return None


def _call_filter(java_type: JavaType, methods: List[Method]):
    """Build a check that rejects calls which cannot reach any of these overloads."""
    counts = {len(m.params) for m in methods}
    varargs = any("..." in m.declaration for m in methods)
    static = all(re.search(r"\bstatic\b", m.declaration.split("(")[0]) for m in methods)

    def accepts(text: str, match: "re.Match[str]", same_file: bool) -> bool:
        before = text[max(0, match.start() - 400):match.start()].rstrip()
        qualified = before.endswith((".", "::"))
        if static and not (before.endswith((java_type.full_name + ".", java_type.full_name + "::"))
                           or (same_file and not qualified)):
            return False
        if match.group().endswith("("):
            count = _argument_count(text, match.end() - 1)
            if count is not None and count not in counts and not varargs:
                return False
        return True
    return accepts


def _text_xrefs(params: Dict[str, Any], only: Optional[set] = None) -> Dict[str, Any]:
    """Find references by matching the source text.

    `only` names the files to look in when the callers are already known, and lifts the
    limits that keep guesses manageable.
    """
    method_name = params.get("method_name") or ""
    field_name = params.get("field_name") or ""
    target_path, _, target = _find_class(params.get("class_name", ""))
    full_name = _full_name_rx(target)
    accepts = None
    members: list = []
    needle = target.full_name

    if method_name:
        members = _source_overloads(target, _find_methods(target, method_name), params)
        if members and members[0].is_constructor or method_name.startswith("<init>"):
            rx = re.compile(rf"\bnew\s+{full_name}|{full_name}::new\b")
        else:
            needle = members[0].name
            name = re.escape(needle)
            rx = re.compile(rf"(?<![\w$]){name}\s*\(|(?<=::){name}(?![\w$])")
            accepts = _call_filter(target, members)
    elif field_name:
        members = _named(target.fields, field_name)
        if not members:
            raise HeadlessUnavailable(
                f"field '{field_name}' is not declared in '{target.full_name}' — it may be "
                "inherited; use get_fields_of_class to list what the class declares.")
        needle = members[0].name
        rx = re.compile(rf"(?<![\w$]){re.escape(needle)}(?![\w$])(?!\s*\()")
    else:
        rx = re.compile(full_name)

    # One- and two-letter names from an obfuscator match all over the app, so files that
    # never name the target class would add nearly nothing but noise.
    only_likely = only is None and bool(members) and len(needle) < 3
    private = bool(members) and all(
        re.search(r"\bprivate\b", m.declaration.split("(")[0]) for m in members)
    static_field = bool(field_name) and "static" in members[0].declaration.split()

    likely: List[Dict[str, Any]] = []
    possible: List[Dict[str, Any]] = []
    truncated = False
    root = _sources_dir().resolve()
    for path in _all_java_files() if only is None else sorted(only):
        same_file = path == target_path
        if private and not same_file:
            continue
        try:
            source = _read(path)
            if needle not in source:
                continue
            types = _types_of(path, root)
        except OSError:
            continue
        text = javasource.mask(source)
        mentions = same_file or re.search(full_name, text) is not None
        if not mentions:
            if only_likely:
                continue
            if len(possible) > MAX_MATCHES:
                truncated = True    # enough of these; keep looking for likely ones only
                continue
        declared = {m.name_at for top in types for t in top.walk()
                    for m in [t, *t.methods, *t.fields]}
        starts = javasource.line_starts(source)
        seen_lines = set()
        for match in rx.finditer(text):
            if match.start() in declared:
                continue
            if accepts and not accepts(text, match, same_file):
                continue
            if field_name:
                if not same_file and text[match.start() - 1] != ".":
                    continue    # a bare name in another file is that file's own variable
                before = text[max(0, match.start() - 400):match.start()]
                if static_field and before.endswith(".") and not before.endswith(
                        (target.full_name + ".", "this.")):
                    continue
            line = javasource.line_of(starts, match.start())
            if line in seen_lines:
                continue
            owner, method = javasource.enclosing(types, match.start())
            if owner is None:
                continue
            seen_lines.add(line)
            (likely if mentions else possible).append({
                "class": owner.full_name,
                "method": ("<init>" if method.is_constructor else method.name) if method else "",
                "class_name": owner.full_name,
                "file": str(path),
                "line": line,
                "snippet": _line_at(source, starts[line - 1]),
                "match": "likely" if mentions else "possible",
            })
        if only is None and len(likely) > MAX_MATCHES:
            truncated = True
            break
    refs = likely + possible
    if only is not None:
        return {"references": refs}
    truncated = truncated or len(refs) > MAX_MATCHES
    result = _paged(refs[:MAX_MATCHES], params, "xrefs", "references")
    result["note"] = ("approximate: matched by name in the decompiled source, not by call graph. "
                      "'likely' references are in files that also name the target class; "
                      "'possible' ones may belong to another class. Calls made through a parent "
                      "class or interface method are not followed.")
    if only_likely:
        result["note"] += (f" '{needle}' is too short to search app-wide, so only files that "
                           "name the target class were used; callers elsewhere are not listed.")
    _mark_truncated(result, truncated)
    return result


def _no_such_member(kind: str, name: str, class_name: str) -> HeadlessUnavailable:
    return HeadlessUnavailable(
        f"{kind} '{name}' is not declared in '{class_name}' — it may be inherited; use "
        f"get_{kind}s_of_class to list what the class declares.")


def _add_lines(references: List[Dict[str, Any]], params: Dict[str, Any]) -> None:
    """Add file, line and snippet to known references where the source shows them."""
    files: Dict[str, Path] = {}
    for ref in references:
        try:
            files[ref["class"]] = _find_class(ref["class"])[0]
        except (HeadlessUnavailable, OSError):
            continue            # no source of its own
    try:
        seen = _text_xrefs(params, set(files.values()))["references"]
    except HeadlessUnavailable:
        seen = []               # the target itself has no source
    lines: Dict[tuple, List[Dict[str, Any]]] = {}
    for hit in seen:
        lines.setdefault((hit["class"], hit["method"]), []).append(hit)
    for ref in references:
        if ref["class"] in files:
            ref["file"] = str(files[ref["class"]])
        hits = lines.get((ref["class"], ref["method"]))
        if hits:
            ref["line"], ref["snippet"] = hits[0]["line"], hits[0]["snippet"]
            if len(hits) > 1:
                ref["lines"] = [hit["line"] for hit in hits]


def _h_xrefs(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    graph = _graph()
    target = graph.find(params.get("class_name", "")) if graph else None
    if target is None:
        # Without usage data this is the best answer; otherwise it reports the bad name.
        return _text_xrefs(params)
    method_name = (params.get("method_name") or "").split("(", 1)[0].strip()
    field_name = params.get("field_name") or ""
    if method_name:
        methods = graph.methods_named(target, method_name)
        if not methods:
            raise _no_such_member("method", method_name, target.name)
        methods = _graph_overloads(methods, params)
        callers = graph.users_of_methods(methods)
    elif field_name:
        fields = _named(target.fields, field_name)
        if not fields:
            raise _no_such_member("field", field_name, target.name)
        callers = graph.users_of_field(fields[0])
    else:
        callers = graph.users_of_class(target)
    refs = [{"class": cls, "method": method, "class_name": cls} for cls, method in callers]
    result = _paged(refs, params, "xrefs", "references")
    _add_lines(result["references"], params)
    result["note"] = ("from jadx's usage data, one entry per calling method. An entry without a "
                      "line has no visible use in the decompiled source.")
    if method_name:
        result["note"] += " Calls through overridden or overriding methods are included."
    return result


# ── tools that only exist headless ────────────────────────────────────────

def _need_graph() -> CallGraph:
    graph = _graph()
    if graph is None:
        raise HeadlessUnavailable(
            "this needs jadx's usage data, which is not available for this app "
            f"({callgraph.status(_cache_dir())}).")
    return graph


def _h_callees(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    graph = _need_graph()
    method_name = params.get("method_name") or ""
    cls = graph.find(params.get("class_name", ""))
    if cls is None:
        raise HeadlessUnavailable(f"class '{params.get('class_name', '')}' not found — "
                                  "use get_all_classes to list what exists.")
    methods = graph.methods_named(cls, method_name.split("(", 1)[0].strip())
    if not methods:
        raise _no_such_member("method", method_name, cls.name)
    methods = _graph_overloads(methods, params)
    calls: Dict[tuple, Dict[str, Any]] = {}
    complete = True
    for method in methods:
        found, readable = graph.calls_from(method)
        complete = complete and readable
        for call in found:
            calls.setdefault((call["class"], call["method"], call["signature"]), call)
    result = _paged(list(calls.values()), params, "callees", "callees")
    notes = ["each distinct method once, in order of first call; reflection is not followed"]
    if len(methods) > 1:
        notes.append(f"combines {len(methods)} overloads, pass method_signature to choose: "
                     + " ".join(m.signature for m in methods))
    if not complete:
        notes.append("some bytecode could not be read, so calls may be missing")
    result["note"] = "; ".join(notes)
    return result


def _h_hierarchy(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    graph = _need_graph()
    class_name = params.get("class_name", "")
    cls = graph.find(class_name)
    name = cls.name if cls else class_name.replace("/", ".")
    subclasses = sorted(graph.descendants(name, str(params.get("transitive", True)).lower() != "false"))
    if cls is None and not subclasses and not graph.knows(name):
        raise HeadlessUnavailable(
            f"'{class_name}' is not a class of this app, and no class of the app extends or "
            "implements it. Framework classes need their full name, such as android.app.Activity.")
    result = _paged(subclasses, params, "class-hierarchy", "subclasses")
    result.update({
        "class_name": name,
        "in_app": cls is not None,
        "superclasses": graph.superclasses(name),
        "interfaces": list(cls.interfaces) if cls else [],
        "all_supertypes": graph.ancestors(name),
    })
    return result


def _compile_pattern(params: Dict[str, Any]) -> "re.Pattern[str]":
    pattern = params.get("pattern") or ""
    if not pattern:
        raise HeadlessUnavailable("Missing 'pattern' parameter.")
    flags = re.MULTILINE | (0 if params.get("case_sensitive") else re.IGNORECASE)
    try:
        rx = re.compile(pattern if params.get("regex") else re.escape(pattern), flags)
    except re.error as exc:
        raise HeadlessUnavailable(f"invalid regular expression: {exc}") from exc
    if rx.match(""):
        raise HeadlessUnavailable("the pattern matches empty text, so it would match everywhere")
    return rx


def _search_files(params: Dict[str, Any], find) -> tuple[list, str]:
    """Run find(source) -> (offset, value) pairs over every file.

    Returns the hits and, when the search stopped early, why.
    """
    package = params.get("package") or ""
    root = _sources_dir().resolve()
    deadline = time.monotonic() + SEARCH_SECONDS
    hits: list = []
    for path in _all_java_files():
        cname = _class_name_of(path, root)
        if package and cname != package and not cname.startswith(package + "."):
            continue
        if time.monotonic() > deadline:
            return hits, f"stopped after {SEARCH_SECONDS} seconds"
        # Kotlin metadata is compiler data; leaving it in would bury the real matches.
        source = slim_source(_read(path))
        starts = None
        last = None
        for at, value in find(source):
            starts = starts or javasource.line_starts(source)
            line = javasource.line_of(starts, at)
            if (line, value) == last:
                continue
            last = (line, value)
            if len(hits) >= MAX_SEARCH_HITS:
                return hits, f"stopped after {MAX_SEARCH_HITS} matches"
            hits.append((path, line, value))
    return hits, ""


def _render_hits(params: Dict[str, Any], hits: list, stopped: str, data_type: str,
                 value_key: str, context: int) -> Dict[str, Any]:
    result = _paged(hits, params, data_type, "matches")
    rendered = []
    for path, line, value in result["matches"]:
        source = _read(path)
        starts = javasource.line_starts(source)
        first_text = starts[line - 1]
        while first_text < len(source) - 1 and source[first_text] in " \t":
            first_text += 1
        types = _types_of(path)
        owner, method = javasource.enclosing(types, first_text)
        entry = {
            "class": owner.full_name if owner else (types[0].full_name if types else path.stem),
            "method": ("<init>" if method.is_constructor else method.name) if method else "",
            "line": line,
            value_key: value[:500],
        }
        lines = slim_source(source).split("\n")
        begin = max(0, line - 1 - context)
        entry["snippet"] = "\n".join(text[:240] for text in lines[begin:line + context])
        rendered.append(entry)
    result["matches"] = rendered
    if stopped:
        result["truncated"] = True
        result["truncated_note"] = f"{stopped}, so 'total' is a minimum. Narrow the pattern or package."
    return result


def _h_grep_code(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    rx = _compile_pattern(params)
    context = min(10, max(0, _signed_int(params.get("context"), 1)))
    hits, stopped = _search_files(
        params, lambda source: ((m.start(), m.group()) for m in rx.finditer(source) if m.group()))
    return _render_hits(params, hits, stopped, "grep-matches", "match", context)


def _h_string_literals(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    rx = _compile_pattern(params)
    hits, stopped = _search_files(
        params, lambda source: ((at, value) for at, value in javasource.string_literals(source)
                                if rx.search(value)))
    return _render_hits(params, hits, stopped, "string-literals", "string", 0)


def _manifest_path() -> Path:
    return _resources_dir() / "AndroidManifest.xml"


def _manifest_text() -> str:
    path = _manifest_path()
    if not path.is_file():
        raise HeadlessUnavailable(
            "AndroidManifest.xml not in the decompile resources — jadx runs with "
            "--no-res? Re-run with JADX_MCP_HEADLESS_REFRESH=1."
        )
    return path.read_text(encoding="utf-8", errors="replace")


def _manifest_package(text: str) -> str:
    try:
        root = ET.fromstring(text)
        pkg = root.attrib.get("package", "")
        if pkg:
            return pkg
    except ET.ParseError:
        pass
    m = re.search(r'<manifest[^>]*package="([^"]+)"', text)
    return m.group(1) if m else ""


def _h_manifest(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    content = _manifest_text()
    return {
        "name": "AndroidManifest.xml",
        "type": "manifest/xml",
        "content": content,
        "headless": True,
    }


def _h_strings(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    """The default strings.xml, as the plugin returns. Translations stay one call away."""
    base = _resources_dir()
    default = base / "res/values/strings.xml"
    entries = []
    if default.is_file():
        entries.append({"file": "res/values/strings.xml", "content": _read(default)})
    result = _paged(entries, params, "resource/strings-xml", "strings")
    translated = len(list(base.glob("res/values-*/strings.xml")))
    if translated:
        result["note"] = (f"default language only; {translated} other strings.xml files exist. "
                          "Read one with get_resource_file, for example "
                          "'res/values-fr/strings.xml'.")
    return result


def _h_list_all_resource_files(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    resources = _resources_dir()
    files: List[str] = []
    if resources.is_dir():
        for path in sorted(resources.rglob("*")):
            if path.is_file():
                files.append(path.relative_to(resources).as_posix())
    result = _paged(files, params, "application-resources", "files")
    result["headless"] = True
    return result


def _h_resource_file(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    name = params.get("file_name", "")
    base = _resources_dir()
    path = base / name
    if not name or not _inside(base, path):
        return {"error": "path traversal refused", "headless": True}
    path = path.resolve()
    if not path.is_file():
        return {"error": f"resource '{name}' not found in the decompile", "headless": True}
    try:
        content = path.read_text(encoding="utf-8")
        file_type = "resource/text"
    except UnicodeDecodeError:
        content = path.read_bytes().decode("utf-8", errors="replace")
        file_type = "resource/binary"
    file_info: Dict[str, Any] = {
        "file_name": name,
        "content": content,
    }
    if file_type == "resource/binary":
        file_info["note"] = "binary resources are decoded with replacement characters"
    return {
        "type": file_type,
        "file": file_info,
        "headless": True,
    }


_LIBRARY_PREFIXES = (
    "androidx.", "android.support.", "com.google.", "com.android.",
    "kotlin.", "kotlinx.", "okhttp3.", "okio.", "retrofit2.",
    "com.squareup.", "io.reactivex.", "rx.", "dagger.",
    "com.facebook.", "com.amazonaws.", "org.apache.", "org.json.",
    "com.fasterxml.", "org.slf4j.", "javax.", "junit.",
    "io.netty.", "com.bumptech.glide.", "org.greenrobot.",
    "com.airbnb.", "io.realm.", "bolts.", "butterknife.",
)


def _is_likely_library(package: str) -> bool:
    return f"{package}.".startswith(_LIBRARY_PREFIXES)


def _h_package_tree(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    graph = _graph()
    root = _sources_dir().resolve()
    package_by_class = {java_type.full_name: ".".join(path.relative_to(root).parts[:-1])
                        for path, java_type in _all_types()}
    if graph:
        for name in graph.by_name:
            package_by_class.setdefault(name, graph.package_of(name))
    counts: Dict[str, int] = {}
    for package in package_by_class.values():
        counts[package or "(default)"] = counts.get(package or "(default)", 0) + 1
    packages = [
        {"name": pkg, "class_count": n, "is_likely_library": _is_likely_library(pkg)}
        for pkg, n in sorted(counts.items(), key=lambda kv: -kv[1])
    ]
    return {
        "total_classes": sum(counts.values()),
        "total_packages": len(packages),
        "packages": packages,
    }


def _main_package() -> str:
    try:
        text = _manifest_text()
    except HeadlessUnavailable:
        return ""
    return _manifest_package(text)


def _main_app_class_names() -> List[str]:
    pkg = _main_package()
    if not pkg:
        return []
    return [c for c in _class_names() if c == pkg or c.startswith(pkg + ".")]


def _h_main_app_classes_names(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    pkg = _main_package()
    names = _main_app_class_names()
    return {
        "package": pkg,
        "classes": [{"name": name} for name in names],
        "total": len(names),
    }


def _h_main_app_classes_code(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    pkg = _main_package()
    root = _sources_dir().resolve()
    items = []
    # One entry per file: nested classes are part of their outer class's source.
    for path in _all_java_files() if pkg else []:
        cname = _class_name_of(path, root)
        if cname == pkg or cname.startswith(pkg + "."):
            items.append({"name": cname, "type": "code/java", "content": _read(path)})
    return _paged(items, params, "application-classes", "classes")


def _android_attr(element: ET.Element, name: str) -> str:
    return element.attrib.get(ANDROID_NS + name) or element.attrib.get(name) or ""


def _resolve_component_name(name: str, package: str) -> str:
    if not name:
        return ""
    if name.startswith("."):
        return f"{package}{name}" if package else name.lstrip(".")
    if "." not in name:
        return f"{package}.{name}" if package else name
    return name


def _h_main_activity(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    text = _manifest_text()
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise HeadlessUnavailable(f"AndroidManifest.xml parse failed: {exc}") from exc
    package = root.attrib.get("package", "") or _manifest_package(text)
    launcher = None
    fallback = None
    for elem in root.iter():
        tag = elem.tag.split("}")[-1] if isinstance(elem.tag, str) else ""
        if tag not in ("activity", "activity-alias"):
            continue
        name = _android_attr(elem, "name")
        target = _android_attr(elem, "targetActivity") if tag == "activity-alias" else ""
        cname = _resolve_component_name(target or name, package)
        if not cname:
            continue
        has_main = False
        has_launcher = False
        for child in elem:
            if not isinstance(child.tag, str) or child.tag.split("}")[-1] != "intent-filter":
                continue
            actions = {
                _android_attr(node, "name")
                for node in child
                if isinstance(node.tag, str) and node.tag.split("}")[-1] == "action"
            }
            categories = {
                _android_attr(node, "name")
                for node in child
                if isinstance(node.tag, str) and node.tag.split("}")[-1] == "category"
            }
            if "android.intent.action.MAIN" in actions:
                has_main = True
                if "android.intent.category.LAUNCHER" in categories:
                    has_launcher = True
        if has_main and has_launcher and launcher is None:
            launcher = cname
        if has_main and fallback is None:
            fallback = cname
    cname = launcher or fallback
    if not cname:
        return {"error": "no MAIN/LAUNCHER activity found in the manifest", "headless": True}
    _, source, _ = _find_class(cname)
    return {
        "name": cname,
        "type": "code/java",
        "content": source,
        "headless": True,
    }


def _h_cache_stats(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    files = _all_java_files()
    mb = sum(f.stat().st_size for f in files if f.is_file()) / 1e6
    return {
        "headless": True,
        "cache_dir": str(_cache_dir()),
        "cached_classes": len(files),
        "original_mb": round(mb, 2),
        "note": "headless backend: the GUI's in-memory cache does not apply",
    }


def _h_cache_clear(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    if not configured():
        return {"error": "no headless APK is set, so there is no cache to clear"}
    if not _decompile_lock.acquire(blocking=False):
        return {"error": "a decompile is running; clear the cache when jadx_mode says it is done"}
    try:
        cache = _cache_dir()
        if cache.exists():
            shutil.rmtree(cache, ignore_errors=True)
        if cache.exists():
            return {"error": f"could not delete all of {cache}"}
    finally:
        _decompile_lock.release()
    return {"status": "cleared", "note": "the next headless call decompiles the APK again"}


_GET_HANDLERS = {
    "class-source": _h_class_source,
    "all-classes": _h_all_classes,
    "methods-of-class": _h_methods_of_class,
    "fields-of-class": _h_fields_of_class,
    "method-by-name": _h_method_by_name,
    "search-method": _h_search_method,
    "search-classes-by-keyword": _h_search_classes,
    "xrefs-to-class": _h_xrefs,
    "xrefs-to-method": _h_xrefs,
    "xrefs-to-field": _h_xrefs,
    "manifest": _h_manifest,
    "strings": _h_strings,
    "list-all-resource-files-names": _h_list_all_resource_files,
    "get-resource-file": _h_resource_file,
    "package-tree": _h_package_tree,
    "main-application-classes-names": _h_main_app_classes_names,
    "main-application-classes-code": _h_main_app_classes_code,
    "main-activity": _h_main_activity,
    "cache-stats": _h_cache_stats,
    "callees": _h_callees,
    "class-hierarchy": _h_hierarchy,
    "grep-code": _h_grep_code,
    "string-literals": _h_string_literals,
}

_POST_HANDLERS = {
    "cache-clear": _h_cache_clear,
}


def _handle_sync(endpoint: str, params: Dict[str, Any], post: bool) -> Dict[str, Any]:
    """Worker-thread body for handle_get / handle_post."""
    if endpoint in GUI_REQUIRED_ENDPOINTS:
        return gui_required(endpoint)
    handlers = _POST_HANDLERS if post else _GET_HANDLERS
    if post and endpoint not in _POST_HANDLERS:
        return gui_required(endpoint)
    if endpoint == "cache-clear":       # must not decompile the APK first
        return {**_h_cache_clear(params, {}), "headless": True}

    with _state_lock:
        active = _runtime.get("apk") or os.environ.get(APK_ENV) or None
        runtime_active = bool(_runtime.get("apk")) and active == _runtime.get("apk")
        status = dict(_status)
    # runtime APK lifecycle: report honestly while the background decompile runs
    if runtime_active and status.get("apk") == active:
        if status.get("state") == "decompiling":
            return {
                "error": "headless decompilation is still in progress — "
                         "check the jadx_mode tool and retry shortly.",
                "headless": True,
            }
        if status.get("state") == "failed":
            return {
                "error": f"{status.get('detail', '')} (call headless_set_apk again to retry)",
                "headless": True,
            }
    try:
        info = _decompile_locked()
    except HeadlessUnavailable as exc:
        return {"error": str(exc), "headless": True}
    handler = handlers.get(endpoint)
    if handler is None:
        return gui_required(endpoint)
    try:
        result = handler(params or {}, info)
    except HeadlessUnavailable as exc:
        return {"error": str(exc), **exc.details, "headless": True}
    if isinstance(result, dict):
        result.setdefault("headless", True)
    return result


async def handle_get(endpoint: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    record_mode("headless", f"served '{endpoint}' from the headless decompile")
    return await asyncio.to_thread(_handle_sync, endpoint, params or {}, False)


async def handle_post(endpoint: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    record_mode("headless", f"POST '{endpoint}'")
    return await asyncio.to_thread(_handle_sync, endpoint, params or {}, True)


def mode_report() -> Dict[str, Any]:
    with _state_lock:
        report = dict(last_mode)
        active = active_apk()
        report["configured"] = bool(active)
        report["apk"] = active or ""
        report["runtime_override"] = _runtime["apk"] or ""
        report["state"] = _status["state"]
        report["cache_dir"] = str(_cache_dir())
        if active:
            report["call_graph"] = callgraph.status(_cache_dir())
            if _cached_jadx(_cache_dir()):
                report["jadx"] = _cached_jadx(_cache_dir())
        errors = _cached_error_count(_cache_dir()) if active else 0
        if errors:
            report["decompile_errors"] = errors
            report["note"] = (
                f"jadx reported {errors} decompile errors. Everything else is "
                "available; affected methods contain a JADX error comment instead of code."
            )
        if _status["state"] == "failed":
            report["detail"] = _status.get("detail", "")
        return report
