from __future__ import annotations

import os
import queue
import subprocess
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from scanner import (
    DriveScanner,
    ScanItem,
    ScanStats,
    format_size,
    send_to_recycle_bin,
)

# Dark slate palette
BG_DARK = "#0f172a"
BG_PANEL = "#1e293b"
BG_INPUT = "#0b1220"
FG_TEXT = "#f8fafc"
FG_MUTED = "#94a3b8"
ACCENT = "#38bdf8"
ACCENT_HOVER = "#0ea5e9"
DANGER = "#ef4444"
SUCCESS = "#22c55e"
WARNING = "#f59e0b"
BORDER = "#334155"

CATEGORIES = ("All", "Temp & Cache", "Logs & Dumps", "Installers", "Large Files")
SAFETY_LEVELS = ("All", "Safe", "Review", "Caution")


class SysCleanerApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Sys-Cleaner — System Unnecessary File Scanner")
        self.geometry("1160x720")
        self.minsize(920, 580)
        self.configure(bg=BG_DARK)

        self.all_items: list[ScanItem] = []
        self.filtered_items: list[ScanItem] = []
        self.checked_paths: set[str] = set()
        self.item_by_iid: dict[str, ScanItem] = {}

        self.scan_thread: threading.Thread | None = None
        self.cancel_event = threading.Event()
        self.event_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self.is_scanning = False

        self.sort_col = "size"
        self.sort_desc = True

        self._setup_styles()
        self._build_ui()
        self.after(100, self._poll_queue)

    def _setup_styles(self) -> None:
        style = ttk.Style(self)
        style.theme_use("clam")

        style.configure(".", background=BG_DARK, foreground=FG_TEXT, font=("Segoe UI", 10))
        style.configure("Panel.TFrame", background=BG_PANEL)
        style.configure("TLabel", background=BG_DARK, foreground=FG_TEXT)
        style.configure("Panel.TLabel", background=BG_PANEL, foreground=FG_TEXT)
        style.configure("Muted.TLabel", background=BG_PANEL, foreground=FG_MUTED, font=("Segoe UI", 9))
        style.configure("Title.TLabel", background=BG_DARK, foreground=FG_TEXT, font=("Segoe UI", 16, "bold"))
        style.configure("CardVal.TLabel", background=BG_PANEL, foreground=ACCENT, font=("Segoe UI", 14, "bold"))
        style.configure("CardTitle.TLabel", background=BG_PANEL, foreground=FG_MUTED, font=("Segoe UI", 9))

        style.configure(
            "Accent.TButton",
            background=ACCENT,
            foreground="#0f172a",
            font=("Segoe UI", 10, "bold"),
            padding=(14, 7),
            borderwidth=0,
        )
        style.map("Accent.TButton", background=[("active", ACCENT_HOVER)])

        style.configure(
            "Secondary.TButton",
            background=BORDER,
            foreground=FG_TEXT,
            font=("Segoe UI", 9),
            padding=(10, 6),
            borderwidth=0,
        )
        style.map("Secondary.TButton", background=[("active", "#475569")])

        style.configure(
            "Danger.TButton",
            background=DANGER,
            foreground=FG_TEXT,
            font=("Segoe UI", 9, "bold"),
            padding=(12, 6),
            borderwidth=0,
        )
        style.map("Danger.TButton", background=[("active", "#dc2626")])

        style.configure(
            "Treeview",
            background=BG_INPUT,
            foreground=FG_TEXT,
            fieldbackground=BG_INPUT,
            rowheight=28,
            borderwidth=0,
            font=("Segoe UI", 9),
        )
        style.configure(
            "Treeview.Heading",
            background=BG_PANEL,
            foreground=FG_TEXT,
            font=("Segoe UI", 9, "bold"),
            borderwidth=0,
            padding=(6, 6),
        )
        style.map("Treeview", background=[("selected", "#1d4ed8")], foreground=[("selected", FG_TEXT)])
        style.map("Treeview.Heading", background=[("active", BORDER)])

        style.configure(
            "Horizontal.TProgressbar",
            troughcolor=BG_INPUT,
            background=ACCENT,
            borderwidth=0,
            thickness=8,
        )

    def _build_ui(self) -> None:
        # Header
        header = tk.Frame(self, bg=BG_DARK, padx=18, pady=12)
        header.pack(fill="x")

        ttk.Label(header, text="Sys-Cleaner", style="Title.TLabel").pack(side="left")
        ttk.Label(
            header,
            text="  |  Scan-only by default — nothing is deleted automatically",
            foreground=FG_MUTED,
            background=BG_DARK,
            font=("Segoe UI", 10),
        ).pack(side="left", pady=(4, 0))

        # Controls Bar
        controls = ttk.Frame(self, style="Panel.TFrame", padding=(14, 12))
        controls.pack(fill="x", padx=18, pady=(0, 10))

        ttk.Label(controls, text="Target Drive / Folder:", style="Panel.TLabel").grid(row=0, column=0, sticky="w")

        self.target_var = tk.StringVar(value="C:\\")
        self.target_entry = tk.Entry(
            controls,
            textvariable=self.target_var,
            bg=BG_INPUT,
            fg=FG_TEXT,
            insertbackground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 10),
            width=36,
        )
        self.target_entry.grid(row=0, column=1, padx=(8, 6), ipady=5)

        ttk.Button(controls, text="Browse", style="Secondary.TButton", command=self._browse_folder).grid(
            row=0, column=2, padx=(0, 14)
        )

        ttk.Label(controls, text="Large File >= (MB):", style="Panel.TLabel").grid(row=0, column=3, sticky="w")
        self.large_mb_var = tk.IntVar(value=100)
        self.large_spin = tk.Spinbox(
            controls,
            from_=10,
            to=10000,
            increment=50,
            textvariable=self.large_mb_var,
            width=7,
            bg=BG_INPUT,
            fg=FG_TEXT,
            buttonbackground=BORDER,
            relief="flat",
            font=("Segoe UI", 10),
        )
        self.large_spin.grid(row=0, column=4, padx=(6, 16), ipady=4)

        self.scan_btn = ttk.Button(controls, text="Scan System", style="Accent.TButton", command=self._start_scan)
        self.scan_btn.grid(row=0, column=5, padx=(0, 8))

        self.stop_btn = ttk.Button(
            controls, text="Stop", style="Secondary.TButton", command=self._stop_scan, state="disabled"
        )
        self.stop_btn.grid(row=0, column=6)

        controls.columnconfigure(7, weight=1)

        # Summary Cards
        cards = tk.Frame(self, bg=BG_DARK)
        cards.pack(fill="x", padx=18, pady=(0, 10))

        self.card_scanned = self._make_card(cards, "Files Scanned", "0")
        self.card_flagged = self._make_card(cards, "Unnecessary Found", "0")
        self.card_reclaimable = self._make_card(cards, "Potential Space", "0 B")
        self.card_selected = self._make_card(cards, "Manually Selected", "0 (0 B)")

        # Search & Category Filter Bar
        filter_bar = ttk.Frame(self, style="Panel.TFrame", padding=(14, 10))
        filter_bar.pack(fill="x", padx=18, pady=(0, 10))

        ttk.Label(filter_bar, text="Search:", style="Panel.TLabel").pack(side="left")
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self._apply_filters())
        search_entry = tk.Entry(
            filter_bar,
            textvariable=self.search_var,
            bg=BG_INPUT,
            fg=FG_TEXT,
            insertbackground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 10),
            width=30,
        )
        search_entry.pack(side="left", padx=(8, 16), ipady=4)

        ttk.Label(filter_bar, text="Category:", style="Panel.TLabel").pack(side="left", padx=(0, 6))
        self.category_var = tk.StringVar(value="All")
        self.cat_combo = ttk.Combobox(
            filter_bar,
            textvariable=self.category_var,
            values=CATEGORIES,
            state="readonly",
            width=16,
        )
        self.cat_combo.pack(side="left", padx=(0, 14))
        self.cat_combo.bind("<<ComboboxSelected>>", lambda _e: self._apply_filters())

        ttk.Label(filter_bar, text="Safety:", style="Panel.TLabel").pack(side="left", padx=(0, 6))
        self.safety_var = tk.StringVar(value="All")
        self.safety_combo = ttk.Combobox(
            filter_bar,
            textvariable=self.safety_var,
            values=SAFETY_LEVELS,
            state="readonly",
            width=11,
        )
        self.safety_combo.pack(side="left")
        self.safety_combo.bind("<<ComboboxSelected>>", lambda _e: self._apply_filters())

        ttk.Button(
            filter_bar, text="Open Location", style="Secondary.TButton", command=self._open_selected_location
        ).pack(side="right", padx=(6, 0))
        ttk.Button(
            filter_bar, text="Clear Selection", style="Secondary.TButton", command=self._clear_selection
        ).pack(side="right", padx=(6, 0))
        ttk.Button(
            filter_bar, text="Select Visible", style="Secondary.TButton", command=self._select_visible
        ).pack(side="right")

        # Results Table
        table_frame = tk.Frame(self, bg=BG_DARK, padx=18)
        table_frame.pack(fill="both", expand=True)

        columns = ("pick", "name", "category", "safety", "size", "modified", "hint", "path")
        self.tree = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="browse")

        headings = [
            ("pick", "Pick", 48, "center"),
            ("name", "File Name", 190, "w"),
            ("category", "Category", 110, "w"),
            ("safety", "Safety", 85, "center"),
            ("size", "Size", 90, "e"),
            ("modified", "Modified", 120, "center"),
            ("hint", "Delete Hint", 260, "w"),
            ("path", "Full Path", 320, "w"),
        ]
        for col, text, width, anchor in headings:
            self.tree.heading(col, text=text, command=lambda c=col: self._sort_by(c))
            self.tree.column(col, width=width, anchor=anchor, minwidth=45)

        self.tree.tag_configure("Safe", foreground="#86efac")
        self.tree.tag_configure("Review", foreground="#fde68a")
        self.tree.tag_configure("Caution", foreground="#fca5a5")

        vsb = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(table_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)

        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)

        self.tree.bind("<Button-1>", self._on_tree_click)
        self.tree.bind("<Double-1>", lambda _e: self._open_selected_location())

        # Footer / Progress & Optional Recycle Bin Action
        footer = ttk.Frame(self, style="Panel.TFrame", padding=(14, 10))
        footer.pack(fill="x", padx=18, pady=(10, 14))

        self.progress = ttk.Progressbar(footer, mode="indeterminate", style="Horizontal.TProgressbar", length=220)
        self.progress.pack(side="left", padx=(0, 12))

        self.status_var = tk.StringVar(value="Ready. Click 'Scan System' to inspect C:\\ without deleting anything.")
        ttk.Label(footer, textvariable=self.status_var, style="Muted.TLabel").pack(side="left", fill="x", expand=True)

        self.recycle_btn = ttk.Button(
            footer,
            text="Move Selected to Recycle Bin",
            style="Danger.TButton",
            command=self._recycle_selected,
            state="disabled",
        )
        self.recycle_btn.pack(side="right")

    def _make_card(self, parent: tk.Frame, title: str, initial: str) -> ttk.Label:
        card = ttk.Frame(parent, style="Panel.TFrame", padding=(14, 10))
        card.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Label(card, text=title, style="CardTitle.TLabel").pack(anchor="w")
        val_lbl = ttk.Label(card, text=initial, style="CardVal.TLabel")
        val_lbl.pack(anchor="w", pady=(2, 0))
        return val_lbl

    def _browse_folder(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.target_var.get() or "C:\\")
        if chosen:
            self.target_var.set(os.path.normpath(chosen))

    def _start_scan(self) -> None:
        if self.is_scanning:
            return
        root_path = self.target_var.get().strip() or "C:\\"
        if not os.path.exists(root_path):
            messagebox.showerror("Invalid Path", f"Path does not exist:\n{root_path}")
            return

        self.all_items.clear()
        self.filtered_items.clear()
        self.checked_paths.clear()
        self.item_by_iid.clear()
        self.tree.delete(*self.tree.get_children())
        self._update_selected_card()

        self.card_scanned.configure(text="0")
        self.card_flagged.configure(text="0")
        self.card_reclaimable.configure(text="0 B")

        self.is_scanning = True
        self.cancel_event.clear()
        self.scan_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.progress.start(12)
        self.status_var.set(f"Scanning {root_path}...")

        large_mb = self.large_mb_var.get() if self.large_mb_var.get() > 0 else 100
        scanner = DriveScanner(root_path=root_path, large_file_mb=large_mb)

        def worker() -> None:
            def on_progress(stats: ScanStats) -> None:
                self.event_queue.put(("progress", stats))

            results, final_stats = scanner.scan(
                cancel_event=self.cancel_event,
                on_progress=on_progress,
            )
            self.event_queue.put(("done", (results, final_stats)))

        self.scan_thread = threading.Thread(target=worker, daemon=True)
        self.scan_thread.start()

    def _stop_scan(self) -> None:
        if self.is_scanning:
            self.cancel_event.set()
            self.status_var.set("Stopping scan...")

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self.event_queue.get_nowait()
                if kind == "progress":
                    stats: ScanStats = payload  # type: ignore[assignment]
                    self.card_scanned.configure(text=f"{stats.scanned_files:,}")
                    self.card_flagged.configure(text=f"{stats.flagged_count:,}")
                    self.card_reclaimable.configure(text=format_size(stats.flagged_bytes))
                    short_path = stats.current_path
                    if len(short_path) > 65:
                        short_path = "..." + short_path[-62:]
                    self.status_var.set(f"Scanning ({stats.elapsed_sec:.1f}s): {short_path}")
                elif kind == "done":
                    results, final_stats = payload  # type: ignore[misc]
                    self._finish_scan(results, final_stats)
        except queue.Empty:
            pass
        self.after(100, self._poll_queue)

    def _finish_scan(self, results: list[ScanItem], stats: ScanStats) -> None:
        self.is_scanning = False
        self.progress.stop()
        self.scan_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")

        self.all_items = results
        self.card_scanned.configure(text=f"{stats.scanned_files:,}")
        self.card_flagged.configure(text=f"{stats.flagged_count:,}")
        self.card_reclaimable.configure(text=format_size(stats.flagged_bytes))

        state_word = "Stopped" if self.cancel_event.is_set() else "Complete"
        self.status_var.set(
            f"Scan {state_word} in {stats.elapsed_sec:.1f}s — "
            f"{stats.flagged_count:,} unnecessary files found ({format_size(stats.flagged_bytes)}), "
            f"{stats.skipped_errors:,} protected/locked skipped."
        )
        self._apply_filters()

    def _apply_filters(self) -> None:
        query = self.search_var.get().strip().lower()
        cat = self.category_var.get()
        safety = self.safety_var.get()

        filtered = []
        for item in self.all_items:
            if cat != "All" and item.category != cat:
                continue
            if safety != "All" and item.safety != safety:
                continue
            if (
                query
                and query not in item.name.lower()
                and query not in item.path.lower()
                and query not in item.reason.lower()
                and query not in item.safety_hint.lower()
            ):
                continue
            filtered.append(item)

        self.filtered_items = filtered
        self._render_table()

    def _sort_by(self, col: str) -> None:
        if col == "pick":
            return
        if self.sort_col == col:
            self.sort_desc = not self.sort_desc
        else:
            self.sort_col = col
            self.sort_desc = col in ("size", "modified")
        self._render_table()

    def _render_table(self) -> None:
        key_map = {
            "name": lambda x: x.name.lower(),
            "category": lambda x: x.category.lower(),
            "safety": lambda x: x.safety.lower(),
            "size": lambda x: x.size_bytes,
            "modified": lambda x: x.modified_ts,
            "hint": lambda x: x.safety_hint.lower(),
            "path": lambda x: x.path.lower(),
        }
        sort_fn = key_map.get(self.sort_col, key_map["size"])
        ordered = sorted(self.filtered_items, key=sort_fn, reverse=self.sort_desc)

        self.tree.delete(*self.tree.get_children())
        self.item_by_iid.clear()

        # Cap rendered rows to keep Tkinter Treeview snappy on huge drives
        display_limit = 5000
        for item in ordered[:display_limit]:
            mark = "[x]" if item.path in self.checked_paths else "[ ]"
            iid = self.tree.insert(
                "",
                "end",
                values=(
                    mark,
                    item.name,
                    item.category,
                    item.safety,
                    item.size_str,
                    item.modified_str,
                    item.safety_hint,
                    item.path,
                ),
                tags=(item.safety,),
            )
            self.item_by_iid[iid] = item

    def _on_tree_click(self, event: tk.Event) -> None:
        region = self.tree.identify("region", event.x, event.y)
        if region != "cell":
            return
        col = self.tree.identify_column(event.x)
        iid = self.tree.identify_row(event.y)
        if not iid or col != "#1":
            return

        item = self.item_by_iid.get(iid)
        if not item:
            return
        if item.path in self.checked_paths:
            self.checked_paths.remove(item.path)
            self.tree.set(iid, "pick", "[ ]")
        else:
            self.checked_paths.add(item.path)
            self.tree.set(iid, "pick", "[x]")
        self._update_selected_card()

    def _select_visible(self) -> None:
        for iid, item in self.item_by_iid.items():
            self.checked_paths.add(item.path)
            self.tree.set(iid, "pick", "[x]")
        self._update_selected_card()

    def _clear_selection(self) -> None:
        self.checked_paths.clear()
        for iid in self.item_by_iid:
            self.tree.set(iid, "pick", "[ ]")
        self._update_selected_card()

    def _update_selected_card(self) -> None:
        total_bytes = sum(it.size_bytes for it in self.all_items if it.path in self.checked_paths)
        count = len(self.checked_paths)
        self.card_selected.configure(text=f"{count:,} ({format_size(total_bytes)})")
        self.recycle_btn.configure(state="normal" if count > 0 else "disabled")

    def _open_selected_location(self) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        item = self.item_by_iid.get(sel[0])
        if not item or not os.path.exists(item.path):
            return
        subprocess.Popen(["explorer", "/select,", os.path.normpath(item.path)])

    def _recycle_selected(self) -> None:
        if not self.checked_paths:
            return
        count = len(self.checked_paths)
        total_bytes = sum(it.size_bytes for it in self.all_items if it.path in self.checked_paths)
        confirm = messagebox.askyesno(
            "Confirm Move to Recycle Bin",
            f"Move {count} selected file(s) ({format_size(total_bytes)}) to the Windows Recycle Bin?\n\n"
            "You can restore them from the Recycle Bin if needed.",
        )
        if not confirm:
            return

        deleted, errors = send_to_recycle_bin(list(self.checked_paths))
        deleted_set = set(deleted)
        self.all_items = [it for it in self.all_items if it.path not in deleted_set]
        self.checked_paths -= deleted_set
        self._apply_filters()
        self._update_selected_card()

        total_flagged = sum(it.size_bytes for it in self.all_items)
        self.card_flagged.configure(text=f"{len(self.all_items):,}")
        self.card_reclaimable.configure(text=format_size(total_flagged))

        if errors:
            messagebox.showwarning(
                "Partial Completion",
                f"Moved {len(deleted)} file(s) to Recycle Bin.\n{len(errors)} file(s) could not be moved.",
            )
        else:
            self.status_var.set(f"Moved {len(deleted)} file(s) to the Recycle Bin.")
