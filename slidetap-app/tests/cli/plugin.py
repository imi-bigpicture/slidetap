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

"""The command group of an application, as the CLI tests add it by an entry
point."""

import typer

from slidetap.cli.errors import CliError
from slidetap.model import NotAllowedActionError

app = typer.Typer(no_args_is_help=True)

not_a_group = "A group the entry point names, which is no typer.Typer."


@app.command()
def hello() -> None:
    """Say hello."""
    print("Hello from the application.")


@app.command()
def fail() -> None:
    """Fail as a command says it cannot run."""
    raise CliError("Nothing to work on.")


@app.command()
def refuse() -> None:
    """Be refused by SlideTap."""
    raise NotAllowedActionError("The batch is being stored.")
