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
import subprocess
import sys
from unittest.mock import patch

import pytest

# Commands that should never trigger a prompt_toolkit import.
BASIC_COMMANDS = [
    's3 ls',
    'configure list',
    'logs describe-log-groups',
    'ecs describe-services',
]

# Dump all thread tracebacks before the parent kills the subprocess so hangs
# report where they are stuck instead of failing with empty output.
_SUBPROCESS_TIMEOUT = 60
_FAULTHANDLER_TIMEOUT = 50

_CHECK_SCRIPT = """\
import faulthandler
import os
import sys
from unittest.mock import patch

faulthandler.dump_traceback_later({faulthandler_timeout}, exit=True)

from awscli.botocore.awsrequest import AWSResponse
from awscli.clidriver import create_clidriver

env = {{
    'AWS_DATA_PATH': os.environ.get('AWS_DATA_PATH', ''),
    'AWS_DEFAULT_REGION': 'us-east-1',
    'AWS_ACCESS_KEY_ID': 'testing',
    'AWS_SECRET_ACCESS_KEY': 'testing',
    'AWS_CONFIG_FILE': '',
    'AWS_SHARED_CREDENTIALS_FILE': '',
}}
if os.environ.get('ComSpec'):
    env['ComSpec'] = os.environ['ComSpec']

http_response = AWSResponse(None, 200, {{}}, None)

with patch('os.environ', env), \\
     patch('awscli.botocore.endpoint.Endpoint.make_request',
           return_value=(http_response, {{}})):
    driver = create_clidriver()
    try:
        driver.main({args})
    except SystemExit:
        pass
    finally:
        faulthandler.cancel_dump_traceback_later()

mods = [m for m in sys.modules if m.startswith('prompt_toolkit')]
if mods:
    print('FAIL: prompt_toolkit modules loaded: ' + ', '.join(sorted(mods)))
    sys.exit(1)
else:
    print('OK')
"""


def _decode_output(output):
    if output is None:
        return ''
    if isinstance(output, bytes):
        return output.decode('utf-8', errors='replace')
    return output


def _run_check_script(cmd, script, timeout=_SUBPROCESS_TIMEOUT):
    try:
        return subprocess.run(
            [sys.executable, '-c', script],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = _decode_output(exc.stdout)
        stderr = _decode_output(exc.stderr)
        raise AssertionError(
            f"subprocess timed out after {timeout}s for 'aws {cmd}':\n"
            f"stdout: {stdout}\nstderr: {stderr}"
        ) from exc


@pytest.mark.parametrize('cmd', BASIC_COMMANDS)
def test_prompt_toolkit_not_imported(cmd):
    # Historically prompt_toolkit has contributed to significant
    # unnecessary initialization time. This test verifies it
    # is not imported for a handful of commands for which we know
    # it is not needed.
    script = _CHECK_SCRIPT.format(
        args=repr(cmd.split()),
        faulthandler_timeout=_FAULTHANDLER_TIMEOUT,
    )
    # Since prompt_toolkit might be imported during test-running, we execute
    # the commands in a subprocess to ensure we are testing only the modules
    # loaded for the commands under test.
    # We apply a timeout to prevent the subprocess for silently stalling our
    # scripts.
    result = _run_check_script(cmd, script)
    assert result.returncode == 0, (
        f"lazy import check failed for 'aws {cmd}' "
        f"(exit code {result.returncode}):\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )


def test_check_script_enables_faulthandler_before_driver():
    assert _FAULTHANDLER_TIMEOUT < _SUBPROCESS_TIMEOUT
    script = _CHECK_SCRIPT.format(
        args=repr(['logs', 'describe-log-groups']),
        faulthandler_timeout=_FAULTHANDLER_TIMEOUT,
    )
    dump_call = (
        f'faulthandler.dump_traceback_later('
        f'{_FAULTHANDLER_TIMEOUT}, exit=True)'
    )
    assert dump_call in script
    assert script.index(dump_call) < script.index('create_clidriver')
    assert script.index(dump_call) < script.index('driver.main(')


@pytest.mark.parametrize(
    ('stdout', 'stderr', 'expected_stdout', 'expected_stderr'),
    [
        (b'partial out', b'stack trace', 'partial out', 'stack trace'),
        ('text out', 'text err', 'text out', 'text err'),
        (None, None, '', ''),
    ],
)
def test_run_check_script_timeout_includes_output(
    stdout, stderr, expected_stdout, expected_stderr
):
    exc = subprocess.TimeoutExpired(
        cmd=[sys.executable, '-c', 'pass'],
        timeout=60,
        output=stdout,
        stderr=stderr,
    )
    with patch.object(subprocess, 'run', side_effect=exc):
        with pytest.raises(AssertionError) as exc_info:
            _run_check_script('logs describe-log-groups', 'pass', timeout=60)
    message = str(exc_info.value)
    assert 'logs describe-log-groups' in message
    assert '60s' in message
    assert f'stdout: {expected_stdout}' in message
    assert f'stderr: {expected_stderr}' in message
    assert exc_info.value.__cause__ is exc


def test_faulthandler_dumps_traceback_before_timeout():
    script = (
        'import faulthandler, time\n'
        'faulthandler.dump_traceback_later(0.2, exit=True)\n'
        'time.sleep(5)\n'
    )
    result = _run_check_script('simulated hang', script, timeout=5)
    assert result.returncode != 0
    assert 'Timeout' in result.stderr
    assert 'Thread' in result.stderr
