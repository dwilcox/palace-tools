from __future__ import annotations

import socket

import pytest

from palace.tools.cli import support_app


@pytest.mark.parametrize(
    "args, expected",
    [
        ([], None),
        (["--server.port=9000"], 9000),
        (["--server.port", "9001"], 9001),
        (["--server.headless", "true", "--server.port", "8501"], 8501),
    ],
)
def test_port_from_args(args: list[str], expected: int | None) -> None:
    assert support_app._port_from_args(args) == expected


def test_flag_given() -> None:
    assert support_app._flag_given(["--server.headless", "true"], "--server.headless")
    assert support_app._flag_given(["--server.headless=true"], "--server.headless")
    assert not support_app._flag_given(["--server.port=1"], "--server.headless")


def test_free_port_skips_a_port_in_use(monkeypatch: pytest.MonkeyPatch) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
        taken.bind((support_app.HOST, 0))
        taken.listen()
        busy_port = taken.getsockname()[1]
        monkeypatch.setattr(support_app, "FIRST_PORT", busy_port)

        port = support_app._free_port()

    assert busy_port < port < busy_port + support_app.PORTS_TO_TRY
