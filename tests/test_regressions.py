"""Regression tests for pagination and manifest component filtering."""

import unittest
from unittest.mock import AsyncMock, patch

from src.PaginationUtils import PaginationUtils
from src.server.tools import resource_tools


class PaginationParamTests(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_limit_is_sent_for_zero_and_positive_counts(self):
        calls = []

        async def fetch(endpoint, params):
            calls.append((endpoint, dict(params)))
            return {"classes": ["a"], "total": 1}

        await PaginationUtils.get_paginated_data(
            "all-classes", offset=0, count=0,
            data_extractor=lambda parsed: parsed["classes"], fetch_function=fetch,
        )
        await PaginationUtils.get_paginated_data(
            "all-classes", offset=5, count=10,
            data_extractor=lambda parsed: parsed["classes"], fetch_function=fetch,
        )
        self.assertEqual(calls, [
            ("all-classes", {"offset": 0, "limit": 0}),
            ("all-classes", {"offset": 5, "limit": 10}),
        ])


MANIFEST = """<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    package="com.example.app">
  <application>
    <activity android:name=".ExplicitExported" android:exported="true"/>
    <activity android:name=".ExplicitPrivate" android:exported="false">
      <intent-filter><action android:name="android.intent.action.VIEW"/></intent-filter>
    </activity>
    <activity android:name=".ImplicitExported">
      <intent-filter><action android:name="android.intent.action.MAIN"/></intent-filter>
    </activity>
    <activity android:name=".ImplicitPrivate"/>
  </application>
</manifest>"""


class ManifestComponentTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_exported_honors_explicit_true_and_false(self):
        with patch.object(
            resource_tools, "get_from_jadx",
            AsyncMock(return_value={"content": MANIFEST}),
        ):
            result = await resource_tools.get_manifest_component("activity", only_exported=True)
        names = ["ExplicitExported" in c for c in result["components"]]
        self.assertEqual(len(result["components"]), 2)
        self.assertTrue(names[0])
        self.assertTrue(any("ImplicitExported" in c for c in result["components"]))
        self.assertFalse(any("ExplicitPrivate" in c for c in result["components"]))
        self.assertFalse(any("ImplicitPrivate" in c for c in result["components"]))


if __name__ == "__main__":
    unittest.main()
