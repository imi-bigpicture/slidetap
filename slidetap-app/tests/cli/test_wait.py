#    Copyright 2026 SECTRA AB
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

"""Waiting for queued work, on a clock that moves only when slept on."""

from collections.abc import Callable

import pytest

from slidetap.cli.errors import CliError, ExitCode
from slidetap.cli.wait import Waiter, waiter

pytestmark = pytest.mark.unittest


class Clock:
    """A clock that moves as far as is slept, recording each sleep."""

    def __init__(self):
        self.now = 100.0
        self.slept: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def running_for(times: int) -> Callable[[], bool]:
    """Says running the first ``times`` it is asked, and done after."""
    answers = iter([True] * times)
    return lambda: next(answers, False)


def test_work_already_done_is_not_waited_for(capsys: pytest.CaptureFixture[str]):
    # Arrange
    clock = Clock()

    # Act
    Waiter(sleep=clock.sleep, clock=clock.time).wait(running_for(0), "batch A")

    # Assert
    assert clock.slept == []
    assert capsys.readouterr().err == ""


def test_waits_until_the_work_is_done(capsys: pytest.CaptureFixture[str]):
    # Arrange
    clock = Clock()

    # Act
    Waiter(interval=2, sleep=clock.sleep, clock=clock.time).wait(
        running_for(3), "batch A"
    )

    # Assert
    assert clock.slept == [2, 2, 2]
    assert capsys.readouterr().err == "Waiting for batch A...\n"


def test_gives_up_at_the_timeout():
    # Arrange
    clock = Clock()

    # Act
    with pytest.raises(CliError) as raised:
        Waiter(timeout=5, interval=2, sleep=clock.sleep, clock=clock.time).wait(
            running_for(100), "batch A"
        )

    # Assert
    assert clock.slept == [2, 2, 1]
    assert raised.value.exit_code == ExitCode.TIMED_OUT
    assert str(raised.value) == (
        "Batch A is still running after 5 seconds. It goes on in the background."
    )


def test_work_done_at_the_timeout_is_done():
    # Arrange
    clock = Clock()

    # Act
    Waiter(timeout=4, interval=2, sleep=clock.sleep, clock=clock.time).wait(
        running_for(2), "batch A"
    )

    # Assert
    assert clock.slept == [2, 2]


def test_ctrl_c_stops_the_wait():
    # Arrange
    def interrupted(seconds: float) -> None:
        raise KeyboardInterrupt

    # Act
    with pytest.raises(CliError) as raised:
        Waiter(sleep=interrupted).wait(running_for(100), "project B")

    # Assert
    assert raised.value.exit_code == ExitCode.INTERRUPTED
    assert str(raised.value) == (
        "Stopped waiting. Project B goes on in the background."
    )


def test_no_waiter_without_wait():
    # Assert
    assert waiter(False, None) is None
    assert waiter(True, None) is not None


def test_a_timeout_without_wait_is_a_usage_error():
    # Act
    with pytest.raises(CliError) as raised:
        waiter(False, 5)

    # Assert
    assert raised.value.exit_code == ExitCode.USAGE
