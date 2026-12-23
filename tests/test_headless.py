"""Tests for the headless fallback backend (src/server/headless.py).

The fixtures are a fake jadx decompile tree (sources/ + resources/) — no
jadx binary and no GUI involved. The config.py seam is exercised too:
a ConnectError must route get_from_jadx into the headless handlers.
"""

import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.server import config, headless  # noqa: E402
from src.server.tools import class_tools  # noqa: E402

# captured before any fixture patches module attributes
REAL_DECOMPILE_LOCKED = headless._decompile_locked

SAMPLE_JAVA = """package com.example.app;

public class MainActivity {
    private static final String TAG = "MainActivity";
    public int counter = 0;

    public void onCreate() {
        start();
    }

    private int start() {
        return counter;
    }
}
"""


class HeadlessTestBase(unittest.TestCase):
    """Fake decompile tree + env pointing the headless backend at it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.proj = self.tmp / "proj"
        self.sources = self.proj / "sources"
        self.resources = self.proj / "resources"
        (self.sources / "com/example/app").mkdir(parents=True)
        (self.resources / "res/values").mkdir(parents=True)
        (self.resources / "res/layout").mkdir(parents=True)
        (self.sources / "com/example/app/MainActivity.java").write_text(SAMPLE_JAVA)
        (self.sources / "com/example/app/Util.java").write_text(
            "package com.example.app;\npublic class Util {\n    public Util() {\n    }\n}\n")
        (self.resources / "AndroidManifest.xml").write_text(
            '<manifest xmlns:android="http://schemas.android.com/apk/res/android" '
            'package="com.example.app">\n<application>\n'
            '<activity android:name=".MainActivity">'
            '<intent-filter>'
            '<action android:name="android.intent.action.MAIN"/>'
            '<category android:name="android.intent.category.LAUNCHER"/>'
            '</intent-filter></activity></application></manifest>\n')
        (self.resources / "res/values/strings.xml").write_text(
            '<resources><string name="app_name">Demo</string></resources>\n')
        (self.resources / "res/layout/activity_main.xml").write_text(
            '<LinearLayout xmlns:android="http://schemas.android.com/apk/res/android"/>\n')

        self._env_patch = patch.dict(
            os.environ, {"JADX_MCP_HEADLESS_APK": str(self.tmp / "demo.apk")}
        )
        self._env_patch.start()
        os.environ.pop(headless.REFRESH_ENV, None)

        self._orig_runtime = headless._runtime
        self._orig_status = headless._status
        self._orig_last_mode = dict(headless.last_mode)
        headless._runtime = {"apk": None}
        headless._status = {"state": "idle", "apk": None, "detail": "", "generation": 0}
        headless.last_mode = {"mode": "unknown", "detail": "no call made yet"}

        self._patches = [
            patch.object(headless, "CACHE_ROOT", self.tmp / "cache"),
            patch.object(headless, "_cache_dir", lambda: self.proj),
            patch.object(headless, "_decompile_locked", lambda: {"apk": "demo.apk", "classes": 2}),
            # Never start the machine's real jadx and Java from a unit test.
            patch.object(headless.callgraph, "ensure", lambda *_: "unavailable: unit test"),
            patch.object(headless.callgraph, "jadx_id", lambda _: ""),
        ]
        for patcher in self._patches:
            patcher.start()

    def tearDown(self):
        for patcher in reversed(self._patches):
            patcher.stop()
        self._env_patch.stop()
        headless._runtime = self._orig_runtime
        headless._status = self._orig_status
        headless.last_mode = self._orig_last_mode
        self._tmp.cleanup()

    def call(self, endpoint, params=None, post=False):
        return headless._handle_sync(endpoint, params or {}, post)


# ── tree-backed handlers ──────────────────────────────────────────────────

class TreeHandlerTests(HeadlessTestBase):
    def test_class_source_reads_file(self):
        out = self.call("class-source", {"class_name": "com.example.app.MainActivity"})
        self.assertIn("headless", out)
        self.assertIn("public class MainActivity", out["response"])
        self.assertTrue(out["source_path"].endswith("MainActivity.java"))

    def test_class_source_missing_class_is_honest(self):
        out = self.call("class-source", {"class_name": "com.example.app.Ghost"})
        self.assertIn("error", out)
        self.assertIn("get_all_classes", out["error"])

    def test_class_source_rejects_path_traversal(self):
        secret = self.tmp / "secret.java"
        secret.write_text("class Secret {}")
        for name in ("/etc/passwd", "../../../secret", str(self.tmp / "secret")):
            with self.subTest(name=name):
                out = self.call("class-source", {"class_name": name})
                self.assertIn("error", out)
                self.assertNotIn("Secret", str(out))

    def test_all_classes_and_pagination(self):
        out = self.call("all-classes", {"offset": 0, "count": 0})
        self.assertEqual(out["total"], 2)
        self.assertEqual(out["classes"],
                         ["com.example.app.MainActivity", "com.example.app.Util"])
        paged = self.call("all-classes", {"offset": 1, "count": 1})
        self.assertEqual(paged["classes"], ["com.example.app.Util"])
        self.assertEqual(paged["pagination"]["total"], 2)
        self.assertEqual(paged["pagination"]["count"], 1)
        # PaginationUtils sends `limit`, not `count`.
        limited = self.call("all-classes", {"offset": 0, "limit": 1})
        self.assertEqual(limited["classes"], ["com.example.app.MainActivity"])
        self.assertEqual(limited["pagination"]["total"], 2)
        self.assertTrue(limited["pagination"]["has_more"])
        self.assertEqual(limited["pagination"]["next_offset"], 1)

    def test_all_classes_tool_keeps_pagination_through_pagination_utils(self):
        async def fake_get(endpoint, params, timeout=None):
            return headless._handle_sync(endpoint, params, False)

        async def run():
            with patch.object(class_tools, "get_from_jadx", AsyncMock(side_effect=fake_get)):
                return await class_tools.get_all_classes(offset=0, count=1)

        result = asyncio.run(run())
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(result["pagination"]["total"], 2)
        self.assertTrue(result["pagination"]["has_more"])

    def test_methods_and_fields_parsed(self):
        out = self.call("methods-of-class", {"class_name": "com.example.app.MainActivity"})
        names = [m["name"] for m in out["methods"]]
        self.assertIn("onCreate", names)
        self.assertIn("start", names)
        self.assertIn("onCreate", out["response"])
        fields = self.call("fields-of-class", {"class_name": "com.example.app.MainActivity"})
        decls = " ".join(f["declaration"] for f in fields["fields"])
        self.assertIn("TAG", decls)
        self.assertIn("counter", decls)
        names = {f["name"] for f in fields["fields"]}
        self.assertIn("TAG", names)
        self.assertIn("counter", names)

    def test_method_by_name_brace_matched(self):
        out = self.call(
            "method-by-name",
            {"class_name": "com.example.app.MainActivity", "method_name": "start"},
        )
        self.assertIn("private int start()", out["code"])
        self.assertIn("return counter", out["code"])
        self.assertEqual(out["method_name"], "start")
        # Signature embedded in the method name is accepted like the plugin.
        with_sig = self.call(
            "method-by-name",
            {"class_name": "com.example.app.MainActivity", "method_name": "start()"},
        )
        self.assertIn("return counter", with_sig["code"])

    def test_manifest_and_strings(self):
        manifest = self.call("manifest", {})
        self.assertEqual(manifest["name"], "AndroidManifest.xml")
        self.assertEqual(manifest["type"], "manifest/xml")
        self.assertIn('package="com.example.app"', manifest["content"])
        strings = self.call("strings", {"offset": 0, "count": 0})
        self.assertEqual(strings["strings"][0]["file"], "res/values/strings.xml")
        self.assertIn('name="app_name"', strings["strings"][0]["content"])
        self.assertIn("Demo", strings["strings"][0]["content"])

    def test_list_all_resource_file_names(self):
        out = self.call("list-all-resource-files-names", {"offset": 0, "count": 0})
        self.assertIn("AndroidManifest.xml", out["files"])
        self.assertIn("res/values/strings.xml", out["files"])
        self.assertEqual(out["pagination"]["total"], len(out["files"]))

    def test_resource_file_shape_and_traversal_refusal(self):
        out = self.call("get-resource-file", {"file_name": "res/values/strings.xml"})
        self.assertEqual(out["type"], "resource/text")
        self.assertIn("Demo", out["file"]["content"])
        evil = self.call("get-resource-file", {"file_name": "../../../etc/passwd"})
        self.assertIn("refused", evil["error"])
        # Sibling directory whose path shares the resources/ prefix must be refused.
        sibling = self.tmp / "proj" / "resources_evil"
        sibling.mkdir()
        (sibling / "secret.txt").write_text("nope")
        evil2 = self.call("get-resource-file", {"file_name": "../resources_evil/secret.txt"})
        self.assertIn("refused", evil2["error"])
        absolute = self.call("get-resource-file", {"file_name": str(sibling / "secret.txt")})
        self.assertIn("refused", absolute["error"])

    def test_main_activity_resolved_from_manifest(self):
        out = self.call("main-activity", {})
        self.assertEqual(out["name"], "com.example.app.MainActivity")
        self.assertEqual(out["type"], "code/java")
        self.assertIn("public class MainActivity", out["content"])

    def test_main_activity_supports_activity_alias(self):
        (self.resources / "AndroidManifest.xml").write_text(
            '<manifest xmlns:android="http://schemas.android.com/apk/res/android" '
            'package="com.example.app"><application>'
            '<activity android:name=".MainActivity"/>'
            '<activity-alias android:name=".Launcher" android:targetActivity=".MainActivity">'
            '<intent-filter>'
            '<action android:name="android.intent.action.MAIN"/>'
            '<category android:name="android.intent.category.LAUNCHER"/>'
            '</intent-filter></activity-alias></application></manifest>')
        out = self.call("main-activity", {})
        self.assertEqual(out["name"], "com.example.app.MainActivity")
        self.assertIn("public class MainActivity", out["content"])

    def test_xrefs_are_text_based(self):
        out = self.call(
            "xrefs-to-method",
            {"class_name": "com.example.app.MainActivity", "method_name": "start"},
        )
        self.assertIn("approximate", out["note"])
        self.assertIsInstance(out["references"], list)
        self.assertIn("pagination", out)

    def test_package_tree_shape_and_library_heuristic(self):
        (self.sources / "com/google/lib").mkdir(parents=True)
        (self.sources / "com/google/lib/Tool.java").write_text(
            "package com.google.lib;\npublic class Tool {}\n")
        (self.sources / "Root.java").write_text("public class Root {}\n")
        out = self.call("package-tree", {})
        self.assertEqual(out["total_classes"], 4)
        by_name = {p["name"]: p for p in out["packages"]}
        self.assertEqual(by_name["com.example.app"]["class_count"], 2)
        self.assertFalse(by_name["com.example.app"]["is_likely_library"])
        self.assertTrue(by_name["com.google.lib"]["is_likely_library"])
        self.assertIn("(default)", by_name)

    def test_main_app_classes_filtered_by_manifest_package(self):
        out = self.call("main-application-classes-names", {})
        self.assertEqual(out["package"], "com.example.app")
        self.assertEqual(
            out["classes"],
            [{"name": "com.example.app.MainActivity"}, {"name": "com.example.app.Util"}],
        )

    def test_main_app_classes_code_entries_have_content(self):
        out = self.call("main-application-classes-code", {"offset": 0, "count": 1})
        self.assertEqual(len(out["classes"]), 1)
        entry = out["classes"][0]
        self.assertEqual(entry["name"], "com.example.app.MainActivity")
        self.assertEqual(entry["type"], "code/java")
        self.assertIn("public class MainActivity", entry["content"])
        self.assertEqual(out["pagination"]["total"], 2)

    def test_search_classes_field_and_package_boundary(self):
        (self.sources / "com/example/appx").mkdir(parents=True)
        (self.sources / "com/example/appx/Other.java").write_text(
            "package com.example.appx;\npublic class Other { int counter; }\n")
        out = self.call(
            "search-classes-by-keyword",
            {"search_term": "counter", "package": "com.example.app", "search_in": "field"},
        )
        self.assertEqual([c["class_name"] for c in out["classes"]],
                         ["com.example.app.MainActivity"])
        self.assertEqual(out["pagination"]["total"], 1)

    def test_search_classes_code_scope(self):
        out = self.call(
            "search-classes-by-keyword",
            {"search_term": "start();", "search_in": "code"},
        )
        self.assertEqual([c["class_name"] for c in out["classes"]],
                         ["com.example.app.MainActivity"])

    def test_search_method_returns_matches_and_response(self):
        out = self.call("search-method", {"method_name": "start"})
        self.assertEqual([m["class_name"] for m in out["matches"]],
                         ["com.example.app.MainActivity"])
        self.assertIn("com.example.app.MainActivity", out["response"])


# ── GUI-required endpoints degrade honestly ───────────────────────────────

class GuiRequiredTests(HeadlessTestBase):
    def test_gui_required_endpoints(self):
        for endpoint in ("current-class", "selected-text", "smali-of-class",
                         "rename-method", "debug/threads", "debug-get-threads",
                         "add-comment"):
            with self.subTest(endpoint=endpoint):
                out = self.call(endpoint, {})
                self.assertTrue(out["gui_required"])
                self.assertIn("JADX-GUI", out["error"])

    def test_gui_required_post(self):
        out = self.call("rename-class", {}, post=True)
        self.assertTrue(out["gui_required"])

    def test_cache_clear_post_is_handled(self):
        cache = self.tmp / "cache" / "demo"
        cache.mkdir(parents=True)
        with patch.object(headless, "_cache_dir", lambda: cache):
            out = self.call("cache-clear", {}, post=True)
        self.assertEqual(out["status"], "cleared")
        self.assertFalse(cache.exists())

    def test_unknown_post_is_gui_required(self):
        out = self.call("some-mutation", {}, post=True)
        self.assertTrue(out["gui_required"])


# ── unconfigured / failed decompile / runtime lifecycle ───────────────────

class LifecycleTests(HeadlessTestBase):
    def test_unconfigured_reports_how_to_enable(self):
        os.environ.pop(headless.APK_ENV, None)
        with patch.object(headless, "_decompile_locked", REAL_DECOMPILE_LOCKED):
            out = self.call("class-source", {"class_name": "x"})
        self.assertIn("error", out)
        self.assertIn("headless_set_apk", out["error"])

    def test_set_apk_starts_and_serves_any_apk(self):
        apk = self.tmp / "anyapp.apk"
        apk.write_bytes(b"PK\x03\x04")
        tree_dir = self.tmp / "tree"
        (tree_dir / "sources/com/other").mkdir(parents=True)
        (tree_dir / "sources/com/other/B.java").write_text("package com.other;\npublic class B {}\n")
        (tree_dir / "resources").mkdir()
        os.environ.pop(headless.APK_ENV, None)
        with patch.object(headless, "_cache_dir", lambda: tree_dir):
            result = headless.set_apk(str(apk))
            self.assertEqual(result["status"], "started")
            for _ in range(200):
                if headless._status["state"] == "ready":
                    break
                time.sleep(0.01)
            self.assertEqual(headless._status["state"], "ready")
            out = headless._handle_sync("all-classes", {"offset": 0, "count": 0}, False)
            self.assertEqual(out["classes"], ["com.other.B"])
            self.assertEqual(headless.active_apk(), str(apk.resolve()))

    def test_set_apk_missing_file_is_honest(self):
        out = headless.set_apk(str(self.tmp / "ghost.apk"))
        self.assertIn("error", out)
        self.assertEqual(headless._status["state"], "idle")

    def test_background_unexpected_exception_marks_failed(self):
        apk = self.tmp / "boom.apk"
        apk.write_bytes(b"PK\x03\x04")
        os.environ.pop(headless.APK_ENV, None)
        with patch.object(headless, "_decompile_for", side_effect=RuntimeError("boom")):
            result = headless.set_apk(str(apk))
            self.assertEqual(result["status"], "started")
            for _ in range(200):
                if headless._status["state"] != "decompiling":
                    break
                time.sleep(0.01)
        self.assertEqual(headless._status["state"], "failed")
        self.assertIn("boom", headless._status["detail"])

    def test_runtime_override_beats_env(self):
        headless._runtime["apk"] = str(self.tmp / "runtime.apk")
        self.assertEqual(headless.active_apk(), str(self.tmp / "runtime.apk"))
        self.assertTrue(headless.configured())

    def test_decompiling_gate_reports_progress(self):
        apk = str(self.tmp / "a.apk")
        headless._runtime["apk"] = apk
        headless._status.update({"state": "decompiling", "apk": apk, "detail": ""})
        out = self.call("all-classes", {})
        self.assertIn("in progress", out["error"])
        self.assertIn("jadx_mode", out["error"])

    def test_failed_status_names_retry_path(self):
        apk = str(self.tmp / "a.apk")
        headless._runtime["apk"] = apk
        headless._status.update({"state": "failed", "apk": apk, "detail": "boom"})
        out = self.call("all-classes", {})
        self.assertTrue(out["error"].startswith("boom"))
        self.assertIn("headless_set_apk again", out["error"])

    def test_jadx_mode_report_shows_lifecycle(self):
        apk = str(self.tmp / "a.apk")
        headless._runtime["apk"] = apk
        headless._status.update({"state": "ready", "apk": apk, "detail": {}})
        report = headless.mode_report()
        self.assertEqual(report["state"], "ready")
        self.assertEqual(report["runtime_override"], apk)
        self.assertTrue(report["configured"])

    def test_mode_report_records_gui_and_headless(self):
        headless.record_mode("gui", "served 'x' from the JADX-GUI plugin")
        self.assertEqual(headless.mode_report()["mode"], "gui")
        config._record_gui_request("manifest")
        self.assertEqual(headless.mode_report()["mode"], "gui")
        with patch.object(headless, "_decompile_locked", lambda: {"apk": "demo.apk"}):
            asyncio.run(headless.handle_get("all-classes", {}))
        self.assertEqual(headless.mode_report()["mode"], "headless")


# ── the config.py seam: ConnectError routes to headless ───────────────────

class ConfigSeamTests(HeadlessTestBase, unittest.IsolatedAsyncioTestCase):
    async def test_get_from_jadx_falls_back_on_connect_error(self):
        old = config.JADX_HTTP_BASE
        config.JADX_HTTP_BASE = "http://127.0.0.1:1"
        try:
            result = await config.get_from_jadx("all-classes", {"offset": 0, "count": 0})
        finally:
            config.JADX_HTTP_BASE = old
        self.assertEqual(result.get("total"), 2)
        self.assertTrue(result.get("headless"))
        self.assertEqual(headless.mode_report()["mode"], "headless")

    async def test_connect_error_without_apk_config_reports_setup_hint(self):
        os.environ.pop(headless.APK_ENV, None)
        with patch.object(headless, "_decompile_locked", REAL_DECOMPILE_LOCKED):
            old = config.JADX_HTTP_BASE
            config.JADX_HTTP_BASE = "http://127.0.0.1:1"
            try:
                result = await config.get_from_jadx("class-source", {"class_name": "x"})
            finally:
                config.JADX_HTTP_BASE = old
        self.assertIn("error", result)
        self.assertIn("headless_set_apk", result["error"])


if __name__ == "__main__":
    unittest.main()
