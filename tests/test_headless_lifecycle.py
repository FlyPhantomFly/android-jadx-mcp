"""Cache clearing, abandoned decompiles and overload selection in the headless backend."""

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from src.server import callgraph, headless
from src.server.slim import slim_source


class CacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.apk = self.tmp / "app.apk"
        self.apk.write_bytes(b"PK")
        for p in (patch.object(headless, "CACHE_ROOT", self.tmp / "cache"),
                  patch.object(headless, "_runtime", {"apk": None}),
                  patch.object(callgraph, "ensure", lambda *_: "unavailable: unit test"),
                  patch.object(callgraph, "jadx_id", lambda _: ""),
                  patch.dict(os.environ, {headless.APK_ENV: str(self.apk)})):
            p.start()
            self.addCleanup(p.stop)

    def _clear(self):
        return headless._handle_sync("cache-clear", {}, True)

    def test_clearing_does_not_decompile_first(self):
        with patch.object(headless, "_run_jadx", side_effect=AssertionError("ran jadx")):
            self.assertEqual(self._clear()["status"], "cleared")

    def test_clearing_waits_for_no_running_decompile(self):
        folder = headless._cache_dir()
        folder.mkdir(parents=True)
        with headless._decompile_lock:
            self.assertIn("running", self._clear()["error"])
        self.assertTrue(folder.exists())
        self._clear()
        self.assertFalse(folder.exists())

    def test_clearing_without_an_apk_is_an_error(self):
        with patch.dict(os.environ):
            del os.environ[headless.APK_ENV]
            self.assertIn("no headless APK", self._clear()["error"])

    @unittest.skipIf(os.name == "nt", "asks a POSIX question about processes")
    def test_only_folders_of_dead_servers_are_removed(self):
        ended = subprocess.Popen([sys.executable, "-c", ""])
        ended.wait()
        out = self.tmp / "cache" / "app[1]-x"
        dead, alive, other = (out.parent / name for name in (
            f".{out.name}.tmp-{ended.pid}-1", f".{out.name}.tmp-{os.getppid()}-1",
            f".other.tmp-{ended.pid}-1"))
        for folder in (dead, alive, other):
            folder.mkdir(parents=True)
        headless._remove_abandoned(out)
        self.assertEqual([p.exists() for p in (dead, alive, other)], [False, True, True])

    def test_jadx_is_stopped_with_the_server(self):
        done = []
        thread = threading.Thread(target=lambda: done.append(
            headless._run_jadx([sys.executable, "-c", "import time; time.sleep(60)"])))
        thread.start()
        for _ in range(200):
            if headless._jadx_process:
                break
            time.sleep(0.01)
        headless._stop_jadx()
        thread.join(10)
        self.assertNotEqual(done[0].returncode, 0)

    def test_overloads_can_be_picked_for_cross_references(self):
        folder = headless._cache_dir()
        source = folder / "sources/a/T.java"
        source.parent.mkdir(parents=True)
        source.write_text("package a;\npublic class T {\n  void f(int i) {\n  }\n  void f(java.lang.String s) {\n"
                          "  }\n  void x() {\n    f(1);\n  }\n  void y() {\n    f(\"s\");\n  }\n}\n")
        (folder / callgraph.INDEX_NAME).write_text(
            "C\t0\ta.T\tjava.lang.Object\t\t\t\n"
            "M\t0\t0\tf\t(int)void\t0\t2\t\nM\t1\t0\tf\t(java.lang.String)void\t0\t3\t\n"
            "M\t2\t0\tx\t()void\t0\t\t\nM\t3\t0\ty\t()void\t0\t\t\n")

        def callers(name):
            result = headless._handle_sync("xrefs-to-method", {"class_name": "a.T", "method_name": name}, False)
            return [r["method"] for r in result["references"]] if "references" in result else result

        self.assertEqual(callers("f"), ["x", "y"])
        self.assertEqual(callers("f(I)V"), ["x"])
        self.assertEqual(callers("f(java.lang.String)"), ["y"])
        self.assertEqual(callers("f(java.lang.String)void"), ["y"])
        self.assertEqual(callers("f(J)V")["overloads"], ["(int)void", "(java.lang.String)void"])


class SmallFixTests(unittest.TestCase):
    def test_a_library_root_package_is_a_library(self):
        self.assertTrue(headless._is_likely_library("okio"))
        self.assertTrue(headless._is_likely_library("okio.internal"))
        self.assertFalse(headless._is_likely_library("okiosk"))

    def test_an_app_annotation_called_metadata_is_kept(self):
        code = '@Metadata(name = "x", owner = "team")\nclass A {}\n'
        self.assertEqual(slim_source(code), code)


if __name__ == "__main__":
    unittest.main()
