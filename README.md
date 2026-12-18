# MR-File-Utilities
Utilities for managing files and directories

## Building directory_tools.exe
The source is `directory_tools.py`. From this folder, run:

    pyinstaller --noconfirm --distpath . directory_tools.spec

This rebuilds `directory_tools.exe` in this folder (close the app first).
PyInstaller's working files go in `build/`, which git ignores.
