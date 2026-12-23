# Contributing

Bug reports, fixes and documentation improvements are welcome. For a larger change, open an issue first so we can agree on the approach.

This repo holds the MCP server. The JADX-GUI plugin is a separate project, [jadx-ai-mcp](https://github.com/zinja-coder/jadx-ai-mcp), so problems inside the GUI belong there.

## Making a change

1. Fork the repo and create a branch.
2. Set it up with `uv sync`. You need Python 3.10 or newer, and a JDK and [jadx](https://github.com/skylot/jadx/releases) to try headless mode.
3. Make the change, with a test for it.
4. Run the checks:

   ```bash
   uv run python -m unittest discover -s tests -t .
   uvx ruff check .
   uv run python tests/smoke.py app.apk    # any app you may analyse
   ```

5. Update the README if behaviour or tools changed.
6. Open a pull request against `main`.

Keep pull requests small and about one thing. [`.opencode/skills/jadx-mcp-dev/SKILL.md`](.opencode/skills/jadx-mcp-dev/SKILL.md) explains how the code fits together and what adding a tool involves.
