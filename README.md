# reMarkable Linux client (unofficial)

> **Unofficial, independent community project.** It is not affiliated with, endorsed
> by, sponsored by or supported by reMarkable AS. "reMarkable" is a trademark of
> reMarkable AS, used here only to say what this software works with. This repository
> contains **no** reMarkable code, interface files, fonts, icons or other assets; see
> [Legal](#legal).

A native Linux desktop client for your reMarkable library. It runs the official
reMarkable desktop app's own interface (its QML, fonts and icons, unmodified) on a
from-scratch Python/Qt implementation of everything underneath: cloud sync, the `.rm`
notebook renderer, PDF/EPUB viewing, page templates, PDF, PNG, SVG and `.rmdoc` export,
imports, folders, moves and the trash, and Screen Share from the tablet. It is a reader
and organiser; editing notebook pages is being added, starting with images (experimental). See
[Feature status and roadmap](#feature-status-and-roadmap) for exactly what works.

It works on a **bring-your-own-asset** basis: `install.sh` takes reMarkable's official
Windows installer (downloaded from reMarkable, or a copy you already have), unpacks
`reMarkable.exe` from it **without running it**, and extracts the interface, fonts,
icons, templates and translations on your machine. Nothing extracted is ever part of
this repository, and nothing leaves your computer.

## Prerequisites

- Linux on x86_64 (on other architectures, provide a Qt 6.10 SDK with `--qt`)
- Python 3.10 to 3.14, with `venv`
- CMake 3.21 or newer, a C++17 compiler (g++ or clang++), and ninja or make
- fontconfig (`fc-cache`), for installing the fonts
- A network connection, and about 2.5 GB of free space while building (most of it
  briefly, while Qt's archives unpack); the app itself takes 350 MB once the build files
  are removed

| Distribution | Command |
|---|---|
| Fedora | `sudo dnf install python3 cmake gcc-c++ ninja-build fontconfig` |
| Debian, Ubuntu | `sudo apt install python3 python3-venv cmake g++ ninja-build fontconfig` |
| Arch | `sudo pacman -S python cmake gcc ninja fontconfig` |

X11 sessions on Debian/Ubuntu may also need `libxcb-cursor0` for Qt.

## Quick start

```sh
git clone https://github.com/AdamGhawanmeh/remarkable-linux.git && cd remarkable-linux && ./install.sh
```

`install.sh` asks first, then works unattended for a few minutes:

```
Download official reMarkable Windows installer (~95 MB) from remarkable.com? [Y/n]:
Download Qt 6.10.3 build files (qtbase + qtdeclarative, ~140 MB) from download.qt.io into build/qt? [Y/n]:
Install the reMarkable fonts into ~/.local/share/fonts/remarkable-linux/? [Y/n]:
Install a "reMarkable Linux" launcher into ~/.local/share/applications/remarkable-linux.desktop (and its icon)? [Y/n]:
```

(The Qt question only appears if no Qt 6.10 SDK is found.) It then checks the
installer's SHA-256, unpacks `reMarkable.exe` from it without running it, extracts what
the client needs, builds the small native module in a temporary build environment, runs
the offline tests, and compiles the client into a **standalone app**,
`dist/remarkable-linux/`, which it self-tests before installing the launcher. Finally:

```
Build complete! Would you like to remove temporary build artifacts and downloads to free disk space (~1.1 GB)? [Y/n]:
```

Yes leaves the checkout as cloned plus `dist/`. No keeps everything, for development.

Already have the installer, or an installed `reMarkable.exe` (for example from a
Windows machine)? Pass it instead of downloading:

```sh
./install.sh --exe ~/Downloads/reMarkable-3.29.0.1804-win64.exe
./install.sh --exe /path/to/reMarkable.exe
```

For automated runs, `./install.sh --yes` answers every question with yes.

### Options

| Option | Effect |
|---|---|
| `--exe PATH` | Use this installer or `reMarkable.exe` instead of downloading |
| `-y`, `--yes`, `--non-interactive` | Answer yes to every question (downloads, fonts, launcher, cleanup) |
| `--qt SDK` | Build against this Qt 6.10 SDK (e.g. `~/Qt/6.10.3/gcc_64`) instead of looking in `build/qt` and `~/Qt` and otherwise downloading `qtbase` + `qtdeclarative` 6.10.3 with [aqtinstall](https://github.com/miurahr/aqtinstall) |
| `--python PATH` | The Python for the build environment (`PYTHON=... ./install.sh` also picks the one that runs the installer) |
| `--no-desktop` | Do not offer the fonts and launcher |
| `--no-tests` | Skip the offline tests |
| `--keep-build` | Keep the build files without asking |
| `--latest` | Use whatever installer reMarkable currently serves, even if untested |
| `--allow-untested` | Accept a `reMarkable.exe` other than the verified build |
| `--uninstall` | Remove the launcher, icon, fonts and `dist/remarkable-linux/` |

Re-running `install.sh` is safe; it reuses what it already downloaded, if you kept it.

### Supported version

The client is verified against **reMarkable desktop 3.29.0 (build 1804)**, whose
`reMarkable.exe` has SHA-256
`42390f0099e60e8712a37e1146355a16e993ba5c1ef14226750bcb2fefc376d3`. A newer release can
change its QML or the C++ types the QML expects, so by default `install.sh` downloads
3.29.0.1804 even when reMarkable's "latest" link points to something newer, and refuses
other builds unless you pass `--allow-untested` or `--latest`.

## Usage

Start **reMarkable Linux** from your applications menu (it also offers *Open Offline*
and *Open Demo Library*), or run the standalone app directly:

```sh
dist/remarkable-linux/remarkable-linux            # your library, then a background sync
dist/remarkable-linux/remarkable-linux --offline  # the cached library only, no network
dist/remarkable-linux/remarkable-linux --demo     # a built-in demo library, no account needed
```

The first time you start it, the app shows reMarkable's own log-in screen. Click
**Log in**: your browser opens <https://my.remarkable.com/device/desktop/connect>, which
shows an 8-letter one-time code. Paste the code into the app and click **Pair the app**.
Your library then syncs into the same window, and the app stays logged in from then on.
**Account > Log out** removes this computer from your account and deletes the local
copy of your library. The demo library opens only with `--demo`.

Your data stays in your home directory, outside the checkout:

| Path | Contents |
|---|---|
| `~/.config/remarkable-linux/` | Device and user tokens (`auth.json`, mode 0600), settings |
| `~/.cache/remarkable-linux/` | The synced library and thumbnails (old versions and thumbnails nothing uses any more are deleted after each sync; pending edits and open documents are never touched) |

Imports, new folders, renames, moves, favorites and the trash change your reMarkable
cloud, as the official app does. So does closing a document: the page you were on and
when you opened it are saved (`lastOpenedPage`, `lastOpened`), so the document reopens
there on every device (`lastOpened` never goes back behind a later opening on another
device). Nothing else about the document changes. `--offline` never writes.

`dist/remarkable-linux/` contains reMarkable's extracted assets: it is for your own use,
not for sharing (see [Legal](#legal)).

### Development and tests

Keep the build files (`./install.sh --keep-build`, or answer no to the cleanup
question), then run the client from source and the tests with the build environment:

```sh
build/venv/bin/python client/run.py --demo
QT_QPA_PLATFORM=offscreen build/venv/bin/python -m unittest discover -s client/tests
client/.venv/bin/python -I client/tools/run_offline_tests.py -j 4
```

The 1,341 offline tests use a fake cloud and synthetic documents; they need no account
or network. `install.sh` runs them before building the standalone app.
`client/tools/run_offline_tests.py` runs the test modules in parallel, each in its own
process with its own temporary config, cache and data directories (`-j N`, module names
to run a subset, `--verbose`; see its docstring).
`client/tools/rm_roundtrip.py` (`--jobs N` for parallel checking) checks the page writer against your own cached pages:
every page must come back byte for byte, and take an image, a move and a delete without
any other block changing (it prints counts only). `client/tools/search_toc_corpus.py`
loads the table of contents of every cached PDF and EPUB and searches every cached page,
and `client/tools/pdf_text_corpus.py` selects text on every cached PDF and EPUB page
(each line, a word on it, the whole page), both in memory and read-only (counts only).

## Feature status and roadmap

What runs on screen is always the official app's interface. Behind it, some of the
app's features are implemented and some are not yet. Those not implemented are
disabled the way the official app disables them, or say "not available on Linux yet"
when you use them.

### Working

| Area | What works |
|---|---|
| Interface | The official desktop app's own QML, fonts, icons and translations, unmodified (1:1 UI) |
| Log in | The app's log-in wizard with a one-time code from my.remarkable.com; **Log out** first does what the official app's logout sync does (it lets your pending uploads finish, asks the cloud whether any of your documents' files are missing there, and uploads those again), then removes this computer from your account. This logout check has been tested against a stand-in cloud only, not yet against the real one |
| Cloud sync | Your library from reMarkable's cloud (sync v3/v4); documents download on demand |
| Live sync | Changes from your tablet or phone appear on their own, as in the official app: the cloud's notifications socket announces each sync of another device ("SyncComplete"), and the client syncs shortly after (a burst of announcements makes one sync; one that arrives during a sync makes one more after it; a reconnection of the socket syncs what it may have missed). Its own announcements are ignored. Nothing syncs on its own while logged out, offline (`--offline`) or while the network is down; it catches up once the network is back. Where you are stays as it is: the library keeps its folder and selection, and an open page that changed is redrawn in place (while you select or type on it, once you finish). Edits not uploaded yet are kept and drawn over the new version of the page, never dropped |
| Outgoing sync | With editing turned on (Settings > Editing), your edits upload in the background: after a short pause when **Upload edits automatically** is on, otherwise with **Upload now** or **Check sync**. The library shows which documents have edits waiting (cloud-upload icon) or failed to upload (cloud-x: click to retry). Offline they stay on disk and go once you are back online |
| Sync status | Settings > Cloud > **Check sync** runs the official app's checks (network, log-in, internet, then a full sync) with its messages; sync progress ("Syncing (3 of 10)"), "No cloud connection" while the network is down, and "Unable to sync" when a sync fails |
| Offline cache | The cached library opens at once, also without a network; `--offline` never connects or writes |
| Library | My files and folders, Notebooks, PDFs, Ebooks, Favorites, Trash, sort orders, grid and list views, thumbnails |
| Search | Title search across the library (Ctrl+F) |
| Search in documents | Ctrl+F inside a document: the text of PDF and EPUB pages and your typed text, case-insensitive; "Page only" (searched as you type) or the whole document (Return), with the official app's progress bar and "2 / 5" count; Return and Shift+Return (or the arrows) step through the hits and wrap around, turning pages; every hit on the page shown is highlighted, the current one darker, at any zoom; Escape closes it. Hits follow the document's own page order, so pages you inserted or moved are allowed for. Handwriting is not searched: the official desktop app 3.29 does not search it either (it has no handwriting index and never reads the tablet's `.searchablepages` files), and their format is not known (ARCHITECTURE.md §5.7) |
| Select and copy PDF/EPUB text | Drag across the text of a PDF or EPUB page to select it, across lines and paragraphs, forward or backward; double-click selects a word (a triple click too, as in the official app); Ctrl+C or right-click > Copy puts it on the clipboard, lines joined by line breaks, ligatures spelled out, ready to paste into other programs or into a notebook's typed text. The highlight follows the text at any zoom, scroll and screen scaling (HiDPI). A click elsewhere, turning the page, closing the document or taking up a pen, the eraser, the lasso or typing clears it; Esc clears it first, then closes the document as before. Pages you inserted have no PDF text to select. Text the PDF places off the page (as some EPUB renditions do) is left out |
| Table of contents | `LibraryController.loadTableOfContents` answers as the app does: a PDF's outline (nested), or an EPUB's own table of contents placed on the pages of its PDF version, each entry on the page that shows it (inserted and moved pages allowed for); nothing for documents without one. The official desktop app has no table of contents panel; this one adds its own: a Contents button (top right of a PDF or EPUB that has a table of contents, or Ctrl+Shift+T) opens a list of its chapters and sections along the right edge, indented by level, with their page numbers and the chapter you are reading marked. Click one to go to its page (pages you inserted or moved are allowed for); Escape or the button closes the list |
| Tags | Tags set on the tablet are listed in Tags, and the library filters by them |
| File operations | New folder, rename, move (drag, Move, Cut and Paste), favorite, move to trash, restore, delete, empty trash |
| Import | PDF and EPUB, from Import or by dragging files onto the window; imported PDFs open at once |
| Viewer | Notebooks (`.rm` v3/v5/v6: ink, highlighters, pencils and paintbrushes with the official app's textures (pencils and the Shader drawn by the official app 3.29's own rules), typed text, page templates including the Hexagon and Calligraphy ones the app draws itself), PDFs and EPUBs with your annotations and the tablet's text highlights, PDF links, page overview, zoom (Ctrl++, Ctrl+-, Ctrl+0), page turning (Left/Right arrows) |
| Reading position | Documents reopen at the page you left; synced like the official app |
| Export | PDF (vector: the original PDF pages, with your ink on top), SVG (one file per page: vector ink, templates and typed text; a PDF page underneath as an embedded image), PNG (one image per page at 226 DPI), `.rmdoc`; whole documents or selected pages, with progress and cancel |
| Screen Share | LiveView of your tablet's screen (Account > Screen Share, or accept the tablet's request) |

### In progress and known limitations

| Area | Status |
|---|---|
| Editing pages | See [Editing (experimental)](#editing-experimental) below: images, typed text, drawing, the eraser, undo/redo of all of them, and adding, duplicating, moving and deleting pages work; on PDFs and EPUBs too, except typed text on the PDF/EPUB pages themselves: as in the official app, text can be typed only on pages you inserted into the document (the Text button shows only there). |
| Editing tags | **Working.** The Tag dialog on documents, folders and pages adds and removes tags as the official app does: ticked tags are kept or added (new ones timestamped now), unticked ones removed, half-ticked ones (only some of the chosen items have them) left alone; the item's `lastModified` is updated. Uploaded at once, like a rename. Pages added here and not uploaded yet cannot be tagged until their edits are uploaded. |
| Duplicating documents | **Working.** Copy, then Paste, in the library makes a copy named as the official app names it ("Name copy", "Name copy 2", ...; translated), with new page ids and the same page files, as the app's copies are; it is uploaded at once like an import (only its `.content` and `.metadata` are new; the cloud already has the rest). A document with edits not uploaded yet is copied as shown, with them. Folders cannot be copied, as in the official app. A clean copy (the official `cloneEntry(..., clean)`, the tablet's copy without annotations; the desktop app's own screens never offer it) is made of PDFs and ebooks as the app makes one: the same PDF/EPUB, a fresh page list (one page per PDF page), none of the pages' ink, pictures, highlights or thumbnails, and not the edits waiting to be uploaded; a notebook cannot be cleaned. |
| EPUBs | Shown through their PDF version. An EPUB imported here gets that PDF made here, laid out as the official desktop app lays it out (EB Garamond, its page size, margins and line spacing), and uploaded with it, so it opens at once; ebooks uploaded elsewhere without one open once a tablet has made it. There is no reflowing, font or margin setting (the official desktop app has none either). |
| Documents from a newer reMarkable | Refused, as the official app refuses them: a document whose format is newer than 3.29 reads shows the official "Software update" dialog, an archived one "Unable to view", and neither is opened or changed here (nor are pages with blocks newer than 3.29 reads). |
| Sync protocol | The cloud's sync v3/v4 (index schemas 3 and 4). The newer generation-tree protocol the official app also has is not implemented: if the cloud ever asks for it, this app says so and syncs nothing rather than guessing. |
| Documents busy exporting or downloading | **Working.** While a document is being exported, or its files are being downloaded, the library shows it so, and moving, copying, deleting, renaming or exporting it again is refused, as in the official app. |
| Your account | **Working.** The account menu shows your name, email and account type (Google or Facebook log-ins) and the Account dialog knows whether you have a subscription, read from your log-in token on this computer (nothing is sent or logged). As in the official app, any subscription level in the token counts as subscribed, and it is shown with each word capitalised ("Connect"); no level reads "Not subscribed". |
| Landscape notebooks | **Working, not yet tried on a tablet.** A notebook whose orientation is landscape shows its pages wide, as the official app does: the page is the paper's landscape bounds (1872 × 1404 on the default paper), nothing is turned, and landscape templates ("LS …") are laid out across it. Thumbnails, the page overview and PDF, PNG and SVG exports are wide too. |
| What's new | The official release-notes dialog appears once on the first start after an update, as in the official app, until it is closed. |
| Password-protected PDFs | **Working.** A PDF that needs a password shows the padlock and "Password protected PDF" in the library; opening it shows the official password dialog, which says "Incorrect password" until the right one is typed, then opens the document. The password is kept in this app's memory only, until it quits (or you log out): never written to disk or logged. Exporting such a PDF uses it too, and "Keep password protection" exports a PDF protected as the original is, as the official app does: the same encryption (RC4 or AES, at the original's strength) and the same permissions, with the password you typed. The original's separate owner password cannot be known, so the password you typed is used for both; a PDF that was not encrypted, or a notebook, is protected with AES-256. The PDF must be downloaded once (opened, or synced) before the app can tell it is locked. |
| Converting handwriting to text | **Working against a stand-in only, not yet tried on the real cloud.** Convert to text (the page's menu or the page overview: a new page of typed text after the page; the selection's Convert: the text pasted where the strokes were, one Undo for both) in the language chosen in Settings > Handwriting conversion language, through reMarkable's cloud recogniser as the official app uses it (needs to be logged in and online). List lines ("- ", "• ", "☐ ", …) become bullet and checkbox paragraphs; the text is also put on the clipboard. Unlike the official app, a conversion that fails (offline, no text found, a server error) or is cancelled always puts the selected strokes back. |
| Not on Linux | The share sheet (Share), scanning documents, in-app updates (Sparkle), reflashing a tablet over USB (recovery), the retail demo reset, macOS's account deletion and the app's usage reports. These are left out on purpose: [ARCHITECTURE.md §2.2](ARCHITECTURE.md) lists every part of the official app's interface that does nothing here, and why; `client/tools/bridge_stub_audit.py --check` keeps that list complete. Import from **File > Import** uses your desktop's file chooser. |

### Editing (experimental)

Editing is being built feature by feature, each one the way the official app does it
(verified against `reMarkable.exe` and real pages), and is **off** until you turn it on.
**Settings > Editing** (in the app's General settings, under Cloud) has two switches,
both off by default and kept in `~/.config/remarkable-linux/settings.ini`:

- **Edit notebooks, PDFs and ebooks** turns the app's own editing interface on for your
  library (not for documents in the trash).
- **Upload edits automatically** uploads your edits in the background a few seconds
  after you stop editing, and at once when you leave the document. Off, edits wait
  until you click **Upload now** (in the same place) or **Check sync**.

```sh
client/.venv/bin/python client/run.py --edit-notebook NAME     # or REMARKABLE_EDIT_NOTEBOOK=NAME
```

limits editing to the one notebook, PDF or ebook with that name (not in the trash, and
no other notebook, PDF or ebook may share the name), whatever the setting says; the
Editing switch then shows "Only “NAME”". Nothing passes it for you: the launcher that
`install.sh` installs starts the app without it, so normally Settings > Editing alone
decides.

Edits are kept on this computer (`~/.cache/remarkable-linux/pending/`) and drawn over
the page until they are uploaded. A document with edits waiting shows the cloud-upload
icon in the library, with a progress bar while it uploads; a failed upload shows the
cloud-x icon, and clicking it tries again. Offline, edits wait and go once the network
is back (retrying every 5 s, then less often, up to every 5 minutes). Uploads and live
sync take turns, never both at once. When another device changes a page you have edits
on, live sync redraws it with the other device's changes and your edits over them, and
the upload applies your edits to that newer version. You can keep drawing or typing
while an upload runs: those edits go with the next one, and undo still works after
your own uploads.

| Feature | Status |
|---|---|
| Images: insert | **Working.** Drop a PNG or JPEG file on a page. It is stored as the official app stores one (turned as its EXIF says, scaled to at most 3200 px, PNG with transparency or else JPEG, at most 3 MiB), placed one unit a pixel at the drop point, and selected. The page's existing content is kept byte for byte. |
| Images: select, move, resize, turn, delete | **Working.** Click an image (also one placed on the tablet) for the app's selection box: drag it to move, a corner to resize, the round handle to turn (saved when the selection closes, as one edit); Delete, Backspace or the bin deletes. Saved as the tablet saves it (a moved image replaces its old item and records a `moveId`; a deleted one leaves a deleted item and its file leaves the document). Verified on a reMarkable: moved, resized and turned images sync and show there. |
| Strokes pasted while typing | **Working, not yet tried on a tablet.** With strokes or images copied, Ctrl+V in text mode does what the official app does: the text makes room after the cursor (new empty lines, as many as the items need), the items are centred on the text in that room (an image is shrunk to the text's width if it is wider), and the strokes are anchored to that part of the text, so they move with it when lines are added or removed above. One Undo takes the items and the room away. Images are placed in the room but not anchored. |
| Images: copy, cut, paste | **Working.** Ctrl+C, Ctrl+X, Ctrl+V or the selection menu. A pasted image is a new copy (its picture stored again under a new file name and key) placed at the mouse. A picture copied in another program (an image, an image file, a picture from a web page) pastes onto the page. As in the official app, copying here puts nothing on the system clipboard. |
| Upload | **Working.** In the app: automatic (Settings > Editing > Upload edits automatically), **Upload now**, or **Check sync**, in the background; offline or when another device keeps syncing it retries with backoff, and nothing pending is dropped. From a terminal, `client/tools/push_edits.py` prints exactly what would be sent (document and page ids, the `.content`/`.metadata` fields that change, every file), without connecting; `--confirm DOCUMENT_ID` uploads; `--discard DOCUMENT_ID` forgets them. Both upload through the same code (`core/outbox.py`), one at a time. |
| Drawing (pens, highlighter) | **Working, not yet tried on a tablet.** A pen toolbar at the left of the page (in the notebook that may be edited): Fineliner, Ballpoint, Marker, Pencil, Mechanical pencil, Paintbrush, Highlighter, Calligraphy pen, Shader; Thin, Medium, Thick; Black, Grey, White, Blue, Red, Green, Yellow, Pink, Cyan (the highlighter has its own: yellow, green, pink, blue, orange, grey, stored as the tablet stores them, as ARGB colours). Click a tool, then draw with the mouse or a stylus (pressure and tilt are used); click it again or press Escape to put it down. Each stroke's points are made as the app's pen code makes them and stored byte for byte as the tablet stores them. The tool, size and colour are kept with the notebook, as the tablet keeps them. On a page with typed text, each stroke is attached to the line of text it was drawn by, grouped with nearby handwriting, as the official app does, so it moves with that line when text above it is added or removed. Straight lines: hold the pen still for half a second at the end of a stroke and it becomes a straight line from where it started; keep dragging to place its end (nearly level or upright lines snap level or upright), then lift. Shapes (rectangles, circles, ...): not available. The official desktop app 3.29 contains only the part that finishes a shape, not the part that recognises one, so there is nothing to port; only straight lines are made. |
| Eraser | **Working, not yet tried on a tablet.** The eraser tool (or Alt, or a stylus's eraser end) deletes what it crosses and leaves the pieces the app leaves, handwriting anchored to typed text included; after an erase on such a page the pieces are regrouped and attached to the text again as the official app does. The tablet's other two eraser modes are in the pen toolbar too: **Erase selection** (draw round an area: what lies inside goes, what crosses its edge is cut there) and **Erase all** (a button: every stroke of the active layer goes at once, images stay; on a page with typed text, handwriting groups it leaves empty are detached from the text, as in the official app). Each is one undo step, active layer only. An undone erase puts the strokes back exactly where they were in the stacking order. On PDF and EPUB pages the eraser, Erase selection, Erase all and deleting a layer also remove text highlights made on the tablet, as the official app does: a highlight goes whole once more than half of its line boxes are under the eraser (a pass over a corner leaves it), and undo brings it back. |
| Hide template | **Working.** View > Hide template (or the Layers panel's Template/Background row) draws the page without its template, or without the PDF page, until shown again. On edit-enabled pages it persists to the page's `SceneInfo` (field 2, undoable); on read-only pages it toggles live without writing. |
| Typed text | Works (not yet tried against the tablet): the Text button, typing, Enter, Backspace/Delete (Ctrl: a word), arrows/Home/End (Shift selects, Ctrl by word or paragraph), Ctrl+1–7 or the format menu for Title, Subheading, Subheading 2, Body, bullet, numbered and checkbox lists (a list button again cycles its indent; Tab/Shift+Tab too), `* ` at a paragraph start for a bullet, Ctrl+B/Ctrl+I, plain-text copy, cut and paste, undo/redo. Shift+Enter breaks the line inside a paragraph (U+2028, as the app types it), and a click on a checkbox checks or unchecks it (one undo step). Kept as pending edits after a 1 s pause and when leaving text mode. On PDFs and EPUBs, text goes only on pages inserted into the document, as the official app allows (its Text button shows only there). Not yet: the checkbox/numbered typing shortcuts, links, clicking below the text to add lines. |
| Selecting strokes: move, resize, turn, copy, cut, paste, delete | **Working, not yet tried on a tablet.** The official selection tool (drag a rectangle; Shift+drag adds or removes) or the lasso at the bottom of the pen toolbar (takes what lies wholly inside) selects strokes and images. Drag the box to move, a corner to resize, the round handle to turn: nothing is written until the selection closes (click outside, Escape, another tool), and then the whole gesture is one edit and one undo step, saved as the official app saves it (each item replaced by a new one whose `moveId` names the item it first was). Ctrl+C / Ctrl+X / Ctrl+V and the selection menu copy, cut and paste (a pasted copy is selected; moving it before closing the selection is the same undo step); Delete or Backspace deletes. Strokes anchored to typed text move in their group but are not re-anchored. |
| New notebooks and Quick sheets | **Working, not yet tried on a tablet.** With editing turned on, Ctrl+N (or File > Create a new notebook) opens the official "New notebook" dialog, and Ctrl+O (Add quick sheets) opens the Quick sheets, making it first if there is none; when its last page already has something on it, a new "Blank" page is added after it. A new notebook is shown and opened at once and uploaded right after, like an import, with the files the official app writes (`.content` and `.metadata` only: one page, "Blank" template, portrait, the cover chosen in the dialog) and may be edited here from then on. The Quick sheets are the notebook named "Quick sheets" (translated) that is not in the trash, as in the official app: nothing else marks them. Needs a connection (it is refused offline). |
| Orientation, cover page, "new" mark | **Working.** Changing a document's orientation or cover page (first page / last page visited) changes only that field of its `.content` and is uploaded at once; `lastModified` stays, as in the official app. Selecting a document the tablet marked new clears the mark the same way. |
| Paper sizes | **Working, not yet tried on a tablet.** Pages whose paper is not the 1404 × 1872 default (the tablet's Settings > "Document paper width" also offers 1620 × 2160 and 954 × 1696) are shown, drawn on, templated, thumbnailed and exported (PDF, PNG, SVG) at their own size: the template is laid out for that paper as the official app lays it out, ink past a 1404-wide page's edge is on the paper rather than beyond it, and fit-to-width and scrolling use that page's bounds. With editing turned on, a new notebook (Ctrl+N) and the Quick sheets (Ctrl+O) take the paper width set in Settings, "Add page" gives the new page the size of the page shown, and Quick sheets' new pages take the size of the last one, all written into the page's `SceneInfo` as the official app writes it (a default-size page still gets no page file until something is put on it). Landscape notebooks: see "Landscape notebooks" under In progress and known limitations. |
| Pages: add, duplicate, move, delete | **Working, not yet tried on a tablet.** "Add page" in the toolbar or page overview, and the page overview's Duplicate, Cut/Copy/Paste (move) and Delete, within the notebook. Saved as the official app saves them: the page list in `.content` is changed as its page map changes it (the same page-order keys, `idx`, and per-field timestamps), a duplicate copies the page's files under a new page id, a deleted page stays listed as deleted and its files leave the document, and a notebook left without pages gets a new "Blank" one. A new page has no `.rm` until something is put on it. A page's template is set as the official app sets it (only when it differs). Pages copied or moved into another document (the page overview's Copy or Cut, then Paste in another notebook or PDF) arrive as the official app makes them: new page ids, the page's template, its files exactly as they were when copied (ink, pictures, typed text, highlights, thumbnail, with any edits not uploaded yet); a page of a PDF arrives as its ink on plain paper (the app copies no PDF page into another document), and pages pasted into a PDF leave its own PDF pages alone. A move is that copy and a delete in the source. The document pasted into must be one that may be edited here; for a move, the source too. |
| Undo / redo | **Working.** Ctrl+Z / Ctrl+Shift+Z or Ctrl+Y (or Edit > Undo, Redo) for strokes, eraser passes, typed text, and image inserts, pastes (several images pasted at once undo together), moves, resizes, turns, deletes and cuts. As in the official app each page has its own undo and redo, any new edit empties redo, and they are kept until the document is closed (or the page changes on another device). An undo is not a step back but new edits, as the tablet records it: an image taken off the page comes back as a new item right where it was among the layer's items, so undo and redo upload like any other edit. |
| Layers | **Working, not yet tried on a tablet.** Full Layers panel (`LayersFoldout`): add up to 5 layers (with the app's default naming), select active layer (switching layers is an undo step, as in the official app), rename (press-and-hold on a layer name), toggle visibility (including the Text and Template/Background rows), reorder up/down, merge down (preserving strokes, images, and text-anchored groups), and delete (refusing the last layer, with active-layer fallback; the layer's strokes and images are deleted with it, as on the tablet, so other apps do not draw them, and undo brings them all back in their order). Quick clicks on a layer's eye each take effect at once, and the panel's rows are updated in place rather than rebuilt. Drawing, straight lines, the eraser, rectangle/lasso selection, move/scale/turn, copy/cut/paste and image insertion all target the active layer. Layers render in exact CRDT stacking order, skipping hidden and detached layers, and every layer and visibility mutation is undoable/redoable and saved cleanly as pending edits (`SceneTreeMove`, `SceneTreeNode`, `CrdtGroupItem`, `SceneInfo`). |
| PDFs and ebooks | **Working, not yet tried on a tablet.** Drawing, straight lines, the eraser, selecting (rectangle and lasso), moving, resizing, turning, copy, cut, paste, images and undo/redo work on PDF and EPUB pages as on notebook pages, over the PDF page at its real size (226/72 pixels per PDF point: A4, Letter, landscape and slide pages are wider or taller than the 1404 × 1872 screen, and ink is never clipped to it). A page that has no annotations yet gets its page file as the tablet makes one; on an annotated page, what the tablet wrote is kept byte for byte (its scene info, PDF text highlights, and anything this client does not read). An older PDF or ebook (`formatVersion` 1) gets the newer page list on its first edit, as the official app writes it when it saves. Typed text stays on notebook pages for now. A PDF or ebook uploaded from a computer and never opened on the tablet has no page list yet and cannot be edited until the tablet has opened it and synced. |

The first time editing turns on, the official app's "Desktop note-taking" introduction
is shown. `client/tools/rm_roundtrip.py` checks the page writer against your own cached
pages (every page must come back byte for byte, and take an image, a move, an undo of
the move and a delete without any other block changing); `client/tools/pdf_edit_corpus.py`
makes every kind of edit on every cached PDF and EPUB page in memory, and works out each
such document's upload, without writing anything. Both print counts only.

## What install.sh puts where

| Location | What | Origin | Removed by the cleanup |
|---|---|---|---|
| `build/downloads/` | The official installer | reMarkable | yes |
| `build/qt/` | Qt 6.10.3 headers and libraries (only if no SDK was found) | download.qt.io | yes |
| `build/venv/` | PySide6 6.10.3, pypdf, aiortc, websockets, pyOpenSSL, PyInstaller | PyPI | yes |
| `build/arkcontrols/`, `build/pyinstaller/` | Build trees | generated | yes |
| `extracted/reMarkable.exe`, `extracted/remarkable.ico` | The app, its icon | the installer | yes |
| `resources/` | The app's Qt resource trees and `manifest.json` | `reMarkable.exe` | yes |
| `client/src/assets/` | `remarkable.rcc` (QML, images, translations), fonts, icons, page templates, pencil and paintbrush textures | `reMarkable.exe` | yes |
| `client/src/ui/quick/bridge/qml_api.json` | The QML API of the app's C++ classes | `reMarkable.exe` (moc metadata) | yes |
| `client/src/ui/quick/native/libarkcontrols.so` | The native module | built from `client/native/arkcontrols` | yes |
| `dist/remarkable-linux/` | The standalone app, with all of the above it needs | PyInstaller (`packaging/`) | no |
| `~/.local/share/fonts/remarkable-linux/` | reMarkable Sans / Serif and the icon fonts | `reMarkable.exe` | no |
| `~/.local/share/icons/hicolor/*/apps/remarkable-linux.png` | The app icon | `reMarkable.exe` | no |
| `~/.local/share/applications/remarkable-linux.desktop` | The launcher, starting `dist/remarkable-linux/remarkable-linux` | generated | no |

Everything in the checkout is listed in `.gitignore`, so `git status` stays clean.
`./install.sh --uninstall` removes the app and the last three.

### The standalone app

`packaging/remarkable-linux.spec` freezes `client/run.py` with PyInstaller into a
one-folder app. The client's own files stay plain files inside it, laid out as in the
repository, because the client finds its assets next to its source. To keep it small,
it leaves out the PySide6 modules the client never imports (Bluetooth, 3D, Sensors,
Test, WebEngine, Multimedia, ...), and `packaging/hooks/hook-PySide6.QtQml.py` bundles
only the QML modules the app's QML imports plus their dependencies (18 of the 102
PySide6 ships). `remarkable-linux --self-test` starts it on the demo library offscreen
and checks that the interface loads and that every Qt QML module the app's QML imports
is present; `install.sh` runs that before installing the launcher.

## How it works

`ARCHITECTURE.md` describes the reverse-engineered pieces: the cloud API (auth,
sync v3/v4, writes), the `.rm` v3/v5/v6 formats, the page templates, Screen Share
(WebRTC from the tablet), and how the app's QML is hosted on Python implementations
of its C++ types. The tools that extract the assets are in `client/tools/`:

| Tool | Does |
|---|---|
| `ifw_extract.py` | Reads the 7z archives appended to the Qt Installer Framework installer, using only the standard library |
| `rcc_carve.py` | Finds the app's `qRegisterResourceData` calls and carves each Qt resource tree, in registration order |
| `moc_api.py` | Reads the Qt moc metadata of the C++ classes the QML uses |
| `pe.py` | The PE parsing they share (imports, version and icon resources) |

```
install.sh, install.py      the bring-your-own-asset installer
packaging/                  the PyInstaller spec, launcher and QML hook for dist/
client/run.py               the app
client/src/core/            auth, sync, data model
client/src/viewer/          .rm parser and renderer, page templates
client/src/liveview/        Screen Share (signaling, DTLS, RFB)
client/src/ui/              pages, export, workers; ui/quick/ hosts the app's QML
client/native/arkcontrols/  C++: the ark.controls value type and the image providers
client/tests/               offline tests, fakes, and two manual CLIs (test_auth, test_sync)
client/tools/               the extraction tools above, and screenshots.py
```

## License

This project's code is free software, released under the
[GNU General Public License v3.0](LICENSE). The license covers only the code in this
repository. reMarkable's software, and the assets `install.sh` extracts from it on your
machine, are not part of this project and remain the property of reMarkable AS.

## Legal

- This is an independent, unofficial project. It is not affiliated with, endorsed by,
  or supported by reMarkable AS. All trademarks belong to their owners.
- The repository distributes only original code. It contains no part of reMarkable's
  software, interface files, fonts, icons, images or documentation. Those are extracted
  by `install.sh`, on your own machine, from an installer you obtain from reMarkable,
  and stay there. Do not commit, upload or redistribute them (the `.gitignore` keeps
  them out of git).
- The project follows an interoperability, bring-your-own-asset model: it exists so
  that people who use reMarkable's products can use their own account and documents on
  Linux, for which reMarkable offers no desktop app. You are responsible for having the
  right to use reMarkable's software and service, and their license and terms of
  service still apply to you.
- The client talks to reMarkable's cloud with your own account, the way the official
  app does. reMarkable can change that service at any time, which may break this
  client. Use it at your own risk; it comes with no warranty.
- None of this is legal advice. If you are unsure whether you may use this software
  where you live, ask a lawyer.
