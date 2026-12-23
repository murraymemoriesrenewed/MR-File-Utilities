#!/usr/bin/env python3
"""
directory_tools.py - Memories Renewed Directory Tools

One application combining seven utilities, each on its own tab:

  1. File Counter         - counts files by format type (Negatives /
                             Photos / Slides)
  2. Master Fixer         - runs the Metadata-er and/or the Naming
                             Standardizer in one pass (Metadata-er first)
  3. Naming Standardizer  - fixes folder names to the Memories Renewed
                             directory naming standards
  4. Directory Truncater  - shortens folder names over a length limit,
                             cutting back to the last comma
  5. Directory Compare    - compares two folders and reports differences
  6. Metadata-er          - copies each file's folder name into the file's
                             Title / Subject / Comments properties (Windows)
  7. Useful Strings       - a list of handy text strings, one per line,
                             with an Edit List button to change them

Each tab has an "About" button that opens a plain-text description of that
utility from the "about" folder, which must sit next to this script.

Run with:   python directory_tools.py

Python standard library only - nothing to pip install. The core logic of
each utility is carried over unchanged from its original script.
"""

import csv
import hashlib
import os
import ctypes
import platform
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
import tkinter as tk
import tkinter.font as tkfont
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

APP_ICON = "file_tools.ico"


# ##########################################################################
# DIRECTORY TRUNCATER - core logic (from directory_truncater.py)
# ##########################################################################


DEFAULT_LIMIT = 50

# ", Etc" is always dropped from folder names (any capitalization). It must
# be a whole word - ", Etcetera" and ", Etched" are left alone - and a period
# straight after it (", etc.") goes too.
_ETC_RE = re.compile(r",\s*etc(?![\w'’-])\.?", re.IGNORECASE)


def remove_etc(name: str) -> str:
    """Remove every ", Etc" (case-insensitive, optional trailing period)
    from `name`, e.g. "Aunt Sue, Uncle Bob, Etc" -> "Aunt Sue, Uncle Bob".
    A name without one is returned exactly as it was."""
    cleaned = _ETC_RE.sub("", name)
    if cleaned == name:
        return name
    return re.sub(r" {2,}", " ", cleaned).strip()


def truncate_name(name: str, limit: int = DEFAULT_LIMIT) -> str:
    """Return `name` with any ", Etc" removed, then truncated to at most
    `limit` characters.

    ", Etc" is always removed first, whatever the length (see remove_etc).
    If the result already fits, it's returned unchanged. Otherwise the name
    is cut to `limit` characters, then trimmed further back to the last
    comma within that cut (dropping the comma and anything after it, and
    stripping trailing whitespace). If the character just past the cut
    is itself a comma, the first `limit` characters are already a
    complete segment and are kept whole. If no comma is found within the
    first `limit` characters, the name is simply hard-truncated to
    `limit` characters.

    Trailing spaces and periods are always stripped from the result,
    because Windows does not allow folder names to end with either.
    """
    name = remove_etc(name)

    if len(name) <= limit:
        return name

    # The comma falls exactly on the boundary: everything before it is a
    # whole segment that fits, so there is no need to back up further.
    if name[limit] == ",":
        return name[:limit].rstrip(" .")

    truncated = name[:limit]
    comma_index = truncated.rfind(",")

    if comma_index == -1:
        return truncated.rstrip(" .")

    return truncated[:comma_index].rstrip(" .")


def unique_path(path: Path, limit: int = None, taken: set = None) -> Path:
    """Return `path`, or if that name is unavailable, the same name with
    ' (1)', ' (2)', etc. added until it is.

    A name is unavailable if it already exists on disk or is in `taken`
    (names already claimed earlier in the same run, so a dry run predicts
    exactly what a real run will do). If `limit` is given, the base name
    is trimmed as needed so that base + suffix never exceeds `limit`
    characters.
    """
    taken = taken if taken is not None else set()

    def available(p):
        return p not in taken and not p.exists()

    if available(path):
        return path

    parent = path.parent
    counter = 1
    while True:
        suffix = f" ({counter})"
        base = path.name
        if limit is not None:
            base = base[: max(1, limit - len(suffix))].rstrip(" .") or base[:1]
        candidate = parent / f"{base}{suffix}"
        if available(candidate):
            return candidate
        counter += 1


# ##########################################################################
# DIRECTORY COMPARE - core logic (from directory_compare.py)
# ##########################################################################


# --------------------------------------------------------------------------
# Core comparison logic (no GUI dependency - independently usable/testable)
# --------------------------------------------------------------------------

@dataclass
class FileRecord:
    rel_path: str
    size: int
    mtime: float


@dataclass
class ComparisonResult:
    dir1: str
    dir2: str
    total_in_dir1: int = 0
    total_in_dir2: int = 0
    only_in_1: list = field(default_factory=list)
    only_in_2: list = field(default_factory=list)
    differing: list = field(default_factory=list)   # list of (rel_path, reason)
    matching: list = field(default_factory=list)
    possible_unedited: list = field(default_factory=list)  # list of (rel_path, mtime_str)
    errors: list = field(default_factory=list)       # list of (path, error message)


def _hash_file(path, chunk_size=1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _scan_directory(root, recursive=True, progress_callback=None, cancel_event=None):
    """
    Walk `root` and return (records, errors) where records is a dict of
    {relative_path: FileRecord}. Relative paths use forward slashes so the
    two sides compare cleanly regardless of OS path separator.
    """
    root = Path(root)
    records = {}
    errors = []
    count = 0

    if recursive:
        walker = os.walk(root)
    else:
        try:
            entries = list(os.scandir(root))
        except OSError as e:
            return records, [(str(root), str(e))]
        walker = [(str(root), [], [e.name for e in entries if e.is_file()])]

    for dirpath, dirnames, filenames in walker:
        if cancel_event is not None and cancel_event.is_set():
            break
        for name in filenames:
            full_path = Path(dirpath) / name
            try:
                stat = full_path.stat()
            except OSError as e:
                errors.append((str(full_path), str(e)))
                continue
            rel_path = full_path.relative_to(root).as_posix()
            records[rel_path] = FileRecord(rel_path=rel_path, size=stat.st_size, mtime=stat.st_mtime)
            count += 1
            if progress_callback is not None and count % 25 == 0:
                progress_callback(root_label=str(root), count=count, current=rel_path)

    if progress_callback is not None:
        progress_callback(root_label=str(root), count=count, current=None, done=True)

    return records, errors


def compare_directories(dir1, dir2, recursive=True, use_hash=False,
                         progress_callback=None, cancel_event=None):
    """
    Compare two directory trees and return a ComparisonResult.

    progress_callback, if given, is called periodically with keyword args
    describing scan progress so a caller (e.g. a GUI) can show status
    without blocking. It's called as progress_callback(side=..., count=...,
    current=..., done=..., total=...).
    """
    result = ComparisonResult(dir1=str(dir1), dir2=str(dir2))

    def scan_progress(side):
        if progress_callback is None:
            return None
        return lambda **kw: progress_callback(side=side, **kw)

    records1, errors1 = _scan_directory(
        dir1, recursive=recursive, progress_callback=scan_progress(1), cancel_event=cancel_event,
    )
    records2, errors2 = _scan_directory(
        dir2, recursive=recursive, progress_callback=scan_progress(2), cancel_event=cancel_event,
    )
    result.errors.extend((p, f"[Dir 1] {msg}") for p, msg in errors1)
    result.errors.extend((p, f"[Dir 2] {msg}") for p, msg in errors2)
    result.total_in_dir1 = len(records1)
    result.total_in_dir2 = len(records2)

    all_paths = sorted(set(records1) | set(records2))
    total = len(all_paths)

    for i, rel_path in enumerate(all_paths):
        if cancel_event is not None and cancel_event.is_set():
            break

        r1 = records1.get(rel_path)
        r2 = records2.get(rel_path)

        if r1 and not r2:
            result.only_in_1.append(rel_path)
        elif r2 and not r1:
            result.only_in_2.append(rel_path)
        else:
            # Present on both sides under the same name. Flag a matching
            # last-modified timestamp as a possible sign the file was never
            # actually re-saved/edited (compared to the second precision,
            # since copying between filesystems can round sub-second
            # timestamp resolution differently).
            if int(r1.mtime) == int(r2.mtime):
                mtime_str = datetime.fromtimestamp(r1.mtime).strftime("%Y-%m-%d %H:%M:%S")
                result.possible_unedited.append((rel_path, mtime_str))

            if r1.size != r2.size:
                result.differing.append((rel_path, f"size differs: {r1.size:,} bytes vs {r2.size:,} bytes"))
            elif use_hash:
                try:
                    h1 = _hash_file(Path(dir1) / rel_path)
                    h2 = _hash_file(Path(dir2) / rel_path)
                except OSError as e:
                    result.errors.append((rel_path, f"hash failed: {e}"))
                else:
                    if h1 != h2:
                        result.differing.append((rel_path, "same size, but content hash differs"))
                    else:
                        result.matching.append(rel_path)
            else:
                result.matching.append(rel_path)

        if progress_callback is not None and i % 25 == 0:
            progress_callback(side="compare", count=i, current=rel_path, total=total)

    if progress_callback is not None:
        progress_callback(side="compare", count=total, current=None, total=total, done=True)

    return result


def write_report(result: ComparisonResult, out_path):
    """Write a plain-text report, or a full CSV (including matches) if out_path ends in .csv."""
    out_path = Path(out_path)
    if out_path.suffix.lower() == ".csv":
        with open(out_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["category", "path", "detail"])
            for p in result.only_in_1:
                writer.writerow(["only_in_dir1", p, ""])
            for p in result.only_in_2:
                writer.writerow(["only_in_dir2", p, ""])
            for p, reason in result.differing:
                writer.writerow(["differs", p, reason])
            for p, err in result.errors:
                writer.writerow(["error", p, err])
            for p in result.matching:
                writer.writerow(["match", p, ""])
            for p, mtime_str in result.possible_unedited:
                writer.writerow(["possible_unedited", p, f"same last-modified time on both sides: {mtime_str}"])
        return out_path

    lines = [
        "Directory Comparison Report",
        f"Generated: {datetime.now().isoformat(timespec='seconds')}",
        f"Directory 1: {result.dir1}",
        f"Directory 2: {result.dir2}",
        "",
        f"Total files in Directory 1: {result.total_in_dir1}",
        f"Total files in Directory 2: {result.total_in_dir2}",
        "",
        f"Files only in Directory 1: {len(result.only_in_1)}",
        f"Files only in Directory 2: {len(result.only_in_2)}",
        f"Files present in both but differing: {len(result.differing)}",
        f"Matching files: {len(result.matching)}",
        f"Possible unedited files (same last-modified time on both sides): {len(result.possible_unedited)}",
        f"Errors encountered: {len(result.errors)}",
        "",
    ]

    def section(title, items):
        lines.append(f"--- {title} ({len(items)}) ---")
        lines.extend(f"  {item}" for item in items) if items else lines.append("  (none)")
        lines.append("")

    section("Only in Directory 1", result.only_in_1)
    section("Only in Directory 2", result.only_in_2)

    lines.append(f"--- Differing files ({len(result.differing)}) ---")
    if result.differing:
        lines.extend(f"  {p}  ->  {reason}" for p, reason in result.differing)
    else:
        lines.append("  (none)")
    lines.append("")

    lines.append(f"--- Possible unedited files - same last-modified time on both sides ({len(result.possible_unedited)}) ---")
    if result.possible_unedited:
        lines.extend(f"  {p}  ->  {mtime_str}" for p, mtime_str in result.possible_unedited)
    else:
        lines.append("  (none)")
    lines.append("")

    if result.errors:
        lines.append(f"--- Errors ({len(result.errors)}) ---")
        lines.extend(f"  {p}: {err}" for p, err in result.errors)
        lines.append("")

    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path


# ##########################################################################
# NAMING STANDARDIZER - core logic (from directory_standardizer.py)
# ##########################################################################


MAX_NAME_LENGTH = 50

# Every note written by the final truncation step starts with this, so other
# code (collision handling) can tell which folders were truncated.
TRUNCATION_NOTE_PREFIX = "Truncated at the last comma"

MINOR_WORDS = {
    "a", "an", "and", "as", "at", "but", "by", "for", "in",
    "nor", "of", "on", "or", "per", "the", "to", "vs", "via", "with",
}

# Name suffixes/titles that must never be expanded, even though some of
# them also appear (ambiguously) in the abbreviation table below.
PROTECTED_TOKENS = {"dr", "sr", "jr", "mr", "mrs"}

# term -> (abbreviation used when *shortening*, [all abbreviations that
# should be *expanded* back to the term])
ABBREVIATION_TABLE = {
    "Birthday": ("Bday", ["bday", "b-day", "bd"]),
    "Christmas": ("Xmas", ["xmas", "x-mas"]),
    "New Years Day": ("New Year's", ["new year's", "new years", "nyd"]),
    "Grandfather": ("Gfather", ["gfather", "gpa"]),
    "Grandmother": ("Gmother", ["gmother", "gma"]),
    "Anniversary": ("Anniv", ["anniv", "ann"]),
    "Graduation": ("Grad", ["grad"]),
    "Commencement": ("Comm", ["comm"]),
    "Grandson": ("Gson", ["gson"]),
    "Granddaughter": ("Gdaughther", ["gdaughther"]),
    "Grandniece": ("Gniece", ["gniece"]),
    "Grandnephew": ("Gnephew", ["gnephew"]),
    "Sister": ("Sr", ["sr", "sis"]),
    "Brother": ("Br", ["br", "bro"]),
    "Mother": ("Mth", ["mth", "mo"]),
    "Father": ("Fr", ["fr", "fth"]),
}

FILLER_WORDS = {
    "photo", "photos", "slide", "slides",
    "negative", "negatives", "album", "albums",
    "format", "formats", "the", "a",
}

CONNECTOR_WORDS = {"with", "in"}

# Phrases describing physical photo/album format rather than content - these
# never carry information worth keeping, so they're always stripped, not
# just as a last resort when the name is too long (unlike FILLER_WORDS).
NOISE_PHRASES = {
    "35mm Format", "120 Format", "110 Format", "127 Format", "126 Format",
    "Medium Format", "Adhesive", "Pocket", "Full Page",
}

MONTH_NAMES = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}

DASH_CHARS = r"\-–"  # hyphen and en dash

DATE_PREFIX_RE = re.compile(r"^(\d{4})-(\d{1,2})(?:-(\d{1,2}))?\b")
FULL_DATE_RE = r"\d{4}-\d{2}-\d{2}"
PARTIAL_DATE_RE = r"\d{4}-\d{2}(?:-\d{2})?"
# "Group <number>" wherever it appears in the name (not just as a leading
# prefix). Same (?!\d) reasoning as GROUP_PREFIX_RE below: it stops the
# number at 1-2 digits without needing a non-word character after it, so
# a number glued directly to a following letter (e.g. "Group 01Vera")
# still matches. Whatever separator (or lack of one) currently follows is
# swallowed here too, so the caller can replace it with a canonical " - ".
GROUP_ANYWHERE_RE = re.compile(
    rf"\bGroup\s*(\d{{1,2}})(?!\d)[\s{DASH_CHARS},:]*", re.IGNORECASE
)

# A "Group <number>" prefix at the very start of the name (e.g. "Group 3",
# "Group  12", or even "Group03Vacation" with no separator at all). The
# lookahead (?!\d) just stops the number at 1-2 digits without requiring a
# non-word character after it (a plain \b would fail to match when the
# number runs directly into a following letter, e.g. "Group 03Vacation" -
# a digit-to-letter transition isn't a word boundary). Anything after the
# number that is only whitespace, a dash/en-dash, a comma, or a colon is
# swallowed too, since it was just separating the group label from the
# rest of the title - the caller always adds its own " - " separator back
# in, so the result is never left without one.
GROUP_PREFIX_RE = re.compile(
    rf"^\s*Group\s*(\d{{1,2}})(?!\d)[\s{DASH_CHARS},:]*", re.IGNORECASE
)

_MONTH_ALT = "|".join(sorted(MONTH_NAMES, key=len, reverse=True))
WRITTEN_DATE_RE = re.compile(
    rf"(?P<month>{_MONTH_ALT})\.?\s+(?:(?P<day>\d{{1,2}})\s*(?:st|nd|rd|th)?\s*,?\s+)?(?P<year>\d{{4}})",
    re.IGNORECASE,
)
RANGE_CONNECTOR_RE = rf"\s*(?:up\s+to|to|until|[{DASH_CHARS}])\s*"

NUMERIC_DATE_ANYWHERE_RE = re.compile(r"\b(\d{4})-(\d{1,2})(?:-(\d{1,2}))?\b")
NUMERIC_RANGE_RE = re.compile(
    rf"(?P<d1>\d{{4}}-\d{{1,2}}(?:-\d{{1,2}})?)\s*(?:up\s+to|to|until|[{DASH_CHARS}])\s*"
    rf"(?P<d2>\d{{4}}-\d{{1,2}}(?:-\d{{1,2}})?)",
    re.IGNORECASE,
)

SEASON_CANON = {
    "spring": "Spring", "summer": "Summer", "fall": "Fall",
    "autumn": "Autumn", "winter": "Winter",
}
_SEASON_ALT = "|".join(SEASON_CANON)
SEASON_YEAR_RE = re.compile(
    rf"\b(?P<season>{_SEASON_ALT})\s+(?P<year>(?:19|20)\d{{2}})\b", re.IGNORECASE
)
YEAR_SEASON_RE = re.compile(
    rf"\b(?P<year>(?:19|20)\d{{2}})\s+(?P<season>{_SEASON_ALT})\b", re.IGNORECASE
)
BARE_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
DMY_RE = re.compile(r"\b(\d{1,2})-(\d{1,2})-(\d{4})\b")

# An apostrophe followed by exactly two digits, e.g. "'84" or "'05" - an
# abbreviated year. Not preceded by a digit (so it can't clip the tail of a
# longer number) and not followed by another digit (so "'840" is left
# alone). Matches both the straight apostrophe and the curly right-quote
# some editors substitute automatically.
APOSTROPHE_YEAR_RE = re.compile(r"(?<!\d)['’](\d{2})(?!\d)")


# ---------------------------------------------------------------------------
# Individual auto-fix rules. Each takes the current name plus a shared
# "notes" list and returns the (possibly) updated name, appending a short
# human-readable description of what it changed.
# ---------------------------------------------------------------------------

def _collapse_spaces(name, notes):
    new_name = re.sub(r" {2,}", " ", name).strip()
    if new_name != name:
        notes.append("Collapsed extra spaces / trimmed")
    return new_name


def _remove_etc_rule(name, notes):
    """Always remove ", Etc" (any capitalization) - see remove_etc."""
    new_name = remove_etc(name)
    if new_name != name and new_name:
        notes.append('Removed ", Etc"')
        return new_name
    return name


def _fix_ampersand_plus(name, notes):
    new_name = name
    if "&" in new_name:
        new_name = re.sub(r"\s*&\s*", " and ", new_name)
        notes.append("Replaced '&' with 'and'")
    if "+" in new_name:
        new_name = re.sub(r"\s*\+\s*", " Plus ", new_name).strip()
        notes.append("Replaced '+' with 'Plus'")
    return new_name


def _fix_and_to_comma(name, notes):
    new_name = re.sub(r"\s+and\s+", ", ", name, flags=re.IGNORECASE)
    if new_name != name:
        notes.append("Replaced 'and' with a comma between subjects")
    return new_name


def _expand_abbreviations(name, notes):
    expand_map = {}
    for term, (_, abbrevs) in ABBREVIATION_TABLE.items():
        for abbrev in abbrevs:
            if abbrev in PROTECTED_TOKENS:
                continue
            expand_map[abbrev] = term
    if not expand_map:
        return name

    pattern = r"\b(" + "|".join(
        re.escape(a) for a in sorted(expand_map, key=len, reverse=True)
    ) + r")\b"
    changed = False

    def repl(m):
        nonlocal changed
        key = m.group(0).lower()
        if key in PROTECTED_TOKENS:
            return m.group(0)
        changed = True
        return expand_map[key]

    new_name = re.sub(pattern, repl, name, flags=re.IGNORECASE)
    if changed:
        notes.append("Expanded known abbreviation to full term")
    return new_name


def _fix_decade_apostrophe(name, notes):
    def repl(m):
        return m.group(1) + "s"

    new_name = re.sub(r"\b(\d{2,4}0)'s\b", repl, name)
    if new_name != name:
        notes.append("Removed non-possessive apostrophe from decade")
    return new_name


def _fix_acronym_periods(name, notes):
    def repl(m):
        return m.group(0).replace(".", "")

    new_name = re.sub(r"\b(?:[A-Za-z]\.){2,}", repl, name)
    if new_name != name:
        notes.append("Removed periods from acronym")
    return new_name


def _expand_two_digit_year(digits):
    """Expand a 2-digit year to 4 digits using the standard pivot-year
    rule: 00-29 -> 20XX, 30-99 -> 19XX."""
    n = int(digits)
    century = 2000 if n <= 29 else 1900
    return str(century + n)


def _expand_apostrophe_year(name, notes):
    """Expand an abbreviated year - an apostrophe followed by exactly two
    digits (e.g. "'84") - to a full 4-digit year (e.g. "1984"), before any
    other date rule runs. This must run before _relocate_date so the
    expanded year is then found and formatted by whichever date rule
    applies, exactly as if it had been written in full."""
    changed = False

    def repl(m):
        nonlocal changed
        changed = True
        return _expand_two_digit_year(m.group(1))

    new_name = APOSTROPHE_YEAR_RE.sub(repl, name)
    if changed:
        notes.append("Expanded abbreviated year (e.g. '84) to full year")
    return new_name


def _format_written_date(month_str, day_str, year_str):
    month = MONTH_NAMES[month_str.lower()]
    if day_str:
        return f"{year_str}-{month:02d}-{int(day_str):02d}"
    return f"{year_str}-{month:02d}"


def _written_date_sort_key(month_str, day_str, year_str):
    month = MONTH_NAMES[month_str.lower()]
    day = int(day_str) if day_str else 1
    return (int(year_str), month, day)


def _search_written_range(name):
    """Find two written dates joined by a range connector (e.g. "January 1,
    1980 up to April 1981") anywhere in the name."""
    for first_m in WRITTEN_DATE_RE.finditer(name):
        rest = name[first_m.end():]
        connector_m = re.match(RANGE_CONNECTOR_RE, rest, re.IGNORECASE)
        if not connector_m:
            continue
        second_m = WRITTEN_DATE_RE.match(rest[connector_m.end():])
        if not second_m:
            continue

        d1 = (first_m.group("month"), first_m.group("day"), first_m.group("year"))
        d2 = (second_m.group("month"), second_m.group("day"), second_m.group("year"))
        s1, s2 = _format_written_date(*d1), _format_written_date(*d2)
        if _written_date_sort_key(*d1) > _written_date_sort_key(*d2):
            s1, s2 = s2, s1

        start = first_m.start()
        end = first_m.end() + connector_m.end() + second_m.end()
        return start, end, f"{s1} to {s2}", False
    return None


def _search_numeric_dmy(name):
    """Find a two-part-day/month plus year date, in either order -
    MM-DD-YYYY (the common US convention, e.g. "07-22-1994") or DD-MM-YYYY
    (e.g. "22-07-1994") - anywhere in the name, and reformat it to
    YYYY-MM-DD. This runs before the YYYY-first checks so a date like
    "07-22-1994" isn't mistaken for the bare year "1994" with "07-22-"
    left dangling.

    Whichever of the two leading numbers can't validly be a month (>12)
    tells us which order it is: if the second number is >12 it must be a
    day, so the first is the month (MM-DD-YYYY); if the first number is
    >12 it must be a day, so the second is the month (DD-MM-YYYY). If
    both numbers are <=12 the order is genuinely ambiguous (e.g.
    "07-08-1994"), so MM-DD-YYYY is assumed, since that's the convention
    most commonly seen here."""
    for m in DMY_RE.finditer(name):
        g1, g2, year = int(m.group(1)), int(m.group(2)), m.group(3)

        mdy_valid = 1 <= g1 <= 12 and 1 <= g2 <= 31  # g1=month, g2=day
        dmy_valid = 1 <= g1 <= 31 and 1 <= g2 <= 12  # g1=day, g2=month

        if mdy_valid:
            month, day = g1, g2
        elif dmy_valid:
            month, day = g2, g1
        else:
            continue  # not a valid date in either order

        return m.start(), m.end(), f"{year}-{month:02d}-{day:02d}", False
    return None


def _search_numeric_range(name):
    """Find two numeric YYYY-MM[-DD] dates joined by a range connector
    anywhere in the name."""
    m = NUMERIC_RANGE_RE.search(name)
    if not m:
        return None

    def parse(s):
        parts = s.split("-")
        return parts[0], parts[1], (parts[2] if len(parts) > 2 else None)

    def fmt(y, mo, d):
        return f"{y}-{int(mo):02d}-{int(d):02d}" if d else f"{y}-{int(mo):02d}"

    def key(y, mo, d):
        return (int(y), int(mo), int(d) if d else 1)

    y1, mo1, d1 = parse(m.group("d1"))
    y2, mo2, d2 = parse(m.group("d2"))
    s1, s2 = fmt(y1, mo1, d1), fmt(y2, mo2, d2)
    if key(y1, mo1, d1) > key(y2, mo2, d2):
        s1, s2 = s2, s1
    return m.start(), m.end(), f"{s1} to {s2}", False


def _search_written_single(name):
    """Find a single written date ("June 1957", "January 1, 1980")
    anywhere in the name."""
    m = WRITTEN_DATE_RE.search(name)
    if not m:
        return None
    formatted = _format_written_date(m.group("month"), m.group("day"), m.group("year"))
    return m.start(), m.end(), formatted, False


def _search_numeric_single(name):
    """Find a single numeric YYYY-MM[-DD] date anywhere in the name."""
    m = NUMERIC_DATE_ANYWHERE_RE.search(name)
    if not m:
        return None
    year, month, day = m.groups()
    formatted = f"{year}-{int(month):02d}-{int(day):02d}" if day else f"{year}-{int(month):02d}"
    return m.start(), m.end(), formatted, False


def _search_season_year(name):
    """Find a season + year combo ("Summer 1977" or "1977 Summer")
    anywhere in the name."""
    m = SEASON_YEAR_RE.search(name)
    if not m:
        m = YEAR_SEASON_RE.search(name)
    if not m:
        return None
    season = SEASON_CANON[m.group("season").lower()]
    year = m.group("year")
    return m.start(), m.end(), f"{year} {season}", True


def _search_bare_year(name):
    """Last-resort: a plausible bare 4-digit year (1900-2099) anywhere in
    the name, with no month/season attached."""
    m = BARE_YEAR_RE.search(name)
    if not m:
        return None
    return m.start(), m.end(), m.group(1), False


def _find_date_span(name):
    """Search the name for the best (highest-priority) date-like span,
    trying the most specific patterns first."""
    for finder in (
        _search_written_range,
        _search_numeric_dmy,
        _search_numeric_range,
        _search_written_single,
        _search_numeric_single,
        _search_season_year,
        _search_bare_year,
    ):
        result = finder(name)
        if result:
            return result
    return None


def _relocate_date(name, notes):
    """Find a date (or date range, optionally with a season) anywhere in
    the name, move it to the front, and format it per the standard. Any
    dash/comma/semicolon immediately touching the date is dropped rather
    than turned into a separator, since it only existed to set the date
    off from the rest of the title."""
    found = _find_date_span(name)
    if not found:
        return name
    start, end, formatted, has_season = found

    before = re.sub(rf"[\s{DASH_CHARS},;]+$", "", name[:start]).strip()
    after = re.sub(rf"^[\s{DASH_CHARS},;]+", "", name[end:]).strip()
    remaining = " ".join(part for part in (before, after) if part)

    if has_season:
        new_name = f"{formatted}, {remaining}" if remaining else formatted
    else:
        new_name = f"{formatted} {remaining}" if remaining else formatted

    if new_name != name:
        if start == 0 and not before:
            notes.append("Reformatted date at the start of the name")
        else:
            notes.append("Moved date to the front of the name and reformatted")
    return new_name


def _fix_date_prefix(name, notes):
    m = DATE_PREFIX_RE.match(name)
    if not m:
        return name
    year, month, day = m.groups()
    month_p = month.zfill(2)
    new_date = f"{year}-{month_p}-{day.zfill(2)}" if day else f"{year}-{month_p}"
    if new_date != m.group(0):
        name = name[: m.start()] + new_date + name[m.end():]
        notes.append("Zero-padded date")
    return name


def _fix_dash_usage(name, notes):
    """Any dash used as a plain title separator becomes a comma. (Dashes
    that were touching a date are already handled by _relocate_date, which
    runs earlier in the pipeline and drops them entirely rather than
    converting them to a comma.)"""
    new_name = re.sub(rf"\s+[{DASH_CHARS}]\s+", ", ", name)
    if new_name != name:
        notes.append("Replaced dash separator with comma")
    return new_name


def _fix_group_number_and_separator(name, notes):
    """Wherever "Group <number>" appears in the name - not just as a
    leading prefix, see _extract_group_prefix for that case, which is
    handled separately and runs before this - zero-pad the number and
    make sure it's followed by exactly " - ". Whatever separator (or lack
    of one) currently follows the number is replaced, including a comma
    that an earlier rule (like _fix_dash_usage) may have turned a dash
    into. If nothing meaningful remains after the number, no trailing
    separator is added, so the name isn't left with a dangling " - "."""
    changed = [False]

    def repl(m):
        num = m.group(1).zfill(2)
        after = name[m.end():]
        if after.strip(" -–,:") == "":
            replacement = f"Group {num}"
        else:
            replacement = f"Group {num} - "
        if replacement != m.group(0):
            changed[0] = True
        return replacement

    new_name = GROUP_ANYWHERE_RE.sub(repl, name)
    if changed[0]:
        notes.append("Standardized \"Group NN\" separator")
    return new_name


def _smart_title_case(name, notes):
    tokens = re.split(r"(\s+|,|;)", name)
    word_positions = [
        i for i, t in enumerate(tokens)
        if t not in ("", ",", ";") and not t.isspace()
    ]
    if not word_positions:
        return name
    first_pos, last_pos = word_positions[0], word_positions[-1]

    result = list(tokens)
    for i in word_positions:
        tok = tokens[i]

        prev_token = None
        for j in range(i - 1, -1, -1):
            if tokens[j].strip() != "":
                prev_token = tokens[j]
                break
        starts_clause = (i == first_pos) or (prev_token in (",", ";"))
        is_last = i == last_pos

        if tok.isupper() and len(tok) > 1:
            new_tok = tok  # acronym - leave alone
        elif any(c.isupper() for c in tok[1:]):
            new_tok = tok  # internal caps (e.g. McDonald) - leave alone
        elif re.match(r"^\d", tok):
            new_tok = tok  # starts with a digit - leave alone
        elif tok.lower() in MINOR_WORDS and not starts_clause and not is_last:
            new_tok = tok.lower()
        else:
            new_tok = tok[:1].upper() + tok[1:]
        result[i] = new_tok

    new_name = "".join(result)
    if new_name != name:
        notes.append("Adjusted capitalization")
    return new_name


def _build_removal_pattern(items):
    """Build a regex that matches any of the given whole words/phrases
    (case-insensitively), swallowing an adjacent comma on either side so
    removing the match doesn't leave orphaned punctuation. Internal spaces
    in multi-word phrases match any run of whitespace."""
    escaped = [
        re.escape(item).replace(r"\ ", r"\s+")
        for item in sorted(items, key=len, reverse=True)
    ]
    return r"\b(?:,\s*)?(" + "|".join(escaped) + r")\b(?:\s*,)?"


def _remove_items(name, items):
    """Remove every whole-word/phrase match of `items` from name and clean
    up the whitespace/punctuation left behind."""
    pattern = _build_removal_pattern(items)
    new_name = re.sub(pattern, " ", name, flags=re.IGNORECASE)
    new_name = re.sub(r" {2,}", " ", new_name)
    new_name = re.sub(r"\s*,\s*,", ",", new_name)
    new_name = re.sub(r"^[,;\s]+", "", new_name)
    new_name = re.sub(r"[,;\s]+$", "", new_name)
    new_name = re.sub(r"\s+,", ",", new_name)
    return new_name.strip()


def _remove_noise_phrases(name, notes):
    """Always strips known noise phrases that describe physical photo/album
    format rather than content (e.g. "35mm Format", "Adhesive", "Pocket")
    - unlike FILLER_WORDS, these are removed unconditionally, not just as a
    last resort when the name is too long."""
    new_name = _remove_items(name, NOISE_PHRASES)
    if new_name != name:
        notes.append("Removed common non-content phrase (photo/album format descriptor)")
    return new_name


# ---------------------------------------------------------------------------
# 50-character directory name limit + remediation
# ---------------------------------------------------------------------------

def _remove_word_set(name, words):
    # Exact whole-word matches only (no automatic "s" pluralization) - the
    # FILLER_WORDS set lists plural forms explicitly where needed, so a
    # short word like "a" can't accidentally also match "as".
    return _remove_items(name, words)


def _remove_duplicate_words(name):
    """Drop repeat occurrences of the same word (case-insensitive), e.g.
    "Bobby's Birthday, Bobby's Confirmation" -> "Bobby's Birthday,
    Confirmation". The first occurrence of each word is kept."""
    tokens = re.split(r"(\s+|,|;)", name)
    seen = set()
    result = []
    for tok in tokens:
        if tok == "" or tok in (",", ";") or tok.isspace():
            result.append(tok)
            continue
        key = tok.lower().strip("'\"")
        if key in seen:
            continue  # drop this duplicate word entirely
        seen.add(key)
        result.append(tok)

    new_name = "".join(result)
    new_name = re.sub(r" {2,}", " ", new_name)
    new_name = re.sub(r"\s*,\s*,", ",", new_name)
    new_name = re.sub(r"^[,;\s]+", "", new_name)
    new_name = re.sub(r"[,;\s]+$", "", new_name)
    new_name = re.sub(r"\s+,", ",", new_name)
    return new_name.strip()


def _drop_date_day(name):
    """Drop the day from any full YYYY-MM-DD date in the name, e.g.
    "1994-07-22" -> "1994-07"."""
    return re.sub(FULL_DATE_RE, lambda m: m.group(0)[:7], name)


def _shorten_terms(name):
    shorten_map = {term: abbrev for term, (abbrev, _) in ABBREVIATION_TABLE.items()}
    pattern = r"\b(" + "|".join(
        re.escape(t) for t in sorted(shorten_map, key=len, reverse=True)
    ) + r")\b"

    def repl(m):
        return shorten_map.get(m.group(0), m.group(0))

    # Match case-insensitively but only replace exact-term hits so we don't
    # clobber unrelated capitalization.
    return re.sub(pattern, repl, name, flags=re.IGNORECASE)


def strip_trailing_punctuation(name):
    """Remove punctuation, dashes, apostrophes, symbols and spaces from the
    END of a name, so it finishes on a letter or digit. The one exception is
    a closing parenthesis that matches an opening one earlier in the name
    (e.g. "Trip (Part 2)", or a " (1)" duplicate suffix). If nothing but
    such characters would be left, the name is returned unchanged."""
    result = name
    while result and not result[-1].isalnum():
        if result[-1] == ")" and result.count("(") >= result.count(")") \
                and "(" in result[:-1]:
            break
        result = result[:-1]
    return result if result else name


def _truncate_to_limit(name, max_length):
    """The Directory Truncater's rule (see truncate_name), plus tidying of
    any separator left dangling at the cut: cut from the right back to the
    last comma within `max_length`; with no comma, hard-cut at the limit."""
    dangling = rf"[\s{DASH_CHARS},;:.]+$"
    candidate = re.sub(dangling, "", truncate_name(name, max_length))
    if not candidate:  # e.g. the only comma was the very first character
        candidate = re.sub(dangling, "", name[:max_length]) or name[:max_length]
    return strip_trailing_punctuation(candidate)


def _enforce_length_limit(name, notes, flags, max_length=MAX_NAME_LENGTH):
    """If name is over max_length, try to shorten it, in order: drop
    the day from any date, remove filler words, remove common connector
    words, remove duplicated words, then abbreviate known terms. If it is
    STILL too long, the final step truncates it with the Directory
    Truncater's rule (cut back to the last comma within the limit), so the
    result always fits. Returns (final_name, exceeds_limit) - exceeds_limit
    is kept for compatibility and is now always False."""
    if len(name) <= max_length:
        return name, False

    candidate = _drop_date_day(name)
    if candidate != name:
        notes.append(f"Dropped day from date to shorten name ({len(name)} -> {len(candidate)} chars)")
    name = candidate

    if len(name) > max_length:
        candidate = _remove_word_set(name, FILLER_WORDS)
        if candidate != name:
            notes.append(f"Removed common filler words to shorten name ({len(name)} -> {len(candidate)} chars)")
        name = candidate

    if len(name) > max_length:
        candidate = _remove_word_set(name, CONNECTOR_WORDS)
        if candidate != name:
            notes.append(f"Removed common connector words to shorten name ({len(name)} -> {len(candidate)} chars)")
        name = candidate

    if len(name) > max_length:
        candidate = _remove_duplicate_words(name)
        if candidate != name:
            notes.append(f"Removed duplicated words to shorten name ({len(name)} -> {len(candidate)} chars)")
        name = candidate

    if len(name) > max_length:
        candidate = _shorten_terms(name)
        if candidate != name:
            notes.append(f"Abbreviated known terms to shorten name ({len(name)} -> {len(candidate)} chars)")
        name = candidate

    # Last resort, applied only after every other rule above has had its
    # turn: the Directory Truncater's rule - cut from the right, back to the
    # last comma that falls within the limit.
    if len(name) > max_length:
        candidate = _truncate_to_limit(name, max_length)
        notes.append(
            f"{TRUNCATION_NOTE_PREFIX} to fit the {max_length}-character "
            f"limit ({len(name)} -> {len(candidate)} chars)"
        )
        name = candidate

    return name, False


def _flag_missing_date(name, flags):
    if not re.search(r"\d{4}", name):
        flags.append("No year/date found - consider adding a YYYY-MM-DD prefix if known")


def _flag_repetitive_possessive(name, flags):
    segments = [s.strip() for s in re.split(r",|;", name) if s.strip()]
    possessive_names = []
    for seg in segments:
        m = re.match(r"^([A-Z][a-zA-Z]*)'s\b", seg)
        if m:
            possessive_names.append(m.group(1))
    if len(possessive_names) >= 2 and len(set(possessive_names)) == 1:
        who = possessive_names[0]
        flags.append(
            f"Repeated \"{who}'s\" across segments - consider e.g. \"{who}, ...\" instead"
        )


def _flag_multi_group_semicolon(name, flags):
    segments = [s.strip() for s in name.split(",") if s.strip()]
    groups_with_at = sum(1 for s in segments if re.search(r"\bat\b", s, re.IGNORECASE))
    if groups_with_at >= 2 and len(segments) >= 3:
        flags.append(
            "Multiple 'people at event' groups separated by commas - consider "
            "using semicolons between groups"
        )


def _extract_group_prefix(name):
    """If name starts with "Group" followed by a number (e.g. "Group 3",
    "Group  12 ..."), pull that off as a fixed, zero-padded prefix that
    stays at the very front of the final name (with " - " after it), while
    every other rule - including moving a date to the front - runs on
    whatever's left.

    Returns (prefix_or_None, remainder, note_or_None).
    """
    m = GROUP_PREFIX_RE.match(name)
    if not m:
        return None, name, None
    prefix = f"Group {m.group(1).zfill(2)}"
    remainder = name[m.end():]
    note = f"Kept \"{prefix}\" at the start of the name, followed by \" - \""
    return prefix, remainder, note


def evaluate_name(original_name, max_length=MAX_NAME_LENGTH):
    """Apply every auto-fix rule to a single folder name.

    Returns (new_name, applied_fixes, advisory_flags, exceeds_limit).
    """
    notes = []
    name = original_name

    group_prefix, name, group_note = _extract_group_prefix(name)

    name = _collapse_spaces(name, notes)
    name = _remove_etc_rule(name, notes)
    name = _remove_noise_phrases(name, notes)
    name = _collapse_spaces(name, notes)
    name = _fix_ampersand_plus(name, notes)
    name = _expand_abbreviations(name, notes)
    name = _fix_and_to_comma(name, notes)
    name = _fix_decade_apostrophe(name, notes)
    name = _fix_acronym_periods(name, notes)
    name = _expand_apostrophe_year(name, notes)
    name = _relocate_date(name, notes)
    name = _fix_date_prefix(name, notes)
    name = _fix_dash_usage(name, notes)
    name = _fix_group_number_and_separator(name, notes)
    name = _collapse_spaces(name, notes)
    name = _smart_title_case(name, notes)
    name = _collapse_spaces(name, notes)
    # Again: "and Etc" and "- Etc" only became ", Etc" in the steps above.
    name = _remove_etc_rule(name, notes)

    if group_prefix:
        notes.insert(0, group_note)
        name = f"{group_prefix} - {name}" if name else group_prefix

    # De-duplicate notes while preserving order.
    notes = list(dict.fromkeys(notes))

    flags = []
    name, exceeds_limit = _enforce_length_limit(name, notes, flags, max_length)

    # Last of all: a name never ends with punctuation or a symbol (a stray
    # " -", a trailing comma, apostrophe, period ...).
    cleaned = strip_trailing_punctuation(name)
    if cleaned != name:
        notes.append(f"Removed trailing punctuation ('{name[len(cleaned):]}')")
        name = cleaned

    _flag_missing_date(name, flags)
    _flag_repetitive_possessive(name, flags)
    _flag_multi_group_semicolon(name, flags)

    return name, notes, flags, exceeds_limit


# ---------------------------------------------------------------------------
# Directory walking / renaming
# ---------------------------------------------------------------------------

def collect_directories(root_dir):
    """All subdirectories under root_dir (excluding root itself), sorted
    deepest-first so renames can be applied bottom-up safely."""
    all_dirs = []
    for dirpath, dirnames, _ in os.walk(root_dir):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        if os.path.abspath(dirpath) == os.path.abspath(root_dir):
            continue
        all_dirs.append(dirpath)
    all_dirs.sort(key=lambda p: p.count(os.sep), reverse=True)
    return all_dirs


def build_plan(root_dir, max_length=MAX_NAME_LENGTH):
    """Evaluate every folder name under root_dir without changing anything.

    Returns a list of dicts describing the proposed change for each folder.
    """
    plan = []
    for dirpath in collect_directories(root_dir):
        old_name = os.path.basename(dirpath)
        new_name, notes, flags, exceeds_limit = evaluate_name(old_name, max_length)

        plan.append({
            "old_path": dirpath,
            "old_name": old_name,
            "new_name": new_name,
            "rel_path": os.path.relpath(dirpath, root_dir),
            "notes": notes,
            "flags": flags,
            "exceeds_limit": exceeds_limit,
        })

    _resolve_truncation_collisions(plan, max_length)
    return plan


def _resolve_truncation_collisions(plan, max_length):
    """Where truncating long names makes folders in the same directory end up
    with identical names (or collide with something already there), keep the
    first as-is and give the others a sequential " (1)", " (2)", ... suffix.
    The base name is shortened with the same cut-back-to-the-last-comma rule
    when needed, so base + suffix never exceeds `max_length`. Only folders
    whose names were truncated are renamed here; other collisions are left
    for the apply step to skip, as before. Modifies `plan` in place."""
    by_parent = defaultdict(list)
    for entry in plan:
        by_parent[os.path.dirname(entry["old_path"])].append(entry)

    for parent, entries in by_parent.items():
        # Names that will still be taken after the renames: anything on disk
        # that isn't one of the folders being processed (files, hidden
        # folders), plus the final name of every non-truncated folder.
        in_plan = {e["old_name"].casefold() for e in entries}
        try:
            on_disk = os.listdir(parent)
        except OSError:
            on_disk = []
        claimed = {n.casefold() for n in on_disk if n.casefold() not in in_plan}

        truncated = []
        for entry in entries:
            if any(n.startswith(TRUNCATION_NOTE_PREFIX) for n in entry["notes"]):
                truncated.append(entry)
            else:
                claimed.add(entry["new_name"].casefold())

        for entry in sorted(truncated, key=lambda e: e["old_name"].casefold()):
            name = entry["new_name"]
            if name.casefold() in claimed:
                n = 1
                while True:
                    suffix = f" ({n})"
                    base = _truncate_to_limit(name, max(1, max_length - len(suffix)))
                    candidate = f"{base}{suffix}"
                    if candidate.casefold() not in claimed:
                        break
                    n += 1
                entry["new_name"] = candidate
                entry["notes"].append(
                    f'Added "{suffix.strip()}" - another folder in this directory '
                    "has the same shortened name"
                )
            claimed.add(entry["new_name"].casefold())


_INVALID_NAME_CHARS = set('<>:"/\\|?*')
_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} \
    | {f"LPT{i}" for i in range(1, 10)}


def validate_folder_name(name):
    """Return a short description of what's wrong with `name` as a folder
    name (using Windows' rules, which are the strictest), or None if it's
    fine. A name longer than the length limit is NOT an error here - a
    person may deliberately choose one."""
    if not name.strip():
        return "the name is empty"
    bad = sorted({c for c in name if c in _INVALID_NAME_CHARS or ord(c) < 32})
    if bad:
        shown = " ".join(c if ord(c) >= 32 else "?" for c in bad)
        return f"contains characters that aren't allowed in folder names ({shown})"
    if name.endswith((" ", ".")):
        return "can't end with a space or a period"
    if name.split(".")[0].strip().upper() in _RESERVED_NAMES:
        return "is a reserved Windows name"
    return None


def _target_taken(old_path, new_path):
    """True if `new_path` is occupied by something other than `old_path`
    itself. (On a case-insensitive filesystem a case-only rename such as
    "birthday party" -> "Birthday Party" points back at the same folder, which
    is fine and must not count as a clash.)"""
    if not os.path.exists(new_path):
        return False
    try:
        return not os.path.samefile(old_path, new_path)
    except OSError:
        return True


def apply_plan(root_dir, max_length=MAX_NAME_LENGTH):
    """Recompute a fresh plan and perform the renames on disk.

    Returns the executed plan with a 'status' field added per entry.
    """
    plan = build_plan(root_dir, max_length)
    for entry in plan:
        old_path = entry["old_path"]
        parent = os.path.dirname(old_path)
        new_path = os.path.join(parent, entry["new_name"])

        if entry["new_name"] == entry["old_name"]:
            entry["status"] = "No change needed"
            continue

        if entry["exceeds_limit"]:
            entry["status"] = f"Not renamed (exceeds {max_length}-character limit)"
            continue

        if _target_taken(old_path, new_path):
            entry["status"] = "Skipped (target name already exists)"
            continue

        try:
            os.rename(old_path, new_path)
            entry["status"] = "Renamed"
        except OSError as exc:
            entry["status"] = f"Skipped (error: {exc})"
    return plan


# ##########################################################################
# FILE COUNTER - core logic (from file_counter_v2.py)
# ##########################################################################


# Search terms per format (from the original three scripts)
FORMAT_SEARCH_TERMS = {
    "Negatives": [
        "120 Format", "35mm", "110 Format", "126 Format",
        "127 Format", "4x5", "APS", "medium", "stereo", "large",
    ],
    "Photos": [
        "memo", "pocket", "adhe", "large", "merge", "full", "back", "frame",
    ],
    "Slides": [
        "120 Format", "35mm", "110 Format", "126 Format",
        "127 Format", "4x5", "stereo", "large", "AireQ",
    ],
}


def group_dirs_and_count_files(root_dir, search_terms, extra_terms=()):
    """extra_terms are tallied in their own columns (key ("extra", term))
    without affecting folder grouping, "other" or the row totals."""
    if not os.path.exists(root_dir):
        raise FileNotFoundError(f"Directory '{root_dir}' does not exist.")
    if not os.path.isdir(root_dir):
        raise NotADirectoryError(f"'{root_dir}' is not a directory.")

    search_terms_lower = [term.lower() for term in search_terms]
    assigned_dirs = set()
    dir_groups = defaultdict(list)

    # Group directories
    for dirpath, dirnames, _ in os.walk(root_dir):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]

        if os.path.abspath(dirpath) == os.path.abspath(root_dir):
            continue

        dir_lower = os.path.basename(dirpath).lower()
        matched_term = None

        for term_lower, term_original in zip(search_terms_lower, search_terms):
            if term_lower in dir_lower:
                matched_term = term_original
                break

        group_name = matched_term if matched_term else "other"
        dir_groups[group_name].append(dirpath)
        assigned_dirs.add(dirpath)

    # Count files
    results = {}
    grand_totals = defaultdict(int)
    total_files = 0
    dir_counts = {}
    total_dirs = 0
    dir_file_totals = {}  # per-directory file totals

    for group_term, dirs in dir_groups.items():
        file_counts = defaultdict(int)
        dir_count = 0

        for d in dirs:
            try:
                dir_total_files = 0

                for _, subdirs, filenames in os.walk(d):
                    subdirs[:] = [sd for sd in subdirs if not sd.startswith(".")]
                    filenames = [f for f in filenames if not f.startswith(".")]

                    dir_count += 1
                    total_dirs += 1

                    for filename in filenames:
                        dir_total_files += 1
                        fname_lower = filename.lower()
                        matched_any = False

                        for term_lower, term_original in zip(search_terms_lower, search_terms):
                            if term_lower in fname_lower:
                                file_counts[term_original] += 1
                                grand_totals[term_original] += 1
                                matched_any = True

                        if not matched_any:
                            file_counts["other"] += 1
                            grand_totals["other"] += 1

                        for extra in extra_terms:
                            if extra.lower() in fname_lower:
                                file_counts[("extra", extra)] += 1
                                grand_totals[("extra", extra)] += 1

                        total_files += 1

                dir_file_totals[d] = dir_total_files

            except PermissionError:
                continue

        results[group_term] = dict(file_counts)
        dir_counts[group_term] = dir_count

    return (
        results,
        dict(grand_totals),
        total_files,
        dir_counts,
        total_dirs,
        dir_groups,
        dir_file_totals,
    )


def format_table(results, grand_totals, total_files, dir_counts, total_dirs, search_terms,
                 extra_terms=()):
    headers = ["Directory Group", "Dir Count"] + \
              [f"f-{term}" for term in search_terms] + \
              ["f-other", "Row Total"] + \
              [f"f-{term}" for term in extra_terms]
    all_widths = [max(len(h), 8) for h in headers]
    split = len(all_widths) - len(extra_terms)
    col_widths, extra_widths = all_widths[:split], all_widths[split:]
    lines = []

    def extra_cells(counts):
        return [str(counts.get(("extra", t), 0)).ljust(w)
                for t, w in zip(extra_terms, extra_widths)]

    header_row = " | ".join(h.ljust(w) for h, w in zip(headers, all_widths))
    lines.append(header_row)
    lines.append("-" * len(header_row))

    for group_term, counts in results.items():
        row_total = sum(counts.get(term, 0) for term in search_terms + ["other"])

        row = [f"d-{group_term}".ljust(col_widths[0])]
        row.append(str(dir_counts.get(group_term, 0)).ljust(col_widths[1]))

        for term, width in zip(search_terms + ["other"], col_widths[2:-1]):
            row.append(str(counts.get(term, 0)).ljust(width))

        row.append(str(row_total).ljust(col_widths[-1]))
        row.extend(extra_cells(counts))
        lines.append(" | ".join(row))

    lines.append("-" * len(header_row))

    total_row = ["TOTAL".ljust(col_widths[0])]
    total_row.append(str(total_dirs).ljust(col_widths[1]))

    for term, width in zip(search_terms + ["other"], col_widths[2:-1]):
        total_row.append(str(grand_totals.get(term, 0)).ljust(width))

    total_row.append(str(total_files).ljust(col_widths[-1]))
    total_row.extend(extra_cells(grand_totals))
    lines.append(" | ".join(total_row))

    return "\n".join(lines)


def format_group_listings(dir_groups, dir_file_totals):
    lines = ["\nDirectory Groups Listing:"]

    for group_name, dirs in dir_groups.items():
        lines.append(f"\nGroup: d-{group_name} ({len(dirs)} top-level dirs)")

        for d in sorted(dirs):
            count = dir_file_totals.get(d, 0)
            dir_name = os.path.basename(d)  # Only directory name
            name_len = len(dir_name)
            lines.append(f" {count}\t|  {dir_name} ({name_len})")

    return "\n".join(lines)


# --- Pre-tally cleanup: duplicate "(1)" files and "title" files -----------

def _walk_visible_files(root_dir):
    """Yield the full path of every non-hidden file under root_dir (same
    hidden-file rules as the counter)."""
    for dirpath, dirnames, filenames in os.walk(root_dir):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for filename in filenames:
            if not filename.startswith("."):
                yield os.path.join(dirpath, filename)


def is_dupe_one_file(filename):
    """True when the name ends with '(1)', ignoring the extension -
    e.g. 'Beach 1977 (1).jpg' or 'scan(1)'."""
    stem = os.path.splitext(filename)[0].rstrip()
    return stem.endswith("(1)") or filename.rstrip().endswith("(1)")


def is_title_file(filename):
    """True when the file name contains 'title' (any upper/lower case)."""
    return "title" in filename.lower()


def find_files(root_dir, predicate):
    return sorted(p for p in _walk_visible_files(root_dir)
                  if predicate(os.path.basename(p)))


if sys.platform == "win32":
    class _SHFILEOPSTRUCTW(ctypes.Structure):
        # shellapi.h packs this struct to 1 byte on 32-bit Windows only.
        if ctypes.sizeof(ctypes.c_void_p) == 4:
            _pack_ = 1
        _fields_ = [
            ("hwnd", ctypes.c_void_p),
            ("wFunc", ctypes.c_uint),
            ("pFrom", ctypes.c_wchar_p),
            ("pTo", ctypes.c_wchar_p),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", ctypes.c_int),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", ctypes.c_wchar_p),
        ]

    _FO_DELETE = 0x0003
    _FOF_SILENT = 0x0004
    _FOF_NOCONFIRMATION = 0x0010
    _FOF_ALLOWUNDO = 0x0040
    _FOF_NOERRORUI = 0x0400


def delete_files(paths, batch_size=500):
    """Delete the given files. On Windows they go to the Recycle Bin (on a
    network drive Windows deletes them outright). Returns (deleted, failed)
    where failed is a list of (path, reason)."""
    deleted, failed = 0, []
    paths = list(paths)

    if sys.platform == "win32":
        flags = _FOF_ALLOWUNDO | _FOF_NOCONFIRMATION | _FOF_SILENT | _FOF_NOERRORUI
        for i in range(0, len(paths), batch_size):
            batch = paths[i:i + batch_size]
            op = _SHFILEOPSTRUCTW()
            op.wFunc = _FO_DELETE
            # Double-null-terminated list of full paths.
            op.pFrom = "\0".join(os.path.abspath(p) for p in batch) + "\0\0"
            op.fFlags = flags
            code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
            for p in batch:
                if os.path.exists(p):
                    failed.append((p, f"could not delete (code {code})"))
                else:
                    deleted += 1
        return deleted, failed

    for p in paths:
        try:
            os.remove(p)
            deleted += 1
        except OSError as e:
            failed.append((p, str(e)))
    return deleted, failed

# ==========================================================================
# GUI - one application window, one tab per utility
# ==========================================================================

# Updated by build_exe.py: a fix adds 1 to the second number (2.9 -> 2.10),
# a release adds 1 to the first and resets the second (2.4 -> 3.0).
APP_VERSION = "2.1"
APP_TITLE = f"Memories Renewed - Directory Tools - Version {APP_VERSION}"

# Relative paths (no drive letters or fixed folders). Each one is looked up
# from the current working folder first, then from the folder this program
# lives in - so the app works however it's launched, as long as the "about"
# folder travels with it.
APP_ICON = "directory_tools.ico"
ABOUT_FILES = {
    "File Counter": "about/file_counter.txt",
    "Directory Truncater": "about/directory_truncater.txt",
    "Directory Compare": "about/directory_compare.txt",
    "Naming Standardizer": "about/naming_standardizer.txt",
    "Metadata-er": "about/metadata_er.txt",
    "Master Fixer": "about/master_fixer.txt",
    "Useful Strings": "about/useful_strings.txt",
}


def app_dir():
    """Folder this program lives in (or the PyInstaller bundle folder if
    the app has been frozen into an .exe)."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent


def find_relative(rel_path):
    """Resolve a relative path: current working folder first, then the
    program's folder. Returns the first match, or None if not found."""
    for base in (Path.cwd(), app_dir()):
        candidate = base / rel_path
        if candidate.is_file():
            return candidate
    return None


def _show_text_window(parent, title, text):
    """Fallback viewer used if the OS can't open the text file itself."""
    win = tk.Toplevel(parent)
    win.title(title)
    win.geometry("720x560")
    box = scrolledtext.ScrolledText(win, wrap=tk.WORD, font=("Consolas", 10))
    box.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
    box.insert("1.0", text)
    box.configure(state="disabled")
    ttk.Button(win, text="Close", command=win.destroy).pack(pady=(0, 8))


def open_about(parent, rel_path, title):
    """Open the About text file at `rel_path` (relative - see find_relative)
    in the computer's default text viewer (Notepad on Windows). Falls back
    to an in-app window if that fails."""
    path = find_relative(rel_path)
    if path is None:
        messagebox.showerror(
            "About file not found",
            f"Couldn't find the About file:\n{rel_path}\n\n"
            "Keep the 'about' folder next to this program.",
            parent=parent,
        )
        return
    try:
        system = platform.system()
        if system == "Windows":
            os.startfile(str(path))  # noqa: S606 - opens in default editor
        elif system == "Darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception:  # noqa: BLE001
        _show_text_window(parent, title, path.read_text(encoding="utf-8"))


# Folder pickers all open in the same place: the folder most recently chosen
# in ANY utility, or - until one has been chosen since the app started -
# this default. (Not saved between runs: each launch starts at the default.)
DEFAULT_START_DIR = r"Z:\_Stage 04 - To Be Reviewed"
_last_directory = None


def choose_directory(parent, title):
    """Show the folder picker, starting in the folder last chosen in any
    utility (or DEFAULT_START_DIR if none yet), remember the new choice, and
    return it - or "" if the dialog was cancelled."""
    global _last_directory
    start = _last_directory or DEFAULT_START_DIR
    options = {"title": title, "parent": parent}
    # On Windows always offer the start folder (checking a network drive that
    # is offline can stall; the dialog just ignores a folder that isn't there).
    if sys.platform == "win32" or os.path.isdir(start):
        options["initialdir"] = start
    path = filedialog.askdirectory(**options)
    if path:
        _last_directory = os.path.normpath(path)
    return path


def add_tab_header(tab, heading):
    """Heading on the left, 'About' button on the right, rule underneath."""
    bar = ttk.Frame(tab)
    bar.pack(fill="x", padx=10, pady=(10, 4))
    ttk.Label(bar, text=heading, font=("Segoe UI", 13, "bold")).pack(side="left")
    ttk.Button(
        bar, text="About",
        command=lambda: open_about(tab, ABOUT_FILES[heading], f"About - {heading}"),
    ).pack(side="right")
    ttk.Separator(tab).pack(fill="x", padx=10, pady=(0, 6))


# --------------------------------------------------------------------------
# Tab 1: Directory Truncater
# --------------------------------------------------------------------------

def truncate_subdirs(root, limit, dry_run, recursive, log):
    """GUI-friendly version of the original rename_subdirs(): same logic,
    but writes to `log` instead of printing, and a failed rename is logged
    and skipped instead of stopping the whole run.
    Returns (renamed_count, skipped_count)."""
    if recursive:
        # Walk bottom-up so renaming a parent doesn't invalidate paths
        # to its not-yet-processed children.
        subdirs = [p for p in root.rglob("*") if p.is_dir()]
        subdirs.sort(key=lambda p: len(p.parts), reverse=True)
    else:
        subdirs = [p for p in root.iterdir() if p.is_dir()]

    renamed_count = 0
    skipped_count = 0
    taken = set()  # target paths already claimed earlier in this run

    for old_path in subdirs:
        old_name = old_path.name
        new_name = truncate_name(old_name, limit)

        if new_name == old_name:
            continue

        if not new_name:
            log(f"Skipping '{old_name}': truncation produced an empty name.")
            skipped_count += 1
            continue

        wanted = old_path.with_name(new_name)
        new_path = unique_path(wanted, limit=limit, taken=taken)
        taken.add(new_path)

        note = "   (name already in use - suffix added)" if new_path != wanted else ""
        first, second = ("Current: ", "Proposed:") if dry_run else ("Was:     ", "Now:     ")
        log(f"{first} {old_name}")
        log(f"{second} {new_path.name}{note}\n")

        if not dry_run:
            try:
                old_path.rename(new_path)
            except OSError as exc:
                log(f"    Failed: {exc}")
                skipped_count += 1
                continue

        renamed_count += 1

    verb = "would be renamed" if dry_run else "renamed"
    log(f"\nDone. {renamed_count} folder(s) {verb}, {skipped_count} skipped.")
    return renamed_count, skipped_count


class TruncaterTab(ttk.Frame):
    def __init__(self, master):
        super().__init__(master)
        add_tab_header(self, "Directory Truncater")

        self.dir_var = tk.StringVar()
        self.limit_var = tk.StringVar(value=str(DEFAULT_LIMIT))
        self.recursive_var = tk.BooleanVar(value=False)

        form = ttk.Frame(self)
        form.pack(fill="x", padx=10, pady=4)
        ttk.Label(form, text="Parent directory:").grid(row=0, column=0, sticky="w")
        ttk.Entry(form, textvariable=self.dir_var).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(form, text="Browse...", command=self._browse).grid(row=0, column=2)
        form.columnconfigure(1, weight=1)

        opts = ttk.Frame(self)
        opts.pack(fill="x", padx=10, pady=4)
        ttk.Label(opts, text="Max name length:").pack(side="left")
        ttk.Spinbox(opts, from_=1, to=255, width=5, textvariable=self.limit_var).pack(
            side="left", padx=(4, 16))
        ttk.Checkbutton(
            opts, text="Also rename nested subfolders (recursive)",
            variable=self.recursive_var,
        ).pack(side="left")

        btns = ttk.Frame(self)
        btns.pack(fill="x", padx=10, pady=4)
        ttk.Button(btns, text="Preview (dry run)",
                   command=lambda: self._run(dry_run=True)).pack(side="left")
        ttk.Button(btns, text="Rename Folders",
                   command=lambda: self._run(dry_run=False)).pack(side="left", padx=8)
        ttk.Button(btns, text="Clear Log", command=self._clear).pack(side="left")

        self.log_box = scrolledtext.ScrolledText(self, wrap=tk.WORD, font=("Consolas", 10))
        self.log_box.pack(fill="both", expand=True, padx=10, pady=(4, 10))
        self._log("Pick a parent directory, then Preview to see what would change.")

    def _browse(self):
        path = choose_directory(self, "Select parent directory")
        if path:
            self.dir_var.set(path)

    def _clear(self):
        self.log_box.delete("1.0", tk.END)

    def _log(self, text):
        self.log_box.insert(tk.END, text + "\n")
        self.log_box.see(tk.END)
        self.log_box.update_idletasks()

    def _run(self, dry_run):
        raw = self.dir_var.get().strip()
        if not raw:
            messagebox.showwarning("No directory", "Please choose a parent directory first.", parent=self)
            return
        root_dir = Path(raw).expanduser().resolve()
        if not root_dir.is_dir():
            messagebox.showerror("Not found", f"'{root_dir}' is not a directory.", parent=self)
            return
        try:
            limit = int(self.limit_var.get())
            if limit <= 0:
                raise ValueError
        except ValueError:
            messagebox.showerror("Invalid length", "Max name length must be a positive whole number.", parent=self)
            return
        recursive = self.recursive_var.get()

        if not dry_run and not messagebox.askyesno(
            "Confirm Rename",
            f"This will rename folders in:\n{root_dir}\n\n"
            f"whose names are longer than {limit} characters"
            f"{' (including nested subfolders)' if recursive else ''}.\n\n"
            "Tip: run Preview first to check the results.\n\nContinue?",
            parent=self,
        ):
            return

        self._clear()
        self._log("Preview (nothing will be changed)" if dry_run else "Renaming")
        self._log(f"Limit: {limit}   Recursive: {'yes' if recursive else 'no'}\n")
        try:
            truncate_subdirs(root_dir, limit, dry_run, recursive, self._log)
        except Exception as exc:  # noqa: BLE001
            self._log(f"\nError: {exc}")
            messagebox.showerror("Error", str(exc), parent=self)


# --------------------------------------------------------------------------
# Tab 2: Directory Compare
# --------------------------------------------------------------------------

class CompareTab(ttk.Frame):
    def __init__(self, master):
        super().__init__(master)
        add_tab_header(self, "Directory Compare")

        self.dir1_var = tk.StringVar()
        self.dir2_var = tk.StringVar()
        self.hash_var = tk.BooleanVar(value=False)
        self.recursive_var = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value="Pick two directories to compare.")
        self.counts_var = tk.StringVar(value="")
        self.summary_var = tk.StringVar(value="")

        self.result = None
        self.cancel_event = threading.Event()
        self.worker = None
        self._pending_status = None

        self._build_widgets()

    # -- UI construction ----------------------------------------------
    def _build_widgets(self):
        pad = {"padx": 8, "pady": 6}

        top = ttk.Frame(self)
        top.pack(fill="x", **pad)
        self._dir_row(top, "Directory 1:", self.dir1_var, 0)
        self._dir_row(top, "Directory 2:", self.dir2_var, 1)
        top.columnconfigure(1, weight=1)

        opts = ttk.Frame(self)
        opts.pack(fill="x", **pad)
        ttk.Checkbutton(opts, text="Include subfolders", variable=self.recursive_var).pack(side="left")
        ttk.Checkbutton(
            opts, text="Compare file contents (SHA-256 - slower, catches corruption)",
            variable=self.hash_var,
        ).pack(side="left", padx=(16, 0))

        btns = ttk.Frame(self)
        btns.pack(fill="x", **pad)
        self.compare_btn = ttk.Button(btns, text="Compare", command=self._start_compare)
        self.compare_btn.pack(side="left")
        self.cancel_btn = ttk.Button(btns, text="Cancel", command=self._cancel, state="disabled")
        self.cancel_btn.pack(side="left", padx=(8, 0))
        self.save_btn = ttk.Button(btns, text="Save Report...", command=self._save_report, state="disabled")
        self.save_btn.pack(side="left", padx=(8, 0))

        self.progress = ttk.Progressbar(self, mode="indeterminate")
        self.progress.pack(fill="x", **pad)

        ttk.Label(self, textvariable=self.status_var, anchor="w").pack(fill="x", padx=8)
        ttk.Label(self, textvariable=self.counts_var, anchor="w").pack(fill="x", padx=8, pady=(2, 0))
        ttk.Label(self, textvariable=self.summary_var, anchor="w",
                  font=("TkDefaultFont", 10, "bold")).pack(fill="x", padx=8, pady=(4, 0))

        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, **pad)

        self.trees = {}
        for key, title, columns in [
            ("only1", "Only in Dir 1", ("path",)),
            ("only2", "Only in Dir 2", ("path",)),
            ("diff", "Differing", ("path", "reason")),
            ("unedited", "Possible Unedited", ("path", "last_modified")),
            ("errors", "Errors", ("path", "detail")),
        ]:
            frame = ttk.Frame(self.notebook)
            self.notebook.add(frame, text=title)
            tree = ttk.Treeview(frame, columns=columns, show="headings")
            for col in columns:
                tree.heading(col, text=col.capitalize())
                tree.column(col, width=300 if col == "path" else 400, anchor="w")
            vsb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
            tree.configure(yscrollcommand=vsb.set)
            tree.pack(side="left", fill="both", expand=True)
            vsb.pack(side="right", fill="y")
            self.trees[key] = tree

    def _dir_row(self, parent, label, var, row):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w")
        ttk.Entry(parent, textvariable=var).grid(row=row, column=1, sticky="ew", padx=6)
        ttk.Button(parent, text="Browse...", command=lambda: self._browse(var)).grid(row=row, column=2)

    def _browse(self, var):
        path = choose_directory(self, "Select a directory")
        if path:
            var.set(path)

    # -- Compare lifecycle ----------------------------------------------
    def _start_compare(self):
        d1, d2 = self.dir1_var.get().strip(), self.dir2_var.get().strip()
        if not d1 or not d2:
            messagebox.showwarning("Missing directories", "Please choose both directories first.", parent=self)
            return
        if not os.path.isdir(d1):
            messagebox.showerror("Not found", f"'{d1}' is not a valid directory.", parent=self)
            return
        if not os.path.isdir(d2):
            messagebox.showerror("Not found", f"'{d2}' is not a valid directory.", parent=self)
            return

        for tree in self.trees.values():
            tree.delete(*tree.get_children())
        self.counts_var.set("")
        self.summary_var.set("")
        self.result = None
        self.save_btn.configure(state="disabled")
        self.compare_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self.cancel_event = threading.Event()
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)
        self.status_var.set("Scanning...")

        self.worker = threading.Thread(
            target=self._run_compare_thread,
            args=(d1, d2, self.recursive_var.get(), self.hash_var.get()),
            daemon=True,
        )
        self.worker.start()
        self.after(150, self._poll_worker)

    def _run_compare_thread(self, d1, d2, recursive, use_hash):
        def progress(side=None, count=0, current=None, done=False, total=None, **_):
            label = {1: "Directory 1", 2: "Directory 2", "compare": "Comparing"}.get(side, side)
            if done:
                msg = f"{label}: done ({count} files)."
            else:
                msg = f"{label}: {count} files scanned" + (f" - {current}" if current else "")
            # Never touch Tk from this worker thread - just leave the latest
            # message for _poll_worker (on the main thread) to display.
            self._pending_status = msg

        try:
            self.result = compare_directories(
                d1, d2, recursive=recursive, use_hash=use_hash,
                progress_callback=progress, cancel_event=self.cancel_event,
            )
        except Exception as e:  # noqa: BLE001 - surface any failure to the UI
            self.result = e

    def _cancel(self):
        self.cancel_event.set()
        self.status_var.set("Cancelling...")

    def _poll_worker(self):
        msg, self._pending_status = self._pending_status, None
        if msg and not self.cancel_event.is_set():
            self.status_var.set(msg)
        if self.worker.is_alive():
            self.after(150, self._poll_worker)
            return

        self.progress.stop()
        self.progress.configure(mode="determinate", value=0)
        self.compare_btn.configure(state="normal")
        self.cancel_btn.configure(state="disabled")

        if isinstance(self.result, Exception):
            messagebox.showerror("Error", f"Comparison failed:\n{self.result}", parent=self)
            self.status_var.set("Failed.")
            return

        if self.cancel_event.is_set():
            self.status_var.set("Cancelled.")
            return

        self._populate_results(self.result)
        self.save_btn.configure(state="normal")
        self.status_var.set("Done.")

    def _populate_results(self, result):
        for p in result.only_in_1:
            self.trees["only1"].insert("", "end", values=(p,))
        for p in result.only_in_2:
            self.trees["only2"].insert("", "end", values=(p,))
        for p, reason in result.differing:
            self.trees["diff"].insert("", "end", values=(p, reason))
        for p, mtime_str in result.possible_unedited:
            self.trees["unedited"].insert("", "end", values=(p, mtime_str))
        for p, err in result.errors:
            self.trees["errors"].insert("", "end", values=(p, err))

        self.counts_var.set(
            f"Total files - Dir 1: {result.total_in_dir1}    Dir 2: {result.total_in_dir2}"
        )
        self.summary_var.set(
            f"Only in Dir 1: {len(result.only_in_1)}    "
            f"Only in Dir 2: {len(result.only_in_2)}    "
            f"Differing: {len(result.differing)}    "
            f"Matching: {len(result.matching)}    "
            f"Possible unedited: {len(result.possible_unedited)}    "
            f"Errors: {len(result.errors)}"
        )

        if not (result.only_in_1 or result.only_in_2 or result.differing or result.errors):
            messagebox.showinfo("Identical", "No discrepancies found - the two directories match.", parent=self)

    def _save_report(self):
        if self.result is None or isinstance(self.result, Exception):
            return
        path = filedialog.asksaveasfilename(
            title="Save report",
            defaultextension=".txt",
            filetypes=[("Text report", "*.txt"), ("CSV", "*.csv")],
            initialfile=f"directory-comparison-{datetime.now().strftime('%Y%m%d-%H%M%S')}.txt",
            parent=self,
        )
        if not path:
            return
        write_report(self.result, path)
        messagebox.showinfo("Saved", f"Report saved to:\n{path}", parent=self)


# --------------------------------------------------------------------------
# Tab 3: Naming Standardizer
# --------------------------------------------------------------------------
#
# The checklist table (checkboxes, editable New Name boxes, tally) lives in
# RenameChecklistMixin so the Master Fixer tab can offer exactly the same
# interface. The two functions below are the checking and renaming steps,
# kept free of any GUI code so a background thread can run them.

def find_name_problems(plan, selected, final_names):
    """Check the names about to be used for the `selected` plan entries.
    Returns a list of "folder -> 'name': problem" strings (empty if all OK)."""
    selected_paths = {e["old_path"] for e in selected}
    staying = {  # folders that keep their current name
        (os.path.dirname(e["old_path"]), e["old_name"].casefold())
        for e in plan if e["old_path"] not in selected_paths
    }
    seen = {}
    problems = []
    for e in selected:
        name = final_names[e["old_path"]]
        problem = validate_folder_name(name)
        key = (os.path.dirname(e["old_path"]), name.casefold())
        if problem is None and key in staying:
            problem = "another folder in the same directory already has this name"
        elif problem is None and key in seen:
            problem = f"same name as '{seen[key]}' - two folders can't share a name"
        seen.setdefault(key, e["old_name"])
        if problem:
            problems.append(f"• {e['old_name']}\n    -> '{name}': {problem}")
    return problems


def apply_chosen_renames(plan, ticked_paths, final_names):
    """Rename on disk the ticked folders whose final name differs from the
    current one, using `final_names` (old_path -> name). Updates each plan
    entry with a 'status' (and 'edited' when the name differs from the
    suggestion). Entries are in deepest-first order, so renames are safe."""
    selected_paths = {
        e["old_path"] for e in plan
        if e["old_path"] in ticked_paths and final_names[e["old_path"]] != e["old_name"]
    }
    for entry in plan:
        old_path = entry["old_path"]
        entry["was_selected"] = old_path in ticked_paths

        if old_path in selected_paths:
            new_name = final_names[old_path]
            if new_name != entry["new_name"]:
                entry["suggested_name"] = entry["new_name"]
                entry["new_name"] = new_name
                entry["edited"] = True
            new_path = os.path.join(os.path.dirname(old_path), new_name)
            if _target_taken(old_path, new_path):
                entry["status"] = "Skipped (target name already exists)"
                continue
            try:
                os.rename(old_path, new_path)
                entry["status"] = "Renamed (edited name)" if entry.get("edited") else "Renamed"
            except OSError as exc:
                entry["status"] = f"Skipped (error: {exc})"
        elif old_path in ticked_paths:
            entry["status"] = "Skipped (kept the original name)"
        elif entry["new_name"] != entry["old_name"] or final_names[old_path] != entry["old_name"]:
            entry["status"] = "Skipped (not selected)"
        else:
            entry["status"] = "No change needed"
    return selected_paths


class RenameChecklistMixin:
    """The Naming Standardizer's table, shared by the Naming Standardizer and
    Master Fixer tabs. It lists EVERY folder: checkbox, previous name,
    editable new name (live length counter, Reset button, highlight when
    edited), proposed fixes and status. A folder with no suggested fix simply
    has its previous name as the new name and starts unticked; a folder with
    a suggested fix starts ticked; typing a different name ticks the row.
    Before renaming, new names are editable; afterwards rows are read-only
    and show the outcome. Big archives are shown a page at a time, and the
    Preview Selected / Unselected / All buttons choose which rows to list."""

    NAME_COL_CHARS = 55   # Previous Name / New Name column width, in characters
    FIXES_WRAP_PX = 480   # wraplength (px) for the fixes column
    PAGE_SIZE = 100       # rows shown at once (the rest are a click away)
    VIEW_LABELS = {"all": "All folders", "selected": "Selected folders",
                   "unselected": "Unselected folders"}

    def _init_checklist_state(self):
        self.current_plan = []
        self.entry_vars = {}       # old_path -> BooleanVar (the row's checkbox)
        self.name_vars = {}        # old_path -> StringVar holding the (editable) new name
        self._suggested = {}       # old_path -> the name the utility suggested
        self._tally_base = (0, 0, 0)
        self._plan_max_length = MAX_NAME_LENGTH
        self._entry_by_path = {}
        self._order = []           # old_paths in plan order
        self._view_mode = "all"
        self._view_paths = []      # the rows the current view lists (a snapshot)
        self._page = 0
        self._page_traces = []     # (var, trace id) for the rows now on screen
        self._readonly_vars = []   # keeps checkbox variables alive after a run
        self._bulk = False         # True while Select All / None is changing many rows

    # -- layout ---------------------------------------------------------------
    def _build_checklist_area(self, status_var=None, canvas_height=380):
        sel_frame = tk.Frame(self)
        sel_frame.pack(pady=(0, 6), anchor="w", padx=10)
        for text, command in (("Select All", self.select_all_changes),
                              ("Select None", self.select_no_changes)):
            tk.Button(sel_frame, text=text, command=command,
                      font=("Segoe UI", 10)).pack(side=tk.LEFT, padx=5)
        tk.Label(sel_frame, text="|", font=("Segoe UI", 10)).pack(side=tk.LEFT, padx=(10, 5))
        for text, mode in (("Preview Selected", "selected"),
                           ("Preview Unselected", "unselected"),
                           ("Preview All", "all")):
            tk.Button(sel_frame, text=text, command=lambda m=mode: self.show_view(m),
                      font=("Segoe UI", 10)).pack(side=tk.LEFT, padx=5)

        if status_var is not None:
            ttk.Label(self, textvariable=status_var).pack(anchor="w", padx=15)
        tk.Label(self, text="Folders (rows with a suggested fix start ticked; "
                            "click a New Name to type your own - typing ticks the row):",
                 font=("Segoe UI", 11, "bold")).pack(anchor="w", padx=10, pady=(5, 0))

        outer = tk.Frame(self)
        outer.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)
        self.canvas = tk.Canvas(outer, height=canvas_height, highlightthickness=0)
        vsb = tk.Scrollbar(outer, orient="vertical", command=self.canvas.yview)
        hsb = tk.Scrollbar(outer, orient="horizontal", command=self.canvas.xview)
        self.checklist_frame = tk.Frame(self.canvas)
        for col, size in ((1, 350), (2, 350), (3, 490), (4, 160)):
            self.checklist_frame.grid_columnconfigure(col, minsize=size)
        self.checklist_frame.bind(
            "<Configure>",
            lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")),
        )
        self.canvas.create_window((0, 0), window=self.checklist_frame, anchor="nw")
        self.canvas.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        outer.rowconfigure(0, weight=1)
        outer.columnconfigure(0, weight=1)
        # Mouse-wheel scrolling while the pointer is over the checklist.
        self.bind_all("<MouseWheel>", self._on_mousewheel, add="+")

        nav = tk.Frame(self)
        nav.pack(fill="x", padx=10)
        self.view_label = tk.Label(nav, text="", font=("Segoe UI", 10), anchor="w")
        self.view_label.pack(side=tk.LEFT)
        self.next_btn = tk.Button(nav, text="Next >", font=("Segoe UI", 9),
                                  command=lambda: self._turn_page(1), state=tk.DISABLED)
        self.next_btn.pack(side=tk.RIGHT, padx=(4, 0))
        self.page_label = tk.Label(nav, text="", font=("Segoe UI", 10))
        self.page_label.pack(side=tk.RIGHT, padx=6)
        self.prev_btn = tk.Button(nav, text="< Prev", font=("Segoe UI", 9),
                                  command=lambda: self._turn_page(-1), state=tk.DISABLED)
        self.prev_btn.pack(side=tk.RIGHT)

        self.tally_label = tk.Label(self, text="", font=("Segoe UI", 10, "bold"))
        self.tally_label.pack(anchor="w", padx=10, pady=(0, 10))

    def _on_mousewheel(self, event):
        widget = self.winfo_containing(event.x_root, event.y_root)
        if widget is None or not str(widget).startswith(str(self.canvas)):
            return
        step = int(-event.delta / 120) or (-1 if event.delta > 0 else 1)
        self.canvas.yview_scroll(step, "units")

    # -- state ------------------------------------------------------------------
    def clear_checklist(self):
        """Empty the table and forget the plan."""
        self.current_plan[:] = []
        self.entry_vars.clear()
        self.name_vars.clear()
        self._suggested.clear()
        self._entry_by_path = {}
        self._order = []
        self._view_mode, self._view_paths, self._page = "all", [], 0
        self._tally_base = (0, 0, 0)
        self._render_page()
        self.tally_label.config(text="")

    def _is_selected(self, path):
        var = self.entry_vars.get(path)
        if var is not None:
            return bool(var.get())
        return bool(self._entry_by_path.get(path, {}).get("was_selected"))

    def _refresh_tally(self):
        """The line under the table. Every number describes the whole table
        (not just the rows listed) and updates as you tick, untick and edit."""
        if self._bulk:
            return
        total, changes, flagged = self._tally_base
        parts = [f"Total folders scanned: {total}", f"Proposed changes: {changes}"]
        applied = any("status" in e for e in self.current_plan)
        if applied:
            renamed = sum(1 for e in self.current_plan
                          if e.get("status", "").startswith("Renamed"))
            skipped = sum(1 for e in self.current_plan
                          if e.get("status", "").startswith("Skipped"))
            parts += [f"Renamed: {renamed}", f"Not renamed: {skipped}"]
            edited = sum(1 for e in self.current_plan if e.get("edited"))
        else:
            parts.append(f"Selected: {sum(1 for v in self.entry_vars.values() if v.get())}")
            edited = sum(1 for path, var in self.name_vars.items()
                         if var.get() != self._suggested.get(path))
        parts.append(f"Flagged for review: {flagged}")
        if (applied and edited) or (not applied and self.name_vars):
            parts.append(f"Edited by you: {edited}")
        self.tally_label.config(text="   |   ".join(parts))

    def _make_row_vars(self, entry):
        """The checkbox and name variables for one folder. They live for the
        whole preview (not just while the row is on screen). The rules: the
        box starts ticked only if a fix was suggested; typing a different
        name ticks the row; for a folder with no suggested fix, putting its
        name back unticks it again."""
        path, suggested = entry["old_path"], entry["new_name"]
        has_fix = suggested != entry["old_name"]
        tick = tk.BooleanVar(value=has_fix)
        name = tk.StringVar(value=suggested)
        tick.trace_add("write", lambda *_: self._refresh_tally())

        def on_name_changed(*_):
            if name.get() != suggested:
                tick.set(True)
            elif not has_fix:
                tick.set(False)
            self._refresh_tally()

        name.trace_add("write", on_name_changed)
        self.entry_vars[path] = tick
        self.name_vars[path] = name
        self._suggested[path] = suggested

    def _add_name_editor(self, frame, entry, row_index):
        """The New Name cell for one row: a box holding the row's name
        variable (pre-filled with the suggestion), a live length counter (red
        when over the limit), and a Reset button that restores the
        suggestion. An edited name is highlighted."""
        path = entry["old_path"]
        suggested = self._suggested[path]
        var = self.name_vars[path]

        cell = tk.Frame(frame)
        cell.grid(row=row_index, column=2, sticky="nw", padx=6, pady=3)
        box = tk.Entry(cell, textvariable=var, font=("Consolas", 9),
                       width=self.NAME_COL_CHARS, relief="solid", bd=1)
        box.pack(side=tk.LEFT)
        count = tk.Label(cell, font=("Consolas", 9), width=5, anchor="w")
        count.pack(side=tk.LEFT, padx=(4, 0))
        reset = tk.Button(cell, text="Reset", font=("Segoe UI", 8),
                          command=lambda: var.set(suggested), state=tk.DISABLED)
        reset.pack(side=tk.LEFT, padx=(4, 0))
        plain_bg, plain_fg = box.cget("background"), count.cget("foreground")

        def update(*_):
            text = var.get()
            edited = text != suggested
            count.config(text=f"({len(text)})",
                         foreground="#b00020" if len(text) > self._plan_max_length else plain_fg)
            box.config(background="#fff4c2" if edited else plain_bg)
            reset.config(state=tk.NORMAL if edited else tk.DISABLED)

        self._page_traces.append((var, var.trace_add("write", update)))
        update()

    # -- building and viewing the table --------------------------------------
    def build_checklist(self, plan):
        """(Re)build the table from `plan`: one row for every folder. Before
        renaming each New Name is an editable box; after renaming rows are
        read-only and show the outcome. Starts on the "all folders" view."""
        self.entry_vars.clear()
        self.name_vars.clear()
        self._suggested.clear()
        self._entry_by_path = {e["old_path"]: e for e in plan}
        self._order = [e["old_path"] for e in plan]

        applied = any("status" in e for e in plan)
        changes = sum(1 for e in plan if e["new_name"] != e["old_name"])
        flagged = sum(1 for e in plan if e["flags"])
        self._tally_base = (len(plan), changes, flagged)
        if not applied:
            for entry in plan:
                self._make_row_vars(entry)

        self._view_mode, self._view_paths, self._page = "all", list(self._order), 0
        self._render_page()

    def show_view(self, mode):
        """List only the ticked rows ("selected"), only the unticked rows
        ("unselected"), or every row ("all"). The choice is a snapshot of the
        ticks at the moment of the click, so a row doesn't vanish while you
        are working on it."""
        if mode == "all":
            paths = list(self._order)
        else:
            want = (mode == "selected")
            paths = [p for p in self._order if self._is_selected(p) == want]
        self._view_mode, self._view_paths, self._page = mode, paths, 0
        self._render_page()

    def _turn_page(self, step):
        pages = max(1, -(-len(self._view_paths) // self.PAGE_SIZE))
        self._page = min(max(self._page + step, 0), pages - 1)
        self._render_page()

    def _render_page(self):
        """Draw the rows of the current view and page."""
        for var, trace_id in self._page_traces:
            try:
                var.trace_remove("write", trace_id)
            except tk.TclError:
                pass
        self._page_traces.clear()
        self._readonly_vars.clear()
        frame = self.checklist_frame
        for child in frame.winfo_children():
            child.destroy()

        name_col_wrap_px = tkfont.Font(family="Consolas", size=9).measure(
            "0" * self.NAME_COL_CHARS
        )
        header_font = ("Segoe UI", 10, "bold")
        headers = ["", "Previous Name", "New Name (click to edit)", "Proposed Fixes", "Status"]
        for col, text in enumerate(headers):
            tk.Label(frame, text=text, font=header_font, anchor="w", justify=tk.LEFT).grid(
                row=0, column=col, sticky="w", padx=6, pady=(4, 6))
        tk.Frame(frame, height=1, bg="gray").grid(row=1, column=0, columnspan=5, sticky="ew", padx=4)

        paths = self._view_paths
        pages = max(1, -(-len(paths) // self.PAGE_SIZE))
        self._page = min(self._page, pages - 1)
        start = self._page * self.PAGE_SIZE
        shown = paths[start:start + self.PAGE_SIZE]

        row_index = 2
        if not self._order:
            message = "No folders found in this directory."
        elif not shown:
            message = "No folders match this view."
        else:
            message = None
        if message:
            tk.Label(frame, text=message, font=("Segoe UI", 10, "italic")).grid(
                row=row_index, column=0, columnspan=5, sticky="w", padx=6, pady=6)

        for path in shown:
            entry = self._entry_by_path[path]
            applied = "status" in entry

            var = self.entry_vars.get(path)
            if var is None:     # after a run: a fixed tick showing what was chosen
                var = tk.BooleanVar(value=bool(entry.get("was_selected")))
                self._readonly_vars.append(var)
            tk.Checkbutton(frame, variable=var,
                           state=tk.DISABLED if applied else tk.NORMAL).grid(
                row=row_index, column=0, sticky="n", padx=6, pady=4)

            tk.Label(frame, text=f"{entry['old_name']} ({len(entry['old_name'])})",
                     justify=tk.LEFT, anchor="w", font=("Consolas", 9),
                     width=self.NAME_COL_CHARS, wraplength=name_col_wrap_px).grid(
                row=row_index, column=1, sticky="nw", padx=6, pady=4)

            if not applied:
                self._add_name_editor(frame, entry, row_index)
            else:
                new_text = f"{entry['new_name']} ({len(entry['new_name'])})"
                if entry.get("edited"):
                    new_text += "\n[edited by you]"
                tk.Label(frame, text=new_text, justify=tk.LEFT, anchor="w", font=("Consolas", 9),
                         width=self.NAME_COL_CHARS, wraplength=name_col_wrap_px).grid(
                    row=row_index, column=2, sticky="nw", padx=6, pady=4)

            fix_lines = [f"fix:  {note}" for note in entry["notes"]]
            fix_lines += [f"note: {flag}" for flag in entry["flags"]]
            tk.Label(frame, text="\n".join(fix_lines) if fix_lines else "-",
                     justify=tk.LEFT, anchor="w", font=("Consolas", 9),
                     wraplength=self.FIXES_WRAP_PX).grid(
                row=row_index, column=3, sticky="nw", padx=6, pady=4)
            tk.Label(frame, text=entry.get("status", ""), justify=tk.LEFT, anchor="w",
                     font=("Consolas", 9), wraplength=160).grid(
                row=row_index, column=4, sticky="nw", padx=6, pady=4)

            tk.Frame(frame, height=1, bg="#dddddd").grid(
                row=row_index + 1, column=0, columnspan=5, sticky="ew", padx=4)
            row_index += 2

        total = len(self._order)
        self.view_label.config(
            text=(f"Showing: {self.VIEW_LABELS[self._view_mode]} - {len(paths)} of {total}"
                  if total else ""))
        multi = pages > 1
        self.page_label.config(text=f"Page {self._page + 1} of {pages}" if multi else "")
        self.prev_btn.config(state=tk.NORMAL if multi and self._page > 0 else tk.DISABLED)
        self.next_btn.config(state=tk.NORMAL if multi and self._page < pages - 1 else tk.DISABLED)
        self._refresh_tally()
        self.canvas.yview_moveto(0)

    def select_all_changes(self):
        """Tick every folder whose New Name differs from its Previous Name."""
        self._bulk = True
        try:
            for path, var in self.entry_vars.items():
                entry = self._entry_by_path[path]
                if self.name_vars[path].get().strip() != entry["old_name"]:
                    var.set(True)
        finally:
            self._bulk = False
        self._refresh_tally()

    def select_no_changes(self):
        self._bulk = True
        try:
            for var in self.entry_vars.values():
                var.set(False)
        finally:
            self._bulk = False
        self._refresh_tally()

    def collect_rename_choices(self):
        """Read the table: which rows are ticked and what name is in each
        box. Checks the names (illegal characters, empty, reserved, clashes)
        and, if any can't be used, shows them and returns None. Otherwise
        returns {"ticked": set of old paths, "final_names": {old_path: name},
        "selected": entries that would actually change}."""
        ticked = {path for path, var in self.entry_vars.items() if var.get()}

        # The names as they now stand in the boxes - the user may have
        # overwritten the suggestions.
        final_names = {}
        for e in self.current_plan:
            var = self.name_vars.get(e["old_path"])
            final_names[e["old_path"]] = var.get().strip() if var is not None else e["new_name"]

        selected = [
            e for e in self.current_plan
            if e["old_path"] in ticked and final_names[e["old_path"]] != e["old_name"]
        ]

        problems = find_name_problems(self.current_plan, selected, final_names)
        if problems:
            shown = "\n".join(problems[:8])
            more = f"\n... and {len(problems) - 8} more" if len(problems) > 8 else ""
            messagebox.showerror(
                "Fix these names first",
                f"{len(problems)} new name(s) can't be used:\n\n{shown}{more}",
                parent=self,
            )
            return None
        return {"ticked": ticked, "final_names": final_names, "selected": selected}

    def describe_choices(self, choices):
        """Extra confirmation text: how many names were edited / are over
        the length limit."""
        limit = self._plan_max_length
        selected, final_names = choices["selected"], choices["final_names"]
        edited = sum(1 for e in selected if final_names[e["old_path"]] != e["new_name"])
        over = sum(1 for e in selected if len(final_names[e["old_path"]]) > limit)
        extra = ""
        if edited:
            extra += f"\n\n{edited} of them use names you edited."
        if over:
            extra += f"\n{over} new name(s) are longer than {limit} characters."
        return extra


class StandardizerTab(RenameChecklistMixin, ttk.Frame):
    def __init__(self, master):
        super().__init__(master)
        add_tab_header(self, "Naming Standardizer")

        self.selected_root = None
        self._init_checklist_state()
        self.max_length_var = tk.StringVar(value=str(MAX_NAME_LENGTH))
        self.status_var = tk.StringVar(value="Select a directory to preview proposed renames.")

        btn_frame = tk.Frame(self)
        btn_frame.pack(pady=(4, 5), anchor="w", padx=10)
        tk.Button(btn_frame, text="Select Directory and Preview",
                  command=self.select_and_preview, font=("Segoe UI", 12)).pack(side=tk.LEFT, padx=5)
        self.apply_button = tk.Button(
            btn_frame, text="Apply Selected Renames", command=self.apply_selected_renames,
            font=("Segoe UI", 12), state=tk.DISABLED,
        )
        self.apply_button.pack(side=tk.LEFT, padx=5)
        tk.Label(btn_frame, text="Max name length:", font=("Segoe UI", 12)).pack(side=tk.LEFT, padx=(20, 5))
        tk.Entry(btn_frame, textvariable=self.max_length_var, font=("Segoe UI", 12), width=5).pack(
            side=tk.LEFT, padx=5)

        self._build_checklist_area(status_var=self.status_var, canvas_height=380)

    def get_max_length(self):
        """Read and validate the "Max name length" field. Falls back to the
        default (with a warning) if the value isn't a positive integer."""
        raw = self.max_length_var.get().strip()
        try:
            value = int(raw)
            if value <= 0:
                raise ValueError
            return value
        except ValueError:
            messagebox.showwarning(
                "Invalid Max Length",
                f"\"{raw}\" isn't a valid positive number. Using the default of "
                f"{MAX_NAME_LENGTH} instead.",
                parent=self,
            )
            self.max_length_var.set(str(MAX_NAME_LENGTH))
            return MAX_NAME_LENGTH

    def select_and_preview(self):
        folder = choose_directory(self, "Select Directory to Evaluate")
        if not folder:
            return

        max_length = self.get_max_length()
        self._plan_max_length = max_length
        self.selected_root = folder
        plan = build_plan(folder, max_length)
        self.current_plan[:] = plan
        self.status_var.set(f"Preview: {folder}")
        self.build_checklist(plan)

        self.apply_button.config(state=tk.NORMAL if plan else tk.DISABLED)

    def apply_selected_renames(self):
        folder = self.selected_root
        if not folder or not self.current_plan:
            messagebox.showwarning("No Directory", "Select and preview a directory first.", parent=self)
            return

        choices = self.collect_rename_choices()   # shows the problems, if any
        if choices is None:
            return
        if not choices["selected"]:
            messagebox.showinfo("Nothing Selected", "No proposed changes are selected.", parent=self)
            return

        if not messagebox.askyesno(
            "Confirm Rename",
            f"This will rename {len(choices['selected'])} selected folder(s) on disk."
            f"{self.describe_choices(choices)}\n\nContinue?",
            parent=self,
        ):
            return

        apply_chosen_renames(self.current_plan, choices["ticked"], choices["final_names"])

        self.status_var.set(f"Renamed: {folder}")
        self.build_checklist(self.current_plan)
        self.apply_button.config(state=tk.DISABLED)


# --------------------------------------------------------------------------
# Tab 4: File Counter
# --------------------------------------------------------------------------

class FileCounterTab(ttk.Frame):
    def __init__(self, master):
        super().__init__(master)
        add_tab_header(self, "File Counter")

        self.dir_var = tk.StringVar()
        self.selected_format = tk.StringVar(value="Negatives")
        self.status_var = tk.StringVar(
            value="Pick a directory and format, then Run File Counter.")
        self.full_log = ""
        self.summary_log = ""
        self._choice = tk.StringVar()  # set by the cleanup panel's buttons

        form = ttk.Frame(self)
        form.pack(fill="x", padx=10, pady=4)
        ttk.Label(form, text="Directory:").grid(row=0, column=0, sticky="w")
        self.dir_entry = ttk.Entry(form, textvariable=self.dir_var)
        self.dir_entry.grid(row=0, column=1, sticky="ew", padx=6)
        self.browse_btn = ttk.Button(form, text="Browse...", command=self._browse)
        self.browse_btn.grid(row=0, column=2)
        form.columnconfigure(1, weight=1)

        opts = ttk.Frame(self)
        opts.pack(fill="x", padx=10, pady=4)
        ttk.Label(opts, text="Format:").pack(side="left")
        self.format_buttons = []
        for fmt_name in FORMAT_SEARCH_TERMS:
            rb = ttk.Radiobutton(opts, text=fmt_name, variable=self.selected_format,
                                 value=fmt_name)
            rb.pack(side="left", padx=(10, 0))
            self.format_buttons.append(rb)

        btns = ttk.Frame(self)
        btns.pack(fill="x", padx=10, pady=4)
        self.run_btn = ttk.Button(btns, text="Run File Counter", command=self.run_analysis)
        self.run_btn.pack(side="left")
        # Copy buttons - enabled once a tally has finished.
        self.copy_all_button = ttk.Button(
            btns, text="Copy Whole Log", state="disabled",
            command=lambda: self.copy_to_clipboard(self.full_log, "Whole log"))
        self.copy_all_button.pack(side="left", padx=(8, 0))
        self.copy_table_button = ttk.Button(
            btns, text="Copy Log Through Table", state="disabled",
            command=lambda: self.copy_to_clipboard(self.summary_log, "Log through table"))
        self.copy_table_button.pack(side="left", padx=(8, 0))
        self.clear_btn = ttk.Button(btns, text="Clear Log", command=self._clear)
        self.clear_btn.pack(side="left", padx=8)

        ttk.Label(self, textvariable=self.status_var, anchor="w").pack(fill="x", padx=10)

        # Cleanup question panel - shown inside the tab (not a pop-up window)
        # while a Delete / Cancel answer is needed.
        self.cleanup_panel = ttk.LabelFrame(self, text="Cleanup before tally")
        self.cleanup_question = ttk.Label(self.cleanup_panel, font=("Segoe UI", 11, "bold"))
        self.cleanup_question.pack(anchor="w", padx=8, pady=(6, 4))
        list_frame = ttk.Frame(self.cleanup_panel)
        list_frame.pack(fill="x", padx=8)
        self.cleanup_list = tk.Listbox(list_frame, height=8, font=("Consolas", 9),
                                       activestyle="none")
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.cleanup_list.yview)
        self.cleanup_list.config(yscrollcommand=scroll.set)
        self.cleanup_list.pack(side="left", fill="x", expand=True)
        scroll.pack(side="left", fill="y")
        answer_row = ttk.Frame(self.cleanup_panel)
        answer_row.pack(fill="x", padx=8, pady=6)
        self.delete_btn = ttk.Button(answer_row, text="Delete",
                                     command=lambda: self._choice.set("delete"))
        self.delete_btn.pack(side="left")
        self.cancel_btn = ttk.Button(answer_row, text="Cancel",
                                     command=lambda: self._choice.set("cancel"))
        self.cancel_btn.pack(side="left", padx=8)
        ttk.Label(answer_row, text="Delete sends the files to the Recycle Bin. "
                                   "Cancel keeps them.").pack(side="left", padx=8)

        self.output_box = scrolledtext.ScrolledText(self, wrap=tk.WORD, font=("Consolas", 10))
        self.output_box.pack(fill="both", expand=True, padx=10, pady=(4, 10))

    # -- helpers ------------------------------------------------------------
    def _browse(self):
        path = choose_directory(self, "Select directory to count")
        if path:
            self.dir_var.set(path)
            self._reset_results()
            self.status_var.set("Ready - click Run File Counter.")

    def _clear(self):
        self.output_box.delete("1.0", tk.END)

    def _reset_results(self):
        """Drop the previous run's results so they can't be mistaken for (or
        copied as) the results of the directory now selected."""
        self._clear()
        self.full_log = ""
        self.summary_log = ""
        self.copy_all_button.config(state="disabled")
        self.copy_table_button.config(state="disabled")

    def _set_busy(self, busy):
        state = "disabled" if busy else "normal"
        for w in (self.run_btn, self.browse_btn, self.dir_entry, self.clear_btn,
                  *self.format_buttons):
            w.config(state=state)
        self.config(cursor="watch" if busy else "")
        self.update_idletasks()

    def run_analysis(self):
        fmt = self.selected_format.get()
        folder = self.dir_var.get().strip()
        if not folder:
            # Nothing typed yet - open the picker so one click still works.
            folder = choose_directory(self, f"Select directory to count ({fmt})")
            if not folder:
                return
            self.dir_var.set(folder)
        folder = os.path.normpath(os.path.expanduser(folder))
        if not os.path.isdir(folder):
            messagebox.showerror("Not found", f"'{folder}' is not a directory.", parent=self)
            return

        search_terms = FORMAT_SEARCH_TERMS[fmt]
        self._reset_results()  # also covers a typed or pasted path
        self._set_busy(True)
        try:
            # Steps 1-6: offer to delete "(1)" duplicates, then "title" files.
            cleanup_lines = ["Cleanup before tally:"]
            lines, _ = self.offer_cleanup(folder, "'(1)'", is_dupe_one_file)
            cleanup_lines.extend(lines)
            lines, titles_kept = self.offer_cleanup(folder, "'title'", is_title_file)
            cleanup_lines.extend(lines)

            # Step 7: the original tally, plus an f-title column if the user
            # chose to keep the title files.
            self.status_var.set("Counting files...")
            self.update_idletasks()
            extra_terms = ("title",) if titles_kept else ()
            (
                results, grand_totals, total_files, dir_counts,
                total_dirs, dir_groups, dir_file_totals,
            ) = group_dirs_and_count_files(folder, search_terms, extra_terms)

            table_text = format_table(
                results, grand_totals, total_files, dir_counts, total_dirs, search_terms,
                extra_terms,
            )
            listing_text = format_group_listings(dir_groups, dir_file_totals)
            cleanup_text = "\n".join(cleanup_lines)

            self.summary_log = (f"Format: {fmt}\nAnalyzing: {folder}\n\n{cleanup_text}\n\n"
                                f"{table_text}\n")
            self.full_log = self.summary_log + listing_text

            self.output_box.delete(1.0, tk.END)
            self.output_box.insert(tk.END, self.full_log)
            self.copy_all_button.config(state="normal")
            self.copy_table_button.config(state="normal")
            self.status_var.set(f"Done. {total_files} file(s) counted.")
        except tk.TclError:
            return  # window closed while waiting for an answer
        except Exception as e:  # noqa: BLE001
            self.status_var.set("Stopped with an error.")
            messagebox.showerror("Error", str(e), parent=self)
        finally:
            try:
                self.cleanup_panel.pack_forget()
                self._set_busy(False)
            except tk.TclError:
                pass

    def copy_to_clipboard(self, text, what):
        self.clipboard_clear()
        self.clipboard_append(text)
        self.update()  # keep the clipboard contents after the app closes
        self.status_var.set(f"{what} copied to clipboard.")

    def offer_cleanup(self, folder, label, predicate):
        """Count matching files, ask Delete/Cancel, delete if chosen.
        Returns (report lines, kept) - kept is True when matching files were
        found and the user chose Cancel."""
        self.status_var.set(f"Looking for {label} files...")
        self.update_idletasks()
        matches = find_files(folder, predicate)

        if not matches:
            return [f"  {label} files found: 0"], False

        if not self.ask_delete(label, matches, folder):
            return [f"  {label} files found: {len(matches)} - cancelled, none deleted"], True

        self.status_var.set(f"Deleting {len(matches)} {label} file(s)...")
        self.update_idletasks()
        deleted, failed = delete_files(matches)

        lines = [f"  {label} files found: {len(matches)} - deleted: {deleted}"]
        if failed:
            lines.append(f"    {len(failed)} could not be deleted:")
            lines.extend(f"      {os.path.relpath(p, folder)}  ({why})" for p, why in failed)
        return lines, False

    def ask_delete(self, label, matches, folder):
        """Show the Delete / Cancel panel inside the tab and wait for an
        answer. True means Delete."""
        rule = "ends with '(1)'" if label == "'(1)'" else "contains 'title'"
        self.cleanup_question.config(
            text=f"Found {len(matches)} file(s) whose name {rule}. Delete them?")
        self.cleanup_list.delete(0, tk.END)
        for p in matches:
            self.cleanup_list.insert(tk.END, os.path.relpath(p, folder))
        self.cleanup_panel.pack(fill="x", padx=10, pady=(6, 2), before=self.output_box)
        self.status_var.set(f"Waiting for your answer: delete the {label} files?")
        self.config(cursor="")

        self._choice.set("")
        self.cancel_btn.focus_set()  # Enter/Space defaults to the safe choice
        self.wait_variable(self._choice)
        answer = self._choice.get()

        self.cleanup_panel.pack_forget()
        self.config(cursor="watch")
        self.update_idletasks()
        return answer == "delete"


# --------------------------------------------------------------------------
# Tab 5: Metadata-er
# --------------------------------------------------------------------------
#
# Copies the name of the folder each file sits in (the folder NAME only,
# never the path) into the file's Title / Subject / Comments properties -
# the same fields shown on the Details tab in Windows Explorer. Writing goes
# through the Windows property system (IPropertyStore) using only ctypes, so
# it needs no extra packages and works for every file type Windows itself can
# write properties for (JPG, TIFF, Office files, PDF, MP3, MP4 ...).

IS_WINDOWS = sys.platform == "win32"

# (key, label) - the order the checkboxes appear in.
METADATA_FIELDS = (("title", "Title"), ("subject", "Subject"), ("comments", "Comments"))
METADATA_FIELD_LABELS = dict(METADATA_FIELDS)

# System.Title / System.Subject / System.Comment all share one format ID.
_SUMMARY_FMTID = "F29F85E0-4FF9-1068-AB91-08002B27B3D9"
_PROPERTY_PIDS = {"title": 2, "subject": 3, "comments": 6}
_IID_IPROPERTYSTORE = "886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99"

# Housekeeping files Windows/macOS create themselves - never worth tagging.
METADATA_SKIP_FILES = {"thumbs.db", "desktop.ini", ".ds_store"}


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8),
    ]


class _PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", _GUID), ("pid", ctypes.c_uint32)]


class _PROPVARIANT(ctypes.Structure):
    # 16 bytes on 32-bit Windows, 24 on 64-bit: vt + 3 reserved words, then
    # a union whose widest member is two pointers.
    _fields_ = [
        ("vt", ctypes.c_uint16), ("wReserved1", ctypes.c_uint16),
        ("wReserved2", ctypes.c_uint16), ("wReserved3", ctypes.c_uint16),
        ("data1", ctypes.c_void_p), ("data2", ctypes.c_void_p),
    ]


def _make_guid(text):
    u = uuid.UUID(text)
    guid = _GUID()
    guid.Data1, guid.Data2, guid.Data3 = u.time_low, u.time_mid, u.time_hi_version
    for i, byte in enumerate(u.bytes[8:]):
        guid.Data4[i] = byte
    return guid


_VT_LPWSTR = 31


def _string_variant(text, alloc):
    """Build a VT_LPWSTR PROPVARIANT holding `text`. `alloc` must be
    CoTaskMemAlloc (so PropVariantClear can free the buffer later)."""
    data = (text + "\0").encode("utf-16-le")
    ptr = alloc(len(data))
    if not ptr:
        raise MemoryError("CoTaskMemAlloc failed")
    ctypes.memmove(ptr, data, len(data))
    variant = _PROPVARIANT()
    variant.vt = _VT_LPWSTR
    variant.data1 = ptr
    return variant


def _property_key(field_name):
    key = _PROPERTYKEY()
    key.fmtid = _make_guid(_SUMMARY_FMTID)
    key.pid = _PROPERTY_PIDS[field_name]
    return key


def _hresult_message(hr):
    code = hr & 0xFFFFFFFF
    known = {
        0x80030005: "access denied - the file may be read-only",
        0x80070005: "access denied - the file may be read-only",
        0x80070020: "the file is in use by another program",
        0x80070002: "file not found",
        0x80070003: "path not found",
    }
    if code in known:
        return known[code]
    return (f"Windows could not write properties for this file "
            f"(error 0x{code:08X}) - this file type may not support them")


class PropertyWriteError(OSError):
    """A Windows property call failed; `code` is its unsigned HRESULT."""

    def __init__(self, hr):
        super().__init__(_hresult_message(hr))
        self.code = hr & 0xFFFFFFFF


class WindowsPropertyWriter:
    """Writes Title / Subject / Comments via the Windows property system.

    Use as a context manager (it initialises COM for the calling thread):

        with WindowsPropertyWriter() as write:
            write(r"C:\\photos\\img001.jpg", {"title": "Beach Trip"})
    """

    GPS_READWRITE = 0x2
    COINIT_APARTMENTTHREADED = 0x2

    def __init__(self):
        if not IS_WINDOWS:
            raise OSError("Writing file properties requires Windows.")
        shell32 = ctypes.WinDLL("shell32")
        self._ole32 = ole32 = ctypes.WinDLL("ole32")

        self._get_store = shell32.SHGetPropertyStoreFromParsingName
        self._get_store.argtypes = [
            ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_int,
            ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
        ]
        self._get_store.restype = ctypes.c_long

        # InitPropVariantFromString is an inline helper in a C header, not a
        # DLL export, so the string PROPVARIANT is built by hand (see
        # _string_variant) using CoTaskMemAlloc - PropVariantClear frees it.
        ole32.CoTaskMemAlloc.argtypes = [ctypes.c_size_t]
        ole32.CoTaskMemAlloc.restype = ctypes.c_void_p
        self._alloc = ole32.CoTaskMemAlloc

        self._clear_pv = ole32.PropVariantClear
        self._clear_pv.argtypes = [ctypes.POINTER(_PROPVARIANT)]
        self._clear_pv.restype = ctypes.c_long

        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        ole32.CoInitializeEx.restype = ctypes.c_long

        self._iid = _make_guid(_IID_IPROPERTYSTORE)
        self._SETVALUE = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p,
            ctypes.POINTER(_PROPERTYKEY), ctypes.POINTER(_PROPVARIANT))
        self._GETVALUE = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p,
            ctypes.POINTER(_PROPERTYKEY), ctypes.POINTER(_PROPVARIANT))
        self._COMMIT = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)
        self._RELEASE = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
        self._com_ready = False

    def __enter__(self):
        hr = self._ole32.CoInitializeEx(None, self.COINIT_APARTMENTTHREADED)
        # S_OK (0) and S_FALSE (1) both need a matching CoUninitialize; a
        # failure such as RPC_E_CHANGED_MODE just means COM is already up.
        self._com_ready = hr in (0, 1)
        return self

    def __exit__(self, *exc_info):
        if self._com_ready:
            self._ole32.CoUninitialize()
            self._com_ready = False

    @staticmethod
    def _check(hr):
        if hr < 0:
            raise PropertyWriteError(hr)

    @staticmethod
    def _method(pps, index, prototype):
        """Fetch method `index` from a COM object's vtable."""
        vtable = ctypes.cast(
            ctypes.cast(pps, ctypes.POINTER(ctypes.c_void_p))[0],
            ctypes.POINTER(ctypes.c_void_p))
        return prototype(vtable[index])

    GPS_DEFAULT = 0x0          # read-only

    def _open_store(self, path, flags):
        pps = ctypes.c_void_p()
        self._check(self._get_store(
            os.path.abspath(path), None, flags,
            ctypes.byref(self._iid), ctypes.byref(pps)))
        return pps

    def _release(self, pps):
        self._method(pps, 2, self._RELEASE)(pps)               # IUnknown::Release

    def _read_state(self, pps, key):
        """Current value of a property as (kind, text): ("string", text),
        ("empty", None) or ("other", None) for a non-text value."""
        get_value = self._method(pps, 5, self._GETVALUE)       # IPropertyStore::GetValue
        variant = _PROPVARIANT()
        hr = get_value(pps, ctypes.byref(key), ctypes.byref(variant))
        try:
            if hr < 0 or variant.vt in (0, 1):                 # VT_EMPTY / VT_NULL
                return ("empty", None)
            if variant.vt == _VT_LPWSTR and variant.data1:
                return ("string", ctypes.wstring_at(variant.data1))
            return ("other", None)
        finally:
            self._clear_pv(ctypes.byref(variant))

    def _states(self, path, names):
        """{field: state} read from a freshly opened (read-only) store, so
        what Windows actually saved is seen rather than a cached value."""
        pps = self._open_store(path, self.GPS_DEFAULT)
        try:
            return {n: self._read_state(pps, _property_key(n)) for n in names}
        finally:
            self._release(pps)

    def _write_states(self, path, wanted, optional=()):
        """Set each field in `wanted` ({field: (kind, text)}) to the given
        state, then commit once. A field in `optional` that this file type
        won't accept is skipped instead of failing the file."""
        pps = self._open_store(path, self.GPS_READWRITE)
        try:
            set_value = self._method(pps, 6, self._SETVALUE)
            commit = self._method(pps, 7, self._COMMIT)
            for name, (kind, text) in wanted.items():
                key = _property_key(name)
                variant = (_string_variant(text, self._alloc) if kind == "string"
                           else _PROPVARIANT())                # vt 0 = VT_EMPTY = clear
                try:
                    hr = set_value(pps, ctypes.byref(key), ctypes.byref(variant))
                    if name not in optional:
                        self._check(hr)
                finally:
                    self._clear_pv(ctypes.byref(variant))
            self._check(commit(pps))
        finally:
            self._release(pps)

    # "The handle is invalid" / "in use by another program": these turn up now
    # and then on a file that saves fine a moment later, so they are retried.
    RETRY_CODES = (0x80070006, 0x80070020)
    RETRY_DELAYS = (0.1, 0.5)

    def _with_retry(self, action, *args):
        for delay in self.RETRY_DELAYS:
            try:
                return action(*args)
            except PropertyWriteError as exc:
                if exc.code not in self.RETRY_CODES:
                    raise
            time.sleep(delay)
        return action(*args)

    def __call__(self, path, values):
        """Set each {field_name: text} pair on `path`.

        If every field already holds exactly that text the file isn't
        rewritten at all (committing is the slow part). Fields NOT in
        `values` must come out untouched, but some file types make Windows
        alter a related field (for example Subject when Title is written).
        So the other fields are set to their existing values in the same
        commit, which keeps it to one rewrite per file. They are checked
        afterwards and, if any still changed, put back with a second write.
        Returns True if the file was written, False if it was already up to
        date, or "restored" if that second write was needed.
        """
        before = self._with_retry(self._states, path, list(_PROPERTY_PIDS))
        wanted = {n: ("string", text) for n, text in values.items()}
        if all(before[n] == state for n, state in wanted.items()):
            return False
        others = [n for n in _PROPERTY_PIDS if n not in values]
        keep = {n: before[n] for n in others if before[n][0] != "other"}

        try:
            self._with_retry(self._write_states, path, {**wanted, **keep}, tuple(keep))
        except PropertyWriteError as exc:
            if not keep or exc.code in self.RETRY_CODES:
                raise
            # This file type may object to the extra fields: write only the
            # ones asked for, and let the check below handle the rest.
            self._with_retry(self._write_states, path, wanted)
        if not others:
            return True

        # Did Windows alter any field we were not asked to touch?
        after = self._with_retry(self._states, path, others)
        drifted = {n: state for n, state in keep.items() if after[n] != state}
        if not drifted:
            return True
        self._with_retry(self._write_states, path, drifted)
        final = self._with_retry(self._states, path, list(_PROPERTY_PIDS))
        still_wrong = [METADATA_FIELD_LABELS[n] for n in drifted if final[n] != drifted[n]]
        lost = [METADATA_FIELD_LABELS[n] for n, t in values.items()
                if final[n] != ("string", t)]
        if still_wrong or lost:
            names = ", ".join(METADATA_FIELD_LABELS[n] for n in drifted)
            raise OSError(
                f"Windows also changed {names} when {', '.join(METADATA_FIELD_LABELS[n] for n in values)} "
                "was written, and this file type links them - they could not be separated")
        return "restored"


def folder_label(dirpath):
    """The folder's NAME (not its path). A drive root like D:\\ has no name,
    so the drive itself is used."""
    p = Path(dirpath)
    return p.name or p.drive or str(p)


def _skip_metadata_file(filename):
    return filename.startswith(".") or filename.lower() in METADATA_SKIP_FILES


def apply_metadata(root, fields, preserve_mtime, dry_run, log, progress=None,
                   cancel_event=None, writer_factory=None, workers=1):
    """Copy each file's folder name into the chosen property fields.

    `fields` is a list of keys from METADATA_FIELDS. With dry_run=True
    nothing is written and no writer is needed. Otherwise `writer_factory`
    is called once per worker thread and must return a context manager that
    yields `write(path, {field: text})` (see WindowsPropertyWriter); `write`
    may return False to say the file was already up to date. Files under
    `root` (nested folders included; hidden folders/files and housekeeping
    files skipped) are written by `workers` threads at once - most of the
    time per file is spent waiting on Windows and the disk, so several in
    parallel is much faster than one at a time.

    If preserve_mtime is True, each written file's Modified date is put back
    afterwards, since Windows would otherwise bump it.

    Returns a result dict (folders, total, written, unchanged, failed,
    cancelled, failed_by_ext). Raises if a worker couldn't start at all.
    """
    field_text = ", ".join(METADATA_FIELD_LABELS[f] for f in fields)
    result = {"folders": 0, "total": 0, "written": 0, "unchanged": 0, "failed": 0,
              "restored": 0, "cancelled": False, "failed_by_ext": defaultdict(int)}
    lock = threading.Lock()
    failures_logged = [0]
    max_failures_logged = 300

    def cancelled():
        return cancel_event is not None and cancel_event.is_set()

    def process(write, path, fname, values):
        try:
            stat = os.stat(path) if preserve_mtime else None
            wrote = write(path, values)
            if wrote is not False and stat is not None:
                try:
                    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                except OSError as exc:
                    log(f"  Warning: wrote properties but couldn't restore "
                        f"modified date: {path} ({exc})")
            outcome = "unchanged" if wrote is False else "written"
            if wrote == "restored":
                with lock:
                    result["restored"] += 1
        except Exception as exc:  # noqa: BLE001 - OSError, or anything unexpected
            ext = os.path.splitext(fname)[1].lower() or "(no extension)"
            with lock:
                result["failed"] += 1
                result["failed_by_ext"][ext] += 1
                if failures_logged[0] < max_failures_logged:
                    log(f"  Failed: {path}\n      {exc}")
                    failures_logged[0] += 1
                elif failures_logged[0] == max_failures_logged:
                    log("  ... further failures not listed (see the summary below)")
                    failures_logged[0] += 1
                done = result["written"] + result["unchanged"] + result["failed"]
            if progress is not None and done % 10 == 0:
                progress(done)
            return
        with lock:
            result[outcome] += 1
            done = result["written"] + result["unchanged"] + result["failed"]
        if progress is not None and done % 10 == 0:
            progress(done)

    # ---- worker pool (real runs only) ----
    work, threads, fatal = None, [], []
    if not dry_run:
        work = queue.Queue(maxsize=max(8, workers * 8))   # bounded: don't buffer a whole archive

        def worker_main():
            got_stop = False
            try:
                with writer_factory() as write:
                    while True:
                        item = work.get()
                        if item is None:
                            got_stop = True
                            return
                        if not cancelled():
                            process(write, *item)
            except Exception as exc:  # noqa: BLE001 - e.g. couldn't initialise Windows APIs
                fatal.append(exc)
                while not got_stop:          # keep draining so the walker never blocks
                    got_stop = work.get() is None

        threads = [threading.Thread(target=worker_main, daemon=True)
                   for _ in range(max(1, workers))]
        for t in threads:
            t.start()

    # ---- walk the tree ----
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            if cancelled():
                break
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            files = sorted(f for f in filenames if not _skip_metadata_file(f))
            if not files:
                continue

            label = folder_label(dirpath)
            values = {f: label for f in fields}
            result["folders"] += 1
            result["total"] += len(files)

            if dry_run:
                log(f"{label}  -  {len(files)} file(s)  ->  {field_text}")
                if progress is not None:
                    progress(result["total"])
                continue

            for fname in files:
                if cancelled():
                    break
                work.put((os.path.join(dirpath, fname), fname, values))
    finally:
        for _ in threads:
            work.put(None)
        for t in threads:
            t.join()

    result["cancelled"] = cancelled()
    if fatal:
        raise fatal[0]
    return result


def format_metadata_summary(result, dry_run, fields):
    field_text = ", ".join(METADATA_FIELD_LABELS[f] for f in fields)
    lines = [""]
    if result["cancelled"]:
        lines.append("Cancelled before finishing.")
    if dry_run:
        lines.append(
            f"Preview complete: {result['total']} file(s) in {result['folders']} "
            f"folder(s) would have {field_text} set to their folder's name.")
        lines.append("Nothing was changed.")
    else:
        lines.append(
            f"Done. {result['written']} file(s) updated, {result.get('unchanged', 0)} "
            f"already up to date, {result['failed']} failed "
            f"(of {result['total']} file(s) in {result['folders']} folder(s)).")
        if result.get("restored"):
            lines.append(
                f"Windows also altered a field you did NOT tick on {result['restored']} "
                "file(s) while writing; the program put it back as it was.")
        if result["failed_by_ext"]:
            lines.append("Failures by file type:")
            for ext, count in sorted(result["failed_by_ext"].items(),
                                     key=lambda kv: -kv[1]):
                lines.append(f"    {ext}: {count}")
    return "\n".join(lines)


class MetadataTab(ttk.Frame):
    def __init__(self, master):
        super().__init__(master)
        add_tab_header(self, "Metadata-er")

        self.dir_var = tk.StringVar()
        # Title on by default; the others are opt-in so nothing is
        # overwritten unless the user chooses it.
        self.field_vars = {
            key: tk.BooleanVar(value=(key == "title")) for key, _ in METADATA_FIELDS
        }
        self.preserve_var = tk.BooleanVar(value=True)
        # Several files are written in parallel; this is where the speed comes from.
        self.workers_var = tk.StringVar(value=str(min(6, os.cpu_count() or 4)))
        self.status_var = tk.StringVar(value="Pick a directory, tick the fields to fill, then Preview.")

        self.queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker = None
        self._run_fields = []
        self._run_dry = True

        form = ttk.Frame(self)
        form.pack(fill="x", padx=10, pady=4)
        ttk.Label(form, text="Directory:").grid(row=0, column=0, sticky="w")
        ttk.Entry(form, textvariable=self.dir_var).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(form, text="Browse...", command=self._browse).grid(row=0, column=2)
        form.columnconfigure(1, weight=1)

        fields = ttk.LabelFrame(self, text="Copy each file's folder name into (at least one):")
        fields.pack(fill="x", padx=10, pady=6)
        for key, label in METADATA_FIELDS:
            ttk.Checkbutton(
                fields, text=label, variable=self.field_vars[key],
                command=lambda k=key: self._on_field_toggled(k),
            ).pack(side="left", padx=(10, 6), pady=6)

        opts = ttk.Frame(self)
        opts.pack(fill="x", padx=12, pady=(0, 4))
        ttk.Checkbutton(
            opts, text="Keep each file's original Modified date",
            variable=self.preserve_var,
        ).pack(side="left")
        ttk.Label(opts, text="Files processed at once:").pack(side="left", padx=(24, 4))
        ttk.Spinbox(opts, from_=1, to=16, width=4,
                    textvariable=self.workers_var).pack(side="left")

        btns = ttk.Frame(self)
        btns.pack(fill="x", padx=10, pady=4)
        self.preview_btn = ttk.Button(btns, text="Preview (dry run)",
                                      command=lambda: self._start(dry_run=True))
        self.preview_btn.pack(side="left")
        self.apply_btn = ttk.Button(btns, text="Write Metadata",
                                    command=lambda: self._start(dry_run=False))
        self.apply_btn.pack(side="left", padx=8)
        self.cancel_btn = ttk.Button(btns, text="Cancel", command=self._cancel, state="disabled")
        self.cancel_btn.pack(side="left")
        ttk.Button(btns, text="Clear Log", command=self._clear).pack(side="left", padx=8)

        self.progress = ttk.Progressbar(self, mode="indeterminate")
        self.progress.pack(fill="x", padx=10, pady=(4, 2))
        ttk.Label(self, textvariable=self.status_var, anchor="w").pack(fill="x", padx=10)

        self.log_box = scrolledtext.ScrolledText(self, wrap=tk.WORD, font=("Consolas", 10))
        self.log_box.pack(fill="both", expand=True, padx=10, pady=(4, 10))

        if not IS_WINDOWS:
            self.apply_btn.configure(state="disabled")
            self.status_var.set(
                "Writing properties needs Windows - Preview still works on this system.")

    # -- helpers ------------------------------------------------------------
    def _browse(self):
        path = choose_directory(self, "Select directory")
        if path:
            self.dir_var.set(path)

    def _clear(self):
        self.log_box.delete("1.0", tk.END)

    def _append_log(self, text):
        self.log_box.insert(tk.END, text + "\n")
        self.log_box.see(tk.END)

    def selected_fields(self):
        return [key for key, _ in METADATA_FIELDS if self.field_vars[key].get()]

    def _on_field_toggled(self, key):
        # At least one field must always stay ticked: undo an un-tick that
        # would leave none.
        if not self.selected_fields():
            self.field_vars[key].set(True)
            self.status_var.set("At least one field must stay checked.")

    # -- run lifecycle -------------------------------------------------------
    def _start(self, dry_run):
        if self.worker is not None and self.worker.is_alive():
            return
        raw = self.dir_var.get().strip()
        if not raw:
            messagebox.showwarning("No directory", "Please choose a directory first.", parent=self)
            return
        root_dir = Path(raw).expanduser()
        if not root_dir.is_dir():
            messagebox.showerror("Not found", f"'{root_dir}' is not a directory.", parent=self)
            return
        fields = self.selected_fields()
        if not fields:
            messagebox.showwarning(
                "No field selected",
                "Tick at least one of Title, Subject or Comments.", parent=self)
            return
        try:
            workers = int(self.workers_var.get())
            if not 1 <= workers <= 16:
                raise ValueError
        except ValueError:
            messagebox.showerror(
                "Invalid setting",
                "'Files processed at once' must be a whole number from 1 to 16.", parent=self)
            return
        if not dry_run:
            if not IS_WINDOWS:
                messagebox.showerror("Windows only", "Writing file properties requires Windows.", parent=self)
                return
            names = ", ".join(METADATA_FIELD_LABELS[f] for f in fields)
            if not messagebox.askyesno(
                "Confirm",
                f"This will set {names} on every file in:\n{root_dir}\n"
                "(including nested folders) to the name of the folder each file is in.\n\n"
                "Any existing value in those fields will be overwritten and this "
                "cannot be undone.\n\nTip: run Preview first, and try a copy of "
                "your files before the real archive.\n\nContinue?",
                parent=self,
            ):
                return

        self._clear()
        self._run_fields, self._run_dry = fields, dry_run
        self._append_log("Preview (nothing will be changed)" if dry_run else "Writing metadata")
        self._append_log(
            "Fields: " + ", ".join(METADATA_FIELD_LABELS[f] for f in fields) + "\n")

        self.cancel_event = threading.Event()
        self.preview_btn.configure(state="disabled")
        self.apply_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self.progress.start(12)
        self.status_var.set("Working...")

        self.worker = threading.Thread(
            target=self._worker_main,
            args=(str(root_dir), fields, self.preserve_var.get(), dry_run, workers),
            daemon=True,
        )
        self.worker.start()
        self.after(100, self._poll)

    def _worker_main(self, root, fields, preserve, dry_run, workers):
        # Runs off the main thread, so it never touches Tk directly - it only
        # drops messages on the queue for _poll to show.
        q = self.queue
        common = dict(
            log=lambda text: q.put(("log", text)),
            progress=lambda n: q.put(("status", f"{n} file(s) processed...")),
            cancel_event=self.cancel_event,
        )
        try:
            result = apply_metadata(
                root, fields, preserve, dry_run, writer_factory=WindowsPropertyWriter,
                workers=workers, **common)
            q.put(("done", result))
        except Exception as exc:  # noqa: BLE001 - surface any failure to the UI
            q.put(("error", exc))

    def _cancel(self):
        self.cancel_event.set()
        self.status_var.set("Cancelling...")

    def _poll(self):
        finished = False
        lines = []
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                if kind == "log":
                    lines.append(payload)
                elif kind == "status":
                    if not self.cancel_event.is_set():
                        self.status_var.set(payload)
                elif kind == "done":
                    lines.append(format_metadata_summary(
                        payload, self._run_dry, self._run_fields))
                    self.status_var.set("Cancelled." if payload["cancelled"] else "Done.")
                    finished = True
                elif kind == "error":
                    lines.append(f"\nError: {payload}")
                    self.status_var.set("Failed.")
                    messagebox.showerror("Error", str(payload), parent=self)
                    finished = True
        except queue.Empty:
            pass

        if lines:
            self._append_log("\n".join(lines))

        if finished:
            self.progress.stop()
            self.preview_btn.configure(state="normal")
            self.apply_btn.configure(state="normal" if IS_WINDOWS else "disabled")
            self.cancel_btn.configure(state="disabled")
        else:
            self.after(100, self._poll)


# --------------------------------------------------------------------------
# Tab 6: Master Fixer
# --------------------------------------------------------------------------
#
# The Naming Standardizer (same preview table, editable names and checks as
# its own tab) and the Metadata-er in one place. When both are ticked the
# Metadata-er runs FIRST - so each file's properties get its folder's name as
# it is now - and the chosen folder renames are made afterwards.

def log_standardizer_plan(plan, log, dry_run):
    """Write a plan from build_plan() / apply_plan() / apply_chosen_renames()
    to `log`: the current and new name of each folder that changes, with the
    fixes applied and any notes for review. Returns a dict of counts."""
    changes = [e for e in plan if e["new_name"] != e["old_name"]]
    flagged = sum(1 for e in plan if e["flags"])
    renamed = skipped = 0

    for entry in changes:
        status = entry.get("status", "")
        if dry_run:
            log(f"Current:  {entry['old_name']}")
            log(f"Proposed: {entry['new_name']}")
        elif status.startswith("Renamed"):
            renamed += 1
            log(f"Was:  {entry['old_name']}")
            log(f"Now:  {entry['new_name']}")
        else:
            skipped += 1
            log(f"Not renamed: {entry['old_name']}")
            log(f"      ({status})")
        for note in entry["notes"]:
            log(f"      fix:  {note}")
        for flag in entry["flags"]:
            log(f"      note: {flag}")
        log("")

    if not changes:
        log("No folder names need changing.")
    elif dry_run:
        log(f"{len(changes)} of {len(plan)} folder(s) would be renamed.")
    else:
        log(f"{renamed} folder(s) renamed, {skipped} not renamed "
            f"(of {len(plan)} scanned).")
    if flagged:
        log(f"{flagged} folder(s) flagged for manual review - see the notes in the table.")
    return {"changes": len(changes), "renamed": renamed, "skipped": skipped,
            "scanned": len(plan), "flagged": flagged}


def run_master_fixer(root, run_metadata, run_standardizer, fields, preserve_mtime,
                     workers, max_length, dry_run, log, progress=None,
                     cancel_event=None, writer_factory=None,
                     plan=None, ticked_paths=None, final_names=None):
    """Run the selected utilities on `root`, Metadata-er first.

    Naming Standardizer step: with `plan`, `ticked_paths` and `final_names`
    (what the user chose in the preview table) only those renames are made,
    using the names given; without them a fresh plan is built and every
    proposed rename is applied. Returns {"metadata": result or None,
    "standardizer": counts or None, "cancelled": bool}. With dry_run=True
    nothing is changed.
    """
    if not (run_metadata or run_standardizer):
        raise ValueError("Select at least one utility to run.")

    out = {"metadata": None, "standardizer": None, "cancelled": False}
    step = 0

    if run_metadata:
        step += 1
        log(f"=== Step {step}: Metadata-er ===")
        log("Fields: " + ", ".join(METADATA_FIELD_LABELS[f] for f in fields) + "\n")
        result = apply_metadata(
            root, fields, preserve_mtime, dry_run, log, progress=progress,
            cancel_event=cancel_event, writer_factory=writer_factory, workers=workers)
        log(format_metadata_summary(result, dry_run, fields))
        out["metadata"] = result
        if result["cancelled"]:
            out["cancelled"] = True
            if run_standardizer:
                log("\nCancelled - no folders were renamed.")
            return out

    if run_standardizer:
        step += 1
        if plan is not None and not dry_run:
            chosen = sum(1 for e in plan if e["old_path"] in (ticked_paths or ())
                         and final_names[e["old_path"]] != e["old_name"])
            log(f"\n=== Step {step}: Renaming folders ({chosen} selected) ===\n")
            apply_chosen_renames(plan, ticked_paths or set(), final_names)
        else:
            log(f"\n=== Step {step}: Naming Standardizer (max {max_length} characters) ===\n")
            if plan is None:
                plan = build_plan(root, max_length) if dry_run else apply_plan(root, max_length)
        out["standardizer"] = log_standardizer_plan(plan, log, dry_run)

    log("\nPreview finished - nothing was changed." if dry_run
        else "\nAll selected steps finished.")
    return out


class MasterFixerTab(RenameChecklistMixin, ttk.Frame):
    def __init__(self, master):
        super().__init__(master)
        add_tab_header(self, "Master Fixer")

        self.dir_var = tk.StringVar()
        self.meta_var = tk.BooleanVar(value=True)
        self.std_var = tk.BooleanVar(value=True)
        self.field_vars = {
            key: tk.BooleanVar(value=(key == "title")) for key, _ in METADATA_FIELDS
        }
        self.preserve_var = tk.BooleanVar(value=True)
        self.workers_var = tk.StringVar(value=str(min(6, os.cpu_count() or 4)))
        self.max_length_var = tk.StringVar(value=str(MAX_NAME_LENGTH))
        self.status_var = tk.StringVar(
            value="Pick a directory, choose what to run, then Preview.")

        self._init_checklist_state()
        self.plan_root = None        # directory the table was built for (None = no usable table)
        self._pending_preview = None  # (root, max_length) when a Preview should also build the table
        self.queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker = None
        self._run_dry = True
        self._meta_widgets = []
        self._std_widgets = []

        form = ttk.Frame(self)
        form.pack(fill="x", padx=10, pady=4)
        ttk.Label(form, text="Directory:").grid(row=0, column=0, sticky="w")
        ttk.Entry(form, textvariable=self.dir_var).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(form, text="Browse...", command=self._browse).grid(row=0, column=2)
        form.columnconfigure(1, weight=1)

        box = ttk.LabelFrame(self, text="Run (tick one or both - Metadata-er always goes first):")
        box.pack(fill="x", padx=10, pady=6)

        # --- Metadata-er ---
        ttk.Checkbutton(
            box, text="Metadata-er  -  copy each file's folder name into its properties",
            variable=self.meta_var, command=lambda: self._on_utility_toggled("meta"),
        ).pack(anchor="w", padx=8, pady=(6, 0))
        meta_row = ttk.Frame(box)
        meta_row.pack(fill="x", padx=30, pady=(2, 2))
        ttk.Label(meta_row, text="Fields:").pack(side="left")
        self._meta_widgets.append(meta_row.winfo_children()[0])
        for key, label in METADATA_FIELDS:
            cb = ttk.Checkbutton(
                meta_row, text=label, variable=self.field_vars[key],
                command=lambda k=key: self._on_field_toggled(k))
            cb.pack(side="left", padx=(10, 0))
            self._meta_widgets.append(cb)
        keep = ttk.Checkbutton(meta_row, text="Keep each file's original Modified date",
                               variable=self.preserve_var)
        keep.pack(side="left", padx=(25, 0))
        lbl = ttk.Label(meta_row, text="Files processed at once:")
        lbl.pack(side="left", padx=(20, 4))
        spin = ttk.Spinbox(meta_row, from_=1, to=16, width=4, textvariable=self.workers_var)
        spin.pack(side="left")
        self._meta_widgets += [keep, lbl, spin]

        ttk.Separator(box).pack(fill="x", padx=8, pady=2)

        # --- Naming Standardizer ---
        std_top = ttk.Frame(box)
        std_top.pack(fill="x", padx=8, pady=(4, 6))
        ttk.Checkbutton(
            std_top, text="Naming Standardizer  -  fix folder names to the naming standards",
            variable=self.std_var, command=lambda: self._on_utility_toggled("std"),
        ).pack(side="left")
        lbl2 = ttk.Label(std_top, text="Max name length:")
        lbl2.pack(side="left", padx=(25, 4))
        ent = ttk.Entry(std_top, textvariable=self.max_length_var, width=6)
        ent.pack(side="left")
        self._std_widgets += [lbl2, ent]

        btns = ttk.Frame(self)
        btns.pack(fill="x", padx=10, pady=4)
        self.preview_btn = ttk.Button(btns, text="Preview",
                                      command=lambda: self._start(dry_run=True))
        self.preview_btn.pack(side="left")
        self.run_btn = ttk.Button(btns, text="Run Master Fixer",
                                  command=lambda: self._start(dry_run=False))
        self.run_btn.pack(side="left", padx=8)
        self.cancel_btn = ttk.Button(btns, text="Cancel", command=self._cancel, state="disabled")
        self.cancel_btn.pack(side="left")
        ttk.Button(btns, text="Clear Log", command=self._clear).pack(side="left", padx=8)

        self.progress = ttk.Progressbar(self, mode="indeterminate")
        self.progress.pack(fill="x", padx=10, pady=(4, 2))
        ttk.Label(self, textvariable=self.status_var, anchor="w").pack(fill="x", padx=10)

        # Log at the bottom; the proposed-renames table takes the space above it.
        self.log_box = scrolledtext.ScrolledText(self, wrap=tk.WORD, font=("Consolas", 10), height=6)
        self.log_box.pack(side=tk.BOTTOM, fill="x", padx=10, pady=(4, 10))
        self._build_checklist_area(status_var=None, canvas_height=220)

        if not IS_WINDOWS:
            self.status_var.set(
                "Writing metadata needs Windows - Preview, and the Naming Standardizer "
                "on its own, work on this system.")

    # -- helpers ------------------------------------------------------------
    def _browse(self):
        path = choose_directory(self, "Select directory")
        if path:
            self.dir_var.set(path)

    def _clear(self):
        self.log_box.delete("1.0", tk.END)

    def _append_log(self, text):
        self.log_box.insert(tk.END, text + "\n")
        self.log_box.see(tk.END)

    def selected_fields(self):
        return [key for key, _ in METADATA_FIELDS if self.field_vars[key].get()]

    def _refresh_states(self):
        for widget in self._meta_widgets:
            widget.configure(state="normal" if self.meta_var.get() else "disabled")
        for widget in self._std_widgets:
            widget.configure(state="normal" if self.std_var.get() else "disabled")

    def _on_utility_toggled(self, which):
        # At least one utility must stay ticked: undo an un-tick that would
        # leave none.
        if not (self.meta_var.get() or self.std_var.get()):
            (self.meta_var if which == "meta" else self.std_var).set(True)
            self.status_var.set("At least one utility must stay checked.")
        self._refresh_states()

    def _on_field_toggled(self, key):
        if not self.selected_fields():
            self.field_vars[key].set(True)
            self.status_var.set("At least one metadata field must stay checked.")

    def _read_settings(self, dry_run):
        """Validate the form. Returns a settings dict, or None (after telling
        the user what is wrong)."""
        raw = self.dir_var.get().strip()
        if not raw:
            messagebox.showwarning("No directory", "Please choose a directory first.", parent=self)
            return None
        root_dir = Path(raw).expanduser()
        if not root_dir.is_dir():
            messagebox.showerror("Not found", f"'{root_dir}' is not a directory.", parent=self)
            return None

        run_meta, run_std = self.meta_var.get(), self.std_var.get()
        if not (run_meta or run_std):
            messagebox.showwarning("Nothing selected",
                                   "Tick Metadata-er, Naming Standardizer, or both.", parent=self)
            return None

        fields, workers, max_length = [], 1, MAX_NAME_LENGTH
        if run_meta:
            fields = self.selected_fields()
            if not fields:
                messagebox.showwarning("No field selected",
                                       "Tick at least one of Title, Subject or Comments.", parent=self)
                return None
            try:
                workers = int(self.workers_var.get())
                if not 1 <= workers <= 16:
                    raise ValueError
            except ValueError:
                messagebox.showerror(
                    "Invalid setting",
                    "'Files processed at once' must be a whole number from 1 to 16.", parent=self)
                return None
            if not dry_run and not IS_WINDOWS:
                messagebox.showerror("Windows only",
                                     "Writing file properties requires Windows.", parent=self)
                return None
        if run_std:
            try:
                max_length = int(self.max_length_var.get())
                if max_length <= 0:
                    raise ValueError
            except ValueError:
                messagebox.showerror("Invalid length",
                                     "Max name length must be a positive whole number.", parent=self)
                return None
        return dict(root=str(root_dir), run_meta=run_meta, run_std=run_std, fields=fields,
                    workers=workers, max_length=max_length)

    def _table_is_current(self, settings):
        """True if the table on screen was built for this directory and length."""
        return (self.plan_root is not None
                and os.path.normcase(os.path.abspath(self.plan_root))
                == os.path.normcase(os.path.abspath(settings["root"]))
                and self._plan_max_length == settings["max_length"])

    # -- run lifecycle -------------------------------------------------------
    def _start(self, dry_run):
        """Preview (dry_run=True): shows the Metadata-er preview in the log
        and the proposed renames in the table. Run (dry_run=False): runs the
        Metadata-er, then makes the renames chosen in the table."""
        if self.worker is not None and self.worker.is_alive():
            return
        s = self._read_settings(dry_run)
        if s is None:
            return

        args = dict(
            root=s["root"], run_metadata=s["run_meta"], run_standardizer=False,
            fields=s["fields"], preserve_mtime=self.preserve_var.get(),
            workers=s["workers"], max_length=s["max_length"], dry_run=dry_run,
        )

        if dry_run:
            # The table is rebuilt from scratch for this directory.
            self.clear_checklist()
            self.plan_root = None
            self._plan_max_length = s["max_length"]
            self._pending_preview = (s["root"], s["max_length"]) if s["run_std"] else None
            intro = "Preview (nothing will be changed)\n"
        else:
            choices = None
            if s["run_std"]:
                if not self._table_is_current(s):
                    messagebox.showinfo(
                        "Preview first",
                        "Click Preview first, so you can review (and edit) the proposed "
                        "folder names before anything is renamed.", parent=self)
                    return
                choices = self.collect_rename_choices()   # shows the problems, if any
                if choices is None:
                    return
                if not choices["selected"] and not s["run_meta"]:
                    messagebox.showinfo("Nothing Selected",
                                        "No proposed changes are selected.", parent=self)
                    return

            steps = []
            if s["run_meta"]:
                steps.append("Metadata-er: set " + ", ".join(METADATA_FIELD_LABELS[f] for f in s["fields"])
                             + " on every file to its folder's CURRENT name (existing values overwritten)")
            extra = ""
            if choices is not None:
                if choices["selected"]:
                    steps.append(f"Rename {len(choices['selected'])} selected folder(s)")
                    extra = self.describe_choices(choices)
                else:
                    steps.append("Rename folders: none selected - skipped")
            order = "\n".join(f"  {i}. {t}" for i, t in enumerate(steps, 1))
            if not messagebox.askyesno(
                "Confirm",
                f"This will run, in this order, on:\n{s['root']}\n(including nested folders)\n\n"
                f"{order}{extra}\n\nThis cannot be undone.\n\n"
                "Tip: try a copy of your files before the real archive.\n\n"
                "Continue?",
                parent=self,
            ):
                return
            if choices is not None and choices["selected"]:
                args.update(run_standardizer=True, plan=self.current_plan,
                            ticked_paths=choices["ticked"], final_names=choices["final_names"])
            self._pending_preview = None
            intro = "Running\n"

        self._clear()
        self._run_dry = dry_run
        self._append_log(intro)

        self.cancel_event = threading.Event()
        self.preview_btn.configure(state="disabled")
        self.run_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self.progress.start(12)
        self.status_var.set("Working...")

        self.worker = threading.Thread(target=self._worker_main, args=(args,), daemon=True)
        self.worker.start()
        self.after(100, self._poll)

    def _worker_main(self, args):
        # Off the main thread: only talks to the UI through the queue.
        q = self.queue
        try:
            if args["run_metadata"] or args["run_standardizer"]:
                result = run_master_fixer(
                    **args,
                    log=lambda text: q.put(("log", text)),
                    progress=lambda n: q.put(("status", f"{n} file(s) processed...")),
                    cancel_event=self.cancel_event,
                    writer_factory=WindowsPropertyWriter,
                )
            else:   # Preview with only the Naming Standardizer: just build the table
                result = {"metadata": None, "standardizer": None, "cancelled": False}
            pending = self._pending_preview
            if pending and args["dry_run"] and not result["cancelled"]:
                q.put(("status", "Checking folder names..."))
                q.put(("plan", (pending[0], pending[1], build_plan(pending[0], pending[1]))))
            q.put(("done", result))
        except Exception as exc:  # noqa: BLE001 - surface any failure to the UI
            q.put(("error", exc))

    def _cancel(self):
        self.cancel_event.set()
        self.status_var.set("Cancelling...")

    def _poll(self):
        finished = False
        lines = []
        done_result = None
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                if kind == "log":
                    lines.append(payload)
                elif kind == "status":
                    if not self.cancel_event.is_set():
                        self.status_var.set(payload)
                elif kind == "plan":
                    root, max_length, plan = payload
                    self.plan_root = root
                    self._plan_max_length = max_length
                    self.current_plan[:] = plan
                    self.build_checklist(plan)
                    changes = sum(1 for e in plan if e["new_name"] != e["old_name"])
                    lines.append(
                        f"Naming Standardizer: {len(plan)} folder(s) scanned, {changes} proposed "
                        "change(s) - review them in the table below, edit any names you "
                        "want, then click Run Master Fixer.")
                elif kind == "done":
                    done_result = payload
                    self.status_var.set("Cancelled." if payload["cancelled"] else "Done.")
                    finished = True
                elif kind == "error":
                    lines.append(f"\nError: {payload}")
                    self.status_var.set("Failed.")
                    messagebox.showerror("Error", str(payload), parent=self)
                    finished = True
        except queue.Empty:
            pass

        if lines:
            self._append_log("\n".join(lines))

        if finished:
            if done_result is not None and done_result["standardizer"] is not None \
                    and not self._run_dry:
                # Renames were made: show the outcome per row. The folders have
                # changed, so a fresh Preview is needed before another rename run.
                self.build_checklist(self.current_plan)
                self.plan_root = None
            self.progress.stop()
            self.preview_btn.configure(state="normal")
            self.run_btn.configure(state="normal")
            self.cancel_btn.configure(state="disabled")
        else:
            self.after(100, self._poll)


# --------------------------------------------------------------------------
# Tab 7: Useful Strings
# --------------------------------------------------------------------------

USEFUL_STRINGS_FILE = "useful_strings.txt"


def useful_strings_path():
    """Where the strings list is saved. Uses the folder the .exe (or this
    script) sits in, so the list stays put between runs."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent / USEFUL_STRINGS_FILE
    return Path(__file__).resolve().parent / USEFUL_STRINGS_FILE


def load_useful_strings():
    path = useful_strings_path()
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8")
    return [line for line in text.splitlines() if line.strip()]


def save_useful_strings(lines):
    useful_strings_path().write_text("\n".join(lines) + "\n", encoding="utf-8")


class UsefulStringsTab(ttk.Frame):
    def __init__(self, master):
        super().__init__(master)
        add_tab_header(self, "Useful Strings")

        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=10, pady=(0, 6))
        ttk.Button(bar, text="Edit List", command=self._edit_list).pack(side="left")
        ttk.Button(bar, text="Copy Selected", command=self._copy_selected).pack(
            side="left", padx=6)
        self.status = ttk.Label(bar, text="Double-click a line to copy it.")
        self.status.pack(side="left", padx=10)

        frame = ttk.Frame(self)
        frame.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        self.listbox = tk.Listbox(frame, font=("Consolas", 11), activestyle="none")
        vsb = ttk.Scrollbar(frame, orient="vertical", command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=vsb.set)
        self.listbox.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.listbox.bind("<Double-Button-1>", lambda e: self._copy_selected())

        self._refresh()

    def _refresh(self):
        self.listbox.delete(0, tk.END)
        try:
            lines = load_useful_strings()
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("Couldn't load list", str(e), parent=self)
            lines = []
        for line in lines:
            self.listbox.insert(tk.END, line)
        if not lines:
            self.status.config(text="List is empty - click Edit List to add strings.")

    def _copy_selected(self):
        sel = self.listbox.curselection()
        if not sel:
            return
        text = self.listbox.get(sel[0])
        self.clipboard_clear()
        self.clipboard_append(text)
        self.status.config(text=f"Copied: {text}")

    def _edit_list(self):
        win = tk.Toplevel(self)
        win.title("Edit Useful Strings")
        win.geometry("700x500")
        win.transient(self.winfo_toplevel())
        win.grab_set()

        ttk.Label(win, text="One string per line. Blank lines are ignored.").pack(
            anchor="w", padx=8, pady=(8, 4))
        box = scrolledtext.ScrolledText(win, wrap=tk.NONE, font=("Consolas", 11), undo=True)
        box.pack(fill="both", expand=True, padx=8)
        box.insert("1.0", "\n".join(self.listbox.get(0, tk.END)))
        box.focus_set()

        def save():
            lines = [ln.rstrip() for ln in box.get("1.0", tk.END).splitlines()]
            lines = [ln for ln in lines if ln.strip()]
            try:
                save_useful_strings(lines)
            except Exception as e:  # noqa: BLE001
                messagebox.showerror("Couldn't save list", str(e), parent=win)
                return
            win.destroy()
            self._refresh()
            self.status.config(text=f"Saved {len(lines)} string(s).")

        buttons = ttk.Frame(win)
        buttons.pack(fill="x", padx=8, pady=8)
        ttk.Button(buttons, text="Cancel", command=win.destroy).pack(side="right")
        ttk.Button(buttons, text="Save", command=save).pack(side="right", padx=6)


# --------------------------------------------------------------------------
# Main window
# --------------------------------------------------------------------------

class DirectoryToolsApp(tk.Tk):
    TABS = [
        (FileCounterTab, "File Counter"),
        (MasterFixerTab, "Master Fixer"),
        (StandardizerTab, "Naming Standardizer"),
        (TruncaterTab, "Directory Truncater"),
        (CompareTab, "Directory Compare"),
        (MetadataTab, "Metadata-er"),
        (UsefulStringsTab, "Useful Strings"),
    ]

    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        try:
            icon = find_relative(APP_ICON)
            if icon:
                self.iconbitmap(str(icon))
        except Exception:  # noqa: BLE001
            pass  # icon is optional
        self.geometry("1250x900")
        self.minsize(900, 600)

        notebook = ttk.Notebook(self)
        notebook.pack(fill="both", expand=True, padx=6, pady=6)
        for tab_cls, label in self.TABS:
            notebook.add(tab_cls(notebook), text=f"  {label}  ")


def main():
    DirectoryToolsApp().mainloop()


if __name__ == "__main__":
    main()