"""The MCP server's tools.

Two kinds (see MangaVibe's DECISIONS.md, "Remote control: an MCP server"):
- **Data** tools answer from the server. They call the app's own API, as the person whose key it is,
  through the whole app (its plugins' guards too), so they see and may do exactly what that person can
  in the app: a locked library stays locked, owner-only settings stay owner-only.
- **Screen** tools act on an open app the person is looking at (screens.py): they navigate, turn pages,
  press buttons and say what is on the screen. They work in any part of the UI, because screen_describe
  lists the controls the page shows and screen_press presses one, whatever it is.

Plugins add tools of both kinds: `mcp_tools` + run_mcp_tool() on the server, and
MangaVibe.screenCommand() in their script (Plugin API 13). Their names are `<plugin id>__<name>`.
"""

import json
import re
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool
from starlette.types import Message

from app import users
from app.plugins import Context, manager as plugins
from app.plugins.sdk import SessionLocal

try:
    from app.plugins.sdk import DEFAULT_SETTINGS, PERSONAL_SETTINGS, READING_STATUSES, asgi_app
except ImportError:  # MangaVibe before Plugin API 68
    from app.api.common import READING_STATUSES
    from app.api.system import DEFAULT_SETTINGS, PERSONAL_SETTINGS

    def asgi_app() -> Callable[..., Awaitable[None]]:
        from app.main import app

        return app


from .screens import NoScreen, ScreenTimeout, hub


class ToolError(Exception):
    """What went wrong, for the assistant (the call's result is an error, not a crash)."""


Runner = Callable[[dict], Awaitable[Any]]  # a tool's function: its arguments -> its answer


async def _no_run(args: dict) -> Any:
    raise ToolError("This tool has nothing to run")


@dataclass
class Tool:
    name: str
    description: str
    params: dict = field(default_factory=dict)
    required: list = field(default_factory=list)
    run: Runner = _no_run  # async fn(args) -> result
    screen: bool = False  # works on an open app: gets a `screen` parameter
    admin: bool = False  # only for people who manage the app
    plugin: str = ""  # a plugin's tool: its id
    read_only: bool = False  # changes nothing (a hint for the assistant)

    def schema(self) -> dict:
        props = dict(self.params)
        if self.screen:
            props["screen"] = {"type": "string", "description": SCREEN_PARAM}
        out = {
            "name": self.name,
            "description": self.description,
            "inputSchema": {
                "type": "object",
                "properties": props,
                **({"required": list(self.required)} if self.required else {}),
            },
        }
        if self.read_only:
            out["annotations"] = {"readOnlyHint": True}
        return out


SCREEN_PARAM = (
    "Which open app to use: its screen id or part of its name (screens_list). Leave it out for the one used last."
)
BUILTIN: dict[str, Tool] = {}


def tool(
    name: str,
    description: str,
    params: dict | None = None,
    required: Sequence[str] = (),
    screen: bool = False,
    read_only: bool = False,
) -> Callable[[Runner], Runner]:
    def add(fn: Runner) -> Runner:
        BUILTIN[name] = Tool(name, description, params or {}, list(required), fn, screen, read_only=read_only)
        return fn

    return add


# ---------------------------------------------------------------- calling the app's own API


async def call_api(
    method: str,
    path: str,
    params: dict | Sequence[tuple[str, Any]] | None = None,
    body: object = None,
    raw: bool = False,
) -> Any:
    """A request to the app as the current user, through every middleware (the plugins' guards
    too). Returns the JSON answer; raises ToolError with the app's message on an error."""
    app = asgi_app()
    user = users.current()
    query = urlencode(
        [
            (k, v)
            for k, v in (params.items() if isinstance(params, dict) else params or [])
            for v in (v if isinstance(v, (list, tuple)) else [v])
            if v is not None
        ]
    )
    data = b"" if body is None else json.dumps(body).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": query.encode(),
        "client": ("127.0.0.1", 0),
        "server": ("mangavibe", 80),
        "headers": [
            (b"host", b"mangavibe"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(data)).encode()),
        ],
        users.SCOPE_KEY: user,
        "mangavibe.internal": True,
    }
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": data, "more_body": False}
        return {"type": "http.disconnect"}

    out: dict[str, Any] = {"status": 500, "headers": {}, "body": b""}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            out["status"] = message["status"]
            out["headers"] = {k.decode().lower(): v.decode() for k, v in message.get("headers", [])}
        elif message["type"] == "http.response.body":
            out["body"] += message.get("body", b"")

    with users.acting_as(user):
        await app(scope, receive, send)
    kind = out["headers"].get("content-type", "")
    if out["status"] >= 400:
        detail = out["body"].decode(errors="replace")
        try:
            detail = json.loads(detail).get("detail", detail)
        except (ValueError, AttributeError):
            pass
        if isinstance(detail, dict):
            detail = detail.get("message") or json.dumps(detail)
        elif isinstance(detail, list):  # FastAPI's validation errors
            detail = "; ".join(f"{'.'.join(map(str, d.get('loc', [])))}: {d.get('msg')}" for d in detail)
        raise ToolError(f"{out['status']}: {detail}")
    if raw:
        return out
    if "json" not in kind:
        return {"content_type": kind, "bytes": len(out["body"])}
    return json.loads(out["body"] or b"null")


def me() -> dict:
    u = users.current()
    return {"id": u.id, "name": u.name, "admin": u.can_manage}


# ---------------------------------------------------------------- library: filters and search

# The library's filters and sorts are the library-query plugin's (MangaVibe's Plugin API 16): another
# plugin can replace or extend the built-in one, and GET /api/library/schema says what it has. These
# copies of the built-in ones are only for a MangaVibe from before that (a test checks they still match).
FILTERS = {
    "read": (
        "Reading status",
        {
            "unread": "Unread",
            "reading": "Reading",
            "completed": "Completed",
            "on_hold": "On hold",
            "dropped": "Dropped",
            "plan_to_read": "Plan to read",
        },
    ),
    "pub": (
        "Publication",
        {
            "RELEASING": "Releasing",
            "FINISHED": "Finished",
            "HIATUS": "Hiatus",
            "CANCELLED": "Cancelled",
            "NOT_YET_RELEASED": "Not yet released",
            "UNKNOWN": "Unknown status",
        },
    ),
    "match": ("Metadata", {"matched": "Has metadata", "attention": "Needs attention", "unmatched": "No metadata"}),
    "format": (
        "Format",
        {"manga": "Manga", "manhwa": "Manhwa", "manhua": "Manhua", "one_shot": "One-shot", "novel": "Novel"},
    ),
    "have": (
        "Collection",
        {"complete": "Complete collection", "incomplete": "Incomplete collection", "unknown": "Can't tell if complete"},
    ),
    # MangaVibe #404: the series' content rating (the owner's, else the metadata's)
    "rating": (
        "Content rating",
        {"safe": "Safe", "suggestive": "Suggestive", "mature": "Mature", "unrated": "Unrated"},
    ),
}
SORTS = {
    "title": "Title",
    "added": "Recently added",
    "updated": "Recently updated",
    "read": "Recently read",
    "score": "Score",
    "year": "Year",
    "unread": "Unread count",
}
NUMBERS = ("year_min", "year_max", "score_min", "chapters_min", "chapters_max", "volumes_min", "volumes_max")


@dataclass
class Library:
    """What the library can be filtered and sorted by now: {param: (label, {value: label})} for the
    filters that take values from a list, and {sort: label}."""

    choices: dict
    sorts: dict
    other: list = field(default_factory=list)  # the other filters: {key, label, kind, params}
    plugin: str = ""  # the plugin doing the job ("" before Plugin API 16)


def _has_schema() -> bool:
    from app import plugins as app_plugins

    return getattr(app_plugins, "API_VERSION", 0) >= 16


async def library() -> Library:
    """The library-query plugin's filters and sorts (GET /api/library/schema), or the built-in copies
    on a MangaVibe from before Plugin API 16."""
    if not _has_schema():  # the content rating filter came long after (MangaVibe #404)
        return Library({k: v for k, v in FILTERS.items() if k != "rating"}, dict(SORTS))
    s = await call_api("GET", "/api/library/schema")
    choices = {
        f["params"][0]: (f["label"], dict(f.get("options") or []))
        for f in s["filters"]
        if f.get("kind") == "choice" and f.get("params")
    }
    other = [
        {k: f[k] for k in ("key", "label", "kind", "params") if k in f}
        for f in s["filters"]
        if f.get("kind") != "choice"
    ]
    return Library(choices, {x["key"]: x["label"] for x in s["sorts"]}, other, s.get("plugin") or "")


def _list(desc: str, values: Iterable[str] | None = None) -> dict:
    items = {"type": "string", **({"enum": list(values)} if values else {})}
    return {"type": "array", "items": items, "description": desc}


# The tools' parameters. The filters with a list of values aren't fixed to the built-in ones (no enum):
# a plugin that replaces the library's filters may have others, and library_filters says which.
FILTER_PARAMS = {
    "q": {"type": "string", "description": "Words in a title, an alternative title or an author"},
    "genre": _list("Genres or tags a series must have, all of them (names from library_filters)"),
    "exclude": _list("Genres or tags a series must not have"),
    **{k: _list(f"{label}: any of these (values from library_filters)") for k, (label, _) in FILTERS.items()},
    "favorites": {"type": "boolean", "description": "Only favorites"},
    "letter": {"type": "string", "description": "Titles starting with this letter (A-Z), or # for the rest"},
    "year_min": {"type": "integer"},
    "year_max": {"type": "integer"},
    "score_min": {"type": "integer", "description": "At least this score (0-100)"},
    "chapters_min": {"type": "integer", "description": "Published chapters at least (from the metadata)"},
    "chapters_max": {"type": "integer"},
    "volumes_min": {"type": "integer"},
    "volumes_max": {"type": "integer"},
    "length_unknown": {
        "type": "boolean",
        "description": "With a chapters/volumes range: also series whose length isn't known",
    },
    "sort": {"type": "string", "description": "One of library_filters' sorts, e.g. title, added, read"},
    "order": {
        "type": "string",
        "enum": ["asc", "desc"],
        "description": "Default: the sort's own (A-Z for title, newest/most first for most)",
    },
    "more": {
        "type": "object",
        "description": "More query parameters: other filters library_filters lists, "
        "and what plugins describe (e.g. the libraries plugin's shelf)",
    },
}


def filter_query(args: dict, lib: Library) -> list[tuple[str, str]]:
    """The tool's filter arguments as the library page's query (the same one its address has). Values
    and sorts are checked against what the library has now (lib)."""
    out: list[tuple[str, str]] = []
    if args.get("q"):
        out.append(("q", str(args["q"])))
    for k in ("genre", "exclude"):
        out += [(k, str(v)) for v in _as_list(args.get(k))]
    for k in FILTERS.keys() - lib.choices.keys():  # a built-in filter this library doesn't have
        if _as_list(args.get(k)):
            raise ToolError(f"This library has no {k} filter: see library_filters")
    for k, (_, values) in lib.choices.items():
        picked = [str(v) for v in _as_list(args.get(k))]
        bad = [v for v in picked if v not in values]
        if bad:
            raise ToolError(f"Unknown {k} value {bad[0]!r}: one of {', '.join(values)}")
        if picked:
            out.append((k, ",".join(picked)))
    if args.get("favorites"):
        out.append(("fav", "1"))
    if args.get("letter"):
        out.append(("letter", str(args["letter"])[:1].upper()))
    for k in NUMBERS:
        if args.get(k) is not None:
            out.append((k, str(int(args[k]))))
    if args.get("length_unknown"):
        out.append(("length_unknown", "1"))
    if args.get("sort"):
        if args["sort"] not in lib.sorts:
            raise ToolError(f"Unknown sort {args['sort']!r}: one of {', '.join(lib.sorts)}")
        out.append(("sort", args["sort"]))
    if args.get("order") in ("asc", "desc"):
        out.append(("order", args["order"]))
    for k, v in (args.get("more") or {}).items():
        values = lib.choices.get(str(k), (None, None))[1]
        picked = [str(x) for x in _as_list(v)]
        if values is not None:  # a filter with a list of values, given here instead of on its own
            bad = [x for x in picked if x not in values]
            if bad:
                raise ToolError(f"Unknown {k} value {bad[0]!r}: one of {', '.join(values)}")
            out.append((str(k), ",".join(picked)))
        else:
            out += [(str(k), x) for x in picked]
    return out


def _as_list(v: object) -> list:
    if v is None or v == "":
        return []
    return list(v) if isinstance(v, (list, tuple)) else [v]


def card(s: dict) -> dict:
    return {
        "series_id": s["id"],
        "title": s["title"],
        "reading_status": s.get("reading_status"),
        "books": s.get("book_count"),
        "unread": s.get("unread_count"),
        "favorite": s.get("favorite"),
        "publication": s.get("publication_status"),
    }


@tool(
    "library_filters",
    "The library's filters and what each can be set to: reading status, publication, "
    "metadata, format, collection, the genres and tags in use (with how many series have them), sorts, "
    "letters and length. Use the values with library_search or screen_library.",
    read_only=True,
)
async def library_filters(args: dict) -> Any:
    lib = await library()
    tags = await call_api("GET", "/api/tags")
    out = {
        "filters": {k: {"label": label, "values": values} for k, (label, values) in lib.choices.items()},
        "genres_and_tags": [{"name": t["name"], "kind": t["kind"], "series": t["count"]} for t in tags],
        "sorts": lib.sorts,
        "letters": "A-Z or #",
        "numbers": {
            "year_min/year_max": "start year",
            "score_min": "score 0-100",
            "chapters_min/chapters_max, volumes_min/volumes_max": "published length (metadata)",
        },
        "favorites": "true: only favorites",
        "q": "words in titles and authors",
        "plugins": "Plugins may add their own tools for more (e.g. libraries, saved searches).",
    }
    # filters that aren't the built-in ones (a plugin's): the tools take their values in `more`
    extra = sorted(lib.choices.keys() - FILTERS.keys())
    if extra:
        out["more_filters"] = {k: f'in `more`, e.g. more={{"{k}": [...]}}' for k in extra}
    if lib.plugin:
        out["filtered_by"] = lib.plugin  # the plugin doing the library's filters and sorting
    return out


@tool(
    "library_search",
    "Search and filter the library; gives the matching series (id, title, reading status, "
    "unread books). Without filters, everything. To show the result on a screen, use screen_library.",
    {
        **FILTER_PARAMS,
        "offset": {"type": "integer", "description": "Skip this many (paging)"},
        "limit": {"type": "integer", "description": "How many, at most 100 (default 30)"},
    },
    read_only=True,
)
async def library_search(args: dict) -> Any:
    q = filter_query(args, await library()) + [
        ("cursor", int(args.get("offset") or 0)),
        ("limit", max(1, min(int(args.get("limit") or 30), 100))),
    ]
    r = await call_api("GET", "/api/series", q)
    return {"total": r["total"], "next_offset": r["next_cursor"], "series": [card(s) for s in r["items"]]}


@tool(
    "continue_reading",
    "What the person is in the middle of, the last read first: the series and the book and page to go on with.",
    read_only=True,
)
async def continue_reading(args: dict) -> Any:
    r = await call_api("GET", "/api/continue-reading")
    return [
        {
            **card(s),
            "continue": {
                "book_id": s["continue"]["book_id"],
                "label": s["continue"]["label"],
                "page": s["continue"]["page"] + 1,
                "pages": s["continue"]["page_count"],
            },
        }
        for s in r
    ]


# ---------------------------------------------------------------- one series


@tool(
    "series_get",
    "A series: its details (titles, description, genres, authors, status) and its books in "
    "reading order, each with how far it is read; `continue` is the book to go on with.",
    {
        "series_id": {"type": "integer"},
        "description": {"type": "boolean", "description": "Include the description (default true)"},
    },
    ["series_id"],
    read_only=True,
)
async def series_get(args: dict) -> Any:
    sid = int(args["series_id"])
    s = await call_api("GET", f"/api/series/{sid}")
    books = await call_api("GET", f"/api/series/{sid}/books")
    out = {
        **card(s),
        "titles": s["titles"],
        "authors": s["authors"],
        "year": s["start_year"],
        "score": s["average_score"],
        "format": s["format"],
        "chapters_total": s["chapters_total"],
        "volumes_total": s["volumes_total"],
        "genres_and_tags": [t["name"] for t in s["tags"] if not t["spoiler"]],
        "reading_mode": s["direction"],
        "manual_reading_status": s["manual_reading_status"],
        "continue": s["continue"] and {**s["continue"], "page": s["continue"]["page"] + 1},
        "plugin_fields": {f["label"]: f["value"] for f in s["plugin_fields"]},
        "books": [
            {
                "book_id": b["id"],
                "label": b["label"],
                "pages": b["page_count"],
                "read": b["completed"],
                "page": b["page"] + 1 if b["page"] and not b["completed"] else None,
                **({"error": b["error"]} if b["error"] else {}),
                **({"badges": [x["text"] for x in b["badges"]]} if b.get("badges") else {}),
            }
            for b in books
        ],
    }
    if args.get("description", True):
        out["description"] = s["description"]
    return out


@tool(
    "series_update",
    "Change a series for the person: reading status (or back to worked out from progress), "
    "favorite, and the reading mode (paged or vertical; admins).",
    {
        "series_id": {"type": "integer"},
        "reading_status": {
            "type": "string",
            "enum": [*READING_STATUSES, "auto"],
            "description": "auto: worked out from what is read",
        },
        "favorite": {"type": "boolean"},
        "reading_mode": {"type": "string", "enum": ["paged", "vertical", "default"]},
    },
    ["series_id"],
)
async def series_update(args: dict) -> Any:
    body = {}
    if args.get("reading_status") == "auto":
        body["clear_reading_status"] = True
    elif args.get("reading_status"):
        body["reading_status"] = args["reading_status"]
    if args.get("favorite") is not None:
        body["favorite"] = bool(args["favorite"])
    if args.get("reading_mode"):
        body["reader_mode"] = args["reading_mode"]
    if not body:
        raise ToolError("Nothing to change")
    await call_api("PATCH", f"/api/series/{int(args['series_id'])}", body=body)
    hub.tell(users.current_id(), {"type": "refresh"})
    return "Done"


@tool(
    "mark_read",
    'Mark books read or unread: one book, every book of a series, or a series\' books before one ("read up to here").',
    {
        "book_id": {"type": "integer", "description": "One book"},
        "series_id": {"type": "integer", "description": "Every book of this series"},
        "before_book_id": {"type": "integer", "description": "With series_id: only the books before this one"},
        "read": {"type": "boolean", "description": "true: read (default), false: unread"},
    },
)
async def mark_read(args: dict) -> Any:
    read = str(args.get("read", True)).strip().lower() not in ("false", "0", "no", "off")
    if args.get("book_id"):
        book = await call_api("GET", f"/api/books/{int(args['book_id'])}")
        body = {"page": max(book["page_count"] - 1, 0), "completed": True} if read else {"page": 0, "completed": False}
        await call_api("PUT", f"/api/books/{book['id']}/progress", body=body)
    elif args.get("series_id"):
        sid = int(args["series_id"])
        if read:
            params = {"before_book": int(args["before_book_id"])} if args.get("before_book_id") else None
            await call_api("POST", f"/api/series/{sid}/mark-read", params)
        else:
            await call_api("POST", f"/api/series/{sid}/mark-unread")
    else:
        raise ToolError("Give book_id or series_id")
    hub.tell(users.current_id(), {"type": "refresh"})
    return "Done"


# ---------------------------------------------------------------- settings

# what each setting can be (as Settings → Display and Reader in app.js); a test checks every one is here
SETTINGS = {
    "title_language": ("Title language", ["english", "romaji", "native"]),
    "theme": ("Theme", ["dark", "light", "auto"]),
    "card_size": ("Card size", ["small", "medium", "large"]),
    "grid_columns": ("Grid columns", ["auto", "4", "5", "6", "8", "10", "12"]),
    "page_width": ("Page width", ["contained", "full"]),
    "page_width_series": ("Series page full width as well", [True, False]),
    "card_width": (
        "Card width (px, with auto columns)",
        ["auto", "120", "140", "160", "180", "200", "240", "280", "320"],
    ),
    "nav_position": ("Navigation bar", ["bottom", "top"]),
    "library_listing": ("Library listing", ["lazy", "paged"]),
    "library_page_size": ("Series per page", [40, 80, 120]),
    "library_view": ("Library view", ["grid", "list"]),
    "language": ("The app's language (auto: the browser's)", ["auto", "en", "bg", "de", "ja"]),
    "series_book_view": ("Series books view, unless picked on the series' page", ["grid", "list", "shelf"]),
    "home_layout": (
        'Home page rows: {"order": [row ids], "hidden": [row ids]} (ids from GET /api/home/sections)',
        None,
    ),
    # the Shelf view's books (Settings → Display → Bookshelf, MangaVibe #351); the server checks the ranges
    "shelf_turn": ("Bookshelf turn: a whole number of degrees, 0 (covers out) to 90 (spines out); 18 leans them", None),
    "shelf_height": ("Bookshelf book height: px, 160-520 (small 196, medium 368, large 490)", None),
    "shelf_overlap": ("Bookshelf overlap: % of a cover the book before it hides, 0-55 (only while covers show)", None),
    "shelf_eye": ("Bookshelf view from above: px, 0-420; higher shows more of the paper on top", None),
    "shelf_wood": ("Bookshelf wood", ["oak", "walnut", "birch", "white"]),
    "shelf_ribbon": (
        "Bookshelf: where the volume being read shows its ribbon (auto: the face that shows more)",
        ["auto", "spine", "cover"],
    ),
    "reader_mode": ("Default reading mode", ["paged", "vertical"]),
    "reader_fit": ("Fit", ["screen", "width", "height", "original"]),
    "reader_spread": ("Two pages side by side (off, on wide screens, always)", ["off", "auto", "on"]),
    "auto_fullscreen": ("Fullscreen on first tap", [True, False]),
    "preload": ("Pages to preload", [2, 3, 4, 5, 8]),
    "reader_autohide": ("Hide the reader controls after (seconds, 0 never)", [3, 5, 8, 15, 0]),
    "reader_top_bar": (
        "Reader top bar: hide with the controls, always visible, or while the page leaves room",
        ["hide", "always", "room"],
    ),
    "reader_drawer_side": ("Reading hand", ["right", "left"]),
    "reader_tap_layout": ("Tap zones", ["default", "one-handed", "off"]),
    "reader_progress": (
        "Reader progress line: along which edge of the screen, or hidden",
        ["bottom", "top", "left", "right", "hidden"],
    ),
    "reader_volume_keys": ("Android app: volume buttons turn pages", [True, False]),
    "overlay_opacity": ("Overlay box background (%)", [100, 75, 50, 25, 0]),
    "overlay_outline": ("Overlay text outline", ["off", "thin", "thick"]),
    "reader_brightness": ("Page brightness (%)", [100, 85, 70, 55, 40]),
    "reader_contrast": ("Page contrast (%)", [75, 100, 125, 150]),
    "reader_colors": ("Page colours", ["normal", "dark", "warm", "dark-warm"]),
    "reader_crop": ("Crop plain white or black borders off the pages (MangaVibe #397)", ["off", "on"]),
    "reader_wide": (
        "Wide pages (a double page, one page at a time): whole, split in two, or turned to fit",
        ["whole", "split", "turn"],
    ),
    "reader_split_order": (
        "Which half of a split double page comes first (auto: the series' page order)",
        ["right", "left", "auto"],
    ),
    "reader_scroll_speed": (
        "Vertical mode's auto-scroll speed, 1 (slow) to 10 (fast)",
        [1, 2, 3, 4, 5, 6, 7, 8, 9, 10],
    ),
    "reader_scroll_touch": (
        "Auto-scroll after touching the page: goes on (resume) or stays paused",
        ["resume", "pause"],
    ),
    "auto_match": ("Match new series automatically", [True, False]),
    "match_threshold": ("Auto-accept match score (0-100)", None),
    "metadata_order": (
        "Metadata sources' order: a list of provider plugin ids, the first is the main source "
        '(e.g. ["anilist", "mangaupdates", "mangabaka"]; ids from GET /api/metadata/providers; [] = the default)',
        None,
    ),
    "include_adult": ("Include adult results from AniList", [True, False]),
    "auto_update": ("Check for a new version once a day", [True, False]),
}


@tool(
    "settings_get",
    "The app's settings: each one's value, what it can be, and whether the person may change "
    "it (Settings → Reader, the theme and the layout are everyone's own; the rest only admins change). "
    "Plugins' own settings are under api_request /api/plugins (admins).",
    read_only=True,
)
async def settings_get(args: dict) -> Any:
    s = await call_api("GET", "/api/settings")
    admin = users.current().can_manage
    return {
        "you": me(),
        "settings": {
            k: {
                "label": label,
                "value": s.get(k),
                **({"values": values} if values else {}),
                "yours": k in PERSONAL_SETTINGS,
                "may_change": admin or k in PERSONAL_SETTINGS,
            }
            for k, (label, values) in SETTINGS.items()
        },
    }


@tool(
    "settings_change",
    'Change settings, e.g. {"reader_mode": "vertical", "theme": "light"} (names and '
    "values from settings_get). Open apps show the change at once.",
    {"values": {"type": "object", "description": "setting name -> new value"}},
    ["values"],
)
async def settings_change(args: dict) -> Any:
    values = args.get("values") or {}
    if not isinstance(values, dict):
        raise ToolError("values must be an object: setting name -> new value")
    values = dict(values)
    unknown = [k for k in values if k not in DEFAULT_SETTINGS or k not in SETTINGS]
    if unknown:
        raise ToolError(f"Unknown setting {unknown[0]!r} (see settings_get)")
    for k, v in values.items():
        allowed = SETTINGS[k][1]
        if k == "match_threshold":
            try:
                n = int(str(v).strip())
            except ValueError:
                n = -1
            if not 0 <= n <= 100:
                raise ToolError("match_threshold is a whole number from 0 to 100")
            values[k] = n
            continue
        if allowed and str(v).lower() not in {str(a).lower() for a in allowed}:
            raise ToolError(f"{k} can be one of: {', '.join(map(str, allowed))}")
        if allowed and isinstance(allowed[0], bool):
            values[k] = str(v).lower() == "true"
        elif allowed and isinstance(allowed[0], int):
            values[k] = int(v)
    await call_api("PUT", "/api/settings", body=values)
    hub.tell(users.current_id(), {"type": "settings"})
    return "Changed: " + ", ".join(values)


# ---------------------------------------------------------------- everything else

API_PATH = re.compile(r"^/api/[A-Za-z0-9_\-./%~]*$")


@tool(
    "api_request",
    "Call MangaVibe's own HTTP API for anything the other tools don't cover (e.g. plugins' "
    "APIs at /api/plugins/<id>/api/..., Needs attention at /api/attention, scanning at /api/scan). Runs "
    "as you, with your rights. See docs/developers.md and the routes in app/api/ of MangaVibe's repo "
    "(github.com/ivokolarov0/manga-vibe).",
    {
        "method": {"type": "string", "enum": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
        "path": {"type": "string", "description": "Starts with /api/"},
        "query": {"type": "object", "description": "Query parameters"},
        "body": {"description": "JSON body"},
    },
    ["method", "path"],
)
async def api_request(args: dict) -> Any:
    path = str(args.get("path") or "")
    if not API_PATH.match(path) or ".." in path:
        raise ToolError("path must be an /api/... path")
    return await call_api(args.get("method") or "GET", path, args.get("query"), args.get("body"))


# ---------------------------------------------------------------- the screens


async def on_screen(args: dict, command_type: str, **command_args: object) -> Any:
    """Send one command to a screen; its answer, with which screen did it."""
    try:
        screen, answer = await hub.send(
            users.current_id(), {"type": command_type, "args": command_args}, args.get("screen")
        )
    except (NoScreen, ScreenTimeout, RuntimeError) as e:  # RuntimeError: the page said it couldn't
        raise ToolError(str(e)) from None
    if isinstance(answer, dict):
        return {**answer, "screen": screen.name}
    return answer


@tool(
    "screens_list",
    "Who you are, and the apps you have open (browser tabs, the Android app): which one screen "
    "tools use by default (the one used last), and what each shows.",
    read_only=True,
)
async def screens_list(args: dict) -> Any:
    live = hub.live(users.current_id())
    return {
        "you": me(),
        "screens": [s.public(chosen=(i == 0)) for i, s in enumerate(live)],
        **(
            {}
            if live
            else {
                "note": "Nothing open. Open MangaVibe in a browser or the Android app, "
                "logged in as you, to use the screen tools."
            }
        ),
    }


@tool(
    "screen_describe",
    "What is on the screen now, for someone who can't see it: the page, its heading, what is "
    "open over it (a sheet, a dialog, the reader's options), the reader's state, and the buttons, links, "
    "fields and switches shown, each with a ref for screen_press / screen_fill. Call it again after "
    "the screen changed: refs only last until the next describe.",
    {"all": {"type": "boolean", "description": "Every control, not only the first 150"}},
    screen=True,
    read_only=True,
)
async def screen_describe(args: dict) -> Any:
    return await on_screen(args, "describe", all=bool(args.get("all")))


@tool(
    "screen_press",
    "Press a button, link, tab, switch or checkbox on the screen, by its ref from "
    "screen_describe. Gives what the screen shows afterwards.",
    {"ref": {"type": "integer"}},
    ["ref"],
    screen=True,
)
async def screen_press(args: dict) -> Any:
    return await on_screen(args, "press", ref=int(args["ref"]))


@tool(
    "screen_fill",
    "Type into a field, pick an option of a dropdown (by its value or text), or set a switch "
    "(true/false) or slider, by its ref from screen_describe.",
    {
        "ref": {"type": "integer"},
        "value": {"type": ["string", "number", "boolean"]},
        "submit": {"type": "boolean", "description": "Press Enter afterwards (e.g. to search)"},
    },
    ["ref", "value"],
    screen=True,
)
async def screen_fill(args: dict) -> Any:
    return await on_screen(args, "fill", ref=int(args["ref"]), value=args["value"], submit=bool(args.get("submit")))


@tool(
    "screen_key",
    "Press a key on the screen, e.g. Escape (closes what is open), ArrowRight / ArrowLeft (turn "
    "the page), Home, End, PageDown, f (fullscreen).",
    {"key": {"type": "string"}},
    ["key"],
    screen=True,
)
async def screen_key(args: dict) -> Any:
    return await on_screen(args, "key", key=str(args["key"]))


@tool(
    "screen_scroll",
    "Scroll the page (e.g. to load more of the library, or see more of a series page).",
    {"direction": {"type": "string", "enum": ["down", "up", "top", "bottom"]}},
    ["direction"],
    screen=True,
)
async def screen_scroll(args: dict) -> Any:
    return await on_screen(args, "scroll", direction=args["direction"])


VIEWS = ["library", "continue", "series", "read", "settings", "back"]


@tool(
    "screen_navigate",
    "Go to a page of the app: library, continue (Continue reading), series (series_id), read "
    "(book_id, or series_id to continue that series; page from 1), settings (section: e.g. reader, display, "
    "library, plugins, updates, or a plugin's own page), or back.",
    {
        "to": {"type": "string", "enum": VIEWS},
        "series_id": {"type": "integer"},
        "book_id": {"type": "integer"},
        "page": {"type": "integer", "description": "read: the page, from 1"},
        "section": {"type": "string", "description": "settings: which page"},
    },
    ["to"],
    screen=True,
)
async def screen_navigate(args: dict) -> Any:
    to = args.get("to")
    if to == "back":
        return await on_screen(args, "back")
    if to == "library":
        address = "#/"
    elif to == "continue":
        address = "#/continue"
    elif to == "settings":
        section = re.sub(r"[^A-Za-z0-9_\-]", "", str(args.get("section") or ""))
        address = "#/settings" + (f"/{section}" if section else "")
    elif to == "series":
        if not args.get("series_id"):
            raise ToolError("Give series_id")
        address = f"#/series/{int(args['series_id'])}"
    elif to == "read":
        book, page = args.get("book_id"), args.get("page")
        if not book:
            if not args.get("series_id"):
                raise ToolError("Give book_id, or series_id to continue that series")
            s = await call_api("GET", f"/api/series/{int(args['series_id'])}")
            if not s.get("continue"):
                raise ToolError("Nothing to read in that series")
            book = s["continue"]["book_id"]
            page = page or s["continue"]["page"] + 1
        address = f"#/read/{int(book)}" + (f"?page={max(int(page) - 1, 0)}" if page else "")
    else:
        raise ToolError(f"to is one of {', '.join(VIEWS)}")
    return await on_screen(args, "go", address=address)


@tool(
    "screen_library",
    "Show the library on the screen with these filters and sort (the same as library_search). "
    "Without any, it shows everything (clears the filters).",
    FILTER_PARAMS,
    screen=True,
)
async def screen_library(args: dict) -> Any:
    query = urlencode(filter_query(args, await library()))
    return await on_screen(args, "go", address="#/" + (f"?{query}" if query else ""))


@tool(
    "reader_state",
    "The open book on the screen: series, book, page (from 1) of how many, reading mode, the "
    "previous and next book, whether the reading options are open, and what plugins put there "
    "(overlays to switch on or off, buttons, for reader_plugin).",
    screen=True,
    read_only=True,
)
async def reader_state(args: dict) -> Any:
    return await on_screen(args, "reader", action="state")


@tool(
    "reader_turn",
    "Turn the page in the open book: next or previous, one or more pages. At the last page, "
    "next shows the end; next again opens the next book.",
    {
        "direction": {"type": "string", "enum": ["next", "previous"]},
        "pages": {"type": "integer", "description": "How many (default 1)"},
    },
    ["direction"],
    screen=True,
)
async def reader_turn(args: dict) -> Any:
    return await on_screen(
        args,
        "reader",
        action="turn",
        forward=args.get("direction") != "previous",
        pages=max(1, min(int(args.get("pages") or 1), 500)),
    )


@tool(
    "reader_go_to",
    "In the reader: go to a page of this book (from 1), or open the next / previous book or "
    "another book by id (at page, if given).",
    {"page": {"type": "integer"}, "book": {"type": "string", "description": "next, previous or a book id"}},
    screen=True,
)
async def reader_go_to(args: dict) -> Any:
    page = args.get("page")
    if args.get("book"):
        return await on_screen(
            args, "reader", action="book", which=str(args["book"]), page=None if page is None else max(int(page) - 1, 0)
        )
    if page is None:
        raise ToolError("Give page or book")
    return await on_screen(args, "reader", action="page", page=max(int(page) - 1, 0))


@tool(
    "reader_mode",
    "Read the open series as pages (one at a time) or vertical (a long strip, for webtoons). "
    "It is saved for the series (admins).",
    {"mode": {"type": "string", "enum": ["paged", "vertical"]}},
    ["mode"],
    screen=True,
)
async def reader_mode(args: dict) -> Any:
    return await on_screen(args, "reader", action="mode", mode=args["mode"])


@tool(
    "reader_options",
    "Open or close the reader's options (the drawer with page, chapter, mode, fit, page look, "
    "fullscreen and the plugins' buttons); then screen_describe lists them.",
    {"open": {"type": "boolean"}},
    ["open"],
    screen=True,
)
async def reader_options(args: dict) -> Any:
    return await on_screen(args, "reader", action="options", open=bool(args["open"]))


@tool(
    "reader_plugin",
    "Use what a plugin put in the reader: switch its overlay (e.g. a translation) on or off, or "
    "press one of its buttons (names from reader_state).",
    {
        "plugin": {"type": "string"},
        "button": {"type": "string", "description": "A button's key"},
        "overlay": {"type": "boolean", "description": "Switch its overlay on (true) or off (false)"},
    },
    ["plugin"],
    screen=True,
)
async def reader_plugin(args: dict) -> Any:
    if args.get("button"):
        return await on_screen(args, "reader", action="press", plugin=args["plugin"], key=args["button"])
    if args.get("overlay") is None:
        raise ToolError("Give button or overlay")
    return await on_screen(args, "reader", action="overlay", plugin=args["plugin"], on=bool(args["overlay"]))


@tool("reader_close", "Leave the reader, back to where it was opened from.", screen=True)
async def reader_close(args: dict) -> Any:
    return await on_screen(args, "reader", action="leave")


@tool(
    "reader_auto_scroll",
    "Vertical mode (webtoons): start or stop scrolling by itself, at a speed from 1 (slow) "
    "to 10 (fast), kept as the person's auto-scroll speed. reader_state's auto_scroll says whether it runs.",
    {"on": {"type": "boolean"}, "speed": {"type": "integer", "minimum": 1, "maximum": 10}},
    ["on"],
    screen=True,
)
async def reader_auto_scroll(args: dict) -> Any:
    speed = args.get("speed")
    on = args["on"] is True or str(args["on"]).strip().lower() in ("true", "1", "yes", "on")  # "false" is off
    return await on_screen(
        args, "reader", action="autoscroll", on=on, speed=None if speed is None else max(1, min(int(speed), 10))
    )


# ---------------------------------------------------------------- the person's own: bookmarks, stats, lists
# (MangaVibe's built-in plugins; a tool says so when its plugin is switched off)


def _tz(args: dict) -> str | None:
    return args.get("time_zone") or None


@tool(
    "bookmarks",
    "The person's bookmarks (pages marked inside books, with a note): list them (all, a series' "
    "or a book's), add one or remove one.",
    {
        "action": {"type": "string", "enum": ["list", "add", "remove"]},
        "series_id": {"type": "integer", "description": "list: only this series'"},
        "book_id": {"type": "integer", "description": "list: only this book's; add/remove: the book"},
        "page": {"type": "integer", "description": "add/remove: the page, from 1"},
        "note": {"type": "string", "description": "add: a note (optional)"},
    },
    ["action"],
)
async def bookmarks(args: dict) -> Any:
    action = args["action"]
    if action == "list":
        if args.get("book_id"):
            rows = await call_api("GET", f"/api/books/{int(args['book_id'])}/bookmarks")
        elif args.get("series_id"):
            rows = await call_api("GET", f"/api/series/{int(args['series_id'])}/bookmarks")
        else:
            rows = await call_api("GET", "/api/bookmarks", {"limit": BOOKMARKS_MAX})
            if len(rows) >= BOOKMARKS_MAX:
                return {
                    "bookmarks": _pages_from_1(rows),
                    "note": f"Only the newest {BOOKMARKS_MAX}: ask for a series' or a book's to see older ones",
                }
        return _pages_from_1(rows)
    if not args.get("book_id") or args.get("page") is None:
        raise ToolError("Give book_id and page (from 1)")
    page = int(args["page"])
    if page < 1:
        raise ToolError("Pages count from 1")
    path = f"/api/books/{int(args['book_id'])}/bookmarks/{page - 1}"
    if action == "add":
        out = await call_api("PUT", path, body={"note": args.get("note")} if args.get("note") else None)
        hub.tell(users.current_id(), {"type": "refresh"})
        return _pages_from_1(out)
    if not (await call_api("DELETE", path)).get("deleted"):
        raise ToolError("No bookmark on that page")
    hub.tell(users.current_id(), {"type": "refresh"})
    return "Done"


BOOKMARKS_MAX = 1000


def _pages_from_1(x: Any) -> Any:
    """The app counts pages from 0; people (and these tools) from 1."""
    if isinstance(x, list):
        return [_pages_from_1(v) for v in x]
    if isinstance(x, dict):
        return {k: (v + 1 if k == "page" and isinstance(v, int) else _pages_from_1(v)) for k, v in x.items()}
    return x


async def _collection_cards(collection_id: int, ids: list[int]) -> list:
    """Cards for a collection's series, in the collection's own order (`ids`): the library filtered to the
    collection, page by page until every one is there."""
    found: dict[int, dict] = {}
    cursor: int | None = 0
    while cursor is not None and set(ids) - found.keys():
        r = await call_api("GET", "/api/series", {"collection": collection_id, "cursor": cursor, "limit": 100})
        found.update({s["id"]: card(s) for s in r["items"]})
        cursor = r.get("next_cursor")
    return [found[i] for i in ids if i in found]


def _list_books(books: list[dict]) -> list:
    """A reading list's books, pages from 1; page None for one not started."""
    return [{**b, "page": b["page"] + 1 if b.get("page") and not b.get("completed") else None} for b in books]


@tool(
    "reading_stats",
    "The person's reading statistics: time read, pages, chapters and volumes today, this week, "
    "month and year, streaks, the most read series, genres and authors; or one year in review.",
    {
        "year": {"type": "integer", "description": "A year in review instead of the summary"},
        "time_zone": {"type": "string", "description": "e.g. Europe/Sofia, for what counts as today"},
    },
    read_only=True,
)
async def reading_stats(args: dict) -> Any:
    if args.get("year"):
        return await call_api(
            "GET", "/api/plugins/reading-stats/api/year", {"year": int(args["year"]), "tz": _tz(args)}
        )
    return await call_api("GET", "/api/plugins/reading-stats/api/summary", {"tz": _tz(args)})


@tool(
    "collections",
    'Collections (series grouped by hand, e.g. "Monogatari") and reading lists (books from any '
    "series in the order to read them): list them, show one, make one, add or remove series (a collection) "
    "or books (a reading list), delete one. To show one on the screen: screen_library with "
    'more={"collection": id}.',
    {
        "action": {"type": "string", "enum": ["list", "get", "create", "add", "remove", "delete"]},
        "id": {"type": "integer", "description": "The collection or list (get, add, remove, delete)"},
        "kind": {"type": "string", "enum": ["collection", "list"], "description": "list/create: which kind"},
        "name": {"type": "string", "description": "create: its name"},
        "shared": {"type": "boolean", "description": "create: everyone can see it"},
        "ids": {
            "type": "array",
            "items": {"type": "integer"},
            "description": "Series ids (a collection) or book ids (a reading list)",
        },
    },
    ["action"],
)
async def collections(args: dict) -> Any:
    base, action = "/api/plugins/collections/api/lists", args["action"]
    if action == "list":
        return await call_api("GET", base, {"kind": args.get("kind")})
    if action == "create":
        if not args.get("kind") or not args.get("name"):
            raise ToolError("Give kind and name")
        out = await call_api(
            "POST",
            base,
            body={
                "kind": args["kind"],
                "name": args["name"],
                "shared": bool(args.get("shared")),
                "ids": list(args.get("ids") or []),
            },
        )
        hub.tell(users.current_id(), {"type": "refresh"})
        return out
    if not args.get("id"):
        raise ToolError("Give id (from action list)")
    path = f"{base}/{int(args['id'])}"
    if action == "get":
        out = await call_api("GET", path)
        if out.get("kind") == "collection":  # its series as cards, in the collection's order
            out["series"] = await _collection_cards(int(args["id"]), out.get("series") or [])
        else:
            out["books"] = _list_books(out.get("books") or [])
        return out
    if action == "delete":
        out = await call_api("DELETE", path)
        hub.tell(users.current_id(), {"type": "refresh"})
        return out
    if not args.get("ids"):
        raise ToolError("Give ids")
    out = await call_api(
        "POST",
        f"{path}/items" if action == "add" else f"{path}/items/remove",
        body={"ids": [int(i) for i in args["ids"]]},
    )
    hub.tell(users.current_id(), {"type": "refresh"})
    return out


@tool(
    "want_to_read",
    "The person's Want to read list: series they don't have yet. List it, search AniList and "
    "MangaBaka for a series to add (then add one of the results as it is), or remove one.",
    {
        "action": {"type": "string", "enum": ["list", "search", "add", "remove"]},
        "query": {"type": "string", "description": "search: a title"},
        "entry": {"type": "object", "description": "add: one result of search, as it came"},
        "item_id": {"type": "integer", "description": "remove: the item's id (from list)"},
    },
    ["action"],
)
async def want_to_read(args: dict) -> Any:
    base, action = "/api/plugins/want-to-read/api", args["action"]
    if action == "list":
        return await call_api("GET", f"{base}/items")
    if action == "search":
        if not args.get("query"):
            raise ToolError("Give query")
        return await call_api("GET", f"{base}/search", {"q": args["query"]})
    if action == "add":
        if not isinstance(args.get("entry"), dict):
            raise ToolError("Give entry: one result of search")
        out = await call_api("POST", f"{base}/items", body=args["entry"])
    else:
        if not args.get("item_id"):
            raise ToolError("Give item_id (from list)")
        out = await call_api("DELETE", f"{base}/items/{int(args['item_id'])}")
    hub.tell(users.current_id(), {"type": "refresh"})
    return out


@tool(
    "new_books",
    "What turned up in the library lately (the last 90 days), by day: for the series the person "
    "follows, or all series. Also how many they haven't seen yet.",
    {
        "all": {"type": "boolean", "description": "Every series, not only the ones followed"},
        "time_zone": {"type": "string", "description": "e.g. Europe/Sofia, for the days"},
    },
    read_only=True,
)
async def new_books(args: dict) -> Any:
    return await call_api(
        "GET", "/api/plugins/new-books/api/feed", {"scope": "all" if args.get("all") else "mine", "tz": _tz(args)}
    )


@tool(
    "releases",
    "What's coming out: the next chapters of the series the person follows (estimated from how often "
    "they came out lately on MangaUpdates: always an estimate), and what came out lately, marking what the "
    "library doesn't have yet. E.g. \"what's coming out this week?\": days=7.",
    {
        "days": {"type": "integer", "description": "How far ahead (default 14)"},
        "back": {"type": "integer", "description": "How far back for what came out (default 14)"},
        "scope": {
            "type": "string",
            "enum": ["mine", "favorites", "all"],
            "description": "Series followed (default), favorites, or all",
        },
    },
    read_only=True,
)
async def releases(args: dict) -> Any:
    days = max(1, min(int(args.get("days") or 14), 366))
    back = max(0, min(int(args["back"]) if args.get("back") is not None else 14, 366))
    r = await call_api(
        "GET",
        "/api/plugins/release-calendar/api/releases",
        {"scope": args.get("scope") or "mine", "days": days, "back": back},
    )
    drop = ("poster",)
    return {
        "today": r["today"],
        "coming": [{k: v for k, v in x.items() if k not in drop} for x in r["upcoming"]],
        "out_lately": [{k: v for k, v in x.items() if k not in drop} for x in r["recent"]],
        **(
            {
                "note": f"Not ready yet: {r.get('waiting', 0)} series still to be asked on MangaUpdates (the first "
                "dates come within the hour)"
                if r.get("waiting")
                else "No series is matched on MangaUpdates, where the dates come from"
            }
            if not r["checked"]
            else {}
        ),
    }


# ---------------------------------------------------------------- notifications (MangaVibe 3.x, issue #513)


@tool(
    "notifications",
    "The person's notifications, newest first: what the app and plugins told them (a new version, new series "
    "and books, problems...), each with its category, whether it's read, and a link in the app. Also the unread "
    "count per category, the categories there are, and which ones they muted.",
    {
        "category": {"type": "string", "description": "Only this category's (a key from `categories`)"},
        "unread": {"type": "boolean", "description": "Only the unread ones"},
        "limit": {"type": "integer", "description": "How many at most (default 50, up to 500)"},
    },
    read_only=True,
)
async def notifications(args: dict) -> Any:
    limit = max(0, min(int(args.get("limit") or 50), 500))
    r = await call_api("GET", "/api/notifications", {"category": args.get("category") or None, "limit": limit})
    if args.get("unread"):
        r["items"] = [n for n in r["items"] if not n["read"]]
    r.pop("version", None)  # the bell's change marker: nothing for an assistant
    return r


@tool(
    "notifications_change",
    "Change the person's notifications: mark one read (id), or all of them or one category's (no id); delete "
    "one (id), or all or one category's; mute a category (nothing more in it reaches them) or unmute it.",
    {
        "action": {"type": "string", "enum": ["read", "delete", "mute", "unmute"]},
        "id": {"type": "integer", "description": "One notification (read, delete)"},
        "category": {"type": "string", "description": "Only this category's (read, delete); the one to (un)mute"},
    },
    ["action"],
)
async def notifications_change(args: dict) -> Any:
    action, nid, category = args["action"], args.get("id"), args.get("category") or None
    if action in ("mute", "unmute"):
        if not category:
            raise ToolError("Which category? Give `category` (see the notifications tool's `categories`)")
        have = set((await call_api("GET", "/api/notifications/muted"))["categories"])
        want = have | {category} if action == "mute" else have - {category}
        return await call_api("PUT", "/api/notifications/muted", body={"categories": sorted(want)})
    if action == "read":
        if nid is not None:
            return await call_api("POST", f"/api/notifications/{int(nid)}/read")
        return await call_api("POST", "/api/notifications/read", {"category": category})
    if action == "delete":
        if nid is not None:
            return await call_api("DELETE", f"/api/notifications/{int(nid)}")
        return await call_api("DELETE", "/api/notifications", {"category": category})
    raise ToolError(f"Unknown action {action!r}: read, delete, mute or unmute")


# ---------------------------------------------------------------- the plugins' tools


def tool_name(plugin_id: str, name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", f"{plugin_id}__{name}")[:64]


def _plugin_tools(user: users.User) -> dict[str, Tool]:
    out: dict[str, Tool] = {}
    for p in plugins.enabled():
        for t in p.mcp_tools or []:
            if t.admin and not user.can_manage:
                continue
            name = tool_name(p.id, t.name)
            out[name] = Tool(
                name,
                f"{p.name}: {t.description}",
                dict(t.params or {}),
                list(t.required or []),
                _server_runner(p.id, t.name),
                admin=t.admin,
                plugin=p.id,
            )
    # what the open apps' plugins offer (MangaVibe.screenCommand), from the screens that say so
    for s in hub.live(user.id):
        for c in s.commands:
            name = tool_name(c["plugin"], c["name"])
            if name in out or plugins.get(c["plugin"]) is None:
                continue
            spec = c.get("spec") if isinstance(c.get("spec"), dict) else {}
            out[name] = Tool(
                name,
                f"{c['plugin']} (on the screen): {spec.get('description') or c['name']}",
                dict(spec.get("params") or {}),
                list(spec.get("required") or []),
                _screen_runner(c["plugin"], c["name"]),
                screen=True,
                plugin=c["plugin"],
            )
    return out


def _server_runner(plugin_id: str, name: str) -> Runner:
    async def run(args: dict) -> Any:
        p = plugins.get(plugin_id)
        if p is None:
            raise ToolError("That plugin is switched off")

        def work() -> Any:
            with SessionLocal() as db:
                result = p.run_mcp_tool(Context(p, db), name, args)
                db.commit()
                return result

        try:
            return await run_in_threadpool(work)
        except HTTPException as e:
            raise ToolError(f"{e.status_code}: {e.detail}") from None
        except (ValueError, KeyError, LookupError, PermissionError) as e:
            raise ToolError(str(e)) from None

    return run


def _screen_runner(plugin_id: str, name: str) -> Runner:
    async def run(args: dict) -> Any:
        rest = {k: v for k, v in args.items() if k != "screen"}
        return await on_screen(args, "plugin", plugin=plugin_id, name=name, params=rest)

    return run


def available() -> dict[str, Tool]:
    """Every tool the current user has: the built-in ones, then the plugins'."""
    user = users.current()
    return {**BUILTIN, **{k: v for k, v in _plugin_tools(user).items() if k not in BUILTIN}}
