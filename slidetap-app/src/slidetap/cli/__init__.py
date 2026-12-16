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

"""Command-line interfaces of SlideTap.

The ``slidetap`` command, in :mod:`slidetap.cli.main`, holds every command
group. :mod:`slidetap.cli.context` gives a command the services it names from
the container of the application it works on, and :mod:`slidetap.cli.change`
runs a command that writes as one transaction, rolled back unless applied.
"""
