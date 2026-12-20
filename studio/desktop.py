"""Start RiviZone Clipped like a desktop app: run the server here, then show it in its own window.

This is what the built Windows app (RiviZoneClipped.exe) runs. Run from source it does the same as
`python -m studio.launch`, but inside one process. If RiviZone Clipped is already running on the port, it
just opens the window again.
"""
import os
import sys
import threading
import time


def _open_when_ready(port: int):
    """Wait for the server to answer, then open the app window. Runs in a background thread."""
    import httpx
    from . import launch

    url = f"http://127.0.0.1:{port}/healthz"
    until = time.time() + 120
    while time.time() < until:
        try:
            if httpx.get(url, timeout=2).status_code == 200:
                launch._window(f"http://127.0.0.1:{port}/app")
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    launch._say("RiviZone Clipped didn't start. Try closing it and opening it again.")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    # The folders the shortcut was made with must be set before the settings are read.
    for flag, name in (("--data", "PEAKCUT_DATA"), ("--models", "PEAKCUT_MODELS")):
        if flag in argv[:-1]:
            os.environ[name] = argv[argv.index(flag) + 1]
    port = int(argv[argv.index("--port") + 1]) if "--port" in argv[:-1] else int(os.environ.get("PEAKCUT_PORT") or 8765)
    os.environ["PEAKCUT_PORT"] = str(port)
    os.environ.setdefault("PEAKCUT_AUTO_RELOAD", "0")
    os.environ.setdefault("PEAKCUT_UPDATE_CHECK", "0")       # a built app updates by installing a new version

    from . import config, launch

    # A windowed Windows app has nowhere to print: keep messages in a log file instead.
    if sys.stdout is None or sys.stderr is None:
        try:
            config.DATA_DIR.mkdir(parents=True, exist_ok=True)
            log = open(config.DATA_DIR / "app.log", "a", encoding="utf-8", errors="replace", buffering=1)  # noqa: SIM115
            if sys.stdout is None:
                sys.stdout = log
            if sys.stderr is None:
                sys.stderr = log
        except OSError:
            pass

    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("RiviZone.Clipped")
        except Exception:  # noqa: BLE001 - only decides which icon the taskbar groups under
            pass

    if launch._running(port):
        if "--no-window" not in argv:
            launch._window(f"http://127.0.0.1:{port}/app")
        return

    if "--no-window" not in argv:
        threading.Thread(target=_open_when_ready, args=(port,), daemon=True, name="open-window").start()
    from . import server
    server.main()
