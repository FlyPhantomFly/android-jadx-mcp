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
    * methods/fields are parsed from the Java source text (best-effort)
    * xrefs and keyword searches are text greps (approximate)
    * smali is not produced by the jadx CLI — use apktool
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import shutil
import subprocess
import threading
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger("jadx-mcp-server.headless")

APK_ENV = "JADX_MCP_HEADLESS_APK"
BIN_ENV = "JADX_MCP_JADX_BIN"
REFRESH_ENV = "JADX_MCP_HEADLESS_REFRESH"

CACHE_ROOT = Path(os.environ.get("JADX_MCP_HOME", str(Path.home() / ".cache"))) / "jadx-mcp-headless"

MAX_GREP_MATCHES = 500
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
    """Headless fallback cannot proceed (no APK configured, jadx missing, decompile failed)."""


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


def _has_cached_sources(out: Path) -> bool:
    sources = out / "sources"
    if (out / _CACHE_MARKER).is_file():
        return True
    # Legacy caches written before the completion marker existed.
    return sources.is_dir() and any(sources.rglob("*.java"))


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
    if not fresh and _has_cached_sources(out):
        java_files = list((out / "sources").rglob("*.java")) if (out / "sources").is_dir() else []
        return {
            "apk": apk,
            "cache_dir": str(out),
            "classes": len(java_files),
            "decompile_errors": _cached_error_count(out),
            "fresh": fresh,
        }

    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.parent / f".{out.name}.tmp-{os.getpid()}-{threading.get_ident()}"
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)

    jadx_bin = os.environ.get(BIN_ENV, "jadx")
    cmd = [jadx_bin, "-d", str(tmp), "--no-imports", apk]
    try:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=1800,
            )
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
            f"errors={errors}\n" if errors else "ok\n", encoding="utf-8")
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
    """Resolve com.example.Foo (+ optional $Inner) to its .java file."""
    if not class_name or "/" in class_name or "\\" in class_name:
        return None
    sources = _sources_dir()
    base = sources.resolve()
    rel = class_name.replace(".", "/")
    candidates = [
        sources / f"{rel}.java",
        sources / f"{rel.replace('$', '/')}.java",
    ]
    if "$" in class_name:
        outer = class_name.split("$")[0]
        candidates.append(sources / f"{outer.replace('.', '/')}.java")
    for candidate in candidates:
        if _inside(base, candidate) and candidate.resolve().is_file():
            return candidate.resolve()
    return None


def _all_java_files() -> List[Path]:
    sources = _sources_dir()
    return sorted(sources.rglob("*.java")) if sources.is_dir() else []


def _class_name_of(path: Path) -> str:
    rel = path.relative_to(_sources_dir()).with_suffix("")
    return ".".join(rel.parts)


def _read_class(class_name: str) -> tuple[Path, str]:
    path = _class_path(class_name)
    if path is None:
        raise HeadlessUnavailable(
            f"class '{class_name}' not found in the headless decompile — "
            "use get_all_classes to list what exists."
        )
    return path, path.read_text(encoding="utf-8", errors="replace")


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


# ── Java-source parsing (best-effort, text-based) ─────────────────────────

_METHOD_RX = re.compile(
    r"^\s*(?:@\w+(?:\([^)]*\))?\s+)*"
    r"(?:public|protected|private|static|final|abstract|synchronized|native|default)"
    r"[^\n{;=]*?\b(?P<name>\w+)\s*\((?P<args>[^)]*)\)\s*(?:throws\s+[\w.$,\s]+)?\s*\{"
)
_FIELD_RX = re.compile(
    r"^\s*(?:public|protected|private|static|final|transient|volatile)"
    r"[^\n()=;{]*\s+\w+\s*(?:=[^;\n]*)?;"
)
_FIELD_NAME_RX = re.compile(r"([A-Za-z_$][\w$]*)\s*(?:\[\s*\]\s*)*(?:=|;)")


def _parse_methods(source: str) -> List[Dict[str, Any]]:
    out = []
    for i, line in enumerate(source.splitlines()):
        m = _METHOD_RX.match(line)
        if m:
            out.append({
                "name": m.group("name"),
                "signature": line.strip().rstrip("{").strip(),
                "line": i + 1,
            })
    return out


def _parse_fields(source: str) -> List[Dict[str, Any]]:
    out = []
    for i, line in enumerate(source.splitlines()):
        if _METHOD_RX.match(line):
            continue  # a declaration line with a { is a method, not a field
        if _FIELD_RX.match(line) and "(" not in line:
            names = _FIELD_NAME_RX.findall(line)
            out.append({
                "declaration": line.strip(),
                "name": names[-1] if names else "",
                "line": i + 1,
            })
    return out


def _extract_method_source(source: str, method_name: str) -> Optional[str]:
    """Brace-matched extraction of one method's source, or None.

    Declaration lines (per _METHOD_RX) are preferred so a call site inside
    another method does not shadow the real declaration.
    """
    base_name = method_name.split("(", 1)[0]
    lines = source.splitlines()
    candidates = [i for i, line in enumerate(lines)
                  if (m := _METHOD_RX.match(line)) and m.group("name") == base_name]
    if not candidates:
        candidates = [i for i, line in enumerate(lines)
                      if re.search(rf"\b{re.escape(base_name)}\s*\(", line)]
    for i in candidates:
        depth = 0
        started = False
        buf = []
        for j in range(i, len(lines)):
            buf.append(lines[j])
            for ch in lines[j]:
                if ch == "{":
                    depth += 1
                    started = True
                elif ch == "}":
                    depth -= 1
            if started and depth <= 0:
                return "\n".join(buf)
    return None


# ── endpoint handlers (sync; run in worker threads) ───────────────────────

def _h_class_source(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    class_name = params.get("class_name", "")
    path, source = _read_class(class_name)
    return {
        "response": source,
        "class_name": class_name,
        "source_path": str(path),
        "note": "served from the headless jadx decompile",
    }


def _h_all_classes(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    names = sorted(_class_name_of(p) for p in _all_java_files())
    return _paged(names, params, "class-list", "classes")


def _h_methods_of_class(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    class_name = params.get("class_name", "")
    _, source = _read_class(class_name)
    methods = _parse_methods(source)
    lines = []
    for method in methods:
        lines.append(f"{method['signature']} {class_name}.{method['name']}")
    return {
        "response": "\n".join(lines),
        "class_name": class_name,
        "methods": methods,
        "total": len(methods),
        "note": "parsed from Java source text (best-effort)",
    }


def _h_fields_of_class(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    class_name = params.get("class_name", "")
    _, source = _read_class(class_name)
    fields = _parse_fields(source)
    return {
        "response": "\n".join(f["declaration"] for f in fields),
        "class_name": class_name,
        "fields": fields,
        "total": len(fields),
        "note": "parsed from Java source text (best-effort)",
    }


def _h_method_by_name(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    class_name = params.get("class_name", "")
    method_name = params.get("method_name", "")
    _, source = _read_class(class_name)
    code = _extract_method_source(source, method_name)
    if code is None:
        return {
            "error": f"method '{method_name}' not found in '{class_name}' (headless text extraction)",
            "headless": True,
        }
    return {
        "class_name": class_name,
        "method_name": method_name.split("(", 1)[0],
        "decl": "",
        "code": code,
        "note": "brace-matched extraction from the decompiled Java source",
    }


def _grep_sources(pattern: str, first_per_class: bool = False) -> tuple[List[Dict[str, Any]], bool]:
    """Find lines containing `pattern`; returns (matches, truncated).

    Stops after MAX_GREP_MATCHES. `truncated` is True only when at least one
    more match exists. With first_per_class, a class counts once however many
    lines match, so one busy class cannot use up the limit.
    """
    rx = re.compile(re.escape(pattern), re.IGNORECASE)
    matches = []
    for path in _all_java_files():
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
            for i, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    if len(matches) >= MAX_GREP_MATCHES:
                        return matches, True
                    matches.append({
                        "class_name": _class_name_of(path),
                        "file": str(path),
                        "line": i,
                        "snippet": line.strip()[:240],
                    })
                    if first_per_class:
                        break
        except OSError:
            continue
    return matches, False


def _mark_truncated(result: Dict[str, Any], truncated: bool) -> None:
    if truncated:
        result["truncated"] = True
        result["truncated_note"] = (
            f"stopped after {MAX_GREP_MATCHES} matches; more exist, so 'total' is a "
            "minimum. Use a more specific term."
        )


def _h_search_method(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    name = params.get("method_name", "")
    if not name:
        return {"error": "Missing 'method_name' parameter.", "headless": True}
    found, truncated = _grep_sources(name, first_per_class=True)
    matches = [
        {"class_name": m["class_name"], "first_seen": m["snippet"], "file": m["file"]}
        for m in found
    ]
    classes = [m["class_name"] for m in matches]
    result = {
        "response": "\n".join(classes),
        "method_name": name,
        "matches": matches,
        "total": len(matches),
        "note": "text-based search over the headless decompile (approximate)",
    }
    _mark_truncated(result, truncated)
    return result


def _h_search_classes(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    term = params.get("search_term", "")
    if not term:
        return {"error": "Missing 'search_term' parameter.", "headless": True}
    package = params.get("package", "") or ""
    scopes = {s.strip().lower() for s in (params.get("search_in", "code") or "code").split(",") if s.strip()}
    needle = term.lower()
    classes = []
    for path in _all_java_files():
        cname = _class_name_of(path)
        if package and cname != package and not cname.startswith(package + "."):
            continue
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        hit = None
        if "class" in scopes and needle in cname.lower():
            hit = {"class_name": cname, "scope": "class", "snippet": cname}
        elif "code" in scopes and needle in source.lower():
            for i, line in enumerate(source.splitlines(), 1):
                if needle in line.lower():
                    hit = {"class_name": cname, "scope": "code", "line": i, "snippet": line.strip()[:240]}
                    break
        elif "method" in scopes and needle in {m["name"].lower() for m in _parse_methods(source)}:
            hit = {"class_name": cname, "scope": "method", "snippet": f"method named '{term}'"}
        elif "field" in scopes and needle in {f["name"].lower() for f in _parse_fields(source) if f["name"]}:
            hit = {"class_name": cname, "scope": "field", "snippet": f"field named '{term}'"}
        if hit:
            classes.append(hit)
    result = _paged(classes, params, "class-list", "classes")
    result["note"] = "text-based search over the headless decompile (approximate)"
    return result


def _h_xrefs(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    # text-based approximation: grep the symbol across sources
    symbol = (params.get("method_name") or params.get("field_name")
              or params.get("class_name") or "")
    if not symbol:
        return {"error": "Missing target class/method/field parameter.", "headless": True}
    simple = symbol.split(".")[-1].split("$")[-1]
    target_class = params.get("class_name", "")
    target_method = params.get("method_name", "")
    target_field = params.get("field_name", "")
    refs = []
    found, truncated = _grep_sources(simple)
    for m in found:
        # Skip the declaration line in the target class itself.
        if m["class_name"] == target_class:
            snippet = m["snippet"]
            if target_method and re.match(
                rf".*\b{re.escape(target_method.split('(', 1)[0])}\s*\(", snippet
            ):
                continue
            if target_field and re.search(rf"\b{re.escape(target_field)}\b\s*(?:=|;)", snippet):
                continue
        refs.append({
            "class": m["class_name"],
            "method": "",
            "class_name": m["class_name"],
            "file": m["file"],
            "line": m["line"],
            "snippet": m["snippet"],
        })
    result = _paged(refs, params, "xrefs", "references")
    result["note"] = "text-based xrefs over the headless decompile (approximate — no call-graph)"
    _mark_truncated(result, truncated)
    return result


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
    entries = []
    res_dir = _resources_dir() / "res"
    for path in sorted(res_dir.glob("values*/strings.xml")) if res_dir.is_dir() else []:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        entries.append({
            "file": path.relative_to(_resources_dir()).as_posix(),
            "content": text,
        })
    result = _paged(entries, params, "resource/strings-xml", "strings")
    result["headless"] = True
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
    return any(package.startswith(prefix) for prefix in _LIBRARY_PREFIXES)


def _h_package_tree(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    counts: Dict[str, int] = {}
    for path in _all_java_files():
        parts = path.relative_to(_sources_dir()).parts[:-1]
        pkg = ".".join(parts) if parts else "(default)"
        counts[pkg] = counts.get(pkg, 0) + 1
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
    return sorted(
        c for c in (_class_name_of(p) for p in _all_java_files())
        if c == pkg or c.startswith(pkg + ".")
    )


def _h_main_app_classes_names(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    pkg = _main_package()
    names = _main_app_class_names()
    return {
        "package": pkg,
        "classes": [{"name": name} for name in names],
        "total": len(names),
    }


def _h_main_app_classes_code(params: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
    items = []
    for cname in _main_app_class_names():
        try:
            _, source = _read_class(cname)
        except HeadlessUnavailable:
            continue
        items.append({"name": cname, "type": "code/java", "content": source})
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
    _, source = _read_class(cname)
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
    cache = _cache_dir()
    if cache.exists():
        shutil.rmtree(cache, ignore_errors=True)
    return {"status": "cleared", "headless": True, "note": "headless decompile cache cleared"}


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
}

_POST_HANDLERS = {
    "cache-clear": _h_cache_clear,
}
# Kept as aliases for callers/tests that used the old spelling.
_POST_HANDLERS["clear-cache"] = _h_cache_clear
_GET_HANDLERS.setdefault("clear-cache", _h_cache_clear)


def _handle_sync(endpoint: str, params: Dict[str, Any], post: bool) -> Dict[str, Any]:
    """Worker-thread body for handle_get / handle_post."""
    if endpoint in GUI_REQUIRED_ENDPOINTS:
        return gui_required(endpoint)
    handlers = _POST_HANDLERS if post else _GET_HANDLERS
    if post and endpoint not in _POST_HANDLERS:
        return gui_required(endpoint)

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
        return {"error": str(exc), "headless": True}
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
