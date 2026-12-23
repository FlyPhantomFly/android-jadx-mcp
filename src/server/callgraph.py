"""
jadx's own usage data for the headless backend: callers, callees and class hierarchy.

The decompiled text cannot say who calls a method: names repeat, and some callers never
make it into the source. jadx works this out from the bytecode when it loads an app, so
JadxIndex.java asks its library for the result and writes it to a file next to the
decompile. Java runs that file straight from source, which needs a JDK but no build step.

Without a JDK or the jadx jar the backend still works and falls back to text matching.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

log = logging.getLogger("jadx-mcp-server.callgraph")

LIB_ENV = "JADX_MCP_JADX_LIB"
INDEX_NAME = "callgraph-v1.tsv"     # raise the number when JadxIndex.java's format changes
_HELPER = Path(__file__).with_name("JadxIndex.java")
_TIMEOUT = 900

# Why building failed, per cache folder, so it is tried once and not on every call.
_failed: Dict[str, str] = {}


def _jar_dir(jadx_bin: str) -> Optional[Path]:
    """The folder holding jadx's jar, found from its launcher."""
    override = os.environ.get(LIB_ENV)
    if override:
        candidates = [Path(override).expanduser()]
    else:
        found = shutil.which(jadx_bin)
        if not found:
            return None
        launcher = Path(found).resolve()
        candidates = [launcher.parent.parent / "lib"]
        # Distribution packages install a small script that points at the real folder.
        if launcher.stat().st_size < 65536:
            text = launcher.read_text(encoding="utf-8", errors="replace")
            candidates += [Path(p) / "lib" for p in re.findall(r"(/[\w./+@-]+)/bin\b", text)]
    return next((c for c in candidates if any(c.glob("jadx*.jar"))), None)


def jadx_id(jadx_bin: str) -> str:
    """Identifies the installed jadx build by its jar, or '' when the jar is not found.

    Asking jadx for its version would start Java on every call, and distribution
    builds only answer 'dev'.
    """
    try:
        folder = _jar_dir(jadx_bin)
        jars = sorted(folder.glob("jadx*.jar")) if folder else []
        return " ".join(f"{jar.name}:{jar.stat().st_size}" for jar in jars)
    except OSError:
        return ""


def _java() -> Optional[str]:
    home = os.environ.get("JAVA_HOME")
    return (shutil.which("java", path=str(Path(home) / "bin")) if home else None) or shutil.which("java")


def forget_failures() -> None:
    _failed.clear()


def ensure(cache_dir: Path, apk: str, jadx_bin: str) -> str:
    """Build the index if it is missing. Returns 'ready' or why it is not available."""
    target = cache_dir / INDEX_NAME
    if target.is_file():
        return "ready"
    key = str(cache_dir)
    if key not in _failed:
        try:
            reason = _build(target, apk, jadx_bin)
        except (OSError, subprocess.SubprocessError) as exc:
            reason = f"{type(exc).__name__}: {exc}"
        if not reason:
            return "ready"
        _failed[key] = f"unavailable: {reason}"
        log.warning("no call graph for %s: %s", apk, reason)
    return _failed[key]


def _build(target: Path, apk: str, jadx_bin: str) -> str:
    """Run the helper; returns an empty string on success, else the reason."""
    jars = _jar_dir(jadx_bin)
    if jars is None:
        return f"jadx's jar was not found next to '{jadx_bin}'; set {LIB_ENV} to its lib folder"
    java = _java()
    if java is None:
        return "java was not found; install a JDK (11 or newer)"
    tmp = target.with_name(f".{target.name}.{os.getpid()}")
    try:
        proc = subprocess.run(
            [java, "-cp", str(jars / "*"), str(_HELPER), apk, str(tmp)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=_TIMEOUT)
        if proc.returncode != 0 or not tmp.is_file():
            output = f"{proc.stdout}\n{proc.stderr}".strip()[-400:]
            return f"the jadx index helper failed (it needs a JDK, not only a JRE): {output}"
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)
    return ""


@dataclass
class GraphMethod:
    owner: int
    name: str
    signature: str              # (java.lang.String,int)void
    is_static: bool
    users: Tuple[int, ...]
    overrides: Tuple[int, ...]
    calls: Tuple[str, ...] = ()


@dataclass
class GraphField:
    name: str
    users: Tuple[int, ...]


@dataclass
class GraphClass:
    name: str
    parent: str
    interfaces: Tuple[str, ...]
    users: Tuple[int, ...]
    method_users: Tuple[int, ...]
    methods: List[int]
    fields: List[GraphField]


def _ids(text: str) -> Tuple[int, ...]:
    return tuple(map(int, text.split()))


class CallGraph:
    def __init__(self, path: Path):
        self.classes: List[GraphClass] = []
        self.methods: List[GraphMethod] = []
        self.framework: Dict[str, Tuple[str, ...]] = {}
        with open(path, encoding="utf-8", newline="\n") as lines:
            for line in lines:
                kind, *row = line.rstrip("\n").split("\t")
                if kind == "C":
                    self.classes.append(GraphClass(row[1], row[2], tuple(row[3].split()),
                                                   _ids(row[4]), _ids(row[5]), [], []))
                elif kind == "M":
                    self.classes[int(row[1])].methods.append(int(row[0]))
                    self.methods.append(GraphMethod(int(row[1]), row[2], row[3], row[4] == "1",
                                                    _ids(row[5]), _ids(row[6])))
                elif kind == "F":
                    self.classes[int(row[1])].fields.append(GraphField(row[2], _ids(row[4])))
                elif kind == "K":
                    self.methods[int(row[0])].calls = tuple(row[1].split(" "))
                elif kind == "S":
                    self.framework[row[0]] = tuple(row[1].split())
        self.by_name = {c.name: c for c in self.classes}
        self._children: Dict[str, List[str]] = {}
        for cls in self.classes:
            for parent in dict.fromkeys((cls.parent, *cls.interfaces)):
                self._children.setdefault(parent, []).append(cls.name)

    def find(self, class_name: str) -> Optional[GraphClass]:
        names = [class_name, class_name.replace("$", ".")]
        names += [f"defpackage.{name}" for name in names]
        return next((self.by_name[n] for n in names if n in self.by_name), None)

    def package_of(self, class_name: str) -> str:
        """The package, also for nested classes, whose names look like deeper packages."""
        outer = class_name
        while (parent := outer.rpartition(".")[0]) in self.by_name:
            outer = parent
        return outer.rpartition(".")[0]

    def _callers(self, ids: Iterable[int]) -> List[Tuple[str, str]]:
        """(class, method) pairs; a static initialiser has no method name, as in the plugin."""
        found = {}
        for i in ids:
            method = self.methods[i]
            name = "" if method.name == "<clinit>" else method.name
            found[(self.classes[method.owner].name, name)] = None
        return list(found)

    def users_of_class(self, cls: GraphClass) -> List[Tuple[str, str]]:
        ids = list(cls.method_users)
        for i in cls.methods:
            if self.methods[i].name == "<init>":
                ids += self.methods[i].users
        found = self._callers(ids)
        named = {name for name, _ in found}
        return found + [(self.classes[i].name, "") for i in cls.users
                        if self.classes[i].name not in named]

    def methods_named(self, cls: GraphClass, name: str) -> List[GraphMethod]:
        if name == cls.name.rpartition(".")[2]:
            name = "<init>"
        methods = [self.methods[i] for i in cls.methods]
        return ([m for m in methods if m.name == name]
                or [m for m in methods if m.name.lower() == name.lower()])

    def users_of_methods(self, methods: List[GraphMethod]) -> List[Tuple[str, str]]:
        """Callers, including calls made through a method these override or are overridden by."""
        ids: List[int] = []
        for method in methods:
            for related in [method, *(self.methods[i] for i in method.overrides)]:
                ids += related.users
        return self._callers(ids)

    def users_of_field(self, field: GraphField) -> List[Tuple[str, str]]:
        return self._callers(field.users)

    def calls_from(self, method: GraphMethod) -> Tuple[List[Dict[str, object]], bool]:
        """What a method calls, in order, and whether its bytecode was fully readable."""
        calls, complete = [], True
        for call in method.calls:
            if call == "!":
                complete = False
                continue
            if call.isdigit():
                target = self.methods[int(call)]
                owner, name, signature = self.classes[target.owner].name, target.name, target.signature
            else:
                head, paren, tail = call.partition("(")
                owner, _, name = head.rpartition(".")
                signature = paren + tail
            calls.append({"class": owner, "method": name, "signature": signature,
                          "in_app": call.isdigit()})
        return calls, complete

    def superclasses(self, class_name: str) -> List[str]:
        """The extends chain, up to and including the first class outside the app."""
        chain: List[str] = []
        cls = self.by_name.get(class_name)
        while cls and cls.parent and cls.parent not in chain:
            chain.append(cls.parent)
            cls = self.by_name.get(cls.parent)
        return chain

    def ancestors(self, class_name: str) -> List[str]:
        """Everything a class extends or implements, directly or not."""
        found: Dict[str, None] = {}
        queue = [class_name]
        while queue:
            name = queue.pop(0)
            cls = self.by_name.get(name)
            parents = (cls.parent, *cls.interfaces) if cls else self.framework.get(name, ())
            for parent in parents:
                if parent and parent not in found:
                    found[parent] = None
                    queue.append(parent)
        return list(found)

    def descendants(self, class_name: str, transitive: bool = True) -> List[str]:
        """App classes that extend or implement a class, which may be a framework one."""
        found = dict.fromkeys(self._children.get(class_name, []))
        if not transitive:
            return list(found)
        # Framework types in between: extending ListActivity also extends Activity.
        for name, parents in self.framework.items():
            if class_name in parents:
                found.update(dict.fromkeys(self._children.get(name, [])))
        queue = list(found)
        while queue:
            for child in self._children.get(queue.pop(0), []):
                if child not in found:
                    found[child] = None
                    queue.append(child)
        return list(found)

    def knows(self, class_name: str) -> bool:
        return class_name in self.by_name or class_name in self.framework


@lru_cache(maxsize=2)
def _load(path: str, mtime_ns: int) -> CallGraph:
    return CallGraph(Path(path))


def load(cache_dir: Path) -> Optional[CallGraph]:
    """The index of a decompile, or None when it was not built."""
    path = cache_dir / INDEX_NAME
    try:
        return _load(str(path), path.stat().st_mtime_ns)
    except OSError:
        return None
    except (ValueError, IndexError) as exc:
        log.warning("unreadable call graph %s: %s", path, exc)
        return None


def status(cache_dir: Path) -> str:
    if (cache_dir / INDEX_NAME).is_file():
        return "ready"
    return _failed.get(str(cache_dir), "not built yet")
