"""Usage data from jadx: reading the index, answering from it, and living without it."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastmcp import Client

import jadx_mcp_server
from src.server import callgraph, headless, javasource

SOURCES = {
    "com/app/Base": """package com.app;

public abstract class Base extends android.app.ListActivity {
    public int count;

    public void load(int i) {
        this.count = i;
        this.count = 0;
    }

    public void load(java.lang.String str) {
    }
}
""",
    "com/app/Main": '''package com.app;

@kotlin.Metadata(d2 = {"https://metadata"})
public final class Main extends com.app.Base implements com.app.Base.Tap {
    static java.lang.String URL = "https://example.com/\\u0061\\"q\\"";

    public Main() {
        // https://comment
        load(1);
    }

    public void onTap() {
        load(2);
        load(3);
    }
}
''',
}

# ids:  classes 0 Base, 1 Base.Tap, 2 Main, 3 hidden (no source)
INDEX = """\
C	0	com.app.Base	android.app.ListActivity		2	
C	1	com.app.Base.Tap	java.lang.Object		2	
C	2	com.app.Main	com.app.Base	com.app.Base.Tap		5
C	3	defpackage.h0	java.lang.Object	java.lang.Runnable		3
F	0	0	count	0	0
M	0	0	load	(int)void	0	2 3 5	
M	1	0	load	(java.lang.String)void	0		
M	2	2	<init>	()void	0		
M	3	2	onTap	()void	0		4
M	4	1	onTap	()void	0	5	3
M	5	3	run	()void	0		
M	6	2	<clinit>	()void	1		
K	3	0 android.util.Log.d(java.lang.String,java.lang.String)int
K	5	0 !
S	android.app.ListActivity	android.app.Activity android.content.Context java.lang.Object
S	java.lang.Object	
S	java.lang.Runnable	java.lang.Object
"""


class GraphBase(unittest.IsolatedAsyncioTestCase):
    index = INDEX

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name, text in SOURCES.items():
            path = self.root / "sources" / f"{name}.java"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        if self.index:
            (self.root / callgraph.INDEX_NAME).write_text(self.index)
        for target, value in (("_cache_dir", lambda: self.root), ("_decompile_locked", lambda: {}),
                              ("_runtime", {"apk": "demo.apk"})):
            p = patch.object(headless, target, value)
            p.start()
            self.addCleanup(p.stop)

    def ask(self, endpoint, **params):
        return headless._handle_sync(endpoint, params, post=False)

    def callers(self, kind, **params):
        result = self.ask(f"xrefs-to-{kind}", **params)
        self.assertNotIn("error", result)
        return [(r["class"], r["method"]) for r in result["references"]]


class XrefTests(GraphBase):
    def test_callers_come_from_the_index(self):
        self.assertEqual(self.callers("method", class_name="com.app.Base", method_name="load"),
                         [("com.app.Main", "<init>"), ("com.app.Main", "onTap"), ("defpackage.h0", "run")])
        self.assertEqual(self.callers("field", class_name="com.app.Base", field_name="count"),
                         [("com.app.Base", "load")])
        self.assertEqual(self.callers("class", class_name="com.app.Base"), [("com.app.Main", "")])

    def test_calls_through_an_interface_count(self):
        self.assertEqual(self.callers("method", class_name="com.app.Main", method_name="onTap"),
                         [("defpackage.h0", "run")])

    def test_lines_are_added_where_the_source_has_them(self):
        refs = self.ask("xrefs-to-method", class_name="com.app.Base", method_name="load")["references"]
        self.assertEqual([r.get("line") for r in refs], [9, 13, None])
        self.assertEqual(refs[1]["lines"], [13, 14])
        self.assertEqual(refs[1]["snippet"], "load(2);")

    def test_bad_names_are_errors(self):
        for kind, params in (("class", {"class_name": "no.Such"}),
                             ("method", {"class_name": "com.app.Base", "method_name": "nope"}),
                             ("field", {"class_name": "com.app.Base", "field_name": "nope"})):
            self.assertIn("error", self.ask(f"xrefs-to-{kind}", **params))


class ClassTests(GraphBase):
    def test_classes_without_source_are_listed(self):
        self.assertEqual(self.ask("all-classes")["classes"],
                         ["com.app.Base", "com.app.Base.Tap", "com.app.Main", "defpackage.h0"])
        tree = self.ask("package-tree")
        self.assertEqual({p["name"]: p["class_count"] for p in tree["packages"]},
                         {"com.app": 3, "defpackage": 1})
        hit = self.ask("search-classes-by-keyword", search_term="h0", search_in="class")
        self.assertEqual([c["class_name"] for c in hit["classes"]], ["defpackage.h0"])

    def test_class_without_source_explains_itself(self):
        self.assertIn("writes no source", self.ask("class-source", class_name="h0")["error"])
        methods = self.ask("methods-of-class", class_name="h0")
        self.assertEqual([m["name"] for m in methods["methods"]], ["run"])

    def test_static_initialiser_is_listed(self):
        names = [m["name"] for m in self.ask("methods-of-class", class_name="com.app.Main")["methods"]]
        self.assertEqual(names, ["Main", "onTap", "<clinit>"])


class NewToolTests(GraphBase):
    async def call(self, tool, **params):
        async with Client(jadx_mcp_server.mcp) as client:
            result = (await client.call_tool(tool, params, raise_on_error=False)).structured_content
        return result

    async def test_callees(self):
        result = await self.call("get_callees", class_name="com.app.Main", method_name="onTap")
        self.assertEqual([(c["class"], c["method"], c["signature"], c["in_app"]) for c in result["items"]], [
            ("com.app.Base", "load", "(int)void", True),
            ("android.util.Log", "d", "(java.lang.String,java.lang.String)int", False)])
        partial = await self.call("get_callees", class_name="h0", method_name="run")
        self.assertIn("could not be read", partial["note"])

    async def test_callees_of_an_overload(self):
        both = await self.call("get_callees", class_name="com.app.Base", method_name="load")
        self.assertIn("2 overloads", both["note"])
        one = await self.call("get_callees", class_name="com.app.Base", method_name="load",
                              method_signature="(Ljava/lang/String;)V")
        self.assertNotIn("overloads", one["note"])
        none = await self.call("get_callees", class_name="com.app.Base", method_name="load",
                               method_signature="(J)V")
        self.assertEqual(len(none["overloads"]), 2)

    async def test_hierarchy(self):
        main = await self.call("get_class_hierarchy", class_name="com.app.Main")
        self.assertEqual(main["superclasses"], ["com.app.Base", "android.app.ListActivity"])
        self.assertEqual(main["interfaces"], ["com.app.Base.Tap"])
        self.assertIn("android.content.Context", main["all_supertypes"])
        # Through a framework class in between.
        activity = await self.call("get_class_hierarchy", class_name="android.app.Activity")
        self.assertEqual(activity["items"], ["com.app.Base", "com.app.Main"])
        direct = await self.call("get_class_hierarchy", class_name="android.app.ListActivity", transitive=False)
        self.assertEqual(direct["items"], ["com.app.Base"])
        self.assertIn("error", await self.call("get_class_hierarchy", class_name="no.Such"))

    async def test_grep(self):
        result = await self.call("grep_code", pattern=r"load\(\d\)", regex=True, context=0)
        self.assertEqual([(m["method"], m["line"], m["match"]) for m in result["items"]],
                         [("<init>", 9, "load(1)"), ("onTap", 13, "load(2)"), ("onTap", 14, "load(3)")])
        self.assertEqual(result["items"][0]["snippet"], "        load(1);")
        page = await self.call("grep_code", pattern="load(", count=1, offset=1, package="com.app")
        self.assertEqual(len(page["items"]), 1)
        self.assertTrue(page["pagination"]["has_more"])

    async def test_grep_rejects_bad_patterns(self):
        for pattern in ("(", "x*", ""):
            with self.subTest(pattern=pattern):
                self.assertIn("error", await self.call("grep_code", pattern=pattern, regex=True))

    async def test_grep_limit_is_reported(self):
        with patch.object(headless, "MAX_SEARCH_HITS", 2):
            result = await self.call("grep_code", pattern="load")
        self.assertTrue(result["truncated"])

    async def test_string_literals_skip_comments_and_metadata(self):
        result = await self.call("search_string_literals", pattern="https://")
        self.assertEqual([m["string"] for m in result["items"]], ['https://example.com/a"q"'])

    async def test_an_apk_is_needed(self):
        with patch.object(headless, "configured", lambda: False):
            result = await self.call("grep_code", pattern="load")
        self.assertIn("headless_set_apk", result["error"])


class WithoutIndexTests(GraphBase):
    index = ""

    def test_xrefs_fall_back_to_text(self):
        result = self.ask("xrefs-to-method", class_name="com.app.Base", method_name="load")
        self.assertIn("approximate", result["note"])
        self.assertTrue(result["references"])

    def test_graph_tools_say_what_is_missing(self):
        with patch.object(callgraph, "_failed", {str(self.root): "unavailable: java was not found"}):
            for endpoint in ("callees", "class-hierarchy"):
                result = self.ask(endpoint, class_name="com.app.Base", method_name="load")
                self.assertIn("java was not found", result["error"])


class BuildTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lib = self.root / "app/lib"
        self.bin = self.root / "app/bin"
        self.lib.mkdir(parents=True)
        self.bin.mkdir()
        (self.lib / "jadx-1.0-all.jar").touch()
        self.launcher = self.bin / "jadx"
        self.launcher.write_text("#!/bin/sh\n")
        self.launcher.chmod(0o755)
        p = patch.object(callgraph, "_failed", {})
        p.start()
        self.addCleanup(p.stop)

    @unittest.skipIf(os.name == "nt", "shell launchers")
    def test_jar_is_found_from_the_launcher(self):
        self.assertEqual(callgraph._jar_dir(str(self.launcher)), self.lib.resolve())
        wrapper = self.root / "jadx"
        wrapper.write_text(f"#!/bin/sh\ncd {self.root.resolve()}/app/bin\nexec ./jadx \"$@\"\n")
        wrapper.chmod(0o755)
        self.assertEqual(callgraph._jar_dir(str(wrapper)), self.lib.resolve())

    def test_failure_is_remembered_and_leaves_no_file(self):
        failed = subprocess.CompletedProcess([], 1, "", "no compiler module")
        with (patch.object(callgraph, "_jar_dir", lambda _: self.lib),
              patch.object(callgraph, "_java", lambda: "java"),
              patch.object(callgraph.subprocess, "run", return_value=failed) as run):
            for _ in range(2):
                self.assertIn("needs a JDK", callgraph.ensure(self.root, "a.apk", "jadx"))
            self.assertEqual(run.call_count, 1)
        self.assertIsNone(callgraph.load(self.root))

    def test_success_writes_the_index(self):
        def fake(cmd, **_):
            Path(cmd[-1]).write_text(INDEX)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        with (patch.object(callgraph, "_jar_dir", lambda _: self.lib),
              patch.object(callgraph, "_java", lambda: "java"),
              patch.object(callgraph.subprocess, "run", side_effect=fake)):
            self.assertEqual(callgraph.ensure(self.root, "a.apk", "jadx"), "ready")
        self.assertEqual(len(callgraph.load(self.root).classes), 4)

    def test_helper_ships_with_the_package(self):
        self.assertTrue(callgraph._HELPER.is_file())


class SignatureTests(unittest.TestCase):
    def test_graph_signatures(self):
        for wanted, expected in {"(I[Ljava/lang/String;)V": True, "(int, String[])": True, "(I)V": False}.items():
            self.assertEqual(javasource.signature_matches(
                "(int,java.lang.String[])void", javasource.parse_signature(wanted)), expected)


if __name__ == "__main__":
    unittest.main()
