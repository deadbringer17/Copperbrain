from collections.abc import Callable

import pytest

from copperbrain import cli
from copperbrain.errors import CopperbrainError
from copperbrain.models import ErrorCode


def test_run_server_starts_the_transport() -> None:
    started: list[str] = []

    def load() -> Callable[[], None]:
        return lambda: started.append("stdio")

    assert cli._run_server(load) == 0
    assert started == ["stdio"]


def test_refused_startup_reports_one_actionable_line_on_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A misconfigured environment must not surface as an unexplained handshake timeout."""

    def load() -> Callable[[], None]:
        raise CopperbrainError(
            ErrorCode.INVALID_INPUT,
            "Environment variable COPPERBRAIN_ROUTING_TIMEOUT_SECONDS must be numeric",
            actionable_hint="Set it to a number of seconds or unset it.",
        )

    assert cli._run_server(load) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "invalid_input" in captured.err
    assert "Next step: Set it to a number of seconds or unset it." in captured.err
