"""Start the support web app in the default browser."""

from __future__ import annotations

import sys
from pathlib import Path

APP_PATH = Path(__file__).parent.parent / "web" / "support_app.py"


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

    sys.argv = [
        "streamlit",
        "run",
        str(APP_PATH),
        # Only this computer can reach the app: it handles patron sign-ins.
        "--server.address=localhost",
        "--browser.gatherUsageStats=false",
        # Hide Streamlit's developer menu (Deploy, Rerun, ...).
        "--client.toolbarMode=minimal",
        *sys.argv[1:],
    ]
    sys.exit(streamlit_cli.main())


if __name__ == "__main__":
    main()
