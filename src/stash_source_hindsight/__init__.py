"""A Hindsight memory bank as a Stash source, in two folders:

- ``pages/``: one file for each knowledge page, in the folders of the page tree.
- ``memories/``: the observation tree of the bank, its observations grouped by
  topic, in the folders that the server gives.

The calls and the shape of a session write-back copy the Hindsight
coding-agents plugin (``hindsight-integrations/coding-agents/src/core/``).
"""

import itertools
import json
import posixpath
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Dict, List, Optional, Tuple

from ._sdk import Failure, Plugin, Record

CLOUD = "https://api.hindsight.vectorize.io"
PAGES = "pages"
MEMORIES = "memories"

# One download of the bank answers list, get, and search for this long. A
# Stash refresh fetches each cached file again in one round, so one download
# answers the whole round.
COPY_FOR = 60.0
# A file that the download does not have makes a new download, but not within
# this time of the last one: then the file is gone.
FRESH_AFTER = 5.0
SEARCH_MAX = 50
START_FILES = 100
TIMEOUT = 30
# From this version the server drops a retain whose operation_id it has
# already applied, so an append that comes again is not stored twice.
MIN_IDEMPOTENT_RETAIN = (0, 8, 6)
OPERATIONS = uuid.UUID("6f1d1b8e-3c55-4a8e-9d0a-5b1c2e7f4a10")

# The DEFAULT_RETAIN_CONTEXT of the coding-agents plugin, word for word.
RETAIN_CONTEXT = (
    "conversation between the user and you (the coding agent): user turns are the user's "
    "words and decisions, assistant turns are yours. When an assistant turn says something "
    'is fixed, passes or works, record it as the agent\'s claim ("the agent reported X '
    'fixed"), not as an established fact.'
)

plugin = Plugin(
    "hindsight",
    description=(
        "`pages/` holds the knowledge pages of the Hindsight bank: each page answers one "
        "question about the project, and Hindsight keeps it current. `memories/` holds every "
        "observation of the bank, grouped by topic, with an index for each folder. "
        "Search finds pages by meaning and by keyword, and memory files by their words, "
        "also the ones that are new since the mount started."
    ),
)


class Bank:
    """One bank of one server, and the last download of its files."""

    def __init__(self, url: str, bank: str, key: Optional[str], actor: str):
        self.server = url.rstrip("/")
        self.base = f"{self.server}/v1/default/banks/{urllib.parse.quote(bank, safe='')}"
        self.bank = bank
        self.key = key
        self.actor = actor
        self.legacy = False  # The server serves pages under /knowledge-base.
        self.lock = threading.Lock()
        self.copy: Optional[Tuple[float, Dict[str, Record]]] = None
        self.appends: Optional[bool] = None
        self.fresh_after = FRESH_AFTER

    def call(self, url: str, body: Any = None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        request = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as answer:
                return json.load(answer)
        except urllib.error.HTTPError as error:
            raise failure(error.code, url) from None
        except TimeoutError:
            raise Failure.timeout(f"Hindsight did not answer {url} in {TIMEOUT}s") from None
        except urllib.error.URLError as error:
            raise Failure.unavailable(f"Hindsight at {url}: {error.reason}") from None

    def pages_call(self, sub: str, query: Optional[Dict[str, str]] = None) -> Any:
        """The answer of a page call, or None when neither path has it, as for
        a bank that does not exist yet. It tries the known paths first, so a
        server that is upgraded while the plugin runs is found again."""
        suffix = "?" + urllib.parse.urlencode(query) if query else ""
        for legacy in (self.legacy, not self.legacy):
            prefix = "knowledge-base/" if legacy else "pages/"
            page = "pages/" if legacy and sub not in ("tree", "export", "search") else ""
            try:
                answer = self.call(f"{self.base}/{prefix}{page}{urllib.parse.quote(sub)}{suffix}")
            except Failure as error:
                if error.kind == "not_found":
                    continue
                raise
            self.legacy = legacy
            return answer
        return None

    def files(self, fresh: bool = False) -> Dict[str, Record]:
        """Each file of the bank by id, from the last download while it is
        younger than COPY_FOR, or from a new one. ``fresh`` downloads again
        unless the last download is younger than FRESH_AFTER."""
        with self.lock:
            if self.copy and time.monotonic() - self.copy[0] < (
                self.fresh_after if fresh else COPY_FOR
            ):
                return self.copy[1]
            records = self.pages() + self.observation_tree()
            self.copy = (time.monotonic(), {record.id: record for record in records})
            return self.copy[1]

    def pages(self) -> List[Record]:
        tree = self.pages_call("tree")
        if tree is None:
            return []
        nodes: List[Tuple[Dict[str, Any], str]] = []
        walk(tree.get("roots") or [], PAGES, nodes)
        bodies = self.bodies(nodes)
        return [
            Record(
                id=node["id"],
                body=bodies[node["id"]],
                dir=folder,
                name=f"{slug(node['name'])}.md",
                updated_at=node.get("timestamp"),
            )
            for node, folder in nodes
            if node["id"] in bodies
        ]

    def bodies(self, nodes: List[Tuple[Dict[str, Any], str]]) -> Dict[str, str]:
        """The body of each page, by id: from the export bundle, or on a
        server with no export, from a read of each page."""
        export = self.pages_call("export")
        if export is not None:
            return {
                f["path"][: -len(".md")]: without_front_matter(f.get("content") or "")
                for f in export.get("files") or []
                if f.get("path", "").endswith(".md")
                and f["path"] != "index.md"
                and not f["path"].endswith(".log.md")
            }
        bodies = {}
        for node, _ in nodes:
            page = self.pages_call(node["id"])
            if page is not None:
                body = page.get("body") or ""
                bodies[node["id"]] = body if body.strip() else page.get("markdown") or ""
        return bodies

    def observation_tree(self) -> List[Record]:
        """Each file of the observation tree, under ``memories/``. A server from
        before the observation tree, and a bank that does not exist yet, have
        none."""
        try:
            tree = self.call(f"{self.base}/observations/tree")
        except Failure as error:
            if error.kind == "not_found":
                return []
            raise
        records: List[Record] = []
        tree_records(tree, records)
        return records

    def can_append(self) -> bool:
        """Whether a session can be one document that each batch appends to.
        A transient failure of a probe raises, so the batch waits for a
        definite answer: a guess would write the batch in the other mode on
        its retry, and the bank would store it two times."""
        if self.appends is None:
            self.appends = self.idempotent_retain() and self.keeps_document_text()
        return self.appends

    def idempotent_retain(self) -> bool:
        try:
            version = self.call(f"{self.server}/v1/version").get("api_version") or ""
        except Failure as error:
            if error.kind in TRANSIENT:
                raise
            return False
        parts = re.split(r"[.+-]", version)[:3]
        if len(parts) < 3 or not all(part.isdigit() for part in parts):
            return False
        return tuple(int(part) for part in parts) >= MIN_IDEMPOTENT_RETAIN

    def keeps_document_text(self) -> bool:
        """Only an explicit ``store_document_text: false`` says no."""
        try:
            config = self.call(f"{self.base}/config")
        except Failure as error:
            if error.kind in TRANSIENT:
                raise
            return True
        return (config.get("config") or {}).get("store_document_text") is not False


TRANSIENT = ("throttled", "unavailable", "timeout")


def failure(status: int, url: str) -> Failure:
    message = f"Hindsight answered HTTP {status} for {url}"
    if status == 404:
        return Failure.not_found(message)
    if status in (401, 403):
        return Failure.access_denied(message)
    if status == 429:
        return Failure.throttled(message)
    if status >= 500:
        return Failure.unavailable(message)
    return Failure.validation(message)


def without_front_matter(markdown: str) -> str:
    if markdown.startswith("---\n") and "\n---\n" in markdown[4:]:
        return markdown[4:].split("\n---\n", 1)[1].lstrip("\n")
    return markdown


def walk(nodes: List[Dict[str, Any]], folder: str, pages: List[Tuple[Dict[str, Any], str]]):
    """Each page of ``nodes``, with its folder below ``folder``. A folder name
    is lowercase, so two that differ by case are one folder on a disk that
    ignores case, and a ``/`` in it becomes ``-``, so it does not add a level.
    A folder that cannot be a path is left out, with what is in it."""
    for node in nodes:
        if not node.get("id") or not node.get("name"):
            continue
        if node.get("kind") == "folder":
            name = node["name"].lower().replace("/", "-")
            if name.strip(".") and name == name.strip():
                walk(node.get("children") or [], f"{folder}/{name}", pages)
            else:
                print(f"Hindsight page folder {node['name']!r} is left out")
            continue
        if node.get("kind") == "page":
            pages.append((node, folder))
        walk(node.get("children") or [], folder, pages)


def tree_records(tree: Dict[str, Any], records: List[Record]):
    for f in tree.get("files") or []:
        path = f.get("path") or ""
        if not path.endswith(".md") or ".." in path.split("/") or path.startswith("/"):
            print(f"Hindsight memory file {path!r} is left out")
            continue
        parent, name = posixpath.split(path)
        times = [o.get("updated_at") or o.get("mentioned_at") for o in f.get("observations") or []]
        records.append(
            Record(
                id=f"{MEMORIES}/{path}",
                body=relink(f.get("content") or "", parent),
                dir=posixpath.join(MEMORIES, parent).rstrip("/"),
                name=name,
                updated_at=max((t for t in times if t), default=None),
            )
        )
    for inner in tree.get("folders") or []:
        tree_records(inner, records)


ROOT_LINK = re.compile(r"\]\((/[^)\s]+\.md)\)")


def relink(text: str, folder: str) -> str:
    """Each link of the tree from its root (``/misc.md``), relative to
    ``folder``: a server before vectorize-io/hindsight#6580 links from the
    root of the tree, which in a mount is the root of the disk."""

    def link(m: "re.Match[str]") -> str:
        path = posixpath.relpath(m.group(1), "/" + folder)
        return f"]({path if path.startswith('../') else './' + path})"

    return ROOT_LINK.sub(link, text)


def slug(text: str) -> str:
    """A file name for a page title, such as ``deploying-kestrel``."""
    composed = unicodedata.normalize("NFC", text)[:64].lower()
    return re.sub(r"[^a-z0-9]+", "-", composed).strip("-") or "untitled"


def in_scope(folder: str, scope: Any) -> bool:
    if not scope or scope == "all":
        return True
    if "exact" in scope:
        return folder == scope["exact"]
    top = scope["subtree"].strip("/")
    return not top or folder == top or folder.startswith(top + "/")


def reaches_pages(scope: Any) -> bool:
    """Whether ``scope`` and ``pages/`` have a folder in common."""
    if not scope or scope == "all":
        return True
    folder = scope.get("exact") or scope.get("subtree", "").strip("/")
    return in_scope(folder, {"subtree": PAGES}) or ("subtree" in scope and not folder)


def refuse(filters: Any):
    if filters:
        raise Failure.unsupported("Hindsight files have no metadata to filter on")


@plugin.initialize
def start(settings: Dict[str, Any], env: Dict[str, str]) -> Bank:
    bank = str(settings.get("bank") or "").strip()
    if not bank:
        raise Failure.validation("settings.bank is required: the id of the memory bank")
    url = str(settings.get("url") or CLOUD)
    host = urllib.parse.urlparse(url).hostname or ""
    if not url.startswith("https://") and host not in ("localhost", "127.0.0.1", "::1"):
        raise Failure.validation(f"settings.url {url} must be https, except on this machine")
    key = env.get("HINDSIGHT_API_KEY", "").strip() or None
    return Bank(url, bank, key, str(settings.get("actor") or "stash"))


@plugin.plan
def plan(bank: Bank, replays: Any) -> Dict[str, Any]:
    return {
        "directories": [PAGES, MEMORIES],
        "steps": [
            {"list": {"limit": START_FILES, "scope": {"subtree": root}}}
            for root in (PAGES, MEMORIES)
        ],
    }


@plugin.list
def list_files(bank: Bank, cursor: Optional[str], limit: Optional[int], scope=None, filters=None):
    refuse(filters)
    files = [r for r in bank.files().values() if in_scope(r.dir, scope)]
    first = int(cursor or 0)
    last = first + (limit or START_FILES)
    return files[first:last], (str(last) if last < len(files) else None)


@plugin.get
def get_file(bank: Bank, id: str) -> Optional[Record]:
    return bank.files().get(id) or bank.files(fresh=True).get(id)


@plugin.search
def search(bank: Bank, query: str, limit: Optional[int], scope=None, filters=None):
    """The pages that Hindsight ranks, and the files of ``memories/`` that
    hold the words of the query, in turns. The scores of the two do not
    compare, so each keeps its own order."""
    refuse(filters)
    limit = min(limit or 10, SEARCH_MAX)
    pages, memories = page_hits(bank, query, limit, scope), memory_hits(bank, query, scope)
    turns = [hit for pair in itertools.zip_longest(pages, memories) for hit in pair if hit]
    return turns[:limit]


def page_hits(bank: Bank, query: str, limit: int, scope: Any) -> List[Tuple[Record, Any]]:
    if not reaches_pages(scope):
        return []
    hits = bank.pages_call("search", {"q": query, "limit": str(limit)})
    if hits is None:
        return []
    results = hits.get("results") or []
    files = bank.files()
    if any(hit.get("id") not in files for hit in results):
        files = bank.files(fresh=True)  # A page that is newer than the copy.
    # shortcut: the scope applies after Hindsight ranks, so a folder can get
    # fewer than `limit` hits; send the folder when page search takes one.
    return [
        (files[hit["id"]], hit.get("score"))
        for hit in results
        if hit.get("id") in files and in_scope(files[hit["id"]].dir, scope)
    ]


def memory_hits(bank: Bank, query: str, scope: Any) -> List[Tuple[Record, float]]:
    """The files of ``memories/`` that hold a word of the query, by the share
    of its words that they hold. A topic that is new since the mount started
    shows in the mount this way."""
    words = set(re.findall(r"\w{3,}", query.lower()))
    hits = []
    for record in bank.files().values() if words else ():
        if record.dir.split("/")[0] != MEMORIES or not in_scope(record.dir, scope):
            continue
        text = record.body.lower()
        share = sum(word in text for word in words) / len(words)
        if share:
            hits.append((record, round(share, 2)))
    # ponytail: substring match over the copy; use Hindsight recall when it
    # can answer with observation files.
    return sorted(hits, key=lambda hit: hit[1], reverse=True)


@plugin.ingest
def ingest(bank: Bank, token: str, session: str, turns: List[Dict[str, Any]]) -> str:
    """One retain of the batch, as the coding-agents plugin writes a session:
    a JSONL transcript under the ``conversation`` strategy. On a server that
    drops a repeated operation_id, a session is one document that each batch
    appends to; on another, each batch is its own document. A retry sends the
    same operation_id, so the server stores the batch once."""
    append = bank.can_append()
    document = f"stash::{session}" if append else f"stash::{session}::{token}"
    start = min((turn["at"] for turn in turns if turn.get("at")), default=None)
    # shortcut: each append starts with the REF-ID line, because the plugin
    # cannot tell the first batch of a session.
    lines = [{"role": "system", "content": f"REF-ID: {document}", "timestamp": start}] + [
        {"role": turn["role"], "content": turn["text"], "timestamp": turn.get("at")}
        for turn in turns
    ]
    item: Dict[str, Any] = {
        "content": "\n".join(json.dumps(line) for line in lines),
        "context": RETAIN_CONTEXT,
        "document_id": document,
        "tags": ["source:chat", "harness:stash", f"actor:{bank.actor}"],
        "strategy": "conversation",
        "observation_scopes": "shared",
        "metadata": {
            "source": "chat",
            "session_id": session,
            "ref_id": document,
            "harness": "stash",
            "actor": bank.actor,
        },
    }
    if start:
        item["timestamp"] = start
    if append:
        item["update_mode"] = "append"
    mode = "append" if append else "replace"
    operation = uuid.uuid5(OPERATIONS, f"{bank.bank}\0{bank.actor}\0{token}\0{mode}")
    bank.call(
        f"{bank.base}/memories",
        {"items": [item], "async": True, "operation_id": str(operation)},
    )
    return document


main = plugin.run
