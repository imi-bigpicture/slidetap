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

"""What a command says when it cannot do what it was asked, and its exit codes.

A command exits with 0 when it did what it was asked, 1 when it failed or a
check found something wrong, 2 when it was called wrong (click's usage error),
and 3 when it was refused: what it was asked to change is in a state that does
not allow it, which SlideTap says by raising
:class:`~slidetap.model.NotAllowedActionError`. A command waiting for work it
queued exits with 4 when its timeout passes first, and with 130 when the wait
is stopped with Ctrl-C.
"""

from enum import IntEnum


class ExitCode(IntEnum):
    """How a command ended."""

    OK = 0
    FAILED = 1
    USAGE = 2
    REFUSED = 3
    TIMED_OUT = 4
    INTERRUPTED = 130


class CliError(Exception):
    """A command could not run, said to the person running it without a
    traceback."""

    def __init__(self, message: str, exit_code: ExitCode = ExitCode.FAILED):
        super().__init__(message)
        self.exit_code = exit_code
