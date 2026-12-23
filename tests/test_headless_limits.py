"""Headless result limits must be visible, and REFRESH must not repeat."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from src.server import headless
from src.server.tools import search_tools, xrefs_tools


class LimitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pkg = self.root / "sources/a"
        self.pkg.mkdir(parents=True)
        for target, value in (("_cache_dir", lambda: self.root), ("MAX_MATCHES", 5),
                              ("_decompile_locked", lambda: {}), ("_runtime", {"apk": None})):
            p = patch.object(headless, target, value)
            p.start()
            self.addCleanup(p.stop)

    def _classes(self, count, lines=1):
        for i in range(count):
            (self.pkg / f"C{i}.java").write_text(
                f"class C{i} {{\n" + "    void target() {\n    }\n" * lines + "}\n")

    def _ask(self, endpoint, **params):
        return headless._handle_sync(endpoint, params, post=False)

    def test_method_search_reports_truncation(self):
        self._classes(6)
        result = self._ask("search-method", method_name="target")
        self.assertEqual(result["total"], 5)
        self.assertTrue(result["truncated"])

    def test_exactly_at_the_limit_is_not_truncated(self):
        self._classes(5)
        self.assertNotIn("truncated", self._ask("search-method", method_name="target"))

    def test_one_busy_class_does_not_hide_the_others(self):
        self._classes(3, lines=50)
        result = self._ask("search-method", method_name="target")
        self.assertEqual(result["total"], 3)
        self.assertNotIn("truncated", result)

    def test_class_search_total_is_complete(self):
        self._classes(12)
        result = self._ask("search-classes-by-keyword", search_term="target", limit=2)
        self.assertEqual(result["total"], 12)
        self.assertEqual(len(result["classes"]), 2)

    async def test_flags_reach_the_tool_result(self):
        self._classes(6)
        (self.pkg / "Y.java").write_text(
            "class Y {\n void target() {\n" + "  this.target();\n" * 9 + " }\n}\n")
        with patch.object(xrefs_tools, "get_from_jadx", headless.handle_get):
            xrefs = await xrefs_tools.get_xrefs_to_method("a.Y", "target")
        self.assertTrue(xrefs["headless"])
        self.assertTrue(xrefs["truncated"])
        self.assertIn("approximate", xrefs["note"])

        fetch = AsyncMock(side_effect=lambda e, p=None, **_: headless._handle_sync(e, p, False))
        with patch.object(search_tools, "get_from_jadx", fetch):
            found = await search_tools.search_classes_by_keyword("target")
        self.assertTrue(found["headless"])
        self.assertNotIn("truncated", found)


@unittest.skipIf(os.name == "nt", "the stub needs a shebang")
class RefreshTests(unittest.TestCase):
    def test_env_refresh_runs_jadx_once_per_process(self):
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            stub, apk, runs = tmp / "jadx", tmp / "app.apk", tmp / "runs"
            apk.write_bytes(b"PK")
            stub.write_text(f'#!/bin/sh\necho x >> "{runs}"\n'
                            'mkdir -p "$2/sources/a"\necho "class B {}" > "$2/sources/a/B.java"\n')
            stub.chmod(0o755)
            env = {headless.APK_ENV: str(apk), headless.BIN_ENV: str(stub)}
            with (patch.dict(os.environ, env), patch.object(headless, "CACHE_ROOT", tmp / "cache"),
                  patch.object(headless, "_runtime", {"apk": None}),
                  patch.object(headless, "_env_refreshed", set())):
                os.environ.pop(headless.REFRESH_ENV, None)
                headless.ensure_decompiled()
                self.assertEqual(len(runs.read_text().split()), 1)
                # A new server process starts with a warm cache and REFRESH=1.
                headless._env_refreshed.clear()
                os.environ[headless.REFRESH_ENV] = "1"
                for _ in range(3):
                    headless.ensure_decompiled()
                self.assertEqual(len(runs.read_text().split()), 2)


if __name__ == "__main__":
    unittest.main()
