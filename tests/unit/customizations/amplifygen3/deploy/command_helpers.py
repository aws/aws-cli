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
import urllib.error
import urllib.request
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.app.utils import (
    APP_NAME_FROM_CONFIG,
    APP_NAME_FROM_PACKAGE_JSON,
)
from awscli.customizations.amplifygen3.deploy.command import DeployCommand
from awscli.customizations.amplifygen3.deploy.uploader import SymlinkReport

APP = 'my-app'
ENV = 'preview'
DEPLOYMENT_ID = 'd-abc123'
UPLOAD_ID = 'upload-xyz'
UPLOAD_URL = 'https://s3.example.com/presigned'

# The standard npm build block emitted when no framework is detected. The
# install command reflects a directory with no package-lock.json, which is
# the case these tests exercise.
DEFAULT_BUILD_CONFIG = {
    'install': 'npm install',
    'build': 'npm run build',
    'output_directory': 'dist',
}
# The deploy block as written to amplify.jsonc (install/build/output_directory).
# node_modules is dropped by SourceUploader on every source upload, so it is
# deliberately not listed in generated configs.
DEFAULT_DEPLOY_BLOCK = dict(DEFAULT_BUILD_CONFIG)


def make_parsed_args(
    app=None,
    env=ENV,
    config='amplify.jsonc',
    logs=False,
    prebuilt=None,
    no_wait=False,
    filter=None,
    allow_destroy=False,
    yes=False,
    follow_symlinks=False,
    branch_arn=None,
    create_publishable_key=False,
    allow_install=False,
    tags=None,
):
    args = MagicMock()
    args.app = app
    args.env = env
    args.branch_arn = branch_arn
    args.config = config
    args.logs = logs
    args.prebuilt = prebuilt
    args.no_wait = no_wait
    args.filter = filter
    args.allow_destroy = allow_destroy
    args.yes = yes
    # ``deploy`` declares no ``--timeout`` flag, so a real parsed_args has no
    # such attribute and the backend-readiness wait falls back to the CI cap.
    # A bare MagicMock would instead expose a truthy Mock here, which the
    # timeout parser then chokes on -- set it to None to match production.
    args.timeout = None
    args.follow_symlinks = follow_symlinks
    # Default off, set explicitly: a bare MagicMock attribute is truthy,
    # which would make every deploy in these tests rotate the key.
    args.create_publishable_key = create_publishable_key
    # Same reason: left as a MagicMock this reads as --allow-install, so a
    # deploy that reaches the adapter offer would install without asking.
    args.allow_install = allow_install
    # The map the CLI parsed from --tags, or None when it is absent.
    args.tags = tags
    return args


def make_parsed_globals(region='us-east-1', endpoint_url=None, output=None):
    g = MagicMock()
    g.region = region
    g.endpoint_url = endpoint_url
    g.output = output
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    g.query = None
    g.color = 'off'
    return g


def make_command():
    session = MagicMock()
    # No ca_bundle, output or other config variable is set.
    session.get_config_variable.return_value = None
    session.create_client.return_value.get_caller_identity.return_value = {
        'Account': '123456789012'
    }
    cmd = DeployCommand(session)
    return cmd, session


def deployment_response(deployment_id=DEPLOYMENT_ID):
    return {'DeploymentId': deployment_id, 'Status': 'IN_PROGRESS'}


class HttpAnswer:
    """The urllib response a URL probe reads only the status of."""

    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_answers(codes_by_url, default=200):
    """An ``OpenerDirector.open`` stub answering each URL with its code.

    A code of ``None`` is no answer at all. A 3xx or higher is raised as
    ``HTTPError``, as an opener that does not follow redirects raises it.
    """

    def open_(request, *args, **kwargs):
        url = getattr(request, 'full_url', request)
        code = codes_by_url.get(url, default)
        if code is None:
            raise urllib.error.URLError('no answer')
        if code >= 300:
            raise urllib.error.HTTPError(url, code, 'x', {}, io.BytesIO())
        return HttpAnswer(code)

    return open_


def probed_urls(mock_open):
    return [
        getattr(c.args[0], 'full_url', c.args[0])
        for c in mock_open.call_args_list
    ]


class PatchContext:
    """Bundles all the patches needed for a DeployCommand._deploy call."""

    def __init__(
        self,
        app_exists=True,
        config_data=None,
        config_file_exists=True,
        upload_id=UPLOAD_ID,
        deployment_id=DEPLOYMENT_ID,
        framework_result=None,
        build_config=None,
        mock_deployer=True,
        name_source=None,
        stored_root=None,
    ):
        self.app_exists = app_exists
        # The existing app's stored RootDirectory. A --filter deploy to an
        # existing app needs the same one, or it is refused.
        self.stored_root = stored_root
        # Where the mocked resolver says the name came from: amplify.jsonc
        # when the file exists, else package.json, as the real one would.
        if name_source is None:
            name_source = (
                APP_NAME_FROM_CONFIG
                if config_file_exists
                else APP_NAME_FROM_PACKAGE_JSON
            )
        self.name_source = name_source
        self.config_data = config_data or {}
        self.config_file_exists = config_file_exists
        self.upload_id = upload_id
        self.deployment_id = deployment_id
        self.framework_result = framework_result
        self.build_config = build_config
        self._mock_deployer = mock_deployer

        self._patches = []
        self.mock_validate = None
        self.mock_resolve_name = None
        self.mock_config_writer = None
        self.mock_api_cls = None
        self.mock_api = None
        self.mock_uploader_cls = None
        self.mock_uploader = None
        self.mock_deployer_cls = None
        self.mock_deployer = None
        self.mock_log_streamer_cls = None
        self.mock_log_streamer = None

    def __enter__(self):
        def _patch(target, **kwargs):
            p = patch(target, **kwargs)
            self._patches.append(p)
            return p.start()

        # validate_aws_credentials returns the account ID that _deploy
        # reuses, so the stub must return an account string.
        self.mock_validate = _patch(
            'awscli.customizations.amplifygen3.deploy.command.validate_aws_credentials',
            return_value='123456789012',
        )
        self.mock_resolve_name = _patch(
            'awscli.customizations.amplifygen3.deploy.command.'
            'resolve_app_name_and_source',
            return_value=(APP, self.name_source),
        )

        mock_config_instance = MagicMock()
        mock_config_instance.read.return_value = self.config_data
        mock_config_cls = _patch(
            'awscli.customizations.amplifygen3.deploy.command.AmplifyConfigWriter',
            return_value=mock_config_instance,
        )
        self.mock_config_cls = mock_config_cls
        self.mock_config_writer = mock_config_instance

        self.mock_api = MagicMock()
        app = None
        if self.app_exists:
            app = {'AppName': APP}
            if self.stored_root is not None:
                app['Web'] = {
                    'BuildConfig': {'RootDirectory': self.stored_root},
                }
        self.mock_api.get_app.return_value = app
        self.mock_api.create_source_upload.return_value = {
            'uploadId': self.upload_id,
            'uploadUrl': UPLOAD_URL,
        }
        self.mock_api.create_deployment.return_value = deployment_response(
            self.deployment_id
        )
        # The leader alias record deploy reads after success: no rollout.
        self.mock_api.get_alias.return_value = {}
        self.mock_api_cls = _patch(
            'awscli.customizations.amplifygen3.deploy.command.AmplifyApiClient',
            return_value=self.mock_api,
        )

        self.mock_uploader = MagicMock()
        self.mock_uploader.upload_source.return_value = self.upload_id
        self.mock_uploader.upload_output_dir.return_value = self.upload_id
        self.mock_uploader.upload_zip.return_value = self.upload_id
        # A real uploader always carries a report; empty means no symlink
        # was skipped or followed, so deploy prints no symlink notice.
        self.mock_uploader.symlinks = SymlinkReport()
        self.mock_uploader_cls = _patch(
            'awscli.customizations.amplifygen3.deploy.command.SourceUploader',
            return_value=self.mock_uploader,
        )

        self.mock_deployer = MagicMock()
        self.mock_deployer.visit_url = None
        self.mock_deployer.wait_for_deployment.return_value = {
            'DeploymentId': self.deployment_id,
            'Status': 'SUCCEEDED',
        }
        self.mock_deployer_cls = (
            _patch(
                'awscli.customizations.amplifygen3.deploy.command.AmplifyDeployer',
                return_value=self.mock_deployer,
            )
            if self._mock_deployer
            else None
        )

        self.mock_log_streamer = MagicMock()
        self.mock_log_streamer_cls = _patch(
            'awscli.customizations.amplifygen3.deploy.command.LogStreamer',
            return_value=self.mock_log_streamer,
        )

        # _ensure_app_exists provisions IAM roles before calling
        # CreateApp (DefaultEnvironmentsConfiguration needs a role per env).
        # Stub the call so the interactive-creation tests don't touch
        # real IAM.
        self.mock_create_iam_roles = _patch(
            'awscli.customizations.amplifygen3.deploy.command.create_iam_roles',
            return_value=[
                {
                    'environment_type': 'production',
                    'role_arn': 'arn:aws:iam::111:role/prod',
                    'role_name': 'Amplify-proj-production-role-aabb0011',
                },
                {
                    'environment_type': 'preview',
                    'role_arn': 'arn:aws:iam::111:role/preview',
                    'role_name': 'Amplify-proj-preview-role-ccdd2233',
                },
            ],
        )
        # A failed CreateApp deletes the roles above; stub it so no test
        # reaches real IAM.
        self.mock_delete_iam_role = _patch(
            'awscli.customizations.amplifygen3.deploy.command.'
            'delete_iam_role_for_env',
        )

        # _ensure_app_exists detects the framework in cwd to resolve the
        # build_config passed to CreateApp. Default: no framework
        # detected, so tests don't depend on the cwd's package.json.
        # Build-config resolution (framework detection + the fallback/default
        # producers) is a single shared helper now. Pin it so tests don't
        # depend on the cwd's package.json / package-lock.json. It returns
        # (build_config, framework_result): a detected framework yields the
        # provided build_config, otherwise the standard npm default block.
        self.mock_resolve_build_config = _patch(
            'awscli.customizations.amplifygen3.deploy.command.resolve_build_config',
            return_value=(
                self.build_config
                if self.build_config is not None
                else dict(DEFAULT_BUILD_CONFIG),
                self.framework_result,
            ),
        )

        _patch(
            'awscli.customizations.amplifygen3.deploy.command.os.path.exists',
            return_value=self.config_file_exists,
        )

        # No test reaches the network: every URL the deploy probes answers
        # 200 unless a test says otherwise.
        self.mock_http_open = _patch(
            'urllib.request.OpenerDirector.open',
            side_effect=http_answers({}),
        )
        # The post-deploy security lint runs host psql against the backend;
        # its own tests are in backend/test_db.py.
        self.mock_warn_security = _patch(
            'awscli.customizations.amplifygen3.deploy.command.warn_security_findings',
        )

        return self

    def __exit__(self, *args):
        for p in reversed(self._patches):
            p.stop()
