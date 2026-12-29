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
import pytest
from review_checks.rules.process_wide_os_patch import ProcessWideOsPatch
from review_checks.testing import check_snippet

PATH = 'tests/unit/customizations/test_thing.py'
RULE_ID = 'tests-no-process-wide-os-patch'


def violations(text, path=PATH):
    return check_snippet(ProcessWideOsPatch, path, text)


@pytest.mark.parametrize(
    'call',
    [
        "mock.patch('os.lstat')",
        "mock.patch('os.stat', side_effect=OSError())",
        "patch('os.isatty', return_value=True)",
        "unittest.mock.patch('os.path.realpath')",
        "mock.patch(target='os.stat')",
        "mock.patch('awscli.customizations.s3.utils.os.stat')",
        "mock.patch(' os.lstat ')",
        "mocker.patch('os.isatty')",
        "mock.patch.object(os, 'lstat')",
        "patch.object(os.path, 'realpath')",
        "patch.object(install.os, 'stat', return_value=info)",
        "patch.object(target=os, attribute='isatty')",
        "patch.object(utils.os.path, 'realpath')",
        "mock.patch.multiple(os, stat=mock.DEFAULT)",
        "mock.patch.multiple('os', lstat=mock.DEFAULT)",
        "monkeypatch.setattr('os.isatty', lambda fd: True)",
        "monkeypatch.setattr(os, 'stat', fake_stat)",
        "monkeypatch.setattr(module.os.path, 'realpath', fake)",
        "setattr(os, 'lstat', fake)",
    ],
)
def test_flags_process_wide_patches(call):
    found = violations(f'def test_it():\n    with {call}:\n        pass\n')
    assert [(v.rule_id, v.line, v.col) for v in found] == [(RULE_ID, 2, 10)]


def test_message_names_the_function():
    (found,) = violations("mock.patch.object(utils.os, 'lstat')\n")
    assert 'os.lstat' in found.message


def test_flags_decorators():
    text = "@mock.patch('os.isatty')\ndef test_it(isatty):\n    pass\n"
    assert [v.line for v in violations(text)] == [1]


def test_flags_each_banned_name_of_patch_multiple():
    text = 'mock.patch.multiple(os, stat=a, lstat=b, getcwd=c)\n'
    found = sorted(v.message.split()[1] for v in violations(text))
    assert found == ['os.lstat', 'os.stat']


@pytest.mark.parametrize(
    'call',
    [
        # Wrappers in the module under test are the fix.
        "mock.patch.object(s3handler, '_lstat')",
        "mock.patch('awscli.customizations.s3.s3handler._lstat')",
        "patch(f'{ASK}.is_a_tty', return_value=True)",
        # Other os functions are out of scope.
        "mock.patch('os.path.islink', return_value=False)",
        "mock.patch('os.getcwd')",
        "mock.patch.object(os, 'scandir')",
        "mock.patch('os.statvfs')",
        "mock.patch('os.fstat')",
        "mock.patch('os.path.stat')",
        "mock.patch.dict(os.environ, {'stat': '1'})",
        "mock.patch.multiple(os, getcwd=mock.DEFAULT)",
        # Names that only look similar.
        "mock.patch('mypos.stat')",
        "mock.patch('chaos.lstat')",
        "mock.patch.object(pos, 'stat')",
        "mock.patch.object(self.os_mock, 'stat')",
        "mock.patch('os.stat.thing')",
        # The sys streams belong to pytest's capture, not to the process.
        "mock.patch('sys.stdout.isatty', return_value=True)",
        # Not patches.
        "os.stat(path)",
        "getattr(os, 'stat')",
        "setattr(self, 'stat', value)",
        "monkeypatch.setattr(thing, 'lstat', fake)",
        "mock.patch(target_name)",
        "mock.patch.object(os, name)",
        "mock.patch()",
        "setattr()",
    ],
)
def test_allows(call):
    assert violations(f'{call}\n') == []


def test_suppressed():
    text = (
        "with mock.patch('os.isatty'):  # review-check: allow "
        f'{RULE_ID}\n'
        '    pass\n'
    )
    assert violations(text) == []


def test_suppressed_on_the_line_before():
    text = (
        f'# review-check: allow {RULE_ID}\n'
        "@mock.patch('os.stat')\n"
        'def test_it(stat):\n'
        '    pass\n'
    )
    assert violations(text) == []


@pytest.mark.parametrize(
    'path',
    [
        'awscli/customizations/s3/s3handler.py',
        'tests/unit/customizations/notes.txt',
    ],
)
def test_out_of_scope(path):
    assert not ProcessWideOsPatch().applies_to(path)


@pytest.mark.parametrize(
    'path',
    [
        PATH,
        'tests/functional/s3/test_cp_command.py',
        'tests/integration/customizations/s3/test_plugin.py',
        'tests/unit/test_clidriver.py',
        'tests/unit/botocore/test_utils.py',
        'tests/functional/botocore/test_thing.py',
        'tests/unit/s3transfer/test_upload.py',
        'tests/functional/s3transfer/test_download.py',
    ],
)
def test_in_scope(path):
    assert ProcessWideOsPatch().applies_to(path)
