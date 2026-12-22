# MR-File-Utilities
Utilities for managing files and directories

## Building directory_tools.exe
The source is `directory_tools.py`. From this folder, run:

    python build_exe.py

It asks whether this is a fix (2.0 -> 2.1) or a release (2.4 -> 3.0) and what
changed. Then it updates the version number shown in the app's title bar, adds
an entry to `changelog.txt`, and rebuilds `directory_tools.exe` in this folder
(close the app first). If the build fails, the version number and change log
are left as they were.

PyInstaller's working files go in `build/`, which git ignores.
