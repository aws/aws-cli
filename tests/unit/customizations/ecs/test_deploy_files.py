# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
import os

import pytest
from botocore.session import get_session

from awscli.customizations.ecs import exceptions
from awscli.customizations.ecs.deploy import ECSDeploy


@pytest.fixture
def command():
    return ECSDeploy(get_session())


def test_file_contents_expand_user_and_vars(command, tmp_path, monkeypatch):
    (tmp_path / 'taskdef.json').write_text('{"family": "x"}')
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.setenv('ECS_TEST_DIR', str(tmp_path))
    assert command._get_file_contents('~/taskdef.json') == '{"family": "x"}'
    assert (
        command._get_file_contents('$ECS_TEST_DIR/taskdef.json')
        == '{"family": "x"}'
    )


def test_missing_file_error_names_path_as_given(command, tmp_path):
    missing = os.path.join('does-not-exist', 'taskdef.json')
    with pytest.raises(exceptions.FileLoadError) as cm:
        command._get_file_contents(missing)
    assert str(cm.value) == (
        f'Unable to load file at {missing}: [Errno 2] No such file or '
        f"directory: '{missing}'"
    )
