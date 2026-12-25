# refdiver

A lightweight, local-first reference manager for Windows 11 and macOS: it scans folders of PDFs, finds each
paper's DOI, fills in the metadata from Crossref, and renames, de-duplicates, groups, cites and
exports them. Single user, nothing leaves your machine except the metadata lookups
(Crossref, and DataCite for arXiv papers). Hobby project,
free and open source under the MIT licence (see [License](#author-and-licence)).

Features: scan, Crossref lookup, title search, OCR fallback, rename with undo, BibTeX, CSL
citations, duplicates, groups, a folder watcher, and a text export of the database.

## Installation

**Windows installer (easiest).** Download `refdiver-<version>-setup.exe` from the
[latest release](https://github.com/krishnaroopc/refdiver-public/releases/latest) and run it.
No administrator rights are needed. It adds a Start Menu entry (and optionally a Desktop
shortcut). The installer is not code-signed, so Windows SmartScreen may warn you: choose "More info", then "Run anyway".
Then add the folders to watch on the Watched folders page. Details are under
[Desktop app](#desktop-app).

**macOS disk image (Apple silicon, macOS 14 or later).** Download
`refdiver-<version>-macos-arm64.dmg` from the same release, open it and drag refdiver onto
Applications. The app is not signed with an Apple Developer ID or notarised, so on its first start
macOS says it cannot verify it: choose Done, then open System Settings > Privacy & Security and
choose "Open Anyway" next to the refdiver message (once). Intel Macs are not supported (onnxruntime, used
for OCR, publishes no Intel macOS build). Details are under [macOS](#macos).

**From source.** Needs Windows 11 and Python 3:

```
git clone https://github.com/krishnaroopc/refdiver-public.git
cd refdiver-public
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

On macOS use Python 3.12 (OCR needs a Python older than 3.13) and `.venv/bin/python` instead of
`.venv\Scripts\python`:

```
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Then create `config.local.toml` as described under [Local configuration](#local-configuration).

## Quick start

```
.venv\Scripts\python -m refdiver scan      # add and look up new PDFs in the watched folders
.venv\Scripts\python -m refdiver watch     # or: rescan now, then add PDFs as they appear
.venv\Scripts\python -m refdiver           # web UI on http://127.0.0.1:8765
```

`python -m refdiver --help` lists every command. Plain `scan`, `watch` and `ocr`
never download cloud-only OneDrive files.

## Web UI

| Page | Use |
|---|---|
| `/` | Library table: search, group filter, sorting, paging, bulk-assign groups |
| `/review` | Needs-review queue: accept a suggested DOI, or enter a DOI or publisher URL |
| `/rename` | Preview, apply and undo renames |
| `/duplicates` | Side-by-side duplicate review, send copies to the Recycle Bin, dismiss, undo of marks |
| `/groups` | Create, rename and delete groups |
| `/export.bib`, `/cite` | BibTeX and CSL citation output |
| `/about` | Version, author, copyright, licence and third-party notices |

The server only answers on 127.0.0.1 and POST routes check the request Origin.

## Local configuration

Create `config.local.toml` in the repo root (it is gitignored and must not be committed):

```toml
onedrive_root = "C:/Users/you"
watched_folders = ["OneDrive - Work/Papers", "OneDrive/Theses"]
```

You can add `mailto = "you@example.com"`, a contact address for Crossref. It is optional: with
one, Crossref allows faster lookups. refdiver never asks for it during installation or at the
first start; the app shows a small notice only if Crossref turns down lookups without an
address, and you can dismiss it. The address is sent to Crossref only.

`onedrive_root` is the folder that every stored path is relative to (the
library's paths are stored as e.g. `OneDrive - Work/Papers/x.pdf`). Watched
folders can be anywhere under it, so one root can cover several OneDrive
accounts. The root itself (`"."`) cannot be watched: `/watched` refuses to add
it. An existing `"."` entry can still be removed there.

Changing `onedrive_root` changes the meaning of every stored path, so do not
edit it by hand; use `rebase-root` below.

## Moving the root (`rebase-root`)

Example: the root moves from `C:/Users/you/OneDrive - Work/Papers` up to
`C:/Users/you`, so `watched_folders = ["."]` becomes
`["OneDrive - Work/Papers"]` and a personal OneDrive folder can be added.

1. Stop the web server and any running `watch` (they would write old-style paths).
2. Copy the database file and `config.local.toml` yourself, to a folder outside the repo.
3. Dry run (writes nothing). It lists each table and column that changes, row
   counts, sample before/after paths, the config lines and the undo commands:

   ```
   .venv\Scripts\python -m refdiver rebase-root --new-root C:/Users/you --dry-run
   ```

4. Read the output. A `WOULD REFUSE:` line means nothing would change; fix the cause and dry-run again.
5. Apply:

   ```
   .venv\Scripts\python -m refdiver rebase-root --new-root C:/Users/you
   ```

6. Start the server (`.venv\Scripts\python -m refdiver`), open `/watched` and add the new folders.

| Option | Meaning |
|---|---|
| `--new-root PATH` | required: an existing folder that contains the current `onedrive_root` |
| `--dry-run` | show what would change; write nothing |
| `--config CONFIG` | path to `config.local.toml` (default: the one in the repo root) |

Apply does three things, in this order: it writes a checked backup of the
database next to it (`<name>.bak-YYYYMMDD-HHMMSS.sqlite`; the newest few are
kept), rewrites every path column in one transaction, then edits the config
(the previous file is kept as `config.local.toml.bak`). If the config step
fails, the database paths are put back automatically. Running it again on an
already rebased library is refused; it never adds the prefix twice.

To roll back, with the server and `watch` stopped: delete `<db>-wal` and
`<db>-shm`, copy the database backup that the apply printed (`Database
backup: ...`) over the database, and copy `config.local.toml.bak` over
`config.local.toml`. Anything recorded after the rebase is lost by that
restore. The apply prints these commands with the real paths.

Both backups are only right until something else writes one: the next config
edit (an add or remove on `/watched`, step 6) overwrites
`config.local.toml.bak`, and a folder removal on `/watched` writes a newer
`.bak-*.sqlite`. After that, roll back with the copies you made in step 2
instead. Restoring the database without the matching config (or the other way
round) makes every file look missing.

Browse on `/watched` opens the system's folder window, starting at the root, and puts the
chosen folder in the box; "Add and scan" then adds it. On Linux this needs `zenity` or
`kdialog`. Without them the page lists the folders itself and hides profile clutter (`AppData`,
`Application Data`, dot-folders) behind a "Show hidden folders" link.

## Text export of the database

The SQLite file is never committed (see `.gitignore`; PDFs are ignored too). To
version the library, write a deterministic text export and commit that:

```
.venv\Scripts\python -m refdiver export-db [DIR]    # default: .\db-export
```

One `item-NNNNNN.json` per item (authors, groups, files by relative path, all
fields) plus `groups.json`. Output is byte-stable (sorted keys, no timestamps),
so re-running gives clean diffs. Stale `item-*.json` files inside DIR are
removed; nothing else is touched.

## Duplicates

```
.venv\Scripts\python -m refdiver duplicates                      # list groups
.venv\Scripts\python -m refdiver duplicates --remove             # preview; prints a token
.venv\Scripts\python -m refdiver duplicates --remove --token T   # apply that preview
.venv\Scripts\python -m refdiver duplicates --dismiss GROUP      # "not a duplicate"
```

Removal sends copies to the Recycle Bin (never deletes for good; to get one
back, restore it from the Recycle Bin and rescan; paths too long for Windows
are shortened first, so the Bin shows a shortened name). Items marked
`duplicate` are left out of BibTeX exports.

Two files with the same DOI or file name (an article and its supporting
information, `paper (2).pdf`) whose sizes differ by more than 3 times are
listed as a low-confidence match, since they are probably different documents;
removing one needs the "these are the same paper" tick. The same goes for a
file still in the review queue whose suggested DOI is that of another item (for
example another version of the same paper).

## Article numbers

Journals that number articles instead of paging them (PLoS `e0193972`, APS
`061103`) are stored in `items.article_number`. Items matched before that
column existed can be filled from the cached Crossref responses, with no
network calls and no PDF reads (safe to re-run):

```
.venv\Scripts\python -m refdiver backfill-article-number [--dry-run]
```

Years: the print year (Crossref `published-print`) is used, falling back to
`issued` for online-only works. Items matched while the earliest (often online)
date was used can be updated the same way; a year edited by hand is left alone:

```
.venv\Scripts\python -m refdiver backfill-year [--dry-run]
```

Citations: real pages are always printed when present; otherwise APA prints
`Article e0193972`, IEEE `Art. no. e0193972`, other styles print it where the
pages go. BibTeX: `eid` is always the article number, `pages` falls back to
it, `number` is only the issue (details in `refdiver/bibtex.py`).

## Retrying the review backlog by title

Items in the review queue that have no suggested DOI (no DOI on page 1-2, or
one Crossref does not know) can be run through the Crossref title search that
the scan also uses when no DOI verifies. A hit passing every guard (close
title, title on the page, author or year on page 1, DOI not on another item,
not a Supporting Information page, journal article / proceedings article /
book chapter) makes the item `matched`; any other best hit becomes its
suggested DOI, to confirm in the web UI at `/review`.

```
.venv\Scripts\python -m refdiver retitle --dry-run [--limit N]   # report only
.venv\Scripts\python -m refdiver retitle [--limit N]             # apply
```

`--dry-run` prints, per file, the proposed outcome, the DOI, the Crossref title,
type, title similarity and the guards that failed; it changes no item or file
row and records nothing as tried (it only caches the Crossref search responses
in `api_cache`). Cloud-only files are never opened, and files changed since the
last scan are skipped (run `scan` first). Each item is tried once: the outcome is
recorded in `api_cache` (source `retitle`) and rerunning skips it, unless its
file changes. A Crossref failure is not recorded, so that item is retried.

## Desktop app

The same app in its own window with a tray icon, instead of a browser tab. It
runs the web UI and the folder watcher together in one program. The browser
version (`python -m refdiver`, above) is unchanged and still works on the same
library. The window is Edge WebView2, which Windows 11 ships (on macOS see [macOS](#macos)).

Run from source:

```
.venv\Scripts\python -m refdiver desktop
```

Options (`python -m refdiver desktop --help`): `--data-dir PATH` (where the
config and database live), `--close-action {quit,hide}` (default `quit`), `--minimize-action {tray,taskbar}` (default `tray`),
`--no-window` (test-only: no window or tray, quits on a stdin line `quit`).

Windows installer: download `refdiver-<version>-setup.exe` from the Releases page and run it. It
installs for the current user (no administrator rights), adds a Start Menu entry (and optionally a
Desktop shortcut), and writes `%APPDATA%\refdiver\config.local.toml` with your profile folder as
the root if there is none. Add the folders to watch on the Watched folders page. Uninstalling removes the program and keeps your library in
`%APPDATA%\refdiver`. To build the installer yourself, build the app (below), install
[Inno Setup 6](https://jrsoftware.org/isinfo.php) (`winget install JRSoftware.InnoSetup`) and run
`.\build_installer.ps1`; the result is `dist\installer\refdiver-<version>-setup.exe`.

Build the packaged app (a one-folder build, about 250 MB, not committed):

```
.\build_desktop.ps1 -DryRun    # shows what it would do, changes nothing
.\build_desktop.ps1            # writes build\ and dist\refdiver\
```

`dist\refdiver` holds `refdiver.exe` (windowed, the app) and
`refdiver-console.exe` (same code with a console, for `ocr` / `scan` from a
terminal and the test-only `--no-window`). Make the Desktop and Start Menu
shortcuts yourself (it writes two `refdiver.lnk` files and nothing else):

```
.\make_shortcut.ps1 -DryRun                                  # lists the two files
.\make_shortcut.ps1                                          # data in %APPDATA%\refdiver
.\make_shortcut.ps1 -DataDir C:\Users\you\repos\refdiver     # use the existing library
```

There is no start-at-login. To add it, put a shortcut in the Startup folder
(`shell:startup`); that is your choice.

### macOS

The same app runs on macOS (Apple silicon) as `refdiver.app`; the window is the system's
WebKit. Differences from Windows:

- The tray icon is a menu-bar icon with the same menu (Open refdiver, Pause / Resume watcher,
  Quit). Minimising puts the window in the Dock (`--minimize-action tray` hides it to the
  menu-bar icon instead). Clicking the Dock icon brings a hidden or minimised window back.
  Cmd+Q, the app menu's Quit and the window's close button all use the
  same safe Quit as the menu-bar Quit.
- The data folder is `~/Library/Application Support/refdiver` (see below). On the first start
  without a `config.local.toml` there, the app writes the config with your home folder as the root, as the Windows installer does. Then add the
  folders to watch on the Watched folders page. OneDrive keeps its files in
  `~/Library/CloudStorage/OneDrive-<account>`; files that are online-only there are skipped like
  cloud-only files on Windows.
- Removed duplicates go to the macOS Trash.
- Messages (errors, "refdiver is still working") are native alerts. Output goes to
  `logs/refdiver.log` in the data folder.

Run from source: `.venv/bin/python -m refdiver desktop`. Build the app and the disk image
on a Mac (about 300 MB, not committed):

```
bash build_desktop.sh --dry-run   # shows what it would do, changes nothing
bash build_desktop.sh             # writes build/, dist/refdiver/ and dist/refdiver.app
bash build_dmg.sh                 # dist/installer/refdiver-<version>-macos-arm64.dmg
```

The app is ad-hoc signed only (no Apple Developer ID) and not notarised, hence the one-time
"Open Anyway" step. `refdiver.app/Contents/MacOS/refdiver-console` is the console variant
(`refdiver-console scan --config ...` and the test-only `--no-window`). There is no
start-at-login; add refdiver under System Settings > General > Login Items if you want it.

### Where the data lives

One folder holds `config.local.toml` and `refdiver.sqlite`. Order: `--data-dir`,
then the `REFDIVER_HOME` environment variable, then the default: the repo root
when run from source, `%APPDATA%\refdiver` for the packaged exe
(`~/Library/Application Support/refdiver` for the macOS app). The packaged
app therefore never opens the repo-root database unless you point it there. On
its first start it needs a `config.local.toml` in its folder (the message says
where), then it creates a new, empty library there. The folder also gets
`logs\refdiver.log` (windowed exe only; it keeps growing, delete it when you
like), `webview-profile\` (the window's browser profile: the font-size and
column settings, and the browser's page cache, which holds copies of library
pages), `refdiver.lock` and `refdiver.port` (single-instance guard), and
`refdiver.sqlite-watch.lock` next to the database. Font-size and column
settings are therefore separate from the browser's. When the folder is the
repo, these files are git-ignored.

To use your existing library, either:

- run `.\make_shortcut.ps1 -DataDir <repo folder>` (the exe then opens the
  repo-root files directly), or
- copy `refdiver.sqlite` and `config.local.toml` once into `%APPDATA%\refdiver`.
  Stop the browser server, `watch` and the desktop app first, and copy only
  when all of them are stopped. First delete any `refdiver.sqlite-wal` and
  `refdiver.sqlite-shm` already in `%APPDATA%\refdiver` (an earlier start of the
  app leaves them): SQLite would replay a stale `-wal` onto the copied database.
  Then, if `refdiver.sqlite-wal` or `refdiver.sqlite-shm` sit next to the source
  database, copy those too. Keep your own backup copy as in step 2 of "Moving
  the root".

`ocr` and `scan` take `--config`, not `--data-dir`. A frozen run of them
(`refdiver-console.exe scan --config <path>`) needs an absolute `db_path` in
that config; a relative one resolves under `%APPDATA%\refdiver`. The same holds
from source for `watch`, `scan` and `ocr`: with `--config` and no `db_path` (or a
relative one) they use the database in the default data folder (`REFDIVER_HOME`,
else the repo root), whatever folder the config file is in. So
`python -m refdiver watch --config "$env:APPDATA\refdiver\config.local.toml"`
writes the repo-root library unless that config has an absolute `db_path`.

### Using it

Tray menu: Open refdiver, Pause watcher / Resume watcher, Quit. Minimising the
window hides it to the tray and the watcher keeps running (`--minimize-action
taskbar` leaves it on the taskbar instead); Open refdiver brings it back. The
window's close button quits the app, with the same safe Quit as the tray menu
(`--close-action hide` makes it hide to the tray instead). Starting the app a
second time just brings the existing window forward.

The watcher follows the watch list: when you add or remove a folder on the
Watched folders page, it notices the config change within a second or two,
scans the new list once and watches it from then on (a removed folder is not
watched any more; its queued scans are dropped). That page's message talks about
restarting a `watch` process, which only applies to `python -m refdiver watch`;
the desktop app needs no restart. If the config cannot be read (half-saved, bad
entry), the old list stays in force until the file changes again. While paused,
the new list takes effect on Resume.

To quit, use the close button or the tray menu Quit. Quit waits for a running
scan, rename or duplicate batch to finish (also one whose request was still being
prepared), and asks if that takes long (30 seconds for a batch or scan, 10 for a
request); nothing is killed. If you quit anyway, the interrupted work is
reconciled later: duplicate moves at a start at least 2 minutes after the quit,
renames at the next rename or undo.

One watcher per library: the desktop app and `python -m refdiver watch` take
the same lock (`refdiver.sqlite-watch.lock` next to the database) and refuse each
other, whichever starts first. The one that starts second stops at once; `watch`
prints a message naming the lock and exits with code 2. (The desktop app also
refuses when another program has the database open.) Windows drops the lock when
a program ends or is killed, so a leftover lock file is harmless.

Known gap: the browser server (`python -m refdiver`, same as `serve`) takes no
lock. Never start it on the same library while the desktop app or `watch` runs.
Only one program should write a library at a time.

### Rolling back to `python -m refdiver`

The browser version's code paths did not change for the desktop app (it only
added files and a sub-command), so there is nothing to revert, and the library
is in the same files.

1. Quit the desktop app from the tray menu (Quit). Wait until the window and
   tray icon are gone.
2. In Task Manager confirm there is no `refdiver.exe` (or `refdiver-console.exe`)
   process, and no `python -m refdiver watch` or browser server either.
3. Delete the two shortcuts: `refdiver.lnk` on the Desktop and `refdiver.lnk` in
   the Start Menu Programs folder (`shell:programs`).
4. Run `.venv\Scripts\python -m refdiver` as before. It uses the library in the
   repo root. If you copied the library to `%APPDATA%\refdiver` and added
   things there, either copy them back with everything stopped: first delete
   `refdiver.sqlite-wal` and `refdiver.sqlite-shm` in the repo root, then copy
   `refdiver.sqlite` (with any `-wal` / `-shm` next to it) and `config.local.toml`
   from `%APPDATA%\refdiver` over the repo-root ones; or run
   `.venv\Scripts\python -m refdiver serve --data-dir "$env:APPDATA\refdiver"`
   (PowerShell; in cmd.exe write `%APPDATA%\refdiver`).
5. Optional: delete `dist\` and `build\` in the repo; they are only build output.

Never run the desktop app and the browser version at the same time.

## Development

```
.venv\Scripts\python -m pytest
```

PDFs are read through one module, `refdiver/pdfio.py`; its only backend is
`refdiver/pdfio_pdfium.py` (pypdfium2). The tests make their PDFs with ReportLab
(`tests/pdfmaker.py`). `scripts/compare_pdf_backends.py --help` explains how to compare
the backend with another one loaded from outside the repo.

## Author and licence

Copyright (c) 2026 Krishnaroop Chaudhuri (<krishnaroop.chaudhuri@colorado.edu>). The same details
are shown on the app's About page.

refdiver is released under the [MIT licence](LICENSE). It is a hobby project, provided as is,
without warranty. Third-party packages and the bundled citation styles keep their own licences:
see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

refdiver is an independent project. It is not affiliated with, endorsed by or derived from
Mendeley, Elsevier, Zotero, Crossref, Microsoft or any other product it is compared with or works
alongside; those names belong to their owners. Metadata comes from the public Crossref REST API.
