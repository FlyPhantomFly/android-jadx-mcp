"""Run every tool of the real server against a real app, and check the answers.

    uv run python tests/smoke.py app.apk             headless, needs jadx
    uv run python tests/smoke.py app.apk --gui       JADX-GUI with the same app open
    uv run python tests/smoke.py app.apk --gui --edit   also rename and comment

--edit changes the project that is open in JADX-GUI and then undoes it. Use a throwaway one.
"""

import argparse
import asyncio
import os
import re
import sys
import tempfile
import time
from pathlib import Path

from fastmcp import Client
from fastmcp.client.transports import StdioTransport

SERVER = Path(__file__).resolve().parent.parent / "jadx_mcp_server.py"
GUI_ONLY = {
    "fetch_current_class": {}, "get_selected_text": {}, "get_smali_of_class": {"class_name": "x"},
    "rename_class": {"class_name": "x", "new_name": "y"},
    "rename_method": {"method_name": "x", "new_name": "y", "class_name": "x"},
    "rename_field": {"class_name": "x", "field_name": "x", "new_name": "y"},
    "rename_package": {"old_package_name": "x", "new_package_name": "y"},
    "rename_variable": {"class_name": "x", "method_name": "x", "variable_name": "x", "new_name": "y"},
    "add_comment": {"class_name": "x", "comment": "y"}, "list_comments": {},
    "debug_get_stack_frames": {}, "debug_get_threads": {}, "debug_get_variables": {},
}


class Smoke:
    def __init__(self, client):
        self.client = client
        self.called = set()
        self.failures = []

    async def call(self, tool, fails=False, **arguments):
        self.called.add(tool)
        result = await self.client.call_tool(tool, arguments, raise_on_error=False)
        data = result.structured_content or {}
        self.check(result.is_error == fails, f"{tool}{arguments}", str(data)[:300])
        return data

    def check(self, passed, what, detail=""):
        print(("ok    " if passed else "FAIL  ") + what[:110])
        if not passed:
            self.failures.append(what)
            print(f"      {detail}")


async def load(smoke, apk):
    await smoke.call("headless_set_apk", apk_path=apk)
    while (mode := await smoke.client.call_tool("jadx_mode", {})).structured_content["state"] == "decompiling":
        await asyncio.sleep(1)
    smoke.called.add("jadx_mode")
    mode = mode.structured_content
    smoke.check(mode["state"] == "ready" and mode["call_graph"] == "ready", "decompile and call graph", str(mode))


async def read(smoke):
    call, check = smoke.call, smoke.check
    tree = await call("get_package_tree")
    classes = await call("get_all_classes", count=5)
    check(classes["pagination"]["total"] == tree["total_classes"], "class totals agree")
    manifest = (await call("get_android_manifest"))["content"]
    for kind in ("activity", "service", "receiver", "provider"):
        found = await call("get_manifest_component", component_type=kind)
        check(found["count"] == len(re.findall(rf"<{kind}(?:-alias)?[\s>]", manifest)), f"all of <{kind}>")
        await call("get_manifest_component", component_type=kind, only_exported=True)
    await call("get_manifest_component", fails=True, component_type="nope")
    files = await call("get_all_resource_file_names")
    check("AndroidManifest.xml" in files["items"], "manifest is among the resources")
    await call("get_strings")
    layout = next((f for f in files["items"] if f.endswith(".xml") and "/" in f), "AndroidManifest.xml")
    await call("get_resource_file", resource_name=layout)
    await call("get_main_application_classes_names")
    code = await call("get_main_application_classes_code")
    check(len(code["items"]) <= 10, "app code comes in pages")
    await call("get_cache_stats")

    launcher = "android.intent.category.LAUNCHER" in manifest
    main = (await call("get_main_activity_class", fails=not launcher)).get("name")
    if not main:        # a plugin app: any activity of its own will do
        app = re.search(r'package="([^"]+)"', manifest).group(1)
        main = next(name for name in re.findall(r'<activity\s[^>]*?android:name="([^"]+)"', manifest)
                    if name.startswith(app))
    source = (await call("get_class_source", class_name=main, slim=False))["response"]
    numbered = (await call("get_class_source", class_name=main, slim=False, with_line_numbers=True))["response"]
    check(numbered.count("\n") == source.count("\n"), "line numbers keep the line count")
    check("onCreate" in str(await call("get_methods_of_class", class_name=main)), "main activity has onCreate")
    check("onCreate" in (await call("get_method_by_name", class_name=main, method_name="onCreate"))["code"],
          "onCreate has code")
    await call("get_class_source", fails=True, class_name="no.such.Class")
    check(main in str(await call("search_method_by_name", method_name="onCreate")), "method search finds it")
    simple = main.rpartition(".")[2]
    for scope in ("class", "method", "field", "code", "comment"):
        await call("search_classes_by_keyword", search_term=simple, search_in=scope)
    await call("get_xrefs_to_class", class_name=main)
    await call("get_xrefs_to_method", class_name=main, method_name="onCreate")
    fields = await call("get_fields_of_class", class_name=main)
    names = [field["name"] for field in fields.get("fields", [])]
    # Whether the class has a field depends on the app; an unknown one must be an error.
    await call("get_xrefs_to_field", fails=not names, class_name=main, field_name=names[0] if names else "noSuch")
    return main


async def headless_only(smoke, main):
    call, check = smoke.call, smoke.check
    simple = main.rpartition(".")[2]
    hits = await call("grep_code", pattern=rf"class {simple}\b", regex=True)
    check(any(hit["class"] == main for hit in hits["items"]), "grep finds the class")
    await call("grep_code", fails=True, pattern="(", regex=True)
    await call("search_string_literals", pattern="https?://", regex=True)
    above = await call("get_class_hierarchy", class_name=main)
    below = await call("get_class_hierarchy", class_name="android.app.Activity", count=0)
    check("android.app.Activity" in above["all_supertypes"] and main in below["items"], "hierarchy, both ways")
    calls = await call("get_callees", class_name=main, method_name="onCreate", count=0)
    check(calls["pagination"]["total"] > 0, "onCreate calls something")
    target = next((c for c in calls["items"] if c["in_app"] and c["method"] != "<init>"), None)
    if target:
        users = await call("get_xrefs_to_method", class_name=target["class"], count=0,
                           method_name=target["method"] + target["signature"])
        check(any(u["class"] == main for u in users["items"]), "callee and caller agree")


async def edit(smoke, main):
    call, check = smoke.call, smoke.check

    async def renamed_to(name, text):
        """JADX-GUI applies a rename in the background, so give it a few seconds."""
        for _ in range(20):
            result = await smoke.client.call_tool("get_class_source", {"class_name": name}, raise_on_error=False)
            if text in str(result.structured_content):
                return True
            await asyncio.sleep(0.5)
        return False

    package, _, simple = main.rpartition(".")
    renamed = f"{package}.SmokeRenamed"
    await call("add_comment", class_name=main, comment="smoke test")
    check("smoke test" in str(await call("list_comments", class_name=main)), "comment is stored")
    await call("add_comment", class_name=main, comment="")
    check("smoke test" not in str(await call("list_comments", class_name=main)), "comment is removed")
    # The class was read above, so an old copy of its source is in the plugin's cache.
    fields = (await call("get_fields_of_class", class_name=main)).get("fields", [])
    if fields:
        field = fields[0]["name"]
        await call("rename_field", class_name=main, field_name=field, new_name="smokeField")
        check(await renamed_to(main, "smokeField"), "field is renamed")
        await call("rename_field", class_name=main, field_name="smokeField", new_name=field)
    await call("rename_package", fails=True, old_package_name="no.such.package", new_package_name="x.y")
    await call("rename_class", class_name=main, new_name="SmokeRenamed")
    check(await renamed_to(renamed, "class SmokeRenamed"), "class is renamed")
    await call("rename_class", class_name=renamed, new_name=simple)
    check(await renamed_to(main, f"class {simple}"), "class has its name back")


async def run(args):
    env = {**os.environ}
    if not args.gui:
        env["JADX_MCP_HOME"] = args.home or tempfile.mkdtemp(prefix="jadx-mcp-smoke-")
    port = args.jadx_port if args.gui else 1
    transport = StdioTransport(sys.executable, [str(SERVER), "--jadx-port", str(port)], env=env)
    async with Client(transport) as client:
        smoke = Smoke(client)
        listed = {tool.name for tool in await client.list_tools()}
        apk = str(Path(args.apk).resolve())
        if not args.gui:
            await load(smoke, apk)
        main = await read(smoke)
        mode = await smoke.call("jadx_mode")
        smoke.check(mode["mode"] == ("gui" if args.gui else "headless"), "the expected backend answered", str(mode))
        if args.gui:
            smoke.check("onCreate" in str(await smoke.call("get_smali_of_class", class_name=main)), "smali")
            if args.edit:
                await edit(smoke, main)
        else:
            await headless_only(smoke, main)
            for tool, arguments in GUI_ONLY.items():
                smoke.check("gui_required" in await smoke.call(tool, fails=True, **arguments), f"{tool} says why")
            await smoke.call("clear_cache")
            smoke.check(not smoke.called ^ listed, "every tool was called", str(smoke.called ^ listed))
        return smoke.failures


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("apk")
    parser.add_argument("--gui", action="store_true", help="test the JADX-GUI plugin instead of headless mode")
    parser.add_argument("--edit", action="store_true", help="with --gui: also rename and comment")
    parser.add_argument("--jadx-port", type=int, default=8650)
    parser.add_argument("--home", help="cache folder for the decompile (default: a new temporary one)")
    args = parser.parse_args()
    started = time.time()
    failures = asyncio.run(run(args))
    print(f"\n{len(failures)} failed, {time.time() - started:.0f} s")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
