#!/usr/bin/env python3
"""
build_exe.py - build directory_tools.exe with a new version number.

    python build_exe.py            asks fix or release, and what changed
    python build_exe.py fix "What changed" ["Another change" ...]
                                   2.0 -> 2.1   (2.9 -> 2.10)
    python build_exe.py release "What changed" ["Another change" ...]
                                   2.4 -> 3.0
    python build_exe.py current    rebuild without changing the version

The version lives in directory_tools.py (APP_VERSION), and each new version
gets an entry in changelog.txt. If the build fails, the version number, the
change log and the existing .exe are left as they were.
"""

import os
import re
import shutil
import subprocess
import sys
import textwrap
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "directory_tools.py"
SPEC = ROOT / "directory_tools.spec"
EXE = ROOT / "directory_tools.exe"
CHANGELOG = ROOT / "changelog.txt"
STAGING = ROOT / "build" / "new_exe"

VERSION_RE = re.compile(rb'^(APP_VERSION = ")(\d+)\.(\d+)(")', re.MULTILINE)


def read_version(source):
    matches = VERSION_RE.findall(source)
    if len(matches) != 1:
        raise SystemExit(f'Expected one APP_VERSION = "X.Y" line in {SOURCE.name}, '
                         f"found {len(matches)}.")
    return int(matches[0][1]), int(matches[0][2])


def next_version(version, kind):
    major, minor = version
    return {"fix": (major, minor + 1),
            "release": (major + 1, 0),
            "current": (major, minor)}[kind]


def with_version(source, version):
    return VERSION_RE.sub(rb"\g<1>%d.%d\g<4>" % version, source)


def show(version):
    return "%d.%d" % version


def ask_kind(version):
    print(f"Current version: {show(version)}\n")
    print(f"  F = Fix      -> {show(next_version(version, 'fix'))}")
    print(f"  R = Release  -> {show(next_version(version, 'release'))}")
    print("  C = Cancel\n")
    while True:
        answer = input("Is this a fix or a release? [F/R/C]: ").strip().lower()
        if answer in ("f", "fix"):
            return "fix"
        if answer in ("r", "release"):
            return "release"
        if answer in ("c", "cancel"):
            return None
        print("Please type F, R or C.")


def ask_changes():
    print("\nWhat changed? One change per line; press Enter on a blank line to finish.")
    changes = []
    while True:
        line = input("  - ").strip()
        if line:
            changes.append(line)
        elif changes:
            return changes
        else:
            print("Please describe at least one change.")


def with_entry(changelog, version, changes):
    """Return the change log text with a new entry above the newest one."""
    heading = f"Version {show(version)} - {date.today().isoformat()}"
    lines = [heading, "-" * len(heading)]
    for change in changes:
        lines += textwrap.wrap(change, 74, initial_indent="- ", subsequent_indent="  ")
    entry = "\n".join(lines) + "\n\n"
    newest = re.search(r"^Version \d+\.\d+", changelog, re.MULTILINE)
    if not newest:
        raise SystemExit(f"No 'Version X.Y' entry found in {CHANGELOG.name}.")
    return changelog[:newest.start()] + entry + changelog[newest.start():]


def build():
    """Build into STAGING, then swap the finished .exe into place."""
    pyinstaller = shutil.which("pyinstaller")
    if not pyinstaller:
        raise RuntimeError("PyInstaller was not found on the PATH.")
    subprocess.run([pyinstaller, "--noconfirm", "--log-level", "WARN",
                    "--distpath", str(STAGING), str(SPEC)], cwd=ROOT, check=True)
    try:
        os.replace(STAGING / EXE.name, EXE)
    except PermissionError:
        raise RuntimeError(f"{EXE.name} is in use. Close the app and try again.") from None


def main(argv):
    original = SOURCE.read_bytes()
    version = read_version(original)

    changes = [c.strip() for c in argv[1:] if c.strip()]
    if argv and (argv[0] not in ("fix", "release", "current")
                 or (argv[0] == "current") == bool(changes)):
        raise SystemExit(__doc__)
    kind = argv[0] if argv else ask_kind(version)
    if kind is None:
        print("Cancelled - nothing changed.")
        return 1
    if kind != "current" and not changes:
        changes = ask_changes()

    new = next_version(version, kind)
    old_log = CHANGELOG.read_bytes()
    new_log = old_log
    if kind != "current":
        text = with_entry(old_log.decode("utf-8").replace("\r\n", "\n"), new, changes)
        new_log = text.replace("\n", "\r\n").encode("utf-8")
    print(f"Building version {show(new)}...")
    try:
        SOURCE.write_bytes(with_version(original, new))
        CHANGELOG.write_bytes(new_log)
        build()
    except BaseException as exc:
        SOURCE.write_bytes(original)
        CHANGELOG.write_bytes(old_log)
        print(f"\nBuild failed - version is still {show(version)}.\n{exc}")
        return 1
    print(f"Done: {EXE.name} is now version {show(new)}.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
