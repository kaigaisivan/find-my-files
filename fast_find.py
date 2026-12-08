#!/usr/bin/env python3
"""fast_find: instant filename search for Windows, backed by a SQLite index.

    python fast_find.py index
    python fast_find.py find report --ext pdf
    python fast_find.py find --ext log --grep "timeout"

Standard library only. Python 3.9+.
"""
from __future__ import annotations

import argparse
import codecs
import os
import sqlite3
import stat
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator, Optional, Sequence

DEFAULT_DB = Path(__file__).resolve().with_name("file_index.db")
BATCH_SIZE = 5_000
DEFAULT_LIMIT = 50
DEFAULT_MAX_GREP_MB = 10.0

# Skipped wherever they appear (compared case-insensitively).
SKIP_ANYWHERE = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "appdata",
    "$recycle.bin", "system volume information",
})
# Skipped only directly under a drive root, so that your own
# "Documents\\Projects\\Windows" folder is still indexed.
SKIP_AT_DRIVE_ROOT = frozenset({
    "windows", "program files", "program files (x86)", "programdata",
})

# Windows constants (not all are exposed by the stat module).
LINK_REPARSE_TAGS = frozenset({0xA000000C, 0xA0000003})  # symlink, junction
CLOUD_ONLY_ATTRS = 0x1000 | 0x40000 | 0x400000  # offline / recall on access

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    path  TEXT PRIMARY KEY,
    name  TEXT NOT NULL,
    ext   TEXT NOT NULL,
    size  INTEGER NOT NULL,
    mtime REAL NOT NULL
);
-- Covers filter + sort, so non-matching rows never touch the table.
CREATE INDEX IF NOT EXISTS idx_files_recent ON files (mtime DESC, name, ext);
"""

Row = tuple[str, str, str, int, float]


@dataclass
class IndexStats:
    files: int = 0
    skipped: int = 0  # entries that could not be read


@dataclass(frozen=True)
class Result:
    path: str
    size: int
    mtime: float
    line_no: Optional[int] = None  # set for --grep matches
    line: Optional[str] = None


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    return conn


# --------------------------------------------------------------------------
# Indexing
# --------------------------------------------------------------------------
def default_roots() -> list[Path]:
    """Personal folders, honouring OneDrive or relocated Desktop/Documents."""
    home = Path.home()
    candidates = [
        home / name
        for name in ("Desktop", "Downloads", "Documents", "Pictures",
                     "Videos", "Music", "source", "Projects")
    ]
    if sys.platform == "win32":
        import winreg

        key_path = (r"Software\Microsoft\Windows\CurrentVersion"
                    r"\Explorer\User Shell Folders")
        values = ("Desktop", "Personal", "{374DE290-123F-4565-9164-39C4925E467B}",
                  "My Pictures", "My Video", "My Music")
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                for value in values:
                    try:
                        raw, _ = winreg.QueryValueEx(key, value)
                    except OSError:
                        continue
                    candidates.append(Path(os.path.expandvars(raw)))
        except OSError:
            pass
        if os.environ.get("OneDrive"):
            candidates.append(Path(os.environ["OneDrive"]))
    return [path for path in candidates if path.is_dir()]


def _prefix(directory: str) -> str:
    """Directory with exactly one trailing separator ('C:\\' stays 'C:\\')."""
    return directory if directory.endswith(os.sep) else directory + os.sep


def normalize_roots(roots: Iterable[Path]) -> list[str]:
    """Resolve roots and drop duplicates and roots nested inside another."""
    resolved = {os.path.realpath(os.path.expanduser(root)) for root in roots}
    kept: list[str] = []
    for root in sorted(resolved, key=len):
        folded = os.path.normcase(_prefix(root))
        if not any(folded.startswith(os.path.normcase(_prefix(k))) for k in kept):
            kept.append(root)
    return kept


def should_skip_dir(name: str, parent: str) -> bool:
    lowered = name.lower()
    if lowered in SKIP_ANYWHERE:
        return True
    is_drive_root = os.path.dirname(parent) == parent
    return is_drive_root and lowered in SKIP_AT_DRIVE_ROOT


def _is_link(entry: os.DirEntry[str]) -> bool:
    """True for symlinks and NTFS junctions (never recursed into: loops).

    Other reparse points, such as OneDrive folders, are ordinary folders here.
    """
    if entry.is_symlink():
        return True
    info = entry.stat(follow_symlinks=False)
    return getattr(info, "st_reparse_tag", 0) in LINK_REPARSE_TAGS


def scan(root: str, stats: IndexStats) -> Iterator[Row]:
    """Walk a tree iteratively, yielding one row per readable file."""
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if not (_is_link(entry)
                                    or should_skip_dir(entry.name, directory)):
                                pending.append(entry.path)
                            continue
                        info = entry.stat()  # raises for broken symlinks
                        if not stat.S_ISREG(info.st_mode):
                            continue
                        entry.path.encode("utf-8")  # SQLite needs valid text
                    except (OSError, UnicodeError):
                        stats.skipped += 1
                        continue
                    name = entry.name.lower()
                    yield (entry.path, name, os.path.splitext(name)[1],
                           info.st_size, info.st_mtime)
        except OSError:
            stats.skipped += 1


def build_index(db_path: Path, roots: Iterable[Path]) -> IndexStats:
    """Refresh the index for the given roots; other roots are left alone.

    Runs as one transaction: searches keep seeing the old index until it
    finishes, and an interrupted run changes nothing.
    """
    stats = IndexStats()
    insert = "INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?)"
    with closing(connect(db_path)) as conn, conn:
        for root in normalize_roots(roots):
            if not os.path.isdir(root):
                print(f"warning: not a directory, skipped: {root}", file=sys.stderr)
                continue
            low = _prefix(root)
            high = low[:-1] + chr(ord(os.sep) + 1)
            conn.execute("DELETE FROM files WHERE path >= ? AND path < ?", (low, high))

            batch: list[Row] = []
            for row in scan(root, stats):
                batch.append(row)
                if len(batch) >= BATCH_SIZE:
                    conn.executemany(insert, batch)
                    stats.files += len(batch)
                    batch.clear()
            conn.executemany(insert, batch)
            stats.files += len(batch)
    return stats


# --------------------------------------------------------------------------
# Searching
# --------------------------------------------------------------------------
def normalize_exts(values: Iterable[str]) -> list[str]:
    """Accept 'py', '.PY', '*.py' and comma-separated lists."""
    exts: list[str] = []
    for value in values:
        for part in value.split(","):
            cleaned = part.strip().lower().lstrip("*.")
            if cleaned:
                exts.append("." + cleaned)
    return exts


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def grep_file(path: str, needle: str, max_bytes: int) -> Optional[tuple[int, str]]:
    """Return (line number, line) of the first case-insensitive match.

    Returns None for no match, and for files that are missing, locked, too
    large, binary, or stored only in the cloud (reading would download them).
    """
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None
        if getattr(info, "st_file_attributes", 0) & CLOUD_ONLY_ATTRS:
            return None
        with open(path, "rb") as handle:
            head = handle.read(8192)
        if head.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            encoding = "utf-16"  # common for Windows and PowerShell logs
        elif b"\0" in head:
            return None
        else:
            encoding = "utf-8-sig"
        target = needle.casefold()
        with open(path, encoding=encoding, errors="replace") as text:
            for number, line in enumerate(text, start=1):
                folded = line.casefold()
                position = folded.find(target)
                if position >= 0:
                    start = max(0, position - 60)
                    return number, line[start:start + 160].strip()
    except (OSError, UnicodeError):
        return None
    return None


def search(
    db_path: Path,
    query: str,
    exts: Sequence[str] = (),
    grep: Optional[str] = None,
    limit: int = DEFAULT_LIMIT,
    max_grep_bytes: int = int(DEFAULT_MAX_GREP_MB * 1024 * 1024),
) -> list[Result]:
    """Newest-first filename substring search, optionally filtered by content."""
    sql = "SELECT path, size, mtime FROM files WHERE name LIKE ? ESCAPE '\\'"
    params: list[object] = [f"%{_escape_like(query.lower())}%"]
    wanted = normalize_exts(exts)
    if wanted:
        sql += f" AND ext IN ({','.join('?' * len(wanted))})"
        params.extend(wanted)
    sql += " ORDER BY mtime DESC"
    if not grep:  # with grep, the limit applies to content matches instead
        sql += " LIMIT ?"
        params.append(limit)

    results: list[Result] = []
    with closing(connect(db_path)) as conn:
        for path, size, mtime in conn.execute(sql, params):
            if len(results) >= limit:
                break
            if not grep:
                results.append(Result(path, size, mtime))
                continue
            match = grep_file(path, grep, max_grep_bytes)
            if match:
                results.append(Result(path, size, mtime, *match))
    return results


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", type=Path, default=DEFAULT_DB,
                        help="index file (default: file_index.db next to the script)")

    parser = argparse.ArgumentParser(description="Fast indexed file search.")
    commands = parser.add_subparsers(dest="command", required=True)

    index = commands.add_parser("index", parents=[common], help="build or refresh")
    index.add_argument("--roots", nargs="+", type=Path,
                       help="folders to scan (default: your personal folders)")

    find = commands.add_parser("find", parents=[common], help="search filenames")
    find.add_argument("query", nargs="?", default="",
                      help="part of a filename (omit to match everything)")
    find.add_argument("--ext", action="append", default=[],
                      help="extension filter; repeat or comma-separate")
    find.add_argument("--grep", help="only files containing this text")
    find.add_argument("--limit", type=_positive_int, default=DEFAULT_LIMIT)
    find.add_argument("--max-grep-mb", type=float, default=DEFAULT_MAX_GREP_MB,
                      help="skip larger files when using --grep (default: 10)")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Exit codes: 0 success, 1 no matches, 2 error."""
    args = build_parser().parse_args(argv)
    # Never crash on a filename the console code page cannot display.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    started = time.perf_counter()
    try:
        if args.command == "index":
            roots = args.roots or default_roots()
            if not any(os.path.isdir(os.path.expanduser(r)) for r in roots):
                print("error: no existing folders to index", file=sys.stderr)
                return 2
            stats = build_index(args.db, roots)
            print(f"Indexed {stats.files:,} files in "
                  f"{time.perf_counter() - started:.2f} s "
                  f"({stats.skipped:,} unreadable entries skipped) -> {args.db}")
            return 0

        if not args.db.is_file():
            print(f"error: no index at {args.db}; run 'index' first", file=sys.stderr)
            return 2
        results = search(args.db, args.query, args.ext, args.grep, args.limit,
                         int(args.max_grep_mb * 1024 * 1024))
        elapsed_ms = (time.perf_counter() - started) * 1000
        for result in results:
            print(f"{format_size(result.size):>10}  {result.path}")
            if result.line_no is not None:
                print(f"{'':12}line {result.line_no}: {result.line}")
        print(f"\n{len(results)} result(s) in {elapsed_ms:.1f} ms")
        return 0 if results else 1
    except sqlite3.Error as error:
        print(f"error: database problem: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\ncancelled", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
