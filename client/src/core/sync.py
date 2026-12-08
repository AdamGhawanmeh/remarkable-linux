"""Cloud sync engine for the reMarkable sync v3/v4 hash tree: download and commit.

Protocol (ARCHITECTURE.md §3.3; observed endpoints/keys, index layout as used by
existing open-source clients):

    GET /sync/v4/root            -> {"hash", "generation", "schemaVersion", ...}
                                    (404 -> /sync/v3/root; both 404 -> empty account)
    GET /sync/v3/files/{hash}    -> content-addressed blob; the request MUST carry
                                    `rm-filename: <name>` (root.docSchema for the root
                                    index, <id>.docSchema for a document index, the
                                    index entry name for files) or the server answers
                                    400 "unexpected 'rm-filename' http header"
    PUT /sync/v3/files/{hash}    <- blob upload, with rm-filename and
                                    `x-goog-hash: crc32c=<base64>` (the server checks
                                    it: "invalid checksum")
    PUT /sync/v3/root            <- {"generation": <the one the change is based on>,
                                    "hash": <new root index>} -> {"hash", "generation"}.
                                    The app commits here (upload-roothash-job.cpp);
                                    /sync/v4/root only appears in the download job.
                                    A stale generation is refused as a failed
                                    precondition (412; 409 handled the same way).

The root hash names a *root index*; each line names a *document index*; each
document index lists the document's files (`<id>.metadata`, `<id>.content`,
`<id>/<page>.rm`, `<id>.pdf`, ...). Index text format:

    3                                       schema 3
    <hash>:<type>:<id>:<subfiles>:<size>    one line per entry

    4                                       schema 4: same, plus a header line
    0:<id or .>:<count>:<total size>

There is no zip download in this API (the legacy /document-storage zip API is
not used by this app). Blobs are cached by hash in
~/.cache/remarkable-linux/blobs/, and documents are materialised to
~/.cache/remarkable-linux/documents/<id>/ or exported as a `.rmdoc` zip.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import logging
import os
import shutil
import socket
import tempfile
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable

from .auth import AuthClient, HttpResponse
from .config import atomic_write_json, cache_dir, ensure_private_dir, read_json
from viewer import rm_select, rm_stroke
from viewer.rm_parser import Color, Tool

from .edits import (EditError, ImageDelete, ImageInsert, ImageRestore, ImageTransform, ItemsTransform, PageAdd,
                    PageCopy, PageDelete, PageImport, PageMove, PageTemplate, PendingEdits, STROKE_EDITS, StrokePaste, StrokeAdd, StrokeDelete, StrokeErase, StrokeRestore,
                    TextEdit, ToolSettings, LAYER_EDITS, SceneFlags, AnchoredGroupAdd, AnchorSet,
                    document_files)
from .models import (COLLECTION_TYPE, DOCUMENT_TYPE, ROOT_ID, TRASH_ID, Content, Document,
                     UnsupportedFormatError, check_format, DocumentTree, FileType, Metadata, Node, json_bytes, make_node, ms_timestamp,
                     new_document_content, new_folder_content, new_metadata)

log = logging.getLogger("rm.sync")

ROOT_V4_PATH = "/sync/v4/root"
ROOT_V3_PATH = "/sync/v3/root"
FILES_PATH = "/sync/v3/files/"
FILENAME_HEADER = "rm-filename"
ROOT_INDEX_NAME = "root.docSchema"
MISSING_PATH = "/sync/v3/missing"
SUCCESS_STATUSES = tuple(range(200, 300))      # blob PUT replies that count as stored
CHECK_FILES_PATH = "/sync/v3/check-files"
# 3.29's DeletedImmutableAction enum (table 0x141011bc0), index = its value; and the
# ReasonForRequest enum (table 0x141018b88) of the check-files request.
DELETED_IMMUTABLE_ACTIONS = ("None", "FailEntry", "Rollback", "ReDownload")
REQUEST_REASONS = ("Other", "Logout", "Archive")
IMMUTABLE_SUFFIXES = (".pdf", ".epub")

ROOT_ENTRY_TYPE = "80000000"   # root index rows, documents and folders alike
FILE_ENTRY_TYPE = "0"          # document index rows
CONFLICT_STATUSES = (409, 412)
COMMIT_ATTEMPTS = 1 + 3        # first try, then up to 3 retries after a conflict
IMPORT_TYPES = {".pdf": FileType.PDF, ".epub": FileType.EPUB}

DEFAULT_NETWORK_JOBS = 8
NETWORK_RETRIES = 3          # extra attempts after the first, for transient failures
MAX_RETRY_DELAY = 30.0
STATE_FILE = "state.json"


class SyncError(Exception):
    """A sync request failed or returned unusable data."""


class UnsupportedProtocolError(SyncError):
    """The cloud asks for a sync protocol this client does not speak (the generation-tree
    API, /gentree/v1/, that reMarkable.exe 3.29 also has, or an index schema other than 3
    and 4): nothing is read or written rather than syncing blindly."""


# Index schemas this client reads and writes (hashOfHashesV3, hashOfSchemaV4).
SUPPORTED_SCHEMAS = (3, 4)
PROTOCOL_REFUSAL = ("Your reMarkable account uses a newer sync protocol than this app supports. "
                    "Nothing was synced: update the app.")


def _mentions(value: Any, word: str) -> bool:
    """Whether `word` appears (any case) in a JSON value's keys or strings."""
    if isinstance(value, str):
        return word in value.lower()
    if isinstance(value, dict):
        return any(_mentions(k, word) or _mentions(v, word) for k, v in value.items())
    if isinstance(value, list):
        return any(_mentions(v, word) for v in value)
    return False


def protocol_refusal(reply: Any) -> str:
    """Why a root or discovery reply is refused ("" when it is not): it names the
    generation-tree protocol ("gentree", 3.29's rmsync::gentree), or its root says an
    index schema this client does not handle. What makes 3.29 choose gentree for an
    account is not known (ARCHITECTURE.md 3.3), so any mention of it stops the sync."""
    if _mentions(reply, "gentree"):
        return f"{PROTOCOL_REFUSAL} (the cloud asked for the generation-tree protocol)"
    if isinstance(reply, dict) and reply.get("schemaVersion") is not None:
        try:
            schema = int(reply["schemaVersion"])
        except (TypeError, ValueError):
            return f"{PROTOCOL_REFUSAL} (unreadable schemaVersion {reply['schemaVersion']!r})"
        if schema not in SUPPORTED_SCHEMAS:
            return f"{PROTOCOL_REFUSAL} (index schema {schema})"
    return ""


class IntegrityError(SyncError):
    """A downloaded blob does not match its content hash."""


class NotCachedError(SyncError):
    """A blob was needed while working from the cache only, and is not cached."""


class NetworkError(SyncError):
    """No usable answer from the cloud after the retries: no network, the cloud down or
    throttling. Nothing was changed by the request; trying again later is safe."""


class ConflictError(SyncError):
    """The cloud kept changing under a commit (another device syncing meanwhile)."""


class SyncStatus(str, Enum):
    NOT_DOWNLOADED = "not_downloaded"   # metadata known, files not fetched
    SYNCED = "synced"                   # local copy matches the remote version
    OUTDATED = "outdated"               # remote changed since the local copy
    LOCAL_MODIFIED = "local_modified"   # local files edited since download
    ENTRY_FAILED = "entry-failed"       # an immutable file went missing and the cloud's action fails the entry
    REMOVED_REMOTE = "removed_remote"   # gone from the cloud, still cached locally


def _now(clock: Callable[[], float]) -> str:
    return datetime.fromtimestamp(clock(), tz=timezone.utc).isoformat()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ------------------------------------------------------------------- root/index

def parse_deleted_immutable_action(value: Any) -> str | None:
    """A root reply's deletedImmutableAction as its canonical name: a string equal to
    one of DELETED_IMMUTABLE_ACTIONS, ASCII case-insensitively (as 3.29 compares it);
    anything else is logged and None."""
    if isinstance(value, str) and value.isascii():
        for name in DELETED_IMMUTABLE_ACTIONS:
            if len(value) == len(name) and value.lower() == name.lower():
                return name
    log.warning("Unable to parse DeletedImmutableAction from JSON: %r", value)
    return None


_HEX = set("0123456789abcdefABCDEF")


def parse_missing_hashes(body: bytes) -> set[str]:
    """The hashes of a GET /sync/v3/missing reply ({"hashes": [...]}), lowercase. Items
    that are not 64-character hex strings are logged and skipped; the all-zero hash is
    dropped (parseMissingHashes, 3.29)."""
    try:
        raw = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as err:
        raise SyncError(f"JSON parse error {err} in download missing hashes") from err
    if not isinstance(raw, dict) or not isinstance(raw.get("hashes"), list):
        raise SyncError("JSON parse error: no \"hashes\" array in download missing hashes")
    out: set[str] = set()
    for item in raw["hashes"]:
        if not isinstance(item, str) or len(item) != 64 or not set(item) <= _HEX:
            log.warning("Failed to parse missing hash from server: %r", item)
            continue
        if item.strip("0"):
            out.add(item.lower())
    return out


@dataclass
class RootInfo:
    hash: str
    generation: int
    schema_version: int = 3
    has_missing_hashes: bool = False
    max_network_jobs: int | None = None
    deleted_immutable_action: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def is_empty(self) -> bool:
        return not self.hash

    @classmethod
    def parse(cls, body: bytes) -> "RootInfo":
        try:
            raw = json.loads(body)
        except json.JSONDecodeError as err:
            raise SyncError(f"JSON parse error in root hash reply: {err}") from err
        if not isinstance(raw, dict):
            raise SyncError("root hash reply is not a JSON object")
        root_hash = raw.get("hash", "")
        if not isinstance(root_hash, str):
            raise SyncError("hash value is not a string in root hash reply")
        try:
            generation = int(raw.get("generation", 0))
        except (TypeError, ValueError) as err:
            raise SyncError(f"invalid generation {raw.get('generation')!r}") from err
        refusal = protocol_refusal(raw)
        if refusal:
            raise UnsupportedProtocolError(refusal)
        jobs = raw.get("maxNetworkJobs")
        action = parse_deleted_immutable_action(raw["deletedImmutableAction"]) \
            if "deletedImmutableAction" in raw else None
        return cls(
            hash=root_hash,
            generation=generation,
            schema_version=int(raw.get("schemaVersion") or 3),
            has_missing_hashes=bool(raw.get("hasMissingHashes", False)),
            max_network_jobs=int(jobs) if isinstance(jobs, int) and jobs > 0 else None,
            deleted_immutable_action=action,
            raw=raw,
        )


@dataclass(frozen=True)
class IndexEntry:
    hash: str
    type: str
    id: str
    subfiles: int
    size: int


@dataclass
class Index:
    schema: int
    entries: list[IndexEntry]


def parse_index(data: bytes) -> Index:
    lines = [ln for ln in data.decode("utf-8").splitlines() if ln.strip()]
    if not lines:
        raise SyncError("empty index file")
    try:
        schema = int(lines[0])
    except ValueError as err:
        raise SyncError(f"bad index schema line {lines[0]!r}") from err
    if schema not in (3, 4):
        raise SyncError(f"unsupported index schema {schema}")
    body = lines[1:]
    if schema == 4 and body and len(body[0].split(":")) == 4:
        body = body[1:]  # header: 0:<id>:<count>:<size>
    entries = []
    for line in body:
        parts = line.split(":")
        if len(parts) != 5:
            raise SyncError(f"malformed index line {line!r}")
        h, typ, ident, sub, size = parts
        if len(h) != 64:
            raise SyncError(f"bad hash in index line {line!r}")
        try:
            entries.append(IndexEntry(h, typ, ident, int(sub), int(size)))
        except ValueError as err:
            raise SyncError(f"malformed index line {line!r}") from err
    return Index(schema, entries)


def index_hash_matches(data: bytes, expected: str) -> bool:
    """True if an index blob matches `expected` under either schema's hashing.

    Schema 4 hashes the index file itself; schema 3 hashes the concatenated child
    hashes sorted by entry id ("hashOfHashesV3").
    """
    if sha256_hex(data) == expected:
        return True
    try:
        entries = parse_index(data).entries
    except SyncError:
        return False
    joined = b"".join(bytes.fromhex(e.hash) for e in sorted(entries, key=lambda e: e.id))
    return sha256_hex(joined) == expected


def build_index(schema: int, entries: Iterable[IndexEntry], header_id: str = ".") -> tuple[str, bytes]:
    """Serialise an index; returns (hash, data) under the schema's hashing rule.

    Rows are sorted by id, which is also the order schema 3 hashes them in.
    """
    rows = sorted(entries, key=lambda e: e.id)
    lines = [str(schema)]
    if schema == 4:
        lines.append(f"0:{header_id}:{len(rows)}:{sum(e.size for e in rows)}")
    lines += [f"{e.hash}:{e.type}:{e.id}:{e.subfiles}:{e.size}" for e in rows]
    data = ("\n".join(lines) + "\n").encode()
    if schema == 4:
        return sha256_hex(data), data
    return sha256_hex(b"".join(bytes.fromhex(e.hash) for e in rows)), data


def file_entry(name: str, data: bytes) -> IndexEntry:
    return IndexEntry(sha256_hex(data), FILE_ENTRY_TYPE, name, 0, len(data))


def opened_lww(existing: Any, opened_ms: int) -> str:
    """The .metadata lastOpened to write when the document was opened at `opened_ms`
    and the metadata has `existing`: the later of the two (as a last-writer-wins value
    keeps it), so that saving where a document was left never puts its lastOpened back
    behind a later opening on another device. `existing` unreadable or missing: ours."""
    try:
        before = int(str(existing))
    except (TypeError, ValueError):
        before = 0
    return str(max(before, int(opened_ms)))


# ------------------------------------------------------------------- checksums

def _crc32c_table() -> list[int]:
    table = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ 0x82F63B78 if c & 1 else c >> 1
        table.append(c)
    return table


_CRC32C_TABLE = _crc32c_table()


def _crc32c_python(data: bytes) -> int:
    crc, table = 0xFFFFFFFF, _CRC32C_TABLE
    for b in data:
        crc = table[(crc ^ b) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


def _crc32c_kernel(data: bytes) -> int:
    """CRC-32C from the Linux kernel crypto API (about 100× the Python loop)."""
    with socket.socket(socket.AF_ALG, socket.SOCK_SEQPACKET, 0) as alg:
        alg.bind(("hash", "crc32c"))
        op, _ = alg.accept()
        with op:
            view, chunk = memoryview(data), 1 << 16
            for start in range(0, max(len(view), 1), chunk):
                last = start + chunk >= len(view)
                op.send(view[start:start + chunk], 0 if last else socket.MSG_MORE)
            return int.from_bytes(op.recv(4), "little")


def crc32c(data: bytes) -> int:
    """CRC-32C (Castagnoli), as used by Google Cloud Storage's x-goog-hash."""
    try:
        return _crc32c_kernel(data)
    except (OSError, AttributeError):          # not Linux, or no crc32c in the kernel
        return _crc32c_python(data)


def goog_hash(data: bytes) -> str:
    return "crc32c=" + base64.b64encode(crc32c(data).to_bytes(4, "big")).decode()


# ---------------------------------------------------------------------- imports

def sniff_import(path: Path, data: bytes) -> FileType:
    """The type of a file to import, checked by extension and content."""
    file_type = IMPORT_TYPES.get(path.suffix.lower())
    if file_type is FileType.PDF and b"%PDF-" in data[:1024]:
        return file_type
    if file_type is FileType.EPUB and data[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                if zf.read("mimetype").strip() == b"application/epub+zip":
                    return file_type
        except (zipfile.BadZipFile, KeyError):
            pass
    raise ValueError(f"{path.name} is not a PDF or EPUB file")


def pdf_page_count(data: bytes) -> int:
    """Pages in a PDF, or 0 if unknown (the tablet counts them when it opens it)."""
    try:
        from pypdf import PdfReader
        return len(PdfReader(io.BytesIO(data)).pages)
    except Exception:          # no pypdf, damaged or encrypted file: pypdf raises anything
        return 0


@dataclass
class ItemChange:
    """One item's part of a commit: its complete new file list (None removes the
    item) and the data of files the cloud does not have yet, by hash."""
    id: str
    files: dict[str, IndexEntry] | None
    data: dict[str, bytes] = field(default_factory=dict)


@dataclass
class FileChange:
    """One file an upload adds (old_* None) or replaces."""
    name: str
    size: int
    sha256: str
    old_sha256: str | None
    old_size: int | None


def json_changes(old: Any, new: Any, path: str = "") -> list[tuple[str, Any, Any]]:
    """(field, old value, new value) for each difference between two JSON values; a
    field of an entry of a list of objects with ids reads "pages[id=...].field"."""
    if isinstance(old, dict) and isinstance(new, dict):
        out = []
        for key in sorted(set(old) | set(new)):
            where = f"{path}.{key}" if path else str(key)
            if key not in old:
                out.append((where, None, new[key]))
            elif key not in new:
                out.append((where, old[key], None))
            else:
                out += json_changes(old[key], new[key], where)
        return out
    if isinstance(old, list) and isinstance(new, list) and _by_id(old) is not None and _by_id(new) is not None \
            and (len(old) != len(new) or [e["id"] for e in old] != [e["id"] for e in new]):
        # A list of entries with ids (cPages.pages) whose entries were added or reordered:
        # by id, so that a page added in the middle does not read as every page changed.
        before, after = _by_id(old), _by_id(new)
        out = []
        for key in list(before) + [k for k in after if k not in before]:
            out += json_changes(before.get(key), after.get(key), f"{path}[id={key}]")
        moved = [k for k in after if k in before]
        if [k for k in before if k in after] != moved:
            out.append((f"{path} (order of entries)", None, None))
        return out
    if isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        out = []
        for n, (a, b) in enumerate(zip(old, new)):
            label = f"id={b['id']}" if isinstance(b, dict) and isinstance(a, dict) and a.get("id") == b.get("id") \
                and "id" in b else str(n)
            out += json_changes(a, b, f"{path}[{label}]")
        return out
    return [] if old == new and type(old) is type(new) else [(path, old, new)]


def _by_id(entries: list) -> dict | None:
    """A list of objects with distinct string ids, by id; None for any other list."""
    if not all(isinstance(e, dict) and isinstance(e.get("id"), str) for e in entries):
        return None
    out = {e["id"]: e for e in entries}
    return out if len(out) == len(entries) else None


def _char(ref) -> str:
    if ref is None:
        return "the start"
    return f"char {ref[1]}:{ref[2]}" if ref[0] == "page" else f"char {ref[2]} of edit {ref[1][:8]}"


def describe_text_edit(e) -> str:
    """A text edit in a few words (only its length is shown of what it types)."""
    if e.op == "insert":
        side = "".join(f", {n} {'inside' if v else 'outside'}" for n, v in (("bold", e.bold), ("italic", e.italic))
                       if v is not None)
        return f"type {len(e.text)} characters after {_char(e.first)}{side}"
    if e.op == "style":
        from viewer.rm_parser import ParagraphStyle
        where = "the first paragraph" if e.first is None else f"the paragraph after {_char(e.first)}"
        if e.stored is not None:
            return f"style {where} as stored {tuple(e.stored)}"
        return f"make {where} {ParagraphStyle(e.paragraph).name.lower()}"
    if e.op == "create":
        from viewer.rm_parser import ParagraphStyle
        return f"make a text box (first paragraph {ParagraphStyle(e.paragraph).name.lower()})"
    if e.op == "reinsert":
        what = f"put back {len(e.text)} characters" if e.text else f"put back a format marker ({e.code})"
        return f"{what} after {_char(e.first)} (undo/redo)"
    what = {"delete": "delete", "format": f"make {e.style}", "unformat": f"make not {e.style}",
            "remove": "take away (undo/redo)"}[e.op]
    return f"{what} {_char(e.first)} .. {_char(e.last)}"


def _name(enum, value: int) -> str:
    """A Line::Tool or Line::Color by its name in the app, e.g. Finelinerv2."""
    member = enum.parse(value)
    if member.value < 0:
        return f"{enum.__name__.lower()} {value}"
    return member.name.title().replace("_V2", "v2").replace("_", "")


_ANCHORED_UIDS: set[str] = set()      # anchored groups described so far (their pastes say so)


def describe_edit(e) -> str:
    """One pending edit, as push plans list them."""
    if isinstance(e, TextEdit):
        return f"  text on page {e.page_id}: {describe_text_edit(e)}"
    if isinstance(e, PageAdd):
        return f"  add page {e.new_id} (template {e.template!r}) at {e.index}, after page {e.after or '(front)'}"
    if isinstance(e, PageCopy):
        pairs = ", ".join(f"{s} -> {n}" for s, n in zip(e.sources, e.new_ids))
        return f"  duplicate pages {pairs}\n    at {e.index}, after page {e.after or '(front)'}"
    if isinstance(e, PageImport):
        pairs = ", ".join(f"{s} -> {n}" for s, n in zip(e.sources, e.new_ids))
        count = sum(len(p) for p in e.files)
        return (f"  pages copied in from document {e.source_doc}: {pairs}\n    at {e.index}, after page "
                f"{e.after or '(front)'} (no PDF page; {count} page file(s) as they were when copied)")
    if isinstance(e, PageMove):
        return f"  move pages {', '.join(e.pages)}\n    to {e.index}, after page {e.after or '(front)'}"
    if isinstance(e, PageDelete):
        return (f"  delete pages {', '.join(e.pages)}\n    (if no page is left: new \"Blank\" page {e.blank_id})")
    if isinstance(e, PageTemplate):
        return f"  template of page {e.page}: {e.template!r} (written only if the page has another)"
    if isinstance(e, (StrokeAdd, StrokeErase)):
        points = rm_stroke.unpack_points(bytes.fromhex(e.points))
        xs, ys = [p.x for p in points], [p.y for p in points]
        where = f"x {min(xs):.1f}..{max(xs):.1f}, y {min(ys):.1f}..{max(ys):.1f} (scene units, x 0 = page centre)"
        if isinstance(e, StrokeErase):
            what = "eraser" if e.tool == rm_stroke.ERASER else "erase-area outline"
            wide = f", {points[0].width / 4:g} wide" if e.tool == rm_stroke.ERASER else ""
            return (f"  erase on page {e.page_id}: {what} of {len(points)} points{wide}\n"
                    f"    over {where}\n"
                    f"    strokes it touches are deleted, what is left of them put back as new strokes")
        return f"  stroke on page {e.page_id}: {_pen(e)}, {len(points)} points\n    drawn over {where}"
    if isinstance(e, StrokeDelete):
        return f"  delete {len(e.items)} stroke{'s' if len(e.items) != 1 else ''} on page {e.page_id}"
    if isinstance(e, StrokeRestore):
        line = e.line()
        return (f"  put back a stroke on page {e.page_id} (undo/redo): {_name(Tool, line.tool)}, "
                f"{line.count} points")
    if isinstance(e, StrokePaste):
        into = " into an anchored group" if e.layer is not None and e.layer[0] == "edit" and \
            str(e.layer[1]) in _ANCHORED_UIDS else ""
        return f"  paste {len(e.values)} stroke{'s' if len(e.values) != 1 else ''}{into} on page {e.page_id}"
    if isinstance(e, AnchoredGroupAdd):
        _ANCHORED_UIDS.add(e.uid)
        what = {1: "bidirectional", 2: "vertical"}.get(e.anchor_type, str(e.anchor_type))
        return f"  group anchored to the typed text ({what}, origin x {e.origin_x:g}) on page {e.page_id}"
    if isinstance(e, AnchorSet):
        return f"  anchored group set on page {e.page_id} (undo/redo of a stroke or an eraser on typed text)"
    if isinstance(e, ItemsTransform):
        m = e.matrix
        what = "move" if rm_select.is_translation(m) else "move/scale/turn"
        return (f"  {what} {len(e.items)} selected item{'s' if len(e.items) != 1 else ''} on page {e.page_id}\n"
                f"    by [{', '.join(f'{v:g}' for v in m)}] (m11 m12 m21 m22 dx dy)")
    if isinstance(e, ToolSettings):
        return "  pen settings: " + ", ".join(f"{k} = {v}" for k, v in e.values)
    if isinstance(e, ImageDelete):
        return f"  delete image {e.key} on page {e.page_id}"
    if isinstance(e, ImageRestore):
        return f"  put back image {e.key} on page {e.page_id} (undo/redo)"
    if isinstance(e, SceneFlags):
        parts = []
        if e.current_layer is not None:
            parts.append(f"current layer {e.current_layer}")
        if e.background_visible is not None:
            parts.append(f"template {'shown' if e.background_visible else 'hidden'}")
        if e.root_document_visible is not None:
            parts.append(f"typed text {'shown' if e.root_document_visible else 'hidden'}")
        if e.paper_size is not None:
            parts.append(f"paper size {e.paper_size[0]:g} x {e.paper_size[1]:g}")
        return f"  page {e.page_id}: {', '.join(parts)}"
    if isinstance(e, LAYER_EDITS):
        what = type(e).__name__.removeprefix("Layer").lower() or "change"
        return f"  layer {what} on page {e.page_id}"
    xs, ys = [v[0] for v in e.vertices], [v[1] for v in e.vertices]
    where = f"x {min(xs):g}..{max(xs):g}, y {min(ys):g}..{max(ys):g} (scene units, x 0 = page centre)"
    if isinstance(e, ImageTransform):
        return f"  move/resize image {e.key} on page {e.page_id}\n    to {where}"
    return (f"  image on page {e.page_id}\n"
            f"    file {e.file_name}  ({e.size} bytes, sha256 {e.sha256[:12]}…), images-table key {e.key}\n"
            f"    placed {where}")


def _pen(e: StrokeAdd) -> str:
    colour = f"ARGB {e.argb:08x}" if e.color == rm_stroke.COLOR_ARGB else _name(Color, e.color)
    return f"{_name(Tool, e.tool)}, {colour}, size {e.thickness:g}"


def _extent(edits) -> str:
    points = [p for e in edits for p in rm_stroke.unpack_points(bytes.fromhex(e.points))]
    xs, ys = [p.x for p in points], [p.y for p in points]
    return f"x {min(xs):.1f}..{max(xs):.1f}, y {min(ys):.1f}..{max(ys):.1f} (scene units, x 0 = page centre)"


def describe_edits(edits) -> list[str]:
    """The pending edits as push plans list them: one entry each, in order, but strokes
    drawn one after the other on a page, and eraser passes likewise, summed up in one."""
    out, at = [], 0
    while at < len(edits):
        e, end = edits[at], at + 1
        if isinstance(e, (StrokeAdd, StrokeErase)):
            while end < len(edits) and type(edits[end]) is type(e) and edits[end].page_id == e.page_id:
                end += 1
        run = edits[at:end]
        at = end
        if len(run) == 1:
            out.append(describe_edit(e))
        elif isinstance(e, StrokeAdd):
            pens: dict[str, int] = {}
            for stroke in run:
                pens[_pen(stroke)] = pens.get(_pen(stroke), 0) + 1
            points = sum(len(stroke.points) // (2 * rm_stroke.POINT.size) for stroke in run)
            out.append(f"  {len(run)} strokes on page {e.page_id}, {points} points\n"
                       + "".join(f"    {count} x {pen}\n" for pen, count in pens.items())
                       + f"    drawn over {_extent(run)}")
        else:
            out.append(f"  {len(run)} eraser passes on page {e.page_id}\n    over {_extent(run)}\n"
                       f"    strokes they touch are deleted, what is left of them put back as new strokes")
    return out


def stroke_changes(old: bytes | None, new: bytes | None) -> tuple[int, int, int, int] | None:
    """What edits do to a page's strokes: (live before, live after, deleted, new); None
    when a page cannot be read."""
    try:
        before = {x.item for x in rm_stroke.strokes(old)}
        after = {x.item for x in rm_stroke.strokes(new)}
    except (ValueError, KeyError, IndexError):
        return None
    return len(before), len(after), len(before - after), len(after - before)


@dataclass
class PushPlan:
    """What uploading a document's pending edits would send (SyncClient.push_plan)."""
    doc_id: str
    edits: list  # core.edits.Edit
    generation: int                 # of the cached root the plan was worked out from
    root_hash: str
    schema: int
    files: list[FileChange]         # document files to upload, in upload order
    fields: dict[str, list[tuple[str, Any, Any]]]    # .content/.metadata: (field, old, new)
    index_hash: str                 # the document's new index (<id>.docSchema)
    index_data: bytes
    old_index_hash: str
    trashed: bool
    removed: list[FileChange] = field(default_factory=list)     # files the document no longer has
    # page file -> its live strokes (before, after, deleted, new), when strokes were drawn or erased
    strokes: dict[str, tuple[int, int, int, int]] = field(default_factory=dict)

    def describe(self) -> str:
        lines = [f"Document  {self.doc_id}" + ("   (IN THE TRASH: the upload would be refused)" if self.trashed else ""),
                 f"Based on  root generation {self.generation}, root index {self.root_hash[:12]}… (schema {self.schema}), "
                 f"as cached; the upload re-reads the cloud first"]
        if not self.files:
            return "\n".join(lines + ["Nothing to upload: the document already has these edits."])
        lines.append(f"Edits     {len(self.edits)}, applied in this order")
        lines += describe_edits(self.edits)
        for name, (before, after, deleted, new) in self.strokes.items():
            lines.append(f"Strokes   {name}: {before} live before, {after} after ({deleted} deleted, {new} new)")
        for name, changes in self.fields.items():
            lines.append(f"Fields changed in {name}")
            lines += [f"  {field}: {json.dumps(old)} -> {json.dumps(new)}" for field, old, new in changes] or ["  (none)"]
        lines.append(f"Files to upload ({len(self.files)} document files, then 2 indexes)")
        for n, f in enumerate(self.files, 1):
            what = "new" if f.old_sha256 is None else f"replaces {f.old_size} bytes, sha256 {f.old_sha256[:12]}…"
            lines.append(f"  {n}. PUT {FILES_PATH}{f.sha256}\n       rm-filename: {f.name}   {f.size} bytes   ({what})")
        for f in self.removed:
            lines.append(f"  (removed from the document's index, not deleted from the cloud's storage: "
                         f"{f.name}, {f.old_size} bytes)")
        n = len(self.files)
        lines.append(f"  {n + 1}. PUT {FILES_PATH}{self.index_hash}\n       rm-filename: {self.doc_id}.docSchema   "
                     f"{len(self.index_data)} bytes   (the document's index; replaces {self.old_index_hash[:12]}…)")
        lines.append(f"  {n + 2}. PUT {FILES_PATH}<new root index>\n       rm-filename: {ROOT_INDEX_NAME}   "
                     f"(the root index with this document's row changed; every other row as the cloud has it)")
        lines.append(f"Then      PUT {ROOT_V3_PATH}  {{\"generation\": <current, {self.generation} as cached>, "
                     f"\"hash\": <new root index>}}\n"
                     f"          refused by the cloud if another device synced meanwhile: then re-read, re-apply, retry")
        lines.append("The document's new index:")
        lines += ["  " + row for row in self.index_data.decode().splitlines()]
        return "\n".join(lines)


# ------------------------------------------------------------------ blob cache

class BlobCache:
    """Content-addressed, immutable blob store under <cache>/blobs/ab/<hash>."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or cache_dir()
        self.blob_dir = self.root / "blobs"

    def _path(self, blob_hash: str) -> Path:
        if len(blob_hash) != 64 or any(c not in "0123456789abcdef" for c in blob_hash):
            raise ValueError(f"not a sha256 hex digest: {blob_hash!r}")
        return self.blob_dir / blob_hash[:2] / blob_hash

    def path(self, blob_hash: str) -> Path:
        """Where a blob is (or would be) stored; check has() before reading it."""
        return self._path(blob_hash)

    def has(self, blob_hash: str) -> bool:
        return self._path(blob_hash).exists()

    def get(self, blob_hash: str) -> bytes | None:
        try:
            return self._path(blob_hash).read_bytes()
        except FileNotFoundError:
            return None

    def put(self, blob_hash: str, data: bytes) -> None:
        path = self._path(blob_hash)
        if path.exists():
            return
        ensure_private_dir(path.parent)
        fd, tmp = tempfile.mkstemp(prefix=".blob.", dir=path.parent)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)

    def hashes(self) -> set[str]:
        if not self.blob_dir.exists():
            return set()
        return {p.name for p in self.blob_dir.glob("??/*") if not p.name.startswith(".")}

    def size(self) -> int:
        if not self.blob_dir.exists():
            return 0
        return sum(p.stat().st_size for p in self.blob_dir.glob("??/*"))

    def prune(self, keep: Iterable[str]) -> int:
        """Delete every blob not in `keep`; returns the number removed."""
        keep = set(keep)
        removed = 0
        for h in self.hashes() - keep:
            self._path(h).unlink(missing_ok=True)
            removed += 1
        return removed

    def clear(self) -> None:
        shutil.rmtree(self.blob_dir, ignore_errors=True)


# ---------------------------------------------------------------- sync engine

class SyncClient:
    """Builds the document tree from the cloud and downloads documents on demand."""

    def __init__(self, auth: AuthClient, cache_root: Path | None = None,
                 max_workers: int | None = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.auth = auth
        self._sleep = sleep
        self.root_dir = cache_root or cache_dir()
        ensure_private_dir(self.root_dir)
        self.blobs = BlobCache(self.root_dir)
        self.documents_dir = self.root_dir / "documents"
        self.state_path = self.root_dir / STATE_FILE
        self.max_workers = max_workers
        self._clock = clock
        self._lock = threading.Lock()
        self._busy = threading.RLock()        # one refresh or commit at a time
        self.state: dict[str, Any] = read_json(self.state_path) or {"docs": {}}
        self.state.setdefault("docs", {})
        self.root: RootInfo | None = None
        self.tree = DocumentTree()
        self.root_index: Index | None = None
        self.throttled = False                # the cloud answered 429 during this refresh
        self.edits = PendingEdits(self.root_dir / "pending")    # made here, not uploaded yet
        self.tree_complete = False            # the tree was refreshed with every entry loaded
        self.last_missing_hashes: dict[str, list[str]] | None = None   # last refresh's reupload outcome
        self.entry_failures: dict[str, str] = {}     # doc id -> why its entry failed (immutable file missing)

    # -- transport ------------------------------------------------------------

    def _request(self, method: str, path: str, *, headers: dict[str, str] | None = None,
                 body: bytes | None = None, accept: tuple[int, ...] = (200, 404)) -> HttpResponse:
        """Send with retries for transient failures; returns replies with a status in
        `accept`.

        Timeouts, connection errors, HTTP 429 and 5xx are retried with exponential
        backoff (honouring Retry-After); anything left over becomes a SyncError, so
        no raw socket/HTTP exception escapes the sync layer. Retrying a PUT is safe:
        blobs are content-addressed, and a root commit that did land before a timeout
        makes the retry fail its generation check, which the commit loop handles.
        """
        delay, problem = 1.0, ""
        for attempt in range(NETWORK_RETRIES + 1):
            if attempt:
                log.info("retrying %s %s in %.0fs (%s)", method, path, delay, problem)
                self._sleep(delay)
                delay = min(delay * 2, MAX_RETRY_DELAY)
            try:
                resp = self.auth.authorized_request(method, path, headers=headers, body=body)
            except (OSError, http.client.HTTPException) as err:
                problem = f"{type(err).__name__}: {err}"
                continue
            if resp.status in accept:
                return resp
            if resp.status == 429 or resp.status >= 500:
                problem = f"HTTP {resp.status}"
                self.throttled = self.throttled or resp.status == 429
                retry_after = resp.header("retry-after")
                if retry_after and retry_after.isdigit():
                    delay = min(max(delay, float(retry_after)), MAX_RETRY_DELAY)
                continue
            raise SyncError(f"{method} {path} failed: HTTP {resp.status} {resp.text[:200]}")
        raise NetworkError(f"{method} {path} failed after {NETWORK_RETRIES + 1} attempts: {problem}")

    def _get(self, path: str, headers: dict[str, str] | None = None) -> HttpResponse:
        return self._request("GET", path, headers=headers)

    def fetch_root(self) -> RootInfo:
        resolver = getattr(self.auth, "resolver", None)
        discovered = getattr(resolver, "_discovered", None)
        refusal = protocol_refusal(discovered) if discovered else ""
        if refusal:
            raise UnsupportedProtocolError(refusal)
        for path in (ROOT_V4_PATH, ROOT_V3_PATH):
            resp = self._get(path)
            if resp.status == 200:
                root = RootInfo.parse(resp.body)
                log.info("root %s generation %d schema %d (%s)", root.hash[:12],
                         root.generation, root.schema_version, path)
                return root
            log.info("%s returned 404", path)
        log.info("no root hash available; new account?")
        return RootInfo(hash="", generation=0)

    def get_blob(self, blob_hash: str, filename: str, *, index: bool = False,
                 cached_only: bool = False) -> bytes:
        """Fetch a blob by hash; `filename` is its logical name, sent as rm-filename.

        With cached_only, never touches the network (NotCachedError on a miss).
        """
        cached = self.blobs.get(blob_hash)
        if cached is not None:
            return cached
        if cached_only:
            raise NotCachedError(f"{filename} ({blob_hash[:12]}) is not cached")
        resp = self._get(FILES_PATH + blob_hash, {FILENAME_HEADER: filename})
        if resp.status == 404:
            local = None if index else self._local_equivalent(blob_hash)
            if local is None:
                raise SyncError(f"blob {blob_hash} not found on server")
            # 3.29 converts the failed download into an upload when a local file matches.
            log.info("Failure 404 triggers forced re-upload for %s", filename)
            self.upload_blob(blob_hash, filename, local)
            return local
        data = resp.body
        if index:
            if not index_hash_matches(data, blob_hash):
                # The schema-3 hashing rule is inferred, so don't fail hard on indexes.
                log.warning("index %s does not match its hash under v3/v4 rules", blob_hash)
        elif sha256_hex(data) != blob_hash:
            raise IntegrityError(f"blob {blob_hash} failed integrity check")
        self.blobs.put(blob_hash, data)
        return data

    def _local_file_bytes(self, doc_id: str, name: str, blob_hash: str) -> bytes | None:
        """The downloaded copy's file `name` of a document if its sha256 is `blob_hash`."""
        try:
            data = (self.local_dir(doc_id) / self._safe_relpath(name)).read_bytes()
        except (OSError, SyncError):
            return None
        return data if sha256_hex(data) == blob_hash else None

    def _local_equivalent(self, blob_hash: str) -> bytes | None:
        """Bytes of a downloaded document file that was downloaded as `blob_hash` and
        still hashes to it, else None."""
        with self._lock:
            candidates = [(doc_id, name) for doc_id, rec in self.state["docs"].items()
                          for name, h in (rec.get("files") or {}).items() if h == blob_hash]
        for doc_id, name in candidates:
            data = self._local_file_bytes(doc_id, name, blob_hash)
            if data is not None:
                return data
        return None

    def get_index(self, blob_hash: str, filename: str, cached_only: bool = False) -> Index:
        return parse_index(self.get_blob(blob_hash, filename, index=True, cached_only=cached_only))

    # -- tree -----------------------------------------------------------------

    def _workers(self) -> int:
        if self.max_workers:
            return self.max_workers
        if self.root and self.root.max_network_jobs:
            return self.root.max_network_jobs
        return DEFAULT_NETWORK_JOBS

    def _load_entry(self, entry: IndexEntry, cached_only: bool = False):
        doc_index = self.get_index(entry.hash, f"{entry.id}.docSchema", cached_only)
        files = {e.id: e.hash for e in doc_index.entries}
        meta_name, content_name = f"{entry.id}.metadata", f"{entry.id}.content"
        if meta_name not in files:
            raise SyncError(f"entry {entry.id} has no .metadata file")
        metadata = Metadata.parse(self.get_blob(files[meta_name], meta_name, cached_only=cached_only))
        content = None
        if content_name in files and not metadata.is_collection:
            content = Content.parse(self.get_blob(files[content_name], content_name,
                                                  cached_only=cached_only))
        return make_node(entry.id, metadata, content, hash=entry.hash, files=files)

    def _load_entries(self, entries: list[IndexEntry], cached_only: bool,
                      done: Callable[[IndexEntry], None] | None = None) -> tuple[list, list]:
        nodes, failures = [], []
        with ThreadPoolExecutor(max_workers=self._workers()) as pool:
            futures = {pool.submit(self._load_entry, e, cached_only): e for e in entries}
            if done is not None:
                for fut, entry in futures.items():
                    fut.add_done_callback(lambda _, entry=entry: done(entry))
            for fut, entry in futures.items():
                try:
                    nodes.append(fut.result())
                except SyncError as err:
                    log.error("skipping %s: %s", entry.id, err)
                    failures.append(entry.id)
        return nodes, failures

    def load_cached(self) -> DocumentTree:
        """Rebuild the tree from the last synced root using cached blobs only.

        No network access: lets the app open instantly (and offline). Entries whose
        blobs are missing from the cache are skipped. Sync state is not changed.
        """
        root = self.state.get("root") or {}
        self.root = RootInfo(hash=root.get("hash", ""), generation=int(root.get("generation", 0)),
                             schema_version=int(root.get("schema_version") or 3))
        if self.root.is_empty or not self.blobs.has(self.root.hash):
            self.root_index = Index(4, [])
            self.tree = DocumentTree()
            return self.tree
        self.root_index = self.get_index(self.root.hash, ROOT_INDEX_NAME, cached_only=True)
        nodes, failures = self._load_entries(self.root_index.entries, cached_only=True)
        self.tree = DocumentTree(nodes)
        self.tree_complete = False                 # cached only: never a base for collecting
        log.info("loaded %d items from cache (%d missing)", len(nodes), len(failures))
        return self.tree

    def refresh(self, progress: Callable[[int, int, bool], None] | None = None) -> DocumentTree:
        """Fetch the remote tree. Only indexes/metadata not already cached are downloaded.

        `progress(transferred, scheduled, throttled)` follows those downloads entry by entry,
        as the app's sync reports its ProgressStats; `throttled` once the cloud has answered
        429 (it is retried)."""
        with self._busy:
            self.throttled = False
            tree = self._apply_root(self.fetch_root(), progress)
            self.last_missing_hashes = None
            if self.root is not None and self.root.has_missing_hashes:
                self._handle_missing_hashes()
            self.check_immutable_files()
            return tree

    # -- missing hashes, check-files, deleted immutable files (ARCHITECTURE.md 3.8) --

    def fetch_missing_hashes(self) -> set[str]:
        """GET /sync/v3/missing: the hashes the cloud says it lacks."""
        return parse_missing_hashes(self._request("GET", MISSING_PATH, accept=(200,)).body)

    def _handle_missing_hashes(self) -> None:
        try:
            hashes = self.fetch_missing_hashes()
        except SyncError as err:           # NetworkError too: the sync goes on (3.29 as well)
            log.warning(" - onDownloadMissingHashesFailed: %s", err)
            return
        if not hashes:
            return
        reuploaded, not_found = self.reupload_missing(hashes)
        self.last_missing_hashes = {"reuploaded": sorted(reuploaded), "not_found": sorted(not_found)}

    def reupload_missing(self, hashes: Iterable[str]) -> tuple[set[str], set[str]]:
        """Upload again the blobs of the current tree whose hash is in `hashes`, from the
        blob cache or a matching downloaded file. Returns (reuploaded, not found); upload
        errors propagate."""
        wanted = {h.lower() for h in hashes}
        names: dict[str, tuple[str, str | None]] = {}      # hash -> (rm-filename, document id)

        def note(blob_hash: str, name: str, doc_id: str | None) -> None:
            if blob_hash in wanted and blob_hash not in names:
                names[blob_hash] = (name, doc_id)

        if self.root is not None and self.root.hash:
            note(self.root.hash, ROOT_INDEX_NAME, None)
        for entry in self.root_index.entries if self.root_index else []:
            index_name = f"{entry.id}.docSchema"
            note(entry.hash, index_name, None)
            try:
                doc_index = self.get_index(entry.hash, index_name, cached_only=True)
            except SyncError:              # NotCachedError, or an unreadable index
                continue
            for item in doc_index.entries:
                note(item.hash, item.id, entry.id)
        reuploaded: set[str] = set()
        not_found: set[str] = set()
        for blob_hash in sorted(wanted):
            name, doc_id = names.get(blob_hash, ("", None))
            data = self.blobs.get(blob_hash) if name else None
            if data is None and name and doc_id is not None:
                data = self._local_file_bytes(doc_id, name, blob_hash)
            if data is None:
                not_found.add(blob_hash)
                continue
            self.upload_blob(blob_hash, name, data)
            reuploaded.add(blob_hash)
        if not_found:
            log.info(" - did not find missing hashes: %s", ", ".join(sorted(not_found)))
        return reuploaded, not_found

    def check_files(self, hashes: Iterable[str], filename: str = "", reason: str = "Other") -> list[str]:
        """POST /sync/v3/check-files: which of `hashes` the cloud does not have."""
        if reason not in REQUEST_REASONS:
            raise ValueError(f"reason must be one of {REQUEST_REASONS}, not {reason!r}")
        body = json.dumps({"files": list(hashes), "filename": filename or "root", "reason": reason}).encode()
        resp = self._request("POST", CHECK_FILES_PATH, headers={"Content-Type": "application/json"},
                             body=body, accept=(200,))
        try:
            raw = json.loads(resp.body)
        except (json.JSONDecodeError, UnicodeDecodeError) as err:
            raise SyncError(f"JSON parse error {err} in check missing files") from err
        if not isinstance(raw, dict):
            raise SyncError("JSON parse error: reply is not an object in check missing files")
        missing = raw.get("missingFiles", [])
        if not isinstance(missing, list):
            raise SyncError("JSON parse error: \"missingFiles\" is not an array in check missing files")
        return [h for h in missing if isinstance(h, str)]

    def logout_check(self) -> dict:
        """The check-files pass of a logout sync (3.29 RequestMissingHashesAction::run with
        isLogout: "Logout request - checking {} entries"): for every entry of the root
        index plus "root", POST /sync/v3/check-files with the entry's hashes (its index
        hash and every file hash of its index; "root": the root index hash) and reason
        "Logout", then upload again the blobs the cloud reports missing. Cached indexes
        only: 3.29 defers downloads during a logout sync. One entry's failed check is
        logged and the others go on; an upload error propagates, as in a refresh.

        The Archive reason (a non-empty archive set) is not used: this client has no
        archive/offload feature. Every entry of the held root index counts as on the
        server [I]: 3.29 skips ids its server tree lacks ("Entry {} not in server -
        nothing to check"), and this client holds no other tree than the last refresh's.

        Returns {"checked": entries sent, "missing": hashes reported, "reuploaded": n,
        "not_found": n}. Nothing is sent when the library has no root (not ready)."""
        summary = {"checked": 0, "missing": 0, "reuploaded": 0, "not_found": 0}
        with self._busy:
            if self.root is None or not self.root.hash or self.root_index is None:
                log.info("logout sync request ignored - library not ready")
                return summary
            entries = list(self.root_index.entries)
            log.info("Logout request - checking %d entries", len(entries) + 1)
            jobs: list[tuple[str, list[str]]] = []
            for entry in entries:
                hashes = [entry.hash]
                try:
                    doc_index = self.get_index(entry.hash, f"{entry.id}.docSchema", cached_only=True)
                    hashes += [item.hash for item in doc_index.entries]
                except SyncError:          # NotCachedError, or an unreadable index
                    pass
                jobs.append((entry.id, hashes))
            jobs.append(("root", [self.root.hash]))
            missing: set[str] = set()
            for filename, hashes in jobs:
                try:
                    reply = self.check_files(list(dict.fromkeys(hashes)), filename, "Logout")
                except SyncError as err:
                    log.warning("check-files for %s failed: %s", filename, err)
                    continue
                summary["checked"] += 1
                missing.update(h.lower() for h in reply)
            summary["missing"] = len(missing)
            if missing:
                reuploaded, not_found = self.reupload_missing(missing)
                summary["reuploaded"], summary["not_found"] = len(reuploaded), len(not_found)
        return summary

    def deleted_immutable_action(self) -> str:
        """The action the cloud last signalled for immutable files gone from disk."""
        stored = (self.state.get("root") or {}).get("deleted_immutable_action")
        return stored if stored in DELETED_IMMUTABLE_ACTIONS else "None"

    def check_immutable_files(self) -> dict[str, str]:
        """Apply the stored deletedImmutableAction to downloaded documents whose
        <id>.pdf / <id>.epub is missing on disk (checkFileIntegrity, 3.29). Returns the
        entries that failed, {doc id: error}; also kept in `entry_failures`, which
        status() reports. Nothing here raises."""
        failures: dict[str, str] = {}
        action = self.deleted_immutable_action()
        if action != "None":
            with self._lock:
                docs = [(doc_id, dict(rec.get("files") or {})) for doc_id, rec in self.state["docs"].items()
                        if rec.get("downloaded_hash")]
            for doc_id, files in docs:
                base = self.local_dir(doc_id)
                if not files or not base.is_dir():
                    continue
                for name in (f"{doc_id}{suffix}" for suffix in IMMUTABLE_SUFFIXES):
                    if name not in files or (base / name).exists():
                        continue
                    try:
                        error = self._immutable_missing(doc_id, name, files[name], action)
                    except (SyncError, OSError, ValueError) as err:
                        log.warning("could not restore missing file %s: %s", name, err)
                        error = f"{name}: {err}"
                    if error:
                        failures[doc_id] = error
        self.entry_failures = failures
        return dict(failures)

    def _immutable_missing(self, doc_id: str, name: str, blob_hash: str, action: str) -> str:
        """One missing immutable file under `action`; the entry's error, or ""."""
        if action == "FailEntry":
            log.info(" - failing entry since file %s is missing", name)
            return f"Missing file:{name}"
        if action == "ReDownload":
            log.info(" - force download of missing file:%s", name)
            data = self.get_blob(blob_hash, name)
            path = self.local_dir(doc_id) / self._safe_relpath(name)
            fd, tmp = tempfile.mkstemp(prefix=".restore.", dir=path.parent)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                os.replace(tmp, path)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
        elif action == "Rollback":
            log.info(" - rollback entry due to missing file:%s", name)
            if isinstance(self.tree.get(doc_id), Document):
                self.download_document(doc_id)
        return ""

    def forget(self) -> None:
        """Delete the cached library (blobs, materialised documents, sync state), as logging
        out does; the cache directory itself and anything else in it stay."""
        with self._busy:
            self.blobs.clear()
            shutil.rmtree(self.documents_dir, ignore_errors=True)
            self.state_path.unlink(missing_ok=True)
            with self._lock:
                self.state = {"docs": {}}
            self.root = None
            self.root_index = None
            self.tree = DocumentTree()
            self.edits.clear()

    def _apply_root(self, root: RootInfo,
                    progress: Callable[[int, int, bool], None] | None = None) -> DocumentTree:
        """Make `root` the current tree and record it in the sync state."""
        self.root = root
        now = _now(self._clock)
        if root.is_empty:
            entries: list[IndexEntry] = []
            self.root_index = Index(4, [])
        else:
            self.root_index = self.get_index(root.hash, ROOT_INDEX_NAME)
            entries = self.root_index.entries

        done = None
        if progress is not None:
            # Entries to download: those whose index is not cached yet.
            scheduled = {e.id for e in entries if not self.blobs.has(e.hash)}
            transferred: list[str] = []
            count = threading.Lock()
            progress(0, len(scheduled), self.throttled)

            def done(entry: IndexEntry) -> None:
                if entry.id in scheduled:
                    with count:
                        transferred.append(entry.id)
                        progress(len(transferred), len(scheduled), self.throttled)
        nodes, failures = self._load_entries(entries, cached_only=False, done=done)
        self.tree = DocumentTree(nodes)
        self.tree_complete = not failures         # collect_garbage only trusts a whole tree

        with self._lock:
            docs = self.state["docs"]
            remote_ids = {n.id for n in nodes}
            for node in nodes:
                rec = docs.setdefault(node.id, {})
                if rec.get("hash") != node.hash:
                    rec["hash"] = node.hash
                    rec["remote_changed_at"] = now
                rec["name"] = node.name
                rec["last_modified"] = (node.last_modified.isoformat()
                                        if node.last_modified else None)
                rec["seen_at"] = now
                rec.pop("removed_at", None)
            for doc_id, rec in list(docs.items()):
                if doc_id in remote_ids or doc_id in failures:
                    continue
                if rec.get("downloaded_hash"):
                    rec.setdefault("removed_at", now)
                else:
                    del docs[doc_id]
            previous = (self.state.get("root") or {}).get("deleted_immutable_action")
            action = previous
            if root.deleted_immutable_action is not None:
                action = root.deleted_immutable_action
                if action != previous:
                    log.info("cloud signalled deletedImmutableAction change: %s -> %s",
                             previous or "None", action)
            self.state["root"] = {"hash": root.hash, "generation": root.generation,
                                  "schema_version": root.schema_version, "fetched_at": now}
            if action is not None:
                self.state["root"]["deleted_immutable_action"] = action
            self.state["last_sync_at"] = now
            self._save_state()
        log.info("tree refreshed: %d items (%d failed)", len(nodes), len(failures))
        return self.tree

    # -- documents ------------------------------------------------------------

    def _document(self, doc_id: str) -> Document:
        node = self.tree.get(doc_id)
        if node is None:
            raise SyncError(f"unknown document {doc_id}")
        if not isinstance(node, Document):
            raise SyncError(f"{doc_id} is a folder, not a document")
        return node

    @staticmethod
    def _safe_relpath(name: str) -> PurePosixPath:
        rel = PurePosixPath(name)
        if rel.is_absolute() or ".." in rel.parts or not rel.parts:
            raise SyncError(f"refusing unsafe file name in index: {name!r}")
        return rel

    def local_dir(self, doc_id: str) -> Path:
        return self.documents_dir / doc_id

    def download_document(self, doc_id: str, cached_only: bool = False) -> Path:
        """Fetch every file of a document and materialise it under documents/<id>/.

        With cached_only, builds it from the blob cache (NotCachedError on a miss).
        """
        doc = self._document(doc_id)
        fetch = lambda h, name: self.get_blob(h, name, cached_only=cached_only)  # noqa: E731
        with ThreadPoolExecutor(max_workers=self._workers()) as pool:
            blobs = dict(zip(doc.files, pool.map(fetch, doc.files.values(), doc.files)))

        target = self.local_dir(doc_id)
        ensure_private_dir(self.documents_dir)
        staging = Path(tempfile.mkdtemp(prefix=f".{doc_id}.", dir=self.documents_dir))
        try:
            for name, data in blobs.items():
                dest = staging / self._safe_relpath(name)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
            # Swap in the complete new version so a crash never leaves a mix.
            if target.exists():
                shutil.rmtree(target)
            os.replace(staging, target)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

        with self._lock:
            rec = self.state["docs"].setdefault(doc_id, {})
            rec.update(downloaded_hash=doc.hash, downloaded_at=_now(self._clock),
                       files=dict(doc.files))
            rec.pop("removed_at", None)
            self.entry_failures.pop(doc_id, None)
            self._save_state()
        log.info("downloaded %s (%d files) to %s", doc.name, len(blobs), target)
        return target

    def export_rmdoc(self, doc_id: str, dest: Path, cached_only: bool = False) -> Path:
        """Write the document as a .rmdoc zip (the app's import/export bundle)."""
        rec = self.state["docs"].get(doc_id, {})
        if self.status(doc_id) != SyncStatus.SYNCED or not rec.get("files"):
            self.download_document(doc_id, cached_only=cached_only)
        src = self.local_dir(doc_id)
        dest = Path(dest)
        if dest.suffix != ".rmdoc":
            dest = dest.with_suffix(".rmdoc")
        tmp = dest.with_name(f".{dest.name}.tmp")
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            for path in sorted(p for p in src.rglob("*") if p.is_file()):
                zf.write(path, path.relative_to(src).as_posix())
        os.replace(tmp, dest)
        return dest

    # -- writing ----------------------------------------------------------------

    def upload_blob(self, blob_hash: str, filename: str, data: bytes) -> None:
        """PUT a blob (idempotent: blobs are named by their hash) and cache it.

        Any 2xx is success, 202 Accepted included: 3.29 fails a reply only on a 4xx/5xx
        status or a network error (qt-transaction.cpp calculateReplyStatus), and its
        upload-blob-job does no follow-up check after a 2xx (ARCHITECTURE.md 3.3)."""
        headers = {FILENAME_HEADER: filename, "x-goog-hash": goog_hash(data),
                   "Content-Type": "application/octet-stream"}
        self._request("PUT", FILES_PATH + blob_hash, headers=headers, body=data, accept=SUCCESS_STATUSES)
        self.blobs.put(blob_hash, data)

    def _put_root(self, generation: int, root_hash: str) -> RootInfo | None:
        """Commit a new root hash; None if `generation` is no longer the current one."""
        body = json.dumps({"generation": generation, "hash": root_hash}).encode()
        resp = self._request("PUT", ROOT_V3_PATH, headers={"Content-Type": "application/json"},
                             body=body, accept=(200,) + CONFLICT_STATUSES)
        if resp.status in CONFLICT_STATUSES:
            return None
        reply = RootInfo.parse(resp.body)
        if reply.hash and reply.hash != root_hash:
            raise SyncError(f"root commit answered with hash {reply.hash[:12]}, not {root_hash[:12]}")
        return RootInfo(root_hash, reply.generation, self.root.schema_version)

    def _commit(self, what: str, edit: Callable[[DocumentTree], list[ItemChange]],
                progress: Callable[[int, int], None] | None = None) -> DocumentTree:
        """Apply `edit` to the latest cloud tree and commit the result.

        Order: new content blobs, then document indexes, then the root index, then the
        root hash with the generation it was built on. The new root index starts from
        the raw root entries, so items this client could not load are kept. When
        another device committed meanwhile, the server refuses the generation: fetch
        the new root, re-apply `edit` to it and try again.
        """
        uploaded: set[str] = set()
        with self._busy:
            for attempt in range(COMMIT_ATTEMPTS):
                tree = self.refresh()
                base = self.root
                changes = edit(tree)
                if not changes:
                    return tree
                entries = {e.id: e for e in self.root_index.entries}
                blobs: dict[str, tuple[str, bytes]] = {}       # hash -> (name, data), in upload order
                indexes: dict[str, tuple[str, bytes]] = {}
                for change in changes:
                    if change.files is None:
                        entries.pop(change.id, None)
                        continue
                    for name, entry in sorted(change.files.items()):
                        if entry.hash in change.data:
                            blobs[entry.hash] = (name, change.data[entry.hash])
                    doc_hash, doc_data = build_index(base.schema_version, change.files.values(), change.id)
                    indexes[doc_hash] = (f"{change.id}.docSchema", doc_data)
                    entries[change.id] = IndexEntry(doc_hash, ROOT_ENTRY_TYPE, change.id, len(change.files),
                                                    sum(e.size for e in change.files.values()))
                root_hash, root_data = build_index(base.schema_version, entries.values())
                if root_hash == base.hash:
                    return tree                                 # nothing to change
                blobs = {h: v for h, v in blobs.items() if h not in uploaded}
                total, done = sum(len(data) for _, data in blobs.values()), 0
                for blob_hash, (name, data) in [*blobs.items(), *indexes.items(),
                                                (root_hash, (ROOT_INDEX_NAME, root_data))]:
                    if blob_hash in uploaded:
                        continue
                    self.upload_blob(blob_hash, name, data)
                    uploaded.add(blob_hash)
                    if blob_hash in blobs:
                        done += len(data)
                        if progress is not None:
                            progress(done, total)
                committed = self._put_root(base.generation, root_hash)
                if committed is not None:
                    log.info("%s: committed root %s, generation %d", what, root_hash[:12], committed.generation)
                    return self._apply_root(committed)
                log.warning("%s: generation %d is stale (another device synced); retrying",
                            what, base.generation)
        raise ConflictError(f"{what}: the cloud kept changing, gave up after {COMMIT_ATTEMPTS} attempts")

    def _replace_file(self, node: Node, name: str, data: bytes) -> ItemChange:
        files = {e.id: e for e in self.get_index(node.hash, f"{node.id}.docSchema").entries}
        files[name] = entry = file_entry(name, data)
        return ItemChange(node.id, files, {entry.hash: data})

    def _metadata_change(self, node: Node, touch: bool = True, **fields: Any) -> ItemChange | None:
        """`node` with some metadata fields changed, or None if they already match.
        `touch` also sets lastModified, as editing an item does (not reading it)."""
        if all(node.metadata.raw.get(k) == v for k, v in fields.items()):
            return None
        raw = {**node.metadata.raw, **fields}
        if touch:
            raw["lastModified"] = ms_timestamp(self._clock())
        return self._replace_file(node, f"{node.id}.metadata", json_bytes(raw))

    @staticmethod
    def _check_folder(tree: DocumentTree, folder_id: str) -> None:
        folder = tree.get(folder_id)
        if folder_id != ROOT_ID and (folder is None or not folder.is_folder or tree.is_trashed(folder_id)):
            raise SyncError("the destination folder no longer exists")

    def _update(self, what: str, item_ids: Iterable[str], touch: bool = True, **fields: Any) -> DocumentTree:
        """Change metadata fields of existing items (ones gone from the cloud are skipped)."""
        item_ids = list(item_ids)

        def edit(tree: DocumentTree) -> list[ItemChange]:
            nodes = [tree.get(i) for i in item_ids]
            changes = [self._metadata_change(n, touch, **fields) for n in nodes if n is not None]
            return [c for c in changes if c is not None]
        return self._commit(what, edit)

    def set_reading_position(self, doc_id: str, page: int, opened_ms: int | None = None) -> DocumentTree:
        """Record where a document was left (lastOpenedPage) and, with `opened_ms`, when it
        was opened (lastOpened). Reading is not editing: lastModified stays, as the
        tablet's own metadata shows (documents opened after their last change keep it).
        lastOpened never goes back: another device that opened the document later than
        `opened_ms` (the cloud's metadata, as the commit finds it, says so) keeps its
        time (opened_lww)."""

        def edit(tree: DocumentTree) -> list[ItemChange]:
            node = tree.get(doc_id)
            if node is None:
                return []
            fields: dict[str, Any] = {"lastOpenedPage": int(page)}
            if opened_ms is not None:
                fields["lastOpened"] = opened_lww(node.metadata.raw.get("lastOpened"), opened_ms)
            change = self._metadata_change(node, False, **fields)
            return [change] if change is not None else []
        return self._commit(f"reading position of {doc_id}", edit)

    def import_file(self, path: str | Path, parent: str = ROOT_ID, name: str | None = None,
                    progress: Callable[[int, int], None] | None = None) -> str:
        """Upload a PDF or EPUB as a new document; returns its id.

        Files: <id>.pdf|.epub, <id>.content, <id>.metadata, as the official apps
        upload them; the tablet adds .pagedata. An EPUB also gets its PDF rendition,
        laid out here as 3.29 lays it out (core.epub), so it can be read at once; an
        EPUB that cannot be laid out goes up without one, as before.
        """
        path = Path(path)
        data = path.read_bytes()
        file_type = sniff_import(path, data)
        doc_id = str(uuid.uuid4())                      # fixed across commit retries
        now = ms_timestamp(self._clock())
        pages = pdf_page_count(data) if file_type is FileType.PDF else 0
        content = new_document_content(file_type, pages, len(data))
        rendition = None
        if file_type is FileType.EPUB:
            from .epub import EpubError, generate_rendition
            try:
                rendition, pages = generate_rendition(
                    data, margins=float(content["margins"]), text_scale=float(content["textScale"]),
                    line_height_value=float(content["lineHeight"]), font_name=str(content["fontName"]))
                content["pageCount"] = pages
            except (EpubError, ValueError, OSError) as err:
                log.warning("no PDF rendition for %s: %s", path.name, err)
        contents = {
            f"{doc_id}.{file_type.value}": data,
            f"{doc_id}.content": json_bytes(content),
            f"{doc_id}.metadata": json_bytes(new_metadata(name or path.stem, parent, DOCUMENT_TYPE, now)),
        }
        if rendition is not None:
            contents[f"{doc_id}.pdf"] = rendition
        files = {n: file_entry(n, d) for n, d in contents.items()}
        change = ItemChange(doc_id, files, {files[n].hash: d for n, d in contents.items()})

        def edit(tree: DocumentTree) -> list[ItemChange]:
            self._check_folder(tree, parent)
            return [change]
        self._commit(f"import {path.name}", edit, progress)
        return doc_id

    def clone_document(self, doc_id: str, parent: str, name: str, copy_id: str | None = None,
                       progress: Callable[[int, int], None] | None = None, clean: bool = False) -> str:
        """Copy a document into folder `parent` under `name` (core.clone: Copy, then Paste,
        as reMarkable.exe makes it); returns the copy's id. The copy is of the document as
        shown here, with its pending edits. Files it shares with the source keep their
        content hash, so only its .content and .metadata are uploaded. `clean`: a copy
        of a PDF or ebook without its annotations (no page files, no pending edits, a
        fresh page list); SyncError when the document cannot be cleaned."""
        from .clone import CloneError, clone_files
        copy_id = copy_id or str(uuid.uuid4())          # fixed across commit retries
        now = int(ms_timestamp(self._clock()))
        author = self.author()

        def edit(tree: DocumentTree) -> list[ItemChange]:
            self._check_folder(tree, parent)
            node = tree.get(doc_id)
            if not isinstance(node, Document) or tree.is_trashed(doc_id):
                raise SyncError("the document to copy is no longer in the library")
            if node.content.unsupported:
                raise SyncError(f"the document to copy has formatVersion {node.content.format_version}, "
                                "newer than this client reads")
            entries = {e.id: e for e in self.get_index(node.hash, f"{node.id}.docSchema").entries}
            try:
                staged = self.staged_files(node, cached_only=False) if self.edits.of(doc_id) and not clean else {}
            except EditError as err:
                raise SyncError(f"its pending edits no longer fit: {err}") from err
            names = (set(entries) | {n for n, d in staged.items() if d is not None}) - \
                {n for n, d in staged.items() if d is None}

            def read(name: str) -> bytes:
                return staged[name] if name in staged else self.get_blob(entries[name].hash, name)
            pdf = f"{node.id}.pdf"
            try:
                copied, written = clone_files(node.id, names, read, copy_id=copy_id, name=name, parent=parent,
                                              now_ms=now, author=author, clean=clean,
                                              pdf_pages=lambda: pdf_page_count(read(pdf)) if pdf in names else 0)
            except CloneError as err:
                raise SyncError(str(err)) from err
            files: dict[str, IndexEntry] = {}
            data: dict[str, bytes] = {}
            for old, new in copied.items():
                if old in staged:                       # a file only this client has yet
                    files[new] = entry = file_entry(new, staged[old])
                    data[entry.hash] = staged[old]
                else:                                   # the cloud has these bytes already
                    e = entries[old]
                    files[new] = IndexEntry(e.hash, e.type, new, e.subfiles, e.size)
            for new, blob in written.items():
                files[new] = entry = file_entry(new, blob)
                data[entry.hash] = blob
            return [ItemChange(copy_id, files, data)]
        self._commit(f"copy {doc_id}", edit, progress)
        return copy_id

    def create_folder(self, name: str, parent: str = ROOT_ID) -> str:
        if not name.strip():
            raise ValueError("a folder needs a name")
        folder_id = str(uuid.uuid4())
        contents = {
            f"{folder_id}.content": json_bytes(new_folder_content()),
            f"{folder_id}.metadata": json_bytes(new_metadata(name.strip(), parent, COLLECTION_TYPE,
                                                             ms_timestamp(self._clock()))),
        }
        files = {n: file_entry(n, d) for n, d in contents.items()}
        change = ItemChange(folder_id, files, {files[n].hash: d for n, d in contents.items()})

        def edit(tree: DocumentTree) -> list[ItemChange]:
            self._check_folder(tree, parent)
            return [change]
        self._commit(f"create folder {name!r}", edit)
        return folder_id

    def create_document(self, doc_id: str, files: dict[str, bytes], parent: str = ROOT_ID,
                        progress: Callable[[int, int], None] | None = None) -> str:
        """Upload a document made here (core.create: a new notebook, Quick sheets, a
        notebook of moved pages) with its files, committed directly as imports are. A
        document already in the cloud under that id is left alone (a retried commit)."""
        files = dict(files)
        entries = {n: file_entry(n, d) for n, d in files.items()}
        change = ItemChange(doc_id, entries, {entries[n].hash: d for n, d in files.items()})

        def edit(tree: DocumentTree) -> list[ItemChange]:
            if doc_id in tree:
                return []
            self._check_folder(tree, parent)
            return [change]
        self._commit(f"create document {doc_id}", edit, progress)
        return doc_id

    def set_document_settings(self, doc_id: str, change: Callable[[dict], bool],
                              drop_thumbnails: bool = False) -> DocumentTree:
        """Change a document's .content with `change(content)` (False: nothing to change),
        as the library's setOrientation and setCoverPageNumber do: lastModified stays
        (neither calls Entry::setLastModified). `drop_thumbnails` also takes the page
        thumbnails out of the document, as setOrientation deletes its thumbnail folder."""
        from .create import thumbnail_files

        def edit(tree: DocumentTree) -> list[ItemChange]:
            node = tree.get(doc_id)
            if not isinstance(node, Document):
                raise SyncError("the document is no longer in the library")
            files = {e.id: e for e in self.get_index(node.hash, f"{node.id}.docSchema").entries}
            name = f"{node.id}.content"
            if name not in files:
                raise SyncError("the document has no .content")
            content = json.loads(self.get_blob(files[name].hash, name))
            if not change(content):
                return []
            blob = json_bytes(content)
            files[name] = entry = file_entry(name, blob)
            if drop_thumbnails:
                for thumb in thumbnail_files(node.id, files):
                    del files[thumb]
            return [ItemChange(node.id, files, {entry.hash: blob})]
        return self._commit(f"settings of {doc_id}", edit)

    def clear_new(self, item_ids: Iterable[str]) -> DocumentTree:
        """LibraryController::clearIsNew: "new" false, lastModified left as it is."""
        return self._update("clear new", item_ids, touch=False, new=False)

    def _content_change(self, node: Node, change: Callable[[dict, int], bool]) -> ItemChange | None:
        """`node` with its .content changed by `change(content, now_ms)` (False: nothing to
        change) and lastModified set to now, as Entry::setLastModified does after a tag
        change; None when nothing changes."""
        files = {e.id: e for e in self.get_index(node.hash, f"{node.id}.docSchema").entries}
        content_name, metadata_name = f"{node.id}.content", f"{node.id}.metadata"
        content = json.loads(self.get_blob(files[content_name].hash, content_name)) if content_name in files else {}
        try:
            check_format(content, f"{node.id}")
        except UnsupportedFormatError as err:
            raise SyncError(str(err)) from err
        now = int(ms_timestamp(self._clock()))
        if not change(content, now):
            return None
        data = {}
        for name, raw in ((content_name, content), (metadata_name, {**node.metadata.raw, "lastModified": str(now)})):
            blob = json_bytes(raw)
            files[name] = entry = file_entry(name, blob)
            data[entry.hash] = blob
        return ItemChange(node.id, files, data)

    def set_tags(self, item_ids: Iterable[str], tags: Iterable[str], keep: Iterable[str] = ()) -> DocumentTree:
        """Set the tags of documents or folders as the app's tag dialog does
        (core.tags.set_entry_tags: `tags` ticked, `keep` half ticked)."""
        from .tags import set_entry_tags
        item_ids, tags, keep = list(item_ids), list(tags), list(keep)

        def edit(tree: DocumentTree) -> list[ItemChange]:
            changes = []
            for item_id in item_ids:
                node = tree.get(item_id)
                if node is None or tree.is_trashed(item_id):
                    continue
                change = self._content_change(node, lambda content, now: set_entry_tags(content, tags, keep, now))
                if change is not None:
                    changes.append(change)
            return changes
        return self._commit(f"tags of {', '.join(item_ids)}", edit)

    def set_page_tags(self, doc_id: str, page_ids: Iterable[str], tags: Iterable[str],
                      keep: Iterable[str] = ()) -> DocumentTree:
        """Set the tags of pages of a document (core.tags.set_page_tags). The pages must be
        in the document as the cloud has it (not only added here, still pending)."""
        from .tags import set_page_tags
        page_ids, tags, keep = list(page_ids), list(tags), list(keep)

        def edit(tree: DocumentTree) -> list[ItemChange]:
            node = tree.get(doc_id)
            if not isinstance(node, Document) or tree.is_trashed(doc_id):
                raise SyncError("the document is no longer in the library")
            live = set(node.content.page_ids)
            missing = [p for p in page_ids if p not in live]
            if missing and not live:
                raise SyncError("the document has no page list yet: open it once on your reMarkable")
            if missing:
                raise SyncError("a page to tag is not in the document in the cloud yet "
                                "(upload its pending page edits first)")
            change = self._content_change(node, lambda content, now: set_page_tags(content, page_ids, tags, keep, now))
            return [change] if change is not None else []
        return self._commit(f"page tags of {doc_id}", edit)

    def rename(self, item_id: str, name: str) -> DocumentTree:
        if not name.strip():
            raise ValueError("a name cannot be empty")
        return self._update(f"rename {item_id}", [item_id], visibleName=name.strip())

    def move(self, item_ids: Iterable[str], parent: str) -> DocumentTree:
        item_ids = list(item_ids)

        def edit(tree: DocumentTree) -> list[ItemChange]:
            self._check_folder(tree, parent)
            changes = []
            for item_id in item_ids:
                node = tree.get(item_id)
                if node is None:
                    continue
                if node.is_folder and tree.is_within(parent, item_id):
                    raise SyncError(f"cannot move {node.name!r} into itself")
                change = self._metadata_change(node, parent=parent)
                if change is not None:
                    changes.append(change)
            return changes
        return self._commit(f"move {len(item_ids)} item(s)", edit)

    def set_pinned(self, item_ids: Iterable[str], pinned: bool) -> DocumentTree:
        return self._update("favorite" if pinned else "unfavorite", item_ids, pinned=pinned)

    def trash(self, item_ids: Iterable[str]) -> DocumentTree:
        return self._update("move to trash", item_ids, parent=TRASH_ID)

    def restore(self, item_ids: Iterable[str]) -> DocumentTree:
        """Back out of the trash, to My files ("%1 items were restored to My files")."""
        return self._update("restore", item_ids, parent=ROOT_ID)

    def delete(self, item_ids: Iterable[str]) -> DocumentTree:
        """Remove items, and everything inside deleted folders, from the cloud tree."""
        item_ids = list(item_ids)

        def edit(tree: DocumentTree) -> list[ItemChange]:
            doomed: dict[str, None] = {}
            for item_id in item_ids:
                if item_id in tree:
                    doomed[item_id] = None
                    doomed.update((n.id, None) for n in tree.descendants(item_id))
            return [ItemChange(i, None) for i in doomed]
        return self._commit(f"delete {len(item_ids)} item(s)", edit)

    def empty_trash(self) -> DocumentTree:
        with self._busy:
            tree = self.refresh()
            return self.delete(n.id for n in tree.nodes.values() if n.in_trash)

    # -- edits made here ---------------------------------------------------------

    def author(self) -> bytes:
        """This device's author UUID in the pages it edits (viewer.rm_writer.author_uuid)."""
        from viewer.rm_writer import author_uuid
        device_id = self.auth.state.device_id if self.auth.is_paired else ""
        if not device_id:
            raise EditError("editing needs this app to be logged in: pages record who changed them")
        return author_uuid(device_id)

    def staged_files(self, doc: Document, cached_only: bool = True,
                     edits: list | None = None) -> dict[str, bytes | None]:
        """The files of `doc` that its pending edits add or change, by name
        (core.edits.document_files): what the viewer shows and push_edits uploads."""
        edits = self.edits.of(doc.id) if edits is None else edits
        if not edits:
            return {}
        return document_files(doc, edits, lambda name: self.get_blob(doc.files[name], name, cached_only=cached_only),
                              self.edits.data, self.author(), self.edits.file)

    def push_plan(self, doc_id: str) -> "PushPlan":
        """What push_edits(doc_id) would upload, worked out from the cached library
        without any network access."""
        if self.root is None:
            self.load_cached()
        doc = self._document(doc_id)
        edits = self.edits.of(doc_id)
        files = self.staged_files(doc, cached_only=True, edits=edits)
        entries = {e.id: e for e in self.get_index(doc.hash, f"{doc.id}.docSchema", cached_only=True).entries}
        changes, fields = [], {}
        removed = []
        for name, data in sorted(files.items()):
            old = entries.get(name)
            if data is None:
                entries.pop(name, None)
                removed.append(FileChange(name, 0, "", old.hash if old else None, old.size if old else None))
                continue
            entries[name] = entry = file_entry(name, data)
            changes.append(FileChange(name, entry.size, entry.hash, old.hash if old else None, old.size if old else None))
            if name.endswith((".content", ".metadata")) and old is not None:
                before = json.loads(self.get_blob(old.hash, name, cached_only=True))
                fields[name] = json_changes(before, json.loads(data))
        index_hash, index_data = build_index(self.root.schema_version, entries.values(), doc.id)
        strokes = {}
        if any(isinstance(e, STROKE_EDITS) for e in edits):
            for change in changes:
                if change.name.endswith(".rm"):
                    old = (self.get_blob(change.old_sha256, change.name, cached_only=True)
                           if change.old_sha256 is not None else None)
                    counted = stroke_changes(old, files[change.name])
                    if counted is not None:
                        strokes[change.name] = counted
        return PushPlan(doc.id, edits, self.root.generation, self.root.hash, self.root.schema_version, changes,
                        fields, index_hash, index_data, doc.hash, self.tree.is_trashed(doc_id), removed, strokes)

    def push_edits(self, doc_id: str, progress: Callable[[int, int], None] | None = None) -> DocumentTree:
        """Upload the pending edits of a document (core.outbox.push_document, the path
        the app's outgoing sync and tools/push_edits.py share): its changed files, its
        index, the root (_commit). The edits are applied to the document as the cloud has
        it at that moment, so what another device changed meanwhile is kept; once the
        cloud has them they are no longer pending. outbox.PushFailed (a SyncError) when
        they did not go through: they are all still pending then."""
        from .outbox import push_document
        push_document(self, doc_id, progress)
        return self.tree

    # -- local vs remote state --------------------------------------------------

    def local_changes(self, doc_id: str) -> list[str]:
        """Files of the downloaded copy whose content differs from what was downloaded."""
        rec = self.state["docs"].get(doc_id, {})
        files: dict[str, str] = rec.get("files") or {}
        base = self.local_dir(doc_id)
        changed = []
        for name, expected in files.items():
            path = base / self._safe_relpath(name)
            if not path.exists() or sha256_hex(path.read_bytes()) != expected:
                changed.append(name)
        if base.exists():
            for path in base.rglob("*"):
                rel = path.relative_to(base).as_posix()
                if path.is_file() and rel not in files:
                    changed.append(rel)
        return sorted(changed)

    def status(self, doc_id: str) -> SyncStatus:
        rec = self.state["docs"].get(doc_id)
        if rec is None or not rec.get("downloaded_hash"):
            return SyncStatus.NOT_DOWNLOADED
        if rec.get("removed_at"):
            return SyncStatus.REMOVED_REMOTE
        if doc_id in self.entry_failures:
            return SyncStatus.ENTRY_FAILED
        if self.local_changes(doc_id):
            return SyncStatus.LOCAL_MODIFIED
        if rec["downloaded_hash"] != rec.get("hash"):
            return SyncStatus.OUTDATED
        return SyncStatus.SYNCED

    def statuses(self) -> dict[str, SyncStatus]:
        return {doc_id: self.status(doc_id) for doc_id in self.state["docs"]}

    # -- cache management -------------------------------------------------------

    def referenced_hashes(self) -> set[str]:
        keep: set[str] = set()
        if self.root and self.root.hash:
            keep.add(self.root.hash)
        for node in self.tree.nodes.values():
            keep.add(node.hash)
            keep.update(node.files.values())
        return keep

    def prune_cache(self) -> dict[str, int]:
        """Drop blobs not in the current tree and local copies of removed documents.

        Local copies with unsynced edits are kept.
        """
        removed_docs = 0
        with self._lock:
            for doc_id, rec in list(self.state["docs"].items()):
                if rec.get("removed_at") and not self.local_changes(doc_id):
                    shutil.rmtree(self.local_dir(doc_id), ignore_errors=True)
                    del self.state["docs"][doc_id]
                    removed_docs += 1
            self._save_state()
        removed_blobs = self.blobs.prune(self.referenced_hashes())
        return {"blobs": removed_blobs, "documents": removed_docs}

    def collect_garbage(self, thumbnails: Path | None = None, protect: Iterable[str] = (),
                        thumbnail_version: int | None = None) -> dict[str, int]:
        """After a sync: delete the cached blobs nothing needs any more (old versions of
        indexes and files) and the thumbnails of document versions that are gone.

        Kept: every blob the current tree references (root, document indexes, files),
        every file the pending edits use (images, imported pages, by sha256), the files
        of local document copies (state "files"), and `protect` (what the app has open).
        Nothing is deleted unless the tree was just refreshed with every entry loaded
        (a partial tree would lose the blobs of what failed to load), and the whole
        collection holds the sync lock, so no upload or sync runs meanwhile.
        Thumbnails are `<document index hash>-<width>-p<page>-v<version>.png`: kept for
        the current documents' hashes (and, given `thumbnail_version`, that version)."""
        from .edits import _hashes

        with self._busy:
            if not self.tree_complete or self.root is None or self.root.is_empty or not self.tree.nodes:
                return {"skipped": 1, "blobs": 0, "thumbnails": 0}
            keep = self.referenced_hashes() | set(protect) | _hashes(self.edits.all())
            with self._lock:
                for rec in self.state["docs"].values():
                    keep.update((rec.get("files") or {}).values())
            removed = self.blobs.prune(keep)
            thumbs = 0
            if thumbnails is not None and thumbnails.is_dir():
                current = {n.hash for n in self.tree.nodes.values()}
                for path in thumbnails.glob("*.png"):
                    parts = path.stem.split("-")
                    stale = parts[0] not in current or (
                        thumbnail_version is not None and parts[-1] != f"v{thumbnail_version}")
                    if stale:
                        path.unlink(missing_ok=True)
                        thumbs += 1
        log.info("cache collected: %d blobs, %d thumbnails", removed, thumbs)
        return {"skipped": 0, "blobs": removed, "thumbnails": thumbs}

    def clear_cache(self) -> None:
        with self._lock:
            self.blobs.clear()
            shutil.rmtree(self.documents_dir, ignore_errors=True)
            self.state = {"docs": {}}
            self._save_state()

    def _save_state(self) -> None:
        atomic_write_json(self.state_path, self.state)
