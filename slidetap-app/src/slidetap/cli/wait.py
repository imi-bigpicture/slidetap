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

"""Waiting for work a command queued, with ``--wait``.

A command that queues work returns at once unless given ``--wait``. With it,
the command asks every few seconds how the work stands until it is done, or
until ``--timeout`` seconds have passed, which exits with
:attr:`ExitCode.TIMED_OUT`. Stopping the wait with Ctrl-C exits with
:attr:`ExitCode.INTERRUPTED`. Either way the work goes on in the background.
"""

import sys
import time
from collections.abc import Callable
from typing import Annotated

import typer

from slidetap.cli.errors import CliError, ExitCode

WaitOption = Annotated[
    bool,
    typer.Option("--wait", help="Wait until the work queued is done."),
]
TimeoutOption = Annotated[
    float | None,
    typer.Option(
        "--timeout",
        min=0,
        metavar="SECONDS",
        help="With --wait, how long to wait at most. No limit if not given.",
    ),
]

INTERVAL = 2.0
"""How many seconds to wait between asking how the work stands."""


class Waiter:
    """Waits for work queued in the background, asking how it stands.

    Parameters
    ----------
    timeout: float | None
        How many seconds to wait at most, or None for no limit.
    interval: float | None
        How many seconds to wait between asking, :data:`INTERVAL` if None.
    sleep: Callable[[float], None]
        Waits the seconds given.
    clock: Callable[[], float]
        The seconds passed since some fixed time.
    """

    def __init__(
        self,
        timeout: float | None = None,
        interval: float | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._timeout = timeout
        self._interval = INTERVAL if interval is None else interval
        self._sleep = sleep
        self._clock = clock

    def wait(self, is_running: Callable[[], bool], what: str) -> None:
        """Wait until ``is_running`` says the work is done.

        Parameters
        ----------
        is_running: Callable[[], bool]
            Whether the work is still running, asked every interval.
        what: str
            What is waited for, such as "batch December", to say while waiting.

        Raises
        ------
        CliError
            If the timeout passes, or the wait is stopped with Ctrl-C, with the
            work still running.
        """
        deadline = None if self._timeout is None else self._clock() + self._timeout
        try:
            if not is_running():
                return
            print(f"Waiting for {what}...", file=sys.stderr)
            while True:
                if deadline is None:
                    self._sleep(self._interval)
                else:
                    left = deadline - self._clock()
                    if left <= 0:
                        raise CliError(
                            f"{_capitalized(what)} is still running after "
                            f"{self._timeout:g} seconds. It goes on in the background.",
                            ExitCode.TIMED_OUT,
                        )
                    self._sleep(min(self._interval, left))
                if not is_running():
                    return
        except KeyboardInterrupt:
            raise CliError(
                f"Stopped waiting. {_capitalized(what)} goes on in the background.",
                ExitCode.INTERRUPTED,
            ) from None


def _capitalized(text: str) -> str:
    return text[:1].upper() + text[1:]


def waiter(wait: bool, timeout: float | None) -> Waiter | None:
    """The waiter for a command given ``--wait``, or None without it.

    Raises
    ------
    CliError
        If given ``--timeout`` without ``--wait``.
    """
    if not wait:
        if timeout is not None:
            raise CliError("--timeout needs --wait.", ExitCode.USAGE)
        return None
    return Waiter(timeout)
