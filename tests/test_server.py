"""The server as a client sees it: errors, annotations, startup and the HTTP host check."""

import json
import os
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastmcp import Client

import jadx_mcp_server
from src.banner import VERSION
from src.server import config
from src.server.tools import class_tools, resource_tools

ROOT = Path(__file__).resolve().parent.parent
INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}


class ToolResultTests(unittest.IsolatedAsyncioTestCase):
    async def _call(self, payload):
        with patch.object(class_tools, "get_from_jadx", AsyncMock(return_value=payload)):
            async with Client(jadx_mcp_server.mcp) as client:
                return await client.call_tool("get_package_tree", {}, raise_on_error=False)

    async def test_an_error_is_flagged_and_keeps_its_details(self):
        result = await self._call({"error": "nope", "overloads": ["a()"]})
        self.assertTrue(result.is_error)
        self.assertEqual(json.loads(result.content[0].text), {"error": "nope", "overloads": ["a()"]})

    async def test_a_normal_result_is_not_flagged(self):
        self.assertFalse((await self._call({"packages": [], "error": None})).is_error)

    async def test_only_tools_that_change_something_are_not_read_only(self):
        async with Client(jadx_mcp_server.mcp) as client:
            tools = [t.model_dump(by_alias=True) for t in await client.list_tools()]
        writes = {t["name"] for t in tools if not t["annotations"]["readOnlyHint"]}
        self.assertEqual(writes, {
            "add_comment", "clear_cache", "headless_set_apk", "rename_class", "rename_field",
            "rename_method", "rename_package", "rename_variable"})

    async def test_mode_names_the_backend_before_the_first_call(self):
        for reachable, mode in ((True, "gui"), (False, "headless")):
            with (patch.object(config, "plugin_reachable", return_value=reachable),
                  patch.dict("src.server.headless.last_mode", {"mode": "unknown"})):
                async with Client(jadx_mcp_server.mcp) as client:
                    report = (await client.call_tool("jadx_mode", {})).structured_content
            self.assertEqual((report["mode"], report["gui_plugin_reachable"]), (mode, reachable))


class ConfigTests(unittest.TestCase):
    def test_ipv6_host_is_bracketed(self):
        self.addCleanup(config.set_jadx_host, config.JADX_HOST)
        for host in ("::1", "[::1]"):
            config.set_jadx_host(host)
            self.assertEqual(httpx.URL(config.JADX_HTTP_BASE).host, "::1")

    def test_a_plugin_that_never_answers_does_not_block(self):
        self.addCleanup(config.set_jadx_port, config.JADX_PORT)
        with socket.create_server(("127.0.0.1", 0)) as silent:
            config.set_jadx_port(silent.getsockname()[1])
            with patch.object(config, "JADX_HEALTH_TIMEOUT", 0.2):
                started = time.monotonic()
                self.assertIn("error", config.health_ping())
                self.assertFalse(config.plugin_reachable())
        self.assertLess(time.monotonic() - started, 5)


ANDROID = 'xmlns:android="http://schemas.android.com/apk/res/android"'


class ManifestTests(unittest.IsolatedAsyncioTestCase):
    async def _components(self, kind, body, sdk='android:targetSdkVersion="34"', app=""):
        manifest = (f'<manifest {ANDROID}><uses-sdk {sdk}/><application {app}>{body}'
                    '</application></manifest>')
        with patch.object(resource_tools, "get_from_jadx", AsyncMock(return_value={"content": manifest})):
            return await resource_tools.get_manifest_component(kind, only_exported=True)

    async def test_connection_errors_are_passed_on(self):
        with patch.object(resource_tools, "get_from_jadx", AsyncMock(return_value={"error": "down"})):
            self.assertEqual(await resource_tools.get_manifest_component("activity"), {"error": "down"})

    async def test_provider_default_depends_on_the_target_sdk(self):
        body = '<provider android:name=".P"><intent-filter/></provider>'
        self.assertEqual((await self._components("provider", body))["count"], 0)
        for sdk in ('android:targetSdkVersion="16"', 'android:minSdkVersion="9"', ""):
            self.assertEqual((await self._components("provider", body, sdk))["count"], 1, sdk)

    async def test_exported_from_a_resource_is_kept_with_a_note(self):
        result = await self._components("service", '<service android:exported="@bool/open"/>')
        self.assertEqual(result["count"], 1)
        self.assertIn("resource", result["note"])

    async def test_application_permission_is_reported(self):
        result = await self._components("service", "", app='android:permission="a.b.GUARD"')
        self.assertEqual(result["application_permission"], "a.b.GUARD")


class ProcessTests(unittest.TestCase):
    def test_http_mode_refuses_foreign_hosts_and_origins(self):
        with socket.create_server(("127.0.0.1", 0)) as free:
            port = free.getsockname()[1]
        server = subprocess.Popen(
            [sys.executable, "jadx_mcp_server.py", "--http", "--port", str(port), "--jadx-port", "1"],
            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={k: v for k, v in os.environ.items() if not k.startswith("FASTMCP_")})
        self.addCleanup(server.wait)
        self.addCleanup(server.terminate)

        def post(**headers):
            return httpx.post(f"http://127.0.0.1:{port}/mcp", json=INITIALIZE, trust_env=False, headers={
                "Accept": "application/json, text/event-stream", **headers}).status_code

        for _ in range(120):
            try:
                self.assertEqual(post(), 200)
                break
            except httpx.TransportError:
                time.sleep(0.25)
        else:
            self.fail("the server did not start")
        self.assertEqual(post(Origin="http://localhost:6274"), 200)
        self.assertGreaterEqual(post(Host="evil.example"), 400)
        self.assertGreaterEqual(post(Origin="http://evil.example"), 400)

    def test_version_is_printed_at_startup(self):
        self.assertIn(f"v{VERSION}", jadx_mcp_server.jadx_mcp_server_banner())


if __name__ == "__main__":
    unittest.main()
