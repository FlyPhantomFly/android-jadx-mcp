---
name: jadx-mcp-dev
description: Maintain the android-jadx-mcp repo itself (fork of jadx-mcp-server). Use when adding, changing or removing an MCP tool, fixing a bug, bumping the version, changing pagination, slimming or the headless fallback, updating the README tool list, or preparing a PR in this repo. Not for analysing an APK with the tools (that is the jadx-mcp skill).
---

# Working on android-jadx-mcp

The server is a thin async proxy: MCP client -> `jadx_mcp_server.py` (tool registration)
-> `src/server/tools/*.py` -> `src/server/config.py` (httpx) -> the `jadx-ai-mcp` Java
plugin inside JADX-GUI on port 8650. The plugin is a separate repo
(`zinja-coder/jadx-ai-mcp`), so its endpoint names and JSON keys are an external contract.

Known defects and ideas are in `reports/` when that directory exists (gitignored, local).
Read it before starting a fix.

## Two backends

When the plugin refuses the connection, `config.py` falls back to `src/server/headless.py`
which runs the jadx CLI and serves results from the decompiled files. Its responses must
keep the same JSON keys as the plugin's. It builds on:

- `src/server/javasource.py`: finds classes, methods and fields in the decompiled text.
- `src/server/callgraph.py` and `JadxIndex.java`: jadx's own callers, callees and hierarchy.
  Java runs `JadxIndex.java` from source against the user's jadx jar. If you change what it
  writes, raise the number in `INDEX_NAME` so old caches are rebuilt, and compare xrefs with
  a real JADX-GUI. Everything except the two structure tools must keep working without it.

Tools with no plugin endpoint (`grep_code`, `get_callees`, ...) go through `_headless_only`
in `search_tools.py`, not `get_from_jadx`.

## Adding or changing a tool

1. Implement it in the matching `src/server/tools/` module, through `get_from_jadx` or
   `post_to_jadx`. Never write your own httpx call: those helpers set `trust_env=False`.
2. Register a wrapper with `@mcp.tool()` in `jadx_mcp_server.py`. The **wrapper's**
   docstring and signature are what the model sees; the module docstring is not.
3. A parameter defaulting to `None` must be typed `X | None`
   (`tests/test_tool_schemas.py` enforces this).
4. List endpoints go through `PaginationUtils.get_paginated_data` with a `data_extractor`
   naming the plugin's JSON key. The plugin reads a *missing* `limit` as 100 items and
   `limit=0` as all.
5. A tool returning decompiled source takes `slim: bool = True` and passes the result
   through `slim_payload`. Slimming must never change the line count, because
   `add_comment(line=N)` depends on it.
6. Return failures as `{"error": ...}` and pass an upstream `error` through unchanged.
7. Also add the endpoint to `_GET_HANDLERS` or
   `GUI_REQUIRED_ENDPOINTS` in `src/server/headless.py`.
8. Add a test and update the README tool list. Names must match the registered names.

## Verify

```bash
uv run python -m unittest discover -s tests -t .
```

Unit tests mock the plugin. `test.sh` drives a live server, but it needs JADX-GUI with
the DVAC sample open, and it **renames classes and adds comments in that project**. Never
run it against a project someone is working in.

Check that the README matches the registered tools:

```bash
uv run python - <<'PY'
import asyncio, re, pathlib
from fastmcp import Client
import jadx_mcp_server as j
async def names():
    async with Client(j.mcp) as c:
        return {t.name for t in await c.list_tools()}
real = asyncio.run(names())
text = pathlib.Path("README.md").read_text().split("## The tool set")[1].split("\n## ")[0]
doc = set(re.findall(r"`(\w+)`", text))
print("undocumented:", sorted(real - doc), "stale:", sorted(doc - real))
PY
```

## Version bump

The version is written in `src/banner.py` and in the fallback log line in
`jadx_mcp_server.py`. `pyproject.toml` still says `0.1.0`. Change them together, and note
which plugin version the release needs.

## Commits

`origin` is `FlyPhantomFly/android-jadx-mcp`, maintained independently; `upstream` is
`zinja-coder/jadx-mcp-server`, used only to pull in useful changes. Commit or push only when
asked. No AI attribution in commits, PRs or files.
