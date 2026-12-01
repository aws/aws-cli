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
import sys

FIRST_RUN_NOTICE = (
    'NOTICE:\naws amplifygen3 collects anonymous usage data (telemetry) to '
    'help improve the product and understand existing issues.\n'
    'This includes the command name, duration, exit status, Amplify API '
    'operations called, CLI and Python versions,\n'
    'OS platform, AWS region, and the location in the CLI\'s code '
    '(module, function, line) where an error occurred.\n'
    'It does NOT include your project files, command arguments, '
    'or credentials.\n'
    'To opt out, use any of the following:\n'
    "  - Run: 'aws amplifygen3 telemetry disable'\n"
    '  - Set the environment variable AWS_AMPLIFY_TELEMETRY=0\n'
    '  - Set "telemetry_enabled" to false in {config_path}\n'
    'This notice is shown only once.\n'
    '\n'
)


def print_first_run_notice(config_path: str, stream=None) -> None:
    """Write the one-time telemetry notice to stderr.

    stderr keeps the notice out of stdout so structured output (``--output
    json``) stays parseable. Write failures are swallowed: the notice must
    never change a command's outcome.
    """
    if stream is None:
        stream = sys.stderr
    try:
        stream.write(FIRST_RUN_NOTICE.format(config_path=config_path))
        stream.flush()
    except Exception:
        pass
