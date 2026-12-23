"""Renames through the plugin: its stale source cache, and results that hide a failure."""

import unittest
from unittest.mock import patch

import httpx

from src.server import config
from src.server.tools import comment_tools, refactor_tools


class PluginTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.calls = []
        self.answers = {}
        real = httpx.AsyncClient

        def handle(request):
            path = request.url.path.lstrip("/")
            self.calls.append(path)
            answer = self.answers.get(path, {})
            if callable(answer):
                answer = answer(request)
            return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

        def client(**_):
            return real(transport=httpx.MockTransport(handle))

        for patcher in (
            patch.object(config.httpx, "AsyncClient", client),
            patch.object(config, "_renamed_at", None),
            patch.object(config, "_record_gui_request"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)


class StaleSourceTest(PluginTest):
    async def test_reads_alone_leave_the_cache(self):
        await config.get_from_jadx("class-source")
        self.assertEqual(self.calls, ["class-source"])

    async def test_cache_is_dropped_before_each_read_after_a_rename(self):
        await refactor_tools.rename_field("a.B", "a", "b")
        await config.get_from_jadx("class-source")
        await config.get_from_jadx("class-source")
        self.assertEqual(
            self.calls, ["rename-field", "cache-clear", "class-source", "cache-clear", "class-source"]
        )

    async def test_dropped_once_more_when_settled(self):
        await refactor_tools.rename_field("a.B", "a", "b")
        with patch.object(config, "RENAME_SETTLE_SECONDS", -1):
            await config.get_from_jadx("class-source")
            await config.get_from_jadx("class-source")
        self.assertEqual(self.calls, ["rename-field", "cache-clear", "class-source", "class-source"])

    async def test_failed_clear_does_not_break_the_read_and_is_retried(self):
        self.answers["cache-clear"] = httpx.Response(500)
        self.answers["class-source"] = {"response": "x"}
        await refactor_tools.rename_field("a.B", "a", "b")
        with patch.object(config, "RENAME_SETTLE_SECONDS", -1):
            self.assertEqual(await config.get_from_jadx("class-source"), {"response": "x"})
            await config.get_from_jadx("class-source")
        self.assertEqual(self.calls.count("cache-clear"), 2)


class HiddenFailureTest(PluginTest):
    async def test_package_without_classes_is_an_error(self):
        self.answers["rename-package"] = {"total": 0, "renamed": 0, "errors": []}
        self.assertIn("no.such", (await refactor_tools.rename_package("no.such", "x"))["error"])

    async def test_partly_renamed_package_is_an_error(self):
        self.answers["rename-package"] = {"total": 2, "renamed": 1, "errors": ["Failed to rename a.B"]}
        result = await refactor_tools.rename_package("a", "x")
        self.assertIn("1 of 2", result["error"])
        self.assertEqual(result["errors"], ["Failed to rename a.B"])

    async def test_renamed_package_is_not(self):
        self.answers["rename-package"] = {"total": 2, "renamed": 2, "errors": []}
        self.assertNotIn("error", await refactor_tools.rename_package("a", "x"))

    async def test_missing_variable_explains_renamed_methods(self):
        self.answers["rename-variable"] = httpx.Response(404, text="Variable v not found in method m")
        self.assertIn("original name", (await refactor_tools.rename_variable("a.B", "m", "v", "w"))["hint"])

    async def test_comments_of_a_renamed_class_are_pointed_to(self):
        stored = {"total": 1, "comments": [{"class_name": "a.Old"}]}
        self.answers["list-comments"] = (
            lambda request: {"total": 0, "comments": []} if "class_name" in request.url.params else stored
        )
        result = await comment_tools.list_comments("a.New")
        self.assertEqual(result["commented_classes"], ["a.Old"])


if __name__ == "__main__":
    unittest.main()
