# PhotoPulse

Offline Windows app for triaging photos and videos spread across several hard drives.
Built with Python 3.11+, PySide6, SQLite, Pillow and send2trash. It does not use the network, has no telemetry, and has no ties to NovaFile.

## Run

```powershell
cd PhotoPulse
python -m pip install -r requirements.txt
python Main.py            # optional: --db D:\path\library.db
```

Optional: put **ffmpeg** and **ffprobe** on `PATH` to get one poster frame per video. Without them, videos show a placeholder tile.

Data lives in `%APPDATA%\PhotoPulse\`:

| Path | Contents |
| --- | --- |
| `photopulse.db` | SQLite library (WAL mode) |
| `thumbs\xx\<sha1>.jpg` | Disk thumbnail cache (320 px JPEG) |
| `audit\purge_*.csv/json`, `audit\move_*.csv/json` | One audit file pair for each Purge or Move |

## Using it

* **Sidebar**
  * **+ Add** watches folders on any drive. Ctrl/Shift-click to add several at once, or drag folders from Explorer onto the sidebar.
  * **− Remove** (or the Del key) stops watching the selected folders. Ctrl-click to remove several; files on disk are never touched. A green dot means the drive is online; a red dot means it is offline.
  * Expand a folder to browse its subfolders. Right-click a folder to rescan it, rename it, set subfolders and excludes (name globs or absolute paths), or remove it from the library (files on disk are never touched).
  * Clicking a folder makes it the active scope. The breadcrumb above the tabs lets you jump back up.
* **Target buckets** are Manual Segregation destinations (any drive or folder). **M** opens the bucket menu; **Ctrl+1…9** moves the selection straight to bucket N.
* **Counts**
  * Under the breadcrumb a strip shows the folder's file types: total files, Images, Videos, PDF, Documents, Archives, Programs, Audio, Other. **File types ▸** opens every extension with counts and exact sizes.
  * The header shows Media, Other and Total counts plus exact byte totals for the active scope.
  * Non-media files (.exe, .pdf, .zip, documents…) never enter Photos/Videos triage. They appear only under the **Other** tab, where you can Show in Explorer (**E**) or Move (**M**).
* **Views**
  * **Details** shows all columns, including the exact size in bytes.
  * **List** is Explorer-style and wraps into columns.
  * **Compact** is dense rows.
  * **Grid** shows thumbnails, sized with the slider.
  * All views share one selection.
* **Keys**

  | Key | Action |
  | --- | --- |
  | **K** | Keep |
  | **X** / Del | Queue for delete |
  | **S** | Star |
  | **M** | Move |
  | **U** | Reset |
  | **E** | Show in Explorer |
  | Enter | Open |
  | Ctrl+F | Filter |
  | F5 | Refresh |

  After K or X, the selection moves to the next item. Pressing X hides the photo from **All** straight away; it stays in the **Delete** tab until you Purge it, or press U there to bring it back.
* **Drag and drop**: drag photos from any view into Explorer, a chat app, an editor or a browser upload box. Files are always copied, never moved.
* **Viewer**: double-click (or Enter) opens photos and videos inside PhotoPulse, following the current folder, tab, filter and sort.
  * Left/Right (Home/End) to move; K / X / S / M / U triage with a live status badge; *Auto-advance* checkbox.
  * Photos show the cached thumbnail at once, then full resolution. Only the previous, current and next images are kept in memory. Z or double-click toggles 100 %, the wheel zooms, drag pans.
  * Videos play inside the viewer: Space play/pause, seek bar, Shift+Left/Right jumps 5 s, Mute.
  * HEIC/HEIF/AVIF need `pillow-heif` (in requirements.txt). F / F11 full screen, Esc leaves it. *Open in External App* (Ctrl+Enter) is still there.
* **Tabs**: All / Unreviewed / Keep / Delete / Dupes / Starred / Other.
* **Duplicates** compares files by size, then a partial hash (first and last 64 KB), then a full streamed SHA-256.
  * It is aware of hard links: links to the same file are collapsed and never reported as duplicates.
  * Hashes are cached using each file's modified time.
  * The drop-down offers *Queue extras for delete*. It keeps one copy per group, preferring starred, then Keep, then the oldest.
* **Purge** has two steps:
  1. Review the full list with byte totals.
  2. Tick the checkbox and type the file count.

  Files go to the **Recycle Bin** through send2trash; nothing is hard-deleted. Only files marked *Delete* are purged. Failures, such as a drive with no Recycle Bin, leave the file and its database row untouched. Every result is recorded in the CSV/JSON audit files and the `auditLog` table.
* **Reconcile** is the only full recount, and only runs when you press it. It removes entries for files that no longer exist on online drives and rebuilds the counters from the database.

## Design notes

* **Counters**
  * The `folderStats` table stores `mediaCount`, `mediaBytes`, `otherCount`, `otherBytes`, `queuedDelete` and `queuedDeleteBytes` for each watched folder.
  * Scans, adds, moves, purges and status changes update them by a single change (delta) in the same SQLite transaction as the file change.
  * Clicking a watched-folder root reads its stored counters directly. A subfolder scope runs one indexed `dirPath` range query.
* **Scanning** walks folders with `os.scandir` without recursion and writes to the database in chunks of 800 files. Each watched folder (usually one per drive) is scanned on its own thread with its own SQLite connection, so separate HDDs are read in parallel.
* **Virtualized views**: the model holds only the ordered list of file IDs. Row data is fetched in pages of 500, with up to 60 pages cached.
* **Thumbnails**
  * Decoding runs on a `ProcessPoolExecutor` with one worker per core minus one, so it uses all cores on an i9.
  * Pillow's `draft()` downscales JPEGs during decode.
  * The newest requests are served first, so fast scrolling never waits behind tiles that have scrolled away.
  * Decoded pixmaps are kept in a 512–1024 MB LRU cache (768 MB by default; the `pixmapCacheBytes` QSettings key changes it).
  * Prefetching pauses when the process's RSS goes above 1.5 GB.
* **Memory**: an idle library of about 1M rows plus a full thumbnail cache stays far below the 16 GB budget.

## Tests

```powershell
cd PhotoPulse
python -m pytest
```

`Tests/TestCore.py` covers counters and deltas, scanning, excludes, scope queries, duplicates (including hard links), purge and move auditing, and the LRU cache and thumbnails. `Tests/TestUI.py` runs offscreen Qt smoke tests for the views, triage keys, breadcrumb and the two-step purge dialog.

## Layout

```
PhotoPulse/
  Main.py  DB.py  Scanner.py  Thumbnails.py  Duplicates.py  Actions.py
  UI/  Theme.qss  SidebarTree.py  MainWindow.py  ReviewTable.py  GridView.py  Inspector.py  PurgeDialog.py
  Tests/  TestCore.py  TestUI.py
  requirements.txt  pytest.ini  README.md
```

File, folder and identifier names follow the organisation's convention: UpperCamelCase for files, folders and classes, and camelCase for functions and variables.
