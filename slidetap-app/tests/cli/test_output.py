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

import datetime
import json

import pytest

from slidetap.cli.output import cell, print_json, print_record, print_table
from slidetap.model import Batch, BatchStatus

pytestmark = pytest.mark.unittest


class TestCell:
    @pytest.mark.parametrize(
        ["value", "expected"],
        [
            (None, "-"),
            (True, "yes"),
            (False, "no"),
            (BatchStatus.IMAGE_STORING, "image_storing"),
            (datetime.datetime(2026, 1, 2, 3, 4, 5, 6), "2026-01-02 03:04:05"),
            (12, "12"),
        ],
    )
    def test_a_value_is_written_for_reading(self, value: object, expected: str):
        # Act
        written = cell(value)

        # Assert
        assert written == expected


class TestPrintTable:
    def test_columns_are_as_wide_as_their_widest_cell(
        self, capsys: pytest.CaptureFixture[str]
    ):
        # Act
        print_table(("name", "count"), [("a long name", 1), ("short", 22)])

        # Assert
        assert capsys.readouterr().out.splitlines() == [
            "name         count",
            "a long name  1",
            "short        22",
        ]

    def test_no_rows_is_said(self, capsys: pytest.CaptureFixture[str]):
        # Act
        print_table(("name",), [])

        # Assert
        assert capsys.readouterr().out == "None.\n"


def test_a_record_has_its_names_aligned(capsys: pytest.CaptureFixture[str]):
    # Act
    print_record([("uid", 1), ("long name", None)])

    # Assert
    assert capsys.readouterr().out.splitlines() == ["uid        1", "long name  -"]


def test_json_has_the_field_names_of_the_web_api(
    batch: Batch, capsys: pytest.CaptureFixture[str]
):
    # Act
    print_json({"batches": [batch]})

    # Assert
    printed = json.loads(capsys.readouterr().out)
    assert printed["batches"][0]["projectUid"] == str(batch.project_uid)
    assert printed["batches"][0]["isDefault"] is True
