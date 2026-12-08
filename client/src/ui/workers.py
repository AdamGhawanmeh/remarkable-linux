"""Background work for the UI: thumbnails, page renders, sync refreshes and cloud
changes.

Results come back as Qt signals on objects living in the GUI thread, so slots run
in the GUI thread. Every job catches its own errors and reports them; nothing
raises across the thread boundary.
"""

from __future__ import annotations

import http.client
import logging
import threading
from pathlib import Path
from typing import Any, Callable

import shiboken6
from PySide6.QtCore import QCoreApplication, QObject, QRunnable, Qt, QThread, QThreadPool, Signal, Slot
from PySide6.QtGui import QImage

from core.auth import AuthClient, AuthError, DeviceRevokedError, NotPairedError, http_error_code, user_agent
from core.models import Document, DocumentTree
from core.sync import SyncClient, SyncError

from .library import LibrarySource
from .export import export_pdf, export_png, export_svg
from .pages import DocumentPages, cover_index, render_content

log = logging.getLogger("rm.ui.workers")

# Failures a background job reports instead of raising.
EXPECTED_ERRORS = (SyncError, AuthError, OSError, ValueError)


def _deliver(owner: QObject, fn: Callable[..., Any], args: tuple = ()) -> None:
    """Run `fn(*args)` unless `owner` was deleted. Always on the GUI thread (or with no
    application), where owners are also deleted, so check and call cannot race."""
    if not shiboken6.isValid(owner):
        return
    try:
        fn(*args)
    except RuntimeError:
        if shiboken6.isValid(owner):      # not a deleted-owner race: a real error
            raise


class _Relay(QObject):
    """App-lifetime object on the GUI thread. Workers never touch an owner's signals:
    they queue (owner, emit) here and the slot runs `emit` on the GUI thread.

    The queued payload holds `owner`'s Python wrapper strongly until delivery. That
    keeps the wrapper (and a Python-owned C++ object without a parent) alive until
    the slot has run, then the reference is dropped; nothing is kept beyond that."""

    deliver = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.deliver.connect(self._run, Qt.ConnectionType.QueuedConnection)

    @Slot(object)
    def _run(self, payload: tuple) -> None:
        owner, fn, args = payload
        payload = None
        _deliver(owner, fn, args)


_relay: _Relay | None = None
_retired: list[_Relay] = []       # relays of an earlier QCoreApplication (tests): never deleted here
_warned_no_relay = False


def _same_thread(a: QThread, b: QThread) -> bool:
    """Whether two QThread wrappers are the same C++ thread (wrapper identity is not
    guaranteed to match)."""
    return shiboken6.getCppPointer(a)[0] == shiboken6.getCppPointer(b)[0]


def _on_gui_thread(app: QCoreApplication) -> bool:
    return _same_thread(QThread.currentThread(), app.thread())


def install_relay() -> _Relay | None:
    """Create the relay (once per QCoreApplication) on the GUI thread; call it at app
    start. Never created on a worker: connecting a signal there, with the GIL held, can
    deadlock against Qt's signal-slot mutex. Returns None, and logs, off the GUI thread
    or without an application."""
    global _relay
    app = QCoreApplication.instance()
    if app is None or not _on_gui_thread(app):
        log.warning("install_relay() must be called on the GUI thread with an application")
        return None
    relay = _relay
    if relay is not None and shiboken6.isValid(relay) and _same_thread(relay.thread(), app.thread()):
        return relay
    if relay is not None:
        _retired.append(relay)
    _relay = relay = _Relay()
    return relay


def emit_from_worker(owner: QObject, fn: Callable[..., Any], *args: Any) -> None:
    """Call `fn(*args)` (usually a bound signal emit) from a worker thread unless
    `owner` has been deleted meanwhile (e.g. the window was closed while a thumbnail
    or export was still running).

    `args` are evaluated by the caller, on the worker, at call time; only the final
    call `fn(*args)` is queued to the GUI thread through the relay. Do NOT pass a
    lambda: it would run late and see rebound or deleted names (an `except ... as err`
    variable is gone by then). Compute every value in the argument list instead.
    On the GUI thread (or with no application) the call runs at once. A worker
    finding no relay (install_relay() never ran on the GUI thread) calls directly,
    as before, and logs that once."""
    global _warned_no_relay
    app = QCoreApplication.instance()
    if app is None:
        _deliver(owner, fn, args)
        return
    if _on_gui_thread(app):
        install_relay()
        _deliver(owner, fn, args)
        return
    relay = _relay
    if relay is None or not shiboken6.isValid(relay) or not _same_thread(relay.thread(), app.thread()):
        if not _warned_no_relay:
            _warned_no_relay = True
            log.debug("no worker relay installed: emitting from the worker thread directly")
        _deliver(owner, fn, args)
        return
    if not shiboken6.isValid(owner):
        return
    relay.deliver.emit((owner, fn, args))


class _Job(QRunnable):
    def __init__(self, fn: Callable[[], None]) -> None:
        super().__init__()
        self.fn = fn
        self.setAutoDelete(True)
        app = QCoreApplication.instance()
        if app is not None and _on_gui_thread(app):       # jobs are started from the GUI thread
            install_relay()

    def run(self) -> None:
        self.fn()


class ThumbnailService(QObject):
    """Cover-page thumbnails clipped to the page frame: the 1404 × 1872 page (3:4)
    for notebooks, the PDF page for PDF-backed pages. Views letterbox them into 3:4.

    Cached in memory and on disk under <cache>/thumbnails/, keyed by the document's
    index hash, so a changed document gets a fresh thumbnail automatically.
    """

    ready = Signal(str)          # document id
    failed = Signal(str, str)    # document id, reason

    def __init__(self, source: LibrarySource, cache_dir: Path, width: int = 2 * 164,
                 threads: int = 3, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.source = source
        self.dir = cache_dir / "thumbnails"
        self.width = width
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(threads)
        self._images: dict[str, tuple[str, QImage | None]] = {}   # id -> (hash, image|None=failed)
        self._pending: set[str] = set()
        self._lock = threading.Lock()

    # Bump when rendering changes so cached thumbnails are redrawn (v2: page templates;
    # v3: landscape documents and landscape templates).
    VERSION = 3

    def _file(self, doc: Document) -> Path:
        return self.dir / f"{doc.hash}-{self.width}-v{self.VERSION}.png"

    def thumbnail(self, doc: Document) -> QImage | None:
        """The thumbnail if available; otherwise schedule it and return None."""
        with self._lock:
            known = self._images.get(doc.id)
            if known and known[0] == doc.hash:
                return known[1]
            if doc.id in self._pending:
                return None
        path = self._file(doc)
        if path.exists():
            image = QImage(str(path))
            if not image.isNull():
                with self._lock:
                    self._images[doc.id] = (doc.hash, image)
                return image
        with self._lock:
            self._pending.add(doc.id)
        self.pool.start(_Job(lambda: self._render(doc)))
        return None

    def has_failed(self, doc: Document) -> bool:
        with self._lock:
            known = self._images.get(doc.id)
            return bool(known and known[0] == doc.hash and known[1] is None)

    def _render(self, doc: Document) -> None:
        try:
            pages = DocumentPages(self.source, doc)
            try:
                if not pages.pages:
                    raise ValueError("document has no pages")
                index = cover_index(doc, len(pages.pages))
                frame = pages.content(index).frame()
                image = pages.render(index, self.width / frame.width(), crop="clip")
            finally:
                pages.close()
            self.dir.mkdir(parents=True, exist_ok=True)
            image.save(str(self._file(doc)))
            with self._lock:
                self._images[doc.id] = (doc.hash, image)
                self._pending.discard(doc.id)
            emit_from_worker(self, self.ready.emit, doc.id)
        except EXPECTED_ERRORS as err:
            log.info("no thumbnail for %s: %s", doc.id, err)
            with self._lock:
                self._images[doc.id] = (doc.hash, None)
                self._pending.discard(doc.id)
            emit_from_worker(self, self.failed.emit, doc.id, str(err))

    def wait(self, msecs: int = 30000) -> bool:
        return self.pool.waitForDone(msecs)


class PageRenderer(QObject):
    """Renders viewer pages off the GUI thread; stale results are dropped by token."""

    rendered = Signal(int, QImage)      # token, image
    failed = Signal(int, str)           # token, reason

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)

    def request(self, token: int, pages: DocumentPages, index: int, width_px: float) -> None:
        """Render page `index` so its frame (screen page or PDF page) is `width_px` wide;
        ink or text beyond the frame extends the image (scrollable, faithful)."""
        def job():
            try:
                content = pages.content(index)
                scale = width_px / content.frame().width()
                image = render_content(content, scale, crop="page")
            except EXPECTED_ERRORS as err:
                emit_from_worker(self, self.failed.emit, token, str(err))
                return
            emit_from_worker(self, self.rendered.emit, token, image)
        self.pool.start(_Job(job))

    def wait(self, msecs: int = 30000) -> bool:
        return self.pool.waitForDone(msecs)


# Page-drawing export formats: kind -> writer(DocumentPages, path, progress=, indexes=).
WRITERS = {"pdf": export_pdf, "png": export_png, "svg": export_svg}


class ExportCancelled(Exception):
    """Raised inside an export job once Exporter.cancel() was called."""


class Exporter(QObject):
    """Exports a document to PDF, PNG or SVG images, or .rmdoc, in the background, one
    at a time.

    Every job ends with exactly one of finished, failed or cancelled: an error nobody
    expected (pypdf raises all kinds on unusual PDFs) is reported as a failure too,
    rather than leaving the export running forever.
    """

    progress = Signal(int, int)      # pages done, total
    finished = Signal(str)           # written path
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, source: LibrarySource, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.source = source
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self.running = False
        self._cancel = threading.Event()
        # Experimental/AnnotatePdfs, read when an export starts (ui.export.annotate_pdfs_enabled)
        self.annotate_pdfs: Callable[[], bool] = lambda: False

    def export(self, kind: str, doc: Document, path: str, pages: list[int] | None = None,
               password: str = "", keep_password: bool = False) -> bool:
        """Export `doc` (only the pages at indexes `pages`, for PDF, PNG or SVG, if given).
        `password`: the one ExportDialog asked for a password-protected PDF (given to
        ui.pdflock first, in memory); `keep_password`: a PDF export is protected with it."""
        if self.running:
            return False
        self.running = True
        cancel = self._cancel = threading.Event()
        annotate = bool(self.annotate_pdfs()) if kind == "pdf" else False

        def report(done: int, total: int) -> None:
            if cancel.is_set():
                raise ExportCancelled()
            emit_from_worker(self, self.progress.emit, done, total)

        def job():
            try:
                if cancel.is_set():
                    raise ExportCancelled()
                if kind in WRITERS:
                    if password:
                        from .pdflock import unlock
                        pdf = self.source.pdf_path(doc)
                        if pdf is not None and not unlock(pdf, password):
                            raise ValueError("Incorrect password")
                    document = DocumentPages(self.source, doc)     # own PDF handle for this thread
                    write = WRITERS[kind]
                    extra = {"password": password} if kind == "pdf" and password and keep_password else {}
                    if annotate:
                        extra["annotate"] = True
                    try:
                        result = write(document, path, progress=report, indexes=pages, **extra)
                    finally:
                        document.close()
                elif kind == "rmdoc":
                    result = self.source.export_rmdoc(doc, path)
                else:
                    raise ValueError(f"unknown export format {kind!r}")
            except ExportCancelled:
                self.running = False
                emit_from_worker(self, self.cancelled.emit)
                return
            except Exception as err:
                if not isinstance(err, EXPECTED_ERRORS):
                    log.exception("exporting %s to %s", doc.id, path)
                self.running = False
                emit_from_worker(self, self.failed.emit, f"{type(err).__name__}: {err}")
                return
            self.running = False
            emit_from_worker(self, self.finished.emit, str(result))
        self.pool.start(_Job(job))
        return True

    def cancel(self) -> None:
        """Stop the running export at its next page (a PDF's pages are drawn before
        anything is written, so nothing is left behind)."""
        self._cancel.set()

    def wait(self, msecs: int = 60000) -> bool:
        return self.pool.waitForDone(msecs)


class Mutator(QObject):
    """Runs cloud changes (imports, new folders, renames, moves, favorites, trash) in
    the background, strictly one after another, so the UI never waits on the network.

    A change is a callable `change(sync, progress)` using the SyncClient's write API;
    `progress(done, total)` reports uploaded bytes.
    """

    started = Signal(str)                # what
    progress = Signal(str, int, int)     # what, bytes uploaded, total bytes
    finished = Signal(object, str)       # DocumentTree, message
    failed = Signal(str)

    def __init__(self, source: LibrarySource, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.source = source
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)

    def run(self, what: str, change: Callable[[SyncClient, Callable[[int, int], None]], object],
            done: str, on_done: Callable[[bool], None] | None = None, quiet: bool = False) -> bool:
        """`on_done(ok)`, if given, runs on the GUI thread after finished/failed. A `quiet`
        change (one the user did not ask for, such as saving the reading position) logs its
        failure instead of reporting it."""
        after = on_done or (lambda ok: None)
        if not self.source.writable:
            if not quiet:
                self.failed.emit(f"{what}: not possible offline")
            after(False)
            return False

        def job():
            emit_from_worker(self, self.started.emit, what)
            try:
                change(self.source.sync, lambda sent, total: emit_from_worker(
                    self, self.progress.emit, what, sent, total))
                tree = self.source.sync.tree
            except EXPECTED_ERRORS as err:
                if quiet:
                    log.warning("%s failed: %s", what, err)
                    emit_from_worker(self, after, False)
                else:
                    emit_from_worker(self, self._report_failure, f"{what} failed: {err}", after)
                return
            emit_from_worker(self, self._report_done, tree, done, after)
        self.pool.start(_Job(job))
        return True

    # GUI-thread steps: emit the signal, then run the caller's `on_done` (two actions in
    # order, so one named method with eagerly computed arguments).
    def _report_failure(self, message: str, after: Callable[[bool], None]) -> None:
        self.failed.emit(message)
        after(False)

    def _report_done(self, tree: object, message: str, after: Callable[[bool], None]) -> None:
        self.finished.emit(tree, message)
        after(True)

    def wait(self, msecs: int = 60000) -> bool:
        return self.pool.waitForDone(msecs)


class Account(QObject):
    """Logs in and out in the background, one after the other (both call the auth host).

    login(code): pair with the one-time code and fetch the first user token
    (AuthClient.login). logout(remote): delete this device on the server (unless
    `remote` is False), forget the tokens, then run `after`, e.g. to clear the library.
    """

    loggedIn = Signal()
    loginFailed = Signal(object)     # the AuthError
    loggedOut = Signal()

    def __init__(self, auth: AuthClient, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.auth = auth
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)

    def login(self, code: str) -> None:
        def job():
            try:
                self.auth.login(code)
            except AuthError as err:
                emit_from_worker(self, self.loginFailed.emit, err)
                return
            emit_from_worker(self, self.loggedIn.emit)
        self.pool.start(_Job(job))

    def logout(self, remote: bool = True, after: Callable[[], None] = lambda: None,
               before: Callable[[], None] | None = None) -> None:
        """`before` (the logout sync, needs the tokens) runs first when the logout is remote;
        whatever it raises is logged and the logout goes on (3.29 forces the logout)."""
        def job():
            if remote and before is not None:
                try:
                    before()
                except Exception as err:    # noqa: BLE001 - the logout must not depend on it
                    log.warning("logout sync failed: %s: %s", type(err).__name__, err)
            try:
                self.auth.unpair(remote=remote)
                after()
            except EXPECTED_ERRORS as err:      # e.g. a read-only cache: still logged out here
                log.error("logging out: %s", err)
            emit_from_worker(self, self.loggedOut.emit)
        self.pool.start(_Job(job))

    def wait(self, msecs: int = 60000) -> bool:
        return self.pool.waitForDone(msecs)


class Syncer(QObject):
    """Runs LibrarySource.refresh() in the background, one at a time. `unauthorized`
    (instead of `failed`) means the cloud no longer accepts this client: log in again."""

    finished = Signal(object)    # DocumentTree
    failed = Signal(str)
    unauthorized = Signal(str)
    started = Signal()
    progress = Signal(int, int, bool)    # entries transferred, scheduled; throttled

    def __init__(self, source: LibrarySource, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.source = source
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)
        self.running = False
        self.last_error: Exception | None = None     # why the last sync failed
        # Post-sync cleanup: `protect()` runs on this thread when a sync starts (what is
        # open then), `collect(protected)` on the worker after a sync that succeeded.
        self.protect: Callable[[], set] | None = None
        self.collect: Callable[[set], object] | None = None

    def refresh(self) -> bool:
        if self.running:
            return False
        self.running = True
        self.started.emit()
        protected = set(self.protect()) if self.protect is not None else set()

        def progress(transferred: int, scheduled: int, throttled: bool) -> None:
            emit_from_worker(self, self.progress.emit, transferred, scheduled, throttled)

        def job():
            try:
                tree: DocumentTree = self.source.refresh(progress)
            except (DeviceRevokedError, NotPairedError) as err:
                self.running, self.last_error = False, err
                emit_from_worker(self, self.unauthorized.emit, f"{type(err).__name__}: {err}")
                return
            except EXPECTED_ERRORS as err:
                self.running, self.last_error = False, err
                emit_from_worker(self, self.failed.emit, f"{type(err).__name__}: {err}")
                return
            if self.collect is not None:
                try:
                    self.collect(protected)
                except Exception:          # cleanup never fails a sync  # noqa: BLE001
                    log.exception("post-sync cache cleanup")
            self.running = False
            emit_from_worker(self, self.finished.emit, tree)
        self.pool.start(_Job(job))
        return True

    def wait(self, msecs: int = 60000) -> bool:
        return self.pool.waitForDone(msecs)


class InternetCheck(QObject):
    """The sync check's internet test (Checker::checkInternetConnection): GET
    /discovery/v1/endpoints on the gateway, in the background. `finished(ok, code)`: ok
    unless there was no answer or it was HTTP 400-599 (as the app's Reply judges it);
    `code` is the app's http::Error for a failure without an answer, else None."""

    finished = Signal(bool, object)

    def __init__(self, auth: AuthClient, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.auth = auth
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(1)

    def start(self) -> None:
        def job():
            code = None
            try:
                resp = self.auth.transport("GET", self.auth.resolver.discovery_url(), {"User-Agent": user_agent()},
                                           None, self.auth.settings.http_timeout_s)
                ok = not 400 <= resp.status <= 599
            except (OSError, http.client.HTTPException) as err:
                log.info("internet check failed: %s: %s", type(err).__name__, err)
                ok, code = False, http_error_code(err)
            emit_from_worker(self, self.finished.emit, ok, code)
        self.pool.start(_Job(job))

    def wait(self, msecs: int = 60000) -> bool:
        return self.pool.waitForDone(msecs)
