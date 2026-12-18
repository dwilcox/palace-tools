"""Start the support web app and open it in the default browser."""

from __future__ import annotations

import socket
import sys
import threading
import time
import webbrowser
from collections.abc import Sequence
from pathlib import Path

APP_PATH = Path(__file__).parent.parent / "web" / "support_app.py"
HOST = "localhost"
FIRST_PORT = 8501
PORTS_TO_TRY = 20
BROWSER_WAIT_SECS = 30


def main() -> None:
    try:
        from streamlit.web import cli as streamlit_cli
    except ImportError:
        sys.exit(
            "The support app needs the 'ui' extra. Install it with:\n"
            "    pipx install 'palace-tools[ui]'\n"
            "or, from a clone of the repository:\n"
            "    uv sync --all-groups --extra ui"
        )

    extra_args = sys.argv[1:]
    port = _port_from_args(extra_args) or _free_port()
    url = f"http://{HOST}:{port}"

    # Running "headless" keeps Streamlit from asking for an email address on
    # first run, advertising things in the terminal, and touching files in the
    # user's home folder. It also stops Streamlit opening the browser, so we
    # do that ourselves, unless the caller asked for headless explicitly.
    if not _flag_given(extra_args, "--server.headless"):
        threading.Thread(
            target=_open_browser_when_ready, args=(port, url), daemon=True
        ).start()

    print(f"\n  Palace support is starting at {url}", flush=True)
    print(
        "  Keep this window open while you use it. Press Ctrl+C to stop.\n", flush=True
    )

    sys.argv = [
        "streamlit",
        "run",
        str(APP_PATH),
        f"--server.port={port}",
        # Only this computer can reach the app: it handles patron sign-ins.
        f"--server.address={HOST}",
        "--server.headless=true",
        "--server.showEmailPrompt=false",
        "--browser.gatherUsageStats=false",
        # Nobody edits the app while using it, so don't watch its files.
        "--server.fileWatcherType=none",
        # Hide Streamlit's developer menu (Deploy, Rerun, ...).
        "--client.toolbarMode=minimal",
        *extra_args,
    ]
    sys.exit(streamlit_cli.main())


def _flag_given(args: Sequence[str], flag: str) -> bool:
    return any(arg == flag or arg.startswith(f"{flag}=") for arg in args)


def _port_from_args(args: Sequence[str]) -> int | None:
    """The port passed as --server.port N or --server.port=N, if any."""
    for i, arg in enumerate(args):
        if arg.startswith("--server.port="):
            return int(arg.split("=", 1)[1])
        if arg == "--server.port" and i + 1 < len(args):
            return int(args[i + 1])
    return None


def _free_port() -> int:
    for port in range(FIRST_PORT, FIRST_PORT + PORTS_TO_TRY):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((HOST, port))
            except OSError:
                continue
            return port
    sys.exit(
        f"Ports {FIRST_PORT}-{FIRST_PORT + PORTS_TO_TRY - 1} are all in use. "
        "Close another copy of the app, or pass --server.port with a free port."
    )


def _open_browser_when_ready(port: int, url: str) -> None:
    deadline = time.monotonic() + BROWSER_WAIT_SECS
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((HOST, port), timeout=1):
                break
        except OSError:
            time.sleep(0.25)
    else:
        return  # The server didn't come up; Streamlit will have said why.
    webbrowser.open(url)


if __name__ == "__main__":
    main()
