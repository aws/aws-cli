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
import io
from unittest.mock import MagicMock, patch


class CreateHappyPath:
    """Mixed into a ``TestCase``: ``_run_happy_path`` runs ``create`` with
    every dependency mocked."""

    def _run_happy_path(
        self,
        detect_framework_return=None,
        config_exists=False,
        output=None,
    ):
        """Run _run_main with all deps mocked, return captured stdout.

        With ``output`` (the global ``--output``), return ``(stdout,
        stderr)`` instead: the document, and the summary a person reads.

        ``config_exists`` drives the ``exists`` patch, selecting which of
        the two step-9 branches runs: a fresh directory writes a new
        config file, an existing one is updated in place. The summary
        names whichever happened, so both need coverage.
        """  # noqa: D401
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        session = MagicMock()
        cmd = CreateCommand(session)
        args = MagicMock()
        args.name = 'other-app'
        args.git = None
        args.git_owner = None
        args.git_branch = None
        args.config = 'amplify.jsonc'
        args.filter = None
        args.role_permissions_mode = None
        args.yes = False
        globals_ = MagicMock()
        globals_.region = 'us-east-1'
        # A bare MagicMock would make `output` and `query` truthy Mocks
        # and select structured output.
        globals_.output = output
        globals_.query = None

        patches = [
            patch(
                'awscli.customizations.amplifygen3.app.create.resolve_app_name',
                return_value='other-app',
            ),
            patch(
                'awscli.customizations.amplifygen3.app.create.validate_aws_credentials'
            ),
            patch(
                'awscli.customizations.amplifygen3.app.create.AmplifyApiClient'
            ),
            patch(
                'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
                return_value={'type': 'local'},
            ),
            patch(
                'awscli.customizations.amplifygen3.app.create.resolve_build_config',
                return_value=(
                    {
                        'install': 'npm install',
                        'build': 'npm run build',
                        'output_directory': 'dist',
                    },
                    detect_framework_return,
                ),
            ),
            patch(
                'awscli.customizations.amplifygen3.app.create.create_iam_roles',
                return_value=[],
            ),
            patch(
                'awscli.customizations.amplifygen3.app.create.AmplifyConfigWriter'
            ),
            patch(
                'awscli.customizations.amplifygen3.app.create.exists',
                return_value=config_exists,
            ),
        ]

        mocks = [p.start() for p in patches]
        mocks[2].return_value.get_app.return_value = None  # AmplifyApiClient
        mocks[6].return_value.read.return_value = {}  # AmplifyConfigWriter

        if output is not None:
            stdout, stderr = io.StringIO(), io.StringIO()
            try:
                with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
                    cmd._run_main(args, globals_)
            finally:
                for p in patches:
                    p.stop()
            return stdout.getvalue(), stderr.getvalue()

        stdout_capture = MagicMock()
        with patch('sys.stdout') as mock_stdout:
            mock_stdout.write = stdout_capture
            cmd._run_main(args, globals_)

        for p in patches:
            p.stop()

        return ''.join(call.args[0] for call in stdout_capture.call_args_list)
