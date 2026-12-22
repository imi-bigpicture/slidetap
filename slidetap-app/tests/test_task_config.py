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

import pytest

from slidetap.config import ConfigParser, TaskConfig


@pytest.mark.unittest
class TestTaskConfig:
    def test_concurrency_of_each_queue_by_default(self):
        # Arrange
        parser = ConfigParser(config={}, env={"SLIDETAP_DBURI": "postgresql://db"})

        # Act
        config = TaskConfig.parse(parser)

        # Assert
        assert config.concurrency_of("image_processing") == 4
        assert config.concurrency_of("image_storing") == 1
        assert config.concurrency_of("metadata_import") == 2
        assert config.concurrency_of("default") == 2
        assert config.concurrency_of("own_queue") == 1

    def test_concurrency_set_for_queues(self):
        # Arrange
        parser = ConfigParser(
            config={
                "task": {
                    "concurrency": 8,
                    "queue_concurrency": {"image_storing": 3, "own_queue": 2},
                }
            },
            env={"SLIDETAP_DBURI": "postgresql://db"},
        )

        # Act
        config = TaskConfig.parse(parser)

        # Assert
        assert config.concurrency_of("image_processing") == 8
        assert config.concurrency_of("image_storing") == 3
        assert config.concurrency_of("own_queue") == 2
        assert config.concurrency_of("default") == 2
