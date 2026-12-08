"""Find My Files: a simple window for fast_find.py (keep both in one folder)."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from datetime import datetime
from functools import partial
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont
from typing import Any, Callable, Optional

import fast_find as ff



def data_dir() -> Path:
    """Where the app keeps its file list and settings.

    A packaged .exe unpacks into a temporary folder that is deleted on exit,
    so it saves under the user's AppData instead.
    """
    if not getattr(sys, "frozen", False):
        return Path(__file__).resolve().parent
    folder = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "FindMyFiles"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


FOLDERS_FILE = data_dir() / "extra_folders.json"
MAX_RESULTS = 200
TYPES: dict[str, list[str]] = {
    "All files": [],
    "Documents": ["pdf", "doc", "docx", "txt", "rtf", "odt"],
    "Spreadsheets": ["xls", "xlsx", "xlsm", "csv", "ods"],
    "Presentations": ["ppt", "pptx", "odp"],
    "Pictures": ["jpg", "jpeg", "png", "gif", "bmp", "heic", "webp", "tif", "tiff"],
    "Videos": ["mp4", "mov", "avi", "mkv", "wmv", "webm"],
    "Music": ["mp3", "wav", "m4a", "flac", "aac", "ogg"],
}


def load_extra_folders() -> list[str]:
    try:
        data = json.loads(FOLDERS_FILE.read_text(encoding="utf-8"))
        return [item for item in data if isinstance(item, str)]
    except (OSError, ValueError, TypeError):
        return []


def format_date(mtime: float) -> str:
    try:
        return datetime.fromtimestamp(mtime).strftime("%d %b %Y  %H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


class App:
    def __init__(self, root: tk.Tk, db: Path = ff.DEFAULT_DB) -> None:
        self.root = root
        self.db = db
        self.events: queue.Queue[Callable[[], None]] = queue.Queue()
        self.search_id = 0  # lets us ignore results of outdated searches
        self.pending: Optional[str] = None
        self.updating = False
        self.update_again = False

        self.name = tk.StringVar()
        self.inside = tk.StringVar()
        self.kind = tk.StringVar(value="All files")
        self.status = tk.StringVar()
        self._build()
        self.root.after(50, self._poll)
        if self.db.is_file():
            self.run_search()
        self.update_index()

    # ---- layout ----------------------------------------------------------
    def _build(self) -> None:
        self.root.title("Find My Files")
        icon = Path(__file__).resolve().with_name("fast_find.ico")
        if sys.platform == "win32" and icon.is_file():
            try:
                self.root.iconbitmap(default=str(icon))
            except tk.TclError:
                pass  # a damaged icon must not stop the app
        scale = self.root.winfo_fpixels("1i") / 96
        width = min(int(1000 * scale), self.root.winfo_screenwidth() - 40)
        height = min(int(600 * scale), self.root.winfo_screenheight() - 100)
        self.root.geometry(f"{width}x{height}")
        for name in ("TkDefaultFont", "TkTextFont", "TkHeadingFont"):
            tkfont.nametofont(name).configure(size=11)
        line = tkfont.nametofont("TkDefaultFont").metrics("linespace")
        ttk.Style().configure("Treeview", rowheight=line + 8)

        top = ttk.Frame(self.root, padding=12)
        top.pack(fill="x")
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="File name:").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.name_box = ttk.Entry(top, textvariable=self.name, font=("", 15))
        self.name_box.grid(row=0, column=1, sticky="ew")
        kinds = ttk.Combobox(top, textvariable=self.kind, values=list(TYPES),
                             state="readonly", width=15)
        kinds.grid(row=0, column=2, padx=(8, 0))
        ttk.Label(top, text="Words inside:").grid(row=1, column=0, sticky="w", pady=(8, 0))
        inside_box = ttk.Entry(top, textvariable=self.inside)
        inside_box.grid(row=1, column=1, sticky="ew", pady=(8, 0))
        ttk.Button(top, text="Search", command=self.run_search).grid(
            row=1, column=2, sticky="ew", padx=(8, 0), pady=(8, 0))
        ttk.Label(top, foreground="gray",
                  text="\"Words inside\" is optional and works on plain text files "
                       "only (not Word, Excel or PDF). Press Enter to use it."
                  ).grid(row=2, column=1, columnspan=2, sticky="w")

        # Pack the bottom bar before the table so it never gets squeezed out.
        bottom = ttk.Frame(self.root, padding=12)
        bottom.pack(side="bottom", fill="x")
        buttons = ttk.Frame(bottom)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Open file", command=self.open_file).pack(side="left")
        ttk.Button(buttons, text="Show in folder", command=self.show_in_folder).pack(
            side="left", padx=8)
        ttk.Button(buttons, text="Add a folder...", command=self.add_folder).pack(side="right")
        self.update_button = ttk.Button(buttons, text="Update file list",
                                        command=self.update_index)
        self.update_button.pack(side="right", padx=8)
        ttk.Label(bottom, textvariable=self.status).pack(fill="x", pady=(8, 0))

        middle = ttk.Frame(self.root, padding=(12, 0))
        middle.pack(fill="both", expand=True)
        columns = ("name", "folder", "date", "size")
        self.table = ttk.Treeview(middle, columns=columns, show="headings",
                                  selectmode="browse")
        for column, title, width in (("name", "Name", 280), ("folder", "Folder", 400),
                                     ("date", "Last changed", 170), ("size", "Size", 90)):
            self.table.heading(column, text=title, anchor="w")
            self.table.column(column, width=int(width * scale),
                              stretch=column in ("name", "folder"))
        scrollbar = ttk.Scrollbar(middle, command=self.table.yview)
        self.table.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.table.pack(side="left", fill="both", expand=True)

        self.name.trace_add("write", lambda *_: self._search_soon())
        kinds.bind("<<ComboboxSelected>>", lambda _: self.run_search())
        for box in (self.name_box, inside_box):
            box.bind("<Return>", lambda _: self.run_search())
        self.table.bind("<Double-1>", self._double_click)
        self.table.bind("<Return>", lambda _: self.open_file())
        self.name_box.focus_set()

    # ---- background work -------------------------------------------------
    def _background(self, work: Callable[[], Any], done: Callable[[Any], None],
                    failed: Callable[[Exception], None]) -> None:
        def target() -> None:
            try:
                value = work()
            except Exception as error:  # a windowed app has no console
                self.events.put(partial(failed, error))
            else:
                self.events.put(lambda: done(value))

        threading.Thread(target=target, daemon=True).start()

    def _poll(self) -> None:
        """Run results on the window's own thread (Tk is not thread-safe)."""
        while not self.events.empty():
            self.events.get()()
        self.root.after(50, self._poll)

    # ---- searching -------------------------------------------------------
    def _search_soon(self) -> None:
        """Search as you type, except for the slower inside-file search."""
        if self.pending:
            self.root.after_cancel(self.pending)
            self.pending = None
        if not self.inside.get().strip():
            self.pending = self.root.after(250, self.run_search)

    def run_search(self) -> None:
        self.search_id += 1
        current = self.search_id
        query = self.name.get().strip()
        inside = self.inside.get().strip() or None
        exts = TYPES[self.kind.get()]
        self.status.set("Searching...")

        def done(results: list[ff.Result]) -> None:
            if current == self.search_id:
                self._show(results)

        def failed(error: Exception) -> None:
            if current == self.search_id:
                self.status.set(f"Search failed: {error}")

        self._background(
            lambda: ff.search(self.db, query, exts, inside, MAX_RESULTS), done, failed)

    def _show(self, results: list[ff.Result]) -> None:
        self.table.delete(*self.table.get_children())
        for result in results:
            folder, name = os.path.split(result.path)
            self.table.insert("", "end", iid=result.path, values=(
                name, folder, format_date(result.mtime), ff.format_size(result.size)))
        if not results:
            text = "No files found. Try fewer letters, or choose \"All files\"."
        elif len(results) == MAX_RESULTS:
            text = f"Showing the newest {MAX_RESULTS}. Type more to narrow it down."
        else:
            text = f"{len(results)} file(s) found. Double-click one to open it."
        if self.updating:
            text += "  (Still updating the file list...)"
        self.status.set(text)

    # ---- actions ---------------------------------------------------------
    def _selected(self) -> Optional[str]:
        chosen = self.table.selection()
        if not chosen:
            messagebox.showinfo("Find My Files", "Click a file in the list first.")
            return None
        if not os.path.exists(chosen[0]):
            messagebox.showwarning(
                "Find My Files",
                "That file was moved or deleted. Press \"Update file list\".")
            return None
        return chosen[0]

    def _double_click(self, event: tk.Event) -> None:
        if self.table.identify_row(event.y):  # ignore clicks on headings
            self.open_file()

    def open_file(self) -> None:
        path = self._selected()
        if not path:
            return
        try:
            if sys.platform == "win32":
                os.startfile(path)
            else:
                subprocess.Popen(["xdg-open", path])
        except OSError as error:
            messagebox.showerror("Find My Files", f"Could not open the file.\n{error}")

    def show_in_folder(self) -> None:
        path = self._selected()
        if not path:
            return
        try:
            if sys.platform == "win32":
                subprocess.Popen(f'explorer /select,"{path}"')
            else:
                subprocess.Popen(["xdg-open", os.path.dirname(path)])
        except OSError as error:
            messagebox.showerror("Find My Files", f"Could not open the folder.\n{error}")

    def add_folder(self) -> None:
        chosen = filedialog.askdirectory(title="Choose a folder or drive to search")
        if not chosen:
            return
        folders = sorted({*load_extra_folders(), os.path.normpath(chosen)})
        try:
            FOLDERS_FILE.write_text(json.dumps(folders, indent=2), encoding="utf-8")
        except OSError as error:
            messagebox.showerror("Find My Files", f"Could not save the folder.\n{error}")
            return
        self.update_index()

    def update_index(self) -> None:
        if self.updating:
            self.update_again = True  # e.g. a folder was added mid-update
            return
        self.updating = True
        self.update_button.state(["disabled"])
        self.status.set("Updating the file list... the first time can take a while.")

        def work() -> ff.IndexStats:
            roots = ff.default_roots() + [Path(p) for p in load_extra_folders()
                                          if os.path.isdir(p)]
            return ff.build_index(self.db, roots)

        def finish() -> None:
            self.updating = False
            self.update_button.state(["!disabled"])

        def done(_: ff.IndexStats) -> None:
            finish()
            if self.update_again:
                self.update_again = False
                self.update_index()
            else:
                self.run_search()

        def failed(error: Exception) -> None:
            finish()
            self.status.set(f"Could not update the file list: {error}")

        self._background(work, done, failed)


def main() -> None:
    if sys.platform == "win32":
        try:
            import ctypes

            # Gives the taskbar our icon instead of Python's.
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("FindMyFiles")
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # sharp text
        except (OSError, AttributeError):
            pass
    root = tk.Tk()
    App(root, data_dir() / "file_index.db")
    root.mainloop()


if __name__ == "__main__":
    main()
