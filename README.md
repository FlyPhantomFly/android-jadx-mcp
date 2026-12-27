<img src="docs/banner.svg" alt="android-jadx-mcp: the winged phantom split by lightning, dex bytes on one side and decompiled Java on the other" width="100%">

# android-jadx-mcp

[![tests](https://img.shields.io/github/actions/workflow/status/FlyPhantomFly/android-jadx-mcp/wheel-build.yml?branch=main&style=flat-square&label=tests&color=10b981)](https://github.com/FlyPhantomFly/android-jadx-mcp/actions) [![python](https://img.shields.io/badge/python-3.10%2B-0e7490?style=flat-square&logo=python&logoColor=white)](https://www.python.org/) [![based on](https://img.shields.io/badge/based%20on-jadx--mcp--server%20v6.5.0-0e7490?style=flat-square)](https://github.com/zinja-coder/jadx-mcp-server) [![license](https://img.shields.io/badge/license-Apache%202.0-10b981?style=flat-square)](LICENSE)

android-jadx-mcp is an MCP server that lets an AI assistant read decompiled Android apps through [jadx](https://github.com/skylot/jadx). Give it an APK and ask in plain language: *where does this app start, what does this class do, and who calls it?*

There are **40 tools**. With JADX-GUI open, the assistant works in your live project and can rename things and leave comments. With it closed, 27 of the tools still work, because the server runs the jadx command line itself ([with some limits](#headless-mode)).

This is a fork of [zinja-coder/jadx-mcp-server](https://github.com/zinja-coder/jadx-mcp-server), maintained separately.

[What's different](#whats-different-from-upstream) · [Install](#install) · [Connect it](#connect-it) · [A first session](#a-first-session) · [The tool set](#the-tool-set) · [Headless mode](#headless-mode) · [Settings](#settings) · [Staying safe](#staying-safe) · [Companion servers](#companion-servers)

## What's different from upstream

The fork starts from upstream v6.5.0. I needed it to work without a GUI open, and the pull request for that sat unanswered, so development moved here.

| | Upstream v6.5.0 | This fork |
| --- | --- | --- |
| JADX-GUI closed | every tool returns a connection error | 27 tools keep working from a headless decompile |
| Choosing an APK | open it in the GUI | `headless_set_apk`, or open it in the GUI |
| Seeing which backend is in use | not available | `jadx_mode` |
| Searching for lines of code or string constants | class names only | `grep_code`, `search_string_literals` |
| Class hierarchy, and what a method calls | not available | `get_class_hierarchy`, `get_callees` |
| Listing with `count=0` ("all") | stops at 100 items | returns everything, as documented |
| `get_manifest_component` with `only_exported` | skips components marked `exported="true"` that have no intent filter | includes them |
| Tool list in the README | 7 tools missing, 3 under the wrong name | matches the server |
| Reading a class again after a rename | can show the old names | shows the new ones |
| A failed call | looks like a success with an `error` inside | flagged as an error, with the same details |
| `get_main_application_classes_code` by default | 100 classes at once | 10 classes, then pages |
| HTTP mode | accepts any `Host` and `Origin` | refuses foreign ones on a local address |
| Agent skills | none | one for using the server, one for working on it |

Tool names and arguments are otherwise the same as upstream. Reading tools are marked read-only and renames are marked destructive, so a client can ask first where it matters. The GUI side still uses upstream's [jadx-ai-mcp](https://github.com/zinja-coder/jadx-ai-mcp) plugin, which is not forked.

## Install

```bash
git clone https://github.com/FlyPhantomFly/android-jadx-mcp.git
cd android-jadx-mcp
uv sync
```

It needs Python 3.10 or newer and [uv](https://docs.astral.sh/uv/). You also need at least one of these:

| Backend | What to install | What you get |
| --- | --- | --- |
| Headless | the [jadx](https://github.com/skylot/jadx/releases) command line, on your `PATH`, and a JDK (11 or newer) | reading, searching and cross-references |
| JADX-GUI | JADX-GUI with the [jadx-ai-mcp](https://github.com/zinja-coder/jadx-ai-mcp) plugin | all of that, plus smali, renames, comments and the debugger |

Version 1.x of this server is tested with plugin 6.5.0; use that or newer. Version 6.4.1 has no comment support, so `add_comment` and `list_comments` fail with it.

If comments are refused with "did not render", set JADX-GUI's code cache to memory in its preferences (`"codeCacheMode": "MEMORY"` in `gui.json`). With jadx 1.5.7 and plugin 6.5.0, comments failed in an app that JADX-GUI reopened from its disk cache. Renames are not affected.

Rename variables before the method they are in. The plugin cannot find the variables of a renamed method.

## Connect it

Claude Code:

```bash
claude mcp add jadx -- uv --directory /path/to/android-jadx-mcp run jadx_mcp_server.py
```

opencode, in `~/.config/opencode/opencode.json`:

```json
{
  "mcp": {
    "jadx": {
      "type": "local",
      "command": ["uv", "--directory", "/path/to/android-jadx-mcp", "run", "jadx_mcp_server.py"],
      "enabled": true
    }
  }
}
```

Claude Desktop, in `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "jadx": {
      "command": "uv",
      "args": ["--directory", "/path/to/android-jadx-mcp", "run", "jadx_mcp_server.py"]
    }
  }
}
```

If the client cannot find `uv`, use its full path. For a client that speaks the OpenAI API and not MCP, there is a small adapter in [`examples/openai_compatible_client.py`](examples/openai_compatible_client.py); start the server with `--http --port 9000` first.

## A first session

- "Open /home/me/apks/app.apk and tell me when it's ready." (`headless_set_apk`, `jadx_mode`)
- "Which packages are the app's own code and which are libraries?" (`get_package_tree`)
- "List the exported activities and what they accept." (`get_manifest_component`)
- "Find where the login request is built." (`search_classes_by_keyword`, `get_method_by_name`)
- "Which URLs are hard-coded in the app's own package?" (`search_string_literals`)
- "Who calls `decrypt` in com.example.app.Crypto, and what does it call?" (`get_xrefs_to_method`, `get_callees`)
- "Does the app have its own TrustManager?" (`get_class_hierarchy`)
- "Work out what class `a.b.c` does, give it a proper name and leave a comment." (`get_class_source`, `rename_class`, `add_comment`)
- "I'm stopped at a breakpoint. Explain how we got here." (`debug_get_stack_frames`, `debug_get_variables`)

Three [agent skills](.opencode/skills) ship in the repo and are picked up by both opencode and Claude Code. `jadx-mcp` covers using the tools, `jadx-mcp-dev` covers changing them, and `jadx-mcp-count-sync` keeps the stated number of tools right.

## The tool set

| Area | Tools | Without the GUI |
| --- | --- | --- |
| Backend | `headless_set_apk`, `jadx_mode` | yes |
| Finding your way around | `get_package_tree`, `get_all_classes`, `get_main_activity_class`, `get_main_application_classes_names`, `get_main_application_classes_code` | yes |
| Reading code | `get_class_source`, `get_method_by_name`, `get_methods_of_class`, `get_fields_of_class` | yes |
| Bytecode | `get_smali_of_class` | no |
| Searching | `search_classes_by_keyword`, `search_method_by_name` | yes |
| Searching line by line | `grep_code`, `search_string_literals` | yes, always headless |
| Cross-references | `get_xrefs_to_class`, `get_xrefs_to_method`, `get_xrefs_to_field` | yes |
| Structure | `get_class_hierarchy`, `get_callees` | yes, always headless |
| Manifest and resources | `get_android_manifest`, `get_manifest_component`, `get_strings`, `get_all_resource_file_names`, `get_resource_file` | yes |
| What's open in the GUI | `fetch_current_class`, `get_selected_text` | no |
| Renaming | `rename_class`, `rename_method`, `rename_field`, `rename_package`, `rename_variable` | no |
| Comments | `add_comment`, `list_comments` | no |
| Debugger | `debug_get_stack_frames`, `debug_get_threads`, `debug_get_variables` | no |
| Cache | `get_cache_stats`, `clear_cache` | yes |

"Always headless" means the tool reads the decompiled copy even while JADX-GUI is open, because the plugin has nothing like it. Call `headless_set_apk` first. Names you changed in the GUI will not show up there.

Tools that return source remove Kotlin's `@Metadata` annotations, which can be a quarter to half of a class and tell you little. Line numbers stay the same, so line comments still land in the right place. Pass `slim=False` for the untouched source.

## Headless mode

If nothing answers on the plugin's port, the server switches to headless mode by itself. Call `headless_set_apk` with a path, and jadx decompiles the APK in the background. `jadx_mode` tells you when it is ready. The result is kept in `~/.cache/jadx-mcp-headless`, so the next session with the same APK starts quickly. It is decompiled again when the APK or your jadx version changes.

Use a recent jadx if you can. On three real apps, 1.5.7 failed on 84 to 88% fewer methods than 1.5.5.

It is not a full replacement for the GUI:

- Most real apps have a few methods jadx cannot decompile. `jadx_mode` reports how many as `decompile_errors`, and those methods hold a JADX error comment instead of code.
- Cross-references, the class hierarchy and the full class list come from jadx's own usage data, which takes a JDK to extract. `jadx_mode` shows `call_graph: ready`, or why it is missing. Without it, `get_class_hierarchy` and `get_callees` do not work, and cross-references fall back to matching text, marked `likely` or `possible`.
- jadx merges some small classes into the code that uses them. They are listed, but have no source of their own.
- Method searches stop at 500 classes, `grep_code` and `search_string_literals` at 5,000 matches or 60 seconds. When that happens the result says `"truncated": true`.
- Searches read the decompiled source, so they cannot see inside methods jadx failed to decompile. `get_callees` and cross-references can.
- `get_strings` returns the default language, like the GUI. Fetch a translation with `get_resource_file`, for example `res/values-fr/strings.xml`.

Every headless result carries `"headless": true`, so you can tell which backend answered.

## Settings

| Flag | Default | What it does |
| --- | --- | --- |
| `--http` | off | serve over HTTP instead of stdio |
| `--host` | `127.0.0.1` | address the MCP server listens on |
| `--port` | `8651` | port the MCP server listens on |
| `--jadx-host` | `127.0.0.1` | where the JADX-GUI plugin is |
| `--jadx-port` | `8650` | the plugin's port |

Headless mode reads these environment variables:

- `JADX_MCP_HEADLESS_APK`: an APK to use by default, if you always work on the same one.
- `JADX_MCP_JADX_BIN`: path to jadx, if it is not on your `PATH`.
- `JADX_MCP_JADX_LIB`: the folder with jadx's jar, if it is not found from the `jadx` command.
- `JADX_MCP_HOME`: where to put the cache folder instead of `~/.cache`.
- `JADX_MCP_HEADLESS_REFRESH=1`: decompile again once per server start instead of using the cache.

To decompile an APK again during a session, call `headless_set_apk` with `refresh=True`.

## Staying safe

- Renames and comments change your open JADX project. Set those tools to ask first in your client.
- `--http` has no password and no encryption. Leave it on `127.0.0.1`, where it also turns away requests that a web page sends through your browser, and use an SSH tunnel to reach it from another machine. Behind a tunnel or proxy with its own hostname, set `FASTMCP_HTTP_ALLOWED_HOSTS='["that.host.name"]'`.
- The JADX-GUI plugin has no password either. Block port 8650 in your firewall on networks you do not trust.
- An app can try to steer the assistant through its own strings and class names. Treat what comes out of an APK as data, and use a VM for hostile samples.

Only analyse apps you own or have permission to test.

## Companion servers

This server reads Java-level code. For the rest of the job:

- [android-re-mcp](https://github.com/FlyPhantomFly/android-re-mcp): devices, Frida, traffic capture, patching and signing
- [android-unidbg-mcp](https://github.com/FlyPhantomFly/android-unidbg-mcp): run native libraries without a phone
- [android-renef-mcp](https://github.com/FlyPhantomFly/android-renef-mcp): Lua hooks on a rooted device
- [android-edbg-mcp](https://github.com/FlyPhantomFly/android-edbg-mcp): eBPF debugging on the device

## Working on it

```bash
uv run python -m unittest discover -s tests -t .
```

The tests need neither JADX-GUI nor a phone. To try every tool on a real app, run the smoke test:

```bash
uv run python tests/smoke.py app.apk         # headless
uv run python tests/smoke.py app.apk --gui   # with the same app open in JADX-GUI
```

Adding `--edit` to the second one also renames and comments, so use a throwaway project for that. [CONTRIBUTING.md](CONTRIBUTING.md) covers pull requests, and [SECURITY.md](SECURITY.md) is for reporting vulnerabilities.

## Credits

Most of this code was written by [Jafar Pathan](https://github.com/zinja-coder) and the [jadx-mcp-server contributors](https://github.com/zinja-coder/jadx-mcp-server/graphs/contributors). jadx itself is by [skylot](https://github.com/skylot). If the GUI plugin is useful to you, star [their repo](https://github.com/zinja-coder/jadx-ai-mcp) too.

## Community

<p align="center">
  <a href="https://t.me/+WeB9czfzI54zNWY5">
    <img src="https://img.shields.io/badge/Telegram-Reverse%20Engineering%20Discussion-2CA5E0?style=for-the-badge&logo=telegram&logoColor=white" alt="Telegram: Reverse Engineering Discussion" />
  </a><br />
  <a href="https://t.me/Fly_Phantom_Fly">
    <img src="https://img.shields.io/badge/Telegram-%40Fly__Phantom__Fly-26A5E4?style=for-the-badge&logo=telegram&logoColor=white" alt="Telegram: @Fly_Phantom_Fly" />
  </a>
</p>

## License

Apache 2.0, the same as upstream. See [LICENSE](LICENSE).
