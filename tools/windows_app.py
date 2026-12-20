"""Entry point used by PyInstaller for the Windows app (RiviZoneClipped.exe)."""
import multiprocessing
import sys

from studio.desktop import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
