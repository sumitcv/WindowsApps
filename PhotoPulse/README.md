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

* **Theme**: the **Light / Dark** switch in the header changes the whole app at once and is remembered. The Lightbox viewer stays dark in both themes.
* **Header**
  * Row 1: a status dot (green = drive online, red = offline, amber = scanning), the breadcrumb, the Media / Other / Total pill with sizes, search, **＋ Add Folder**, **Scan Drive**, **Purge Queue (N)** and the **⋮** menu (duplicates, Reconcile, Cancel, Photos/Videos filter, List view, histogram on/off, File types).
  * Row 2: filter chips with live counts (All, Unreviewed, Keep, Queue Delete, Starred, Other; Dupes appears once duplicates exist), the Grid / Compact / Details switch, the size slider, **Auto-Scan** and **Pause Video Thumbs**.
* **Sidebar**
  * **WATCHED DRIVES** shows each watched folder as a card: Online / Offline badge, drive health bar (percent of the drive in use, refreshed at most once a minute) and media count.
  * **＋** watches folders on any drive. Ctrl/Shift-click to add several at once, or drag folders from Explorer onto the sidebar.
  * **−** (or the Del key) stops watching the selected folders. Ctrl-click to remove several; files on disk are never touched.
  * Click the ▸ on a card (or double-click it) to browse its subfolders. Right-click a folder to rescan it, rename it, set subfolders and excludes (name globs or absolute paths), or remove it from the library (files on disk are never touched).
  * Clicking a folder makes it the active scope. The breadcrumb above the tabs lets you jump back up.
* **Target buckets** are Manual Segregation destinations (any drive or folder), shown as "Drop to …" cards. Drag tiles from any view onto a card to move them there, press **M** for the bucket menu, or **Ctrl+1…9** to move the selection straight to bucket N.
* **Counts**
  * Under the breadcrumb a strip shows the folder's file types: total files, Images, Videos, PDF, Documents, Archives, Programs, Audio, Other. **File types ▸** opens every extension with counts and exact sizes.
  * The header shows Media, Other and Total counts plus exact byte totals for the active scope.
  * Non-media files (.exe, .pdf, .zip, documents…) never enter Photos/Videos triage. They appear only under the **Other** tab, where you can Show in Explorer (**E**) or Move (**M**).
* **Views**
  * **Details** shows all columns, including the exact size in bytes.
  * **List** is Explorer-style and wraps into columns.
  * **Compact** is dense rows.
  * **Grid** shows uniform rounded tiles, sized with the slider: a status dot (green Keep, red Delete), a star badge, a duration tag on videos, and the file name and exact size on hover.
  * Under the grid, the **timeline filmstrip** shows evenly spaced samples of the current list with date markers. Click or drag it to scrub. It only ever loads about one thumbnail per 44 px of width.
  * List view is in the **⋮** menu. All views share one selection.
* **Inspector** (right): preview, an optional RGB histogram of the selected photo, then Date Taken (EXIF DateTimeOriginal, or the MP4/MOV creation_time for videos; "—" when there is none), Date Modified, Type and MIME, Size (human-readable and exact bytes), Dimensions or Duration, full Path (hover for all of it) and Status. Buttons: Keep (K), Star (S), Move (M), Queue Delete (X), Open in Explorer. Only the selected file is read, off the UI thread.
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
  * HEIC/HEIF/AVIF use `pillow-heif` (in requirements.txt). Without it, thumbnails and the viewer fall back to the Windows HEIF extension (shell thumbnail), then ffmpeg. F / F11 full screen, Esc leaves it. *Open in External App* (Ctrl+Enter) is still there.
* **Filter chips**: All / Unreviewed / Keep / Queue Delete / Dupes / Starred / Other. Keep, Starred and Dupes counts come from small index-only queries; the rest come from the stored counters.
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
  * Thumbnail requests made while painting are queued and handed to the worker pools on the next event-loop turn, never from inside a paint. Starting a pool worker on Windows can repaint the window mid-start, and that repaint must not re-enter the pool.
* **Memory**: an idle library of about 1M rows plus a full thumbnail cache stays far below the 16 GB budget.

## Tests

```powershell
cd PhotoPulse
python -m pytest
```

`Tests/TestCore.py` covers counters and deltas, scanning, excludes, scope queries, duplicates (including hard links), purge and move auditing, and the LRU cache and thumbnails. `Tests/TestUI.py` runs offscreen Qt smoke tests for the views, triage keys, chip counts, theme switching, bucket drops, the timeline filmstrip, inspector rows, the breadcrumb and the two-step purge dialog. `Tests/TestViewer.py` covers the Lightbox viewer.

## Layout

```
PhotoPulse/
  Main.py  DB.py  Scanner.py  Thumbnails.py  Duplicates.py  Actions.py
  UI/  Theme.py  Theme.qss  SidebarTree.py  MainWindow.py  ReviewTable.py  GridView.py  Inspector.py
       ViewerDialog.py  PurgeDialog.py
  Tests/  TestCore.py  TestUI.py  TestViewer.py
  requirements.txt  pytest.ini  README.md
```

File, folder and identifier names follow the organisation's convention: UpperCamelCase for files, folders and classes, and camelCase for functions and variables.
