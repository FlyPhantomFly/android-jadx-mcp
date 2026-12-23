"""jadx exit codes: a partly successful decompile must stay usable.

These run the real decompile path against a stub jadx executable.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.server import headless

STUB = """#!{python}
import pathlib, sys
out = pathlib.Path(sys.argv[2])
if {files}:
    (out / "sources/a").mkdir(parents=True)
    (out / "sources/a/B.java").write_text("package a;\\npublic class B {{ }}\\n")
print("ERROR - finished with errors, count: 205")
sys.exit({code})
"""


@unittest.skipIf(os.name == "nt", "the stub needs a shebang")
class JadxExitCodeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.apk = self.tmp / "app.apk"
        self.apk.write_bytes(b"PK")
        self.bin = self.tmp / "jadx"
        env = patch.dict(os.environ, {
            headless.APK_ENV: str(self.apk), headless.BIN_ENV: str(self.bin)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(headless.REFRESH_ENV, None)
        for target, value in (("CACHE_ROOT", self.tmp / "cache"),
                              ("_runtime", {"apk": None})):
            p = patch.object(headless, target, value)
            p.start()
            self.addCleanup(p.stop)

    def _stub(self, code, files=True):
        self.bin.write_text(STUB.format(python=sys.executable, code=code, files=files))
        self.bin.chmod(0o755)

    def _tree(self):
        return headless._handle_sync("package-tree", {}, post=False)

    def test_exit_3_with_sources_is_served_and_reported(self):
        self._stub(3)
        self.assertEqual(self._tree()["total_classes"], 1)
        report = headless.mode_report()
        self.assertEqual(report["decompile_errors"], 205)
        self.assertIn("205", report["note"])

    def test_partial_status_survives_cache_reuse(self):
        self._stub(3)
        self._tree()
        self.bin.unlink()  # a second run would now fail
        self.assertEqual(headless.ensure_decompiled()["decompile_errors"], 205)

    def test_clean_run_reports_no_errors(self):
        self._stub(0)
        self.assertEqual(self._tree()["total_classes"], 1)
        self.assertNotIn("decompile_errors", headless.mode_report())

    def test_cache_is_not_reused_after_a_jadx_update(self):
        self._stub(3)
        cached = lambda: headless.ensure_decompiled()["decompile_errors"]
        with patch.object(headless.callgraph, "ensure", lambda *_: "unavailable: unit test"):
            with patch.object(headless.callgraph, "jadx_id", lambda _: ""):
                self.assertEqual(cached(), 205)      # like a cache from before builds were recorded
            self._stub(0)
            with patch.object(headless.callgraph, "jadx_id", lambda _: "jadx-2.jar:1"):
                self.assertEqual(cached(), 0)
                self.assertEqual(headless.mode_report()["jadx"], "jadx-2.jar:1")
                self._stub(3)
                self.assertEqual(cached(), 0)        # same build: reused
            with patch.object(headless.callgraph, "jadx_id", lambda _: "jadx-3.jar:1"):
                self.assertEqual(cached(), 205)
            self.bin.unlink()
            with patch.object(headless.callgraph, "jadx_id", lambda _: ""):
                self.assertEqual(cached(), 205)      # jadx gone: keep what there is

    def test_exit_3_without_sources_fails(self):
        self._stub(3, files=False)
        self.assertIn("exit 3", self._tree()["error"])

    def test_other_exit_codes_fail_even_with_sources(self):
        self._stub(1)
        self.assertIn("exit 1", self._tree()["error"])
        self.assertFalse(any((self.tmp / "cache").rglob("*.java")))


if __name__ == "__main__":
    unittest.main()
