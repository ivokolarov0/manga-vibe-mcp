"""Remote control: an MCP server, so an assistant (and, through the Manga Accessibility plugin, a voice)
can use the whole app: search and filter the library, open series, read, turn pages, change settings,
and press any button on a screen where MangaVibe is open. A folder plugin: this folder goes into
MangaVibe's data folder as plugins/mcp/ (see the README). Needs Plugin API 13 and a MangaVibe newer
than 2.17.0: that one still has Remote control built in (app/plugins/builtin/mcp, same id), and the
built-in one wins; this plugin then refuses to load with a message that says so.

Off when it's installed (it's a new way in); switched on in Settings → Plugins, each
person makes keys in Settings → Remote control and gives one to their assistant with the address
http://<the app's address>/mcp. A key acts as its person (app/users.py).

- keys.py: the keys, and KeyGuard in front of /mcp
- protocol.py: MCP's JSON-RPC over HTTP
- tools.py: the tools: data ones through the app's own API, screen ones through screens.py
- screens.py: the open pages that wait for commands (long polling)
- api.py: its API at /api/plugins/mcp/api/...
- mcp.js, settings.html, mcp.css: the page's side (a "screen"), Settings → Remote control

Plugins add tools: `mcp_tools` and run_mcp_tool() on the server, MangaVibe.screenCommand() in the page.
See the README and MangaVibe's docs/PLUGINS.md (Assistants and voice control).
"""

from pathlib import Path

from app.plugins import BUILTIN, Plugin

try:
    from app.plugins import Screenshot
except ImportError:  # MangaVibe before Plugin API 84: everything works, its page just shows no pictures
    Screenshot = None

if (BUILTIN / "mcp" / "__init__.py").exists():  # MangaVibe 2.17.0: its own copy is loaded instead
    raise RuntimeError(
        "This MangaVibe still has Remote control built in, which is used instead. "
        "Update MangaVibe to a version newer than 2.17.0 to use this plugin."
    )

from . import api, keys

HERE = Path(__file__).parent


def _read(name: str) -> str:
    return (HERE / name).read_text(encoding="utf-8")


class RemoteControl(Plugin):
    id = "mcp"
    category = "system"
    name = "Remote control (MCP)"
    version = "1.5.0"  # a release tagged v<version> is offered as an update (see README)
    repo = "ivokolarov0/manga-vibe-mcp"
    description = (
        "Lets an assistant use MangaVibe for you through MCP: search, read, turn pages, change "
        "settings and press any button on an open screen. The base for voice control."
    )
    permissions = [
        "Answers assistants at /mcp that bring one of your keys; each acts as the person who made it",
        "Open pages ask the server for an assistant's commands and do them",
        "Keeps the keys (only their hashes) in MangaVibe's database; connects to nothing",
    ]
    enabled_by_default = False  # a new way into the app: the owner switches it on
    router = api.router
    middleware = keys.KeyGuard
    middleware_order = -10  # before the accounts plugin's login: /mcp brings a key instead
    js = _read("mcp.js")
    css = _read("mcp.css")
    html = {"settings": _read("settings.html")}
    # what it adds, outlined, on its page (Plugin API 84); taken with MangaVibe's demo/plugin_shots.py from
    # screenshots.json, which also gives plugins.json's entry
    screenshots = (
        [
            Screenshot(
                "shots/settings.png",
                "Adds Remote control to Settings, for each account",
                [{"x": 21.88, "y": 88.53, "w": 74.69, "h": 6.97}],
            ),
            Screenshot(
                "shots/remote-control.png",
                "The address to give an assistant, and a key for each assistant you use",
                [
                    {"x": 21.8, "y": 30.19, "w": 74.84, "h": 24.56},
                    {"x": 21.8, "y": 54.75, "w": 74.84, "h": 27.88},
                    {"x": 21.8, "y": 82.62, "w": 74.84, "h": 17.38},
                ],
            ),
            Screenshot(
                "shots/new-key.png",
                "Make a key: it comes with the setup to paste into the assistant",
                [{"x": 21.88, "y": 25.0, "w": 74.69, "h": 49.9}],
            ),
        ]
        if Screenshot
        else []
    )
