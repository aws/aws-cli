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
import datetime
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from contextlib import ExitStack
from io import StringIO
from unittest.mock import ANY, MagicMock, call, patch

from awscli.argparser import ArgParseException
from awscli.customizations.amplifygen3.app.utils import (
    APP_NAME_FROM_ARG,
    APP_NAME_FROM_CONFIG,
    APP_NAME_FROM_DIRECTORY,
    APP_NAME_FROM_PACKAGE_JSON,
)
from awscli.customizations.amplifygen3.config import (
    AMPLIFY_BUILD_OUTPUT_DIRECTORY,
)
from awscli.customizations.amplifygen3.deploy.command import (
    _CLI_DEPLOYMENT_DESCRIPTION,
    NEW_BACKEND_DEFAULT_AUTH,
    STORED_AUTH_REPLACED,
    DeployCommand,
    DeploymentCommand,
)
from awscli.customizations.amplifygen3.deploy.deployer import (
    TRAFFIC_PROPAGATION_NOTE,
)
from awscli.customizations.amplifygen3.deploy.source import (
    resolve_deployment_source,
)
from awscli.customizations.amplifygen3.deploy.uploader import SymlinkReport
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    AmplifyThrottledError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
    SERVICE_THROTTLED_RC,
)
from awscli.customizations.amplifygen3.local._auth_config import (
    PASSWORD_SIGN_IN_OFF,
)

_APP = 'my-app'
_ENV = 'preview'
_DEPLOYMENT_ID = 'd-abc123'
_UPLOAD_ID = 'upload-xyz'
_UPLOAD_URL = 'https://s3.example.com/presigned'

# The standard npm build block emitted when no framework is detected. The
# install command reflects a directory with no package-lock.json, which is
# the case these tests exercise.
_DEFAULT_BUILD_CONFIG = {
    'install': 'npm install',
    'build': 'npm run build',
    'output_directory': 'dist',
}
# The deploy block as written to amplify.jsonc (install/build/output_directory).
# node_modules is dropped by SourceUploader on every source upload, so it is
# deliberately not listed in generated configs.
_DEFAULT_DEPLOY_BLOCK = dict(_DEFAULT_BUILD_CONFIG)


def _make_parsed_args(
    app=None,
    env=_ENV,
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


def _make_parsed_globals(region='us-east-1', endpoint_url=None, output=None):
    g = MagicMock()
    g.region = region
    g.endpoint_url = endpoint_url
    g.output = output
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    g.query = None
    g.color = 'off'
    return g


def _make_command():
    session = MagicMock()
    # No ca_bundle, output or other config variable is set.
    session.get_config_variable.return_value = None
    session.create_client.return_value.get_caller_identity.return_value = {
        'Account': '123456789012'
    }
    cmd = DeployCommand(session)
    return cmd, session


def _deployment_response(deployment_id=_DEPLOYMENT_ID):
    return {'DeploymentId': deployment_id, 'Status': 'IN_PROGRESS'}


class _HttpAnswer:
    """The urllib response a URL probe reads only the status of."""

    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _http_answers(codes_by_url, default=200):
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
        return _HttpAnswer(code)

    return open_


def _probed_urls(mock_open):
    return [
        getattr(c.args[0], 'full_url', c.args[0])
        for c in mock_open.call_args_list
    ]


class _PatchContext:
    """Bundles all the patches needed for a DeployCommand._deploy call."""

    def __init__(
        self,
        app_exists=True,
        config_data=None,
        config_file_exists=True,
        upload_id=_UPLOAD_ID,
        deployment_id=_DEPLOYMENT_ID,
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
            return_value=(_APP, self.name_source),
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
            app = {'AppName': _APP}
            if self.stored_root is not None:
                app['Web'] = {
                    'BuildConfig': {'RootDirectory': self.stored_root},
                }
        self.mock_api.get_app.return_value = app
        self.mock_api.create_source_upload.return_value = {
            'uploadId': self.upload_id,
            'uploadUrl': _UPLOAD_URL,
        }
        self.mock_api.create_deployment.return_value = _deployment_response(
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
                else dict(_DEFAULT_BUILD_CONFIG),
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
            side_effect=_http_answers({}),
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


class TestHappyPathLocalSource(unittest.TestCase):
    def test_returns_zero_on_success(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            result = cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        self.assertEqual(result, 0)

    def test_validates_credentials_first(self):
        cmd, session = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_validate.assert_called_once_with(session, ANY)

    def test_resolves_app_name_with_app_arg_and_config(self):
        cmd, _ = _make_command()
        args = _make_parsed_args(app='explicit-name', config='custom.jsonc')
        with _PatchContext() as ctx:
            cmd._deploy(args, _make_parsed_globals())
        # No --filter, so project_dir is None (resolve_app_name defaults
        # it to cwd -- unchanged from before this flag existed).
        ctx.mock_resolve_name.assert_called_once_with(
            'explicit-name', 'custom.jsonc', project_dir=None
        )

    def test_reads_config_file(self):
        cmd, _ = _make_command()
        args = _make_parsed_args(config='amplify.jsonc')
        with _PatchContext() as ctx:
            cmd._deploy(args, _make_parsed_globals())
        ctx.mock_config_writer.read.assert_called_once()

    def test_does_not_write_config_when_file_exists(self):
        cmd, _ = _make_command()
        with _PatchContext(config_file_exists=True) as ctx:
            cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_config_writer.write.assert_not_called()

    def test_writes_config_when_file_missing(self):
        # No framework detected: the deploy block is still written, using
        # the standard npm build commands.
        cmd, _ = _make_command()
        with _PatchContext(config_file_exists=False) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_config_writer.write.assert_called_once_with(
            {
                'name': _APP,
                'env': {
                    'production': {},
                    'preview': {},
                },
                'deploy': _DEFAULT_DEPLOY_BLOCK,
            }
        )

    def test_backfills_deploy_block_into_existing_config(self):
        # An existing amplify.jsonc with no deploy block gets one written,
        # rather than being left without install/build commands.
        cmd, _ = _make_command()
        with _PatchContext(
            config_file_exists=True,
            config_data={'name': _APP, 'env': {'preview': {}}},
        ) as ctx:
            with patch('sys.stderr', new_callable=StringIO):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_config_writer.update_build.assert_called_once_with(
            _DEFAULT_DEPLOY_BLOCK
        )
        # The whole file is not rewritten -- only the deploy key is merged.
        ctx.mock_config_writer.write.assert_not_called()

    def test_does_not_backfill_over_legacy_build_block(self):
        # resolve_deployment_source falls back to build.output_directory for
        # configs using the legacy top-level "build" key. Backfilling a
        # deploy block there would shadow it and change which directory
        # --prebuilt uploads, so the legacy shape is left alone.
        cmd, _ = _make_command()
        legacy = {'name': _APP, 'build': {'output_directory': 'build'}}
        with _PatchContext(config_file_exists=True, config_data=legacy) as ctx:
            with patch('sys.stderr', new_callable=StringIO):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_config_writer.update_build.assert_not_called()
        ctx.mock_config_writer.write.assert_not_called()

    def test_a_backend_with_no_deploy_block_of_an_existing_app_is_refused_unchanged(
        self,
    ):
        # Refused before anything is written: no deploy block is backfilled,
        # which would rewrite amplify.jsonc (stripping comments).
        from awscli.customizations.amplifygen3.exceptions import (
            ValidationError,
        )

        cmd, _ = _make_command()
        no_frontend = {
            'name': _APP,
            'env': {'preview': {}},
            'backend': {'Database': {'MaxMemoryGiB': 8}},
        }
        with _PatchContext(
            app_exists=True,
            config_file_exists=True,
            config_data=no_frontend,
        ) as ctx:
            with (
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
                self.assertRaises(ValidationError),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_config_writer.update_build.assert_not_called()
        ctx.mock_config_writer.write.assert_not_called()
        ctx.mock_api.create_deployment.assert_not_called()

    def test_non_dict_deploy_fails_before_creating_roles(self):
        # A non-object `deploy` value is forwarded into create_app on the
        # new-app path, so it must be rejected before create_iam_roles
        # runs rather than tracebacking after.
        from awscli.customizations.amplifygen3.exceptions import (
            ValidationError,
        )

        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=False,
            config_file_exists=True,
            config_data={'name': _APP, 'env': {}, 'deploy': 'oops'},
        ) as ctx:
            with patch('sys.stdout', new_callable=StringIO):
                with patch('sys.stderr', new_callable=StringIO):
                    with self.assertRaises(ValidationError):
                        cmd._deploy(
                            _make_parsed_args(), _make_parsed_globals()
                        )
        ctx.mock_create_iam_roles.assert_not_called()
        ctx.mock_api.create_app.assert_not_called()

    def test_does_not_backfill_when_deploy_block_present(self):
        # The common path: a config that already has a deploy block is left
        # untouched and no framework-detection warning is emitted.
        cmd, _ = _make_command()
        existing = {
            'name': _APP,
            'env': {'preview': {}},
            'deploy': {'install': 'pnpm i', 'build': 'pnpm build'},
        }
        with _PatchContext(
            config_file_exists=True, config_data=existing
        ) as ctx:
            with patch('sys.stderr', new_callable=StringIO) as mock_stderr:
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_config_writer.update_build.assert_not_called()
        ctx.mock_config_writer.write.assert_not_called()
        ctx.mock_resolve_build_config.assert_not_called()
        self.assertEqual(mock_stderr.getvalue(), '')

    def test_backfilled_deploy_block_is_visible_to_source_resolution(self):
        # resolve_deployment_source reads deploy.output_directory from the
        # in-memory config, so the backfilled block must be merged into
        # config_data -- not just written to disk.
        cmd, _ = _make_command()
        with _PatchContext(
            config_file_exists=True,
            config_data={'name': _APP, 'env': {'preview': {}}},
        ) as ctx:
            with (
                patch('sys.stderr', new_callable=StringIO),
                patch(
                    'awscli.customizations.amplifygen3.deploy.command.'
                    'resolve_deployment_source'
                ) as mock_resolve,
            ):
                mock_resolve.return_value = MagicMock(
                    type='source', value=None
                )
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        passed_config = mock_resolve.call_args.args[1]
        self.assertEqual(passed_config['deploy'], _DEFAULT_DEPLOY_BLOCK)

    def test_fresh_config_does_not_list_node_modules(self):
        # node_modules exclusion is enforced by SourceUploader on every
        # source upload, so a fresh amplify.jsonc does not list it -- writing
        # it would imply users could opt out by deleting the entry.
        cmd, _ = _make_command()
        build_config = {
            'install': 'npm install',
            'build': 'npm run build',
            'output_directory': '.amplify',
        }
        with _PatchContext(
            config_file_exists=False,
            app_exists=True,
            framework_result=('nextjs', '16.2.0'),
            build_config=build_config,
        ) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stderr', new_callable=StringIO),
                # The 'y' must not accept a real adapter install.
                patch.object(DeployCommand, '_offer_adapter_install'),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        written = ctx.mock_config_writer.write.call_args.args[0]
        self.assertEqual(written['deploy'], build_config)

    def _offers_adapter(self, output_directory):
        """The patched _offer_adapter_install, after a deploy that detects
        Astro and builds to *output_directory*."""
        cmd, _ = _make_command()
        build_config = {
            'install': 'npm ci',
            'build': 'npm run build',
            'output_directory': output_directory,
        }
        with (
            _PatchContext(
                config_file_exists=False,
                framework_result=('astro', (5,)),
                build_config=build_config,
            ),
            patch.object(DeployCommand, '_offer_adapter_install') as offer,
        ):
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        return offer

    def test_offers_the_adapter_for_a_build_that_writes_amplify(self):
        self.assertTrue(self._offers_adapter('.amplify').called)

    def test_a_static_build_is_not_offered_the_adapter(self):
        # A static Astro site deploys dist, which Astro writes on its own.
        self.assertFalse(self._offers_adapter('dist').called)

    def test_offers_the_adapter_the_framework_name_and_its_version(self):
        # _select_build_config hands back detection's (name, version) pair,
        # and _offer_adapter_install keys CONFIGURED_ADAPTERS by name: while
        # the pair itself was passed through, the lookup missed and every
        # offer returned silently, for all three adapters. So assert the
        # arguments, not just that the call happened.
        offer = self._offers_adapter('.amplify')
        offer.assert_called_once_with('astro', '.', False, (5,))

    _NEXTJS_PNPM_BUILD = {
        'install': 'pnpm install --frozen-lockfile',
        'build': 'pnpm exec adapter-nextjs',
        'output_directory': '.amplify',
    }

    def _pnpm_step_after(self, parsed_args=None, offer=None, **context):
        """The patched pnpm_allow_builds_step and what deploy wrote to
        stderr, after a deploy set up by *context* (see _PatchContext).
        *offer* stands in for the adapter offer."""
        cmd, _ = _make_command()
        stderr = StringIO()
        with (
            _PatchContext(**context),
            # The 'y' must not accept a real adapter install.
            patch.object(
                DeployCommand, '_offer_adapter_install', side_effect=offer
            ),
            patch(
                'awscli.customizations.amplifygen3.deploy.command'
                '.pnpm_allow_builds_step',
                return_value='<pnpm step>\n',
            ) as step,
        ):
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new=stderr),
            ):
                cmd._deploy(
                    parsed_args or _make_parsed_args(), _make_parsed_globals()
                )
        return step, stderr.getvalue()

    def test_a_first_deploy_prints_the_pnpm_step_create_prints(self):
        # Installing the Next.js adapter brings esbuild, whose install
        # script pnpm 11+ blocks, so a first deploy says what create says.
        step, written = self._pnpm_step_after(
            config_file_exists=False,
            framework_result=('nextjs', (16, 2, 0)),
            build_config=self._NEXTJS_PNPM_BUILD,
        )
        step.assert_called_once_with('nextjs')
        self.assertIn('<pnpm step>', written)

    def test_the_pnpm_step_comes_before_the_adapter_steps(self):
        # pnpm 11+ writes the adapter to package.json and the lock file and
        # then fails its install on a blocked build script, so the install
        # step the offer prints only works once allowBuilds is set.
        def offer(*args):
            sys.stderr.write('<adapter steps>\n')

        _, written = self._pnpm_step_after(
            offer=offer,
            config_file_exists=False,
            framework_result=('nextjs', (16, 2, 0)),
            build_config=self._NEXTJS_PNPM_BUILD,
        )
        self.assertLess(
            written.index('<pnpm step>'), written.index('<adapter steps>')
        )

    def test_a_static_build_still_gets_the_pnpm_step(self):
        # Not an adapter concern: a framework's own dependencies can need
        # their install scripts too, which is why create prints it outside
        # the adapter branch.
        step, written = self._pnpm_step_after(
            config_file_exists=False,
            framework_result=('astro', (5,)),
            build_config={
                'install': 'pnpm install --frozen-lockfile',
                'build': 'pnpm build',
                'output_directory': 'dist',
            },
        )
        step.assert_called_once_with('astro')
        self.assertIn('<pnpm step>', written)

    def test_a_configured_deploy_block_is_not_told_again(self):
        # No detection on this path, so an app already set up does not see
        # the step on every deploy.
        step, written = self._pnpm_step_after(
            config_file_exists=True,
            config_data={'name': _APP, 'deploy': self._NEXTJS_PNPM_BUILD},
        )
        step.assert_not_called()
        self.assertNotIn('<pnpm step>', written)

    def test_a_prebuilt_deploy_is_not_told(self):
        # --prebuilt uploads built output: the service runs no install. A
        # deploy that creates the app still detects the framework, for the
        # CreateApp build config, so this is the case the check is for.
        with tempfile.TemporaryDirectory() as site:
            step, written = self._pnpm_step_after(
                parsed_args=_make_parsed_args(prebuilt=site),
                app_exists=False,
                config_file_exists=False,
                framework_result=('nextjs', (16, 2, 0)),
                build_config=self._NEXTJS_PNPM_BUILD,
            )
        step.assert_not_called()
        self.assertNotIn('<pnpm step>', written)

    def test_defers_url_announcement_when_not_available_up_front(self):
        # When the up-front summary can't resolve a URL (first deploy),
        # print_deployment_summary returns False and the waiter is asked
        # to announce the URL after the deployment completes.
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            ctx.mock_deployer.print_deployment_summary.return_value = False
            cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        _, kwargs = ctx.mock_deployer.wait_for_deployment.call_args
        self.assertTrue(kwargs['announce_url'])

    def test_suppresses_final_announcement_when_shown_up_front(self):
        # When the up-front summary already showed a usable URL, the
        # waiter must not print the summary again.
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            ctx.mock_deployer.print_deployment_summary.return_value = True
            cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        _, kwargs = ctx.mock_deployer.wait_for_deployment.call_args
        self.assertFalse(kwargs['announce_url'])

    def test_checks_app_existence(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_api.get_app.assert_called_once_with(_APP)

    def test_uploads_source_when_no_prebuilt_flag(self):
        # No --prebuilt flag means the source-upload path is taken.
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            with patch('sys.stderr', new_callable=StringIO):
                cmd._deploy(
                    _make_parsed_args(prebuilt=None), _make_parsed_globals()
                )
        ctx.mock_uploader.upload_source.assert_called_once_with(
            output_directory='dist',
            config_path='amplify.jsonc',
            config_arcname='amplify.jsonc',
            email_templates_dir=None,
        )

    def test_creates_deployment_with_upload_id(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_api.create_deployment.assert_called_once_with(
            _APP,
            _ENV,
            {
                'ManualUploadSource': {
                    'SourceUploadId': _UPLOAD_ID,
                    'SourceType': 'SOURCE_CODE',
                }
            },
            _CLI_DEPLOYMENT_DESCRIPTION,
            branch_arn=None,
            publishable_key_action=None,
            tags=None,
        )

    def test_waits_for_deployment(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        # _deploy must thread parsed_args.env into the waiter so it can
        # call GetAlias against the right environment.
        ctx.mock_deployer.wait_for_deployment.assert_called_once_with(
            _APP,
            _DEPLOYMENT_ID,
            environment=_ENV,
            announce_url=False,
        )

    def test_threads_env_into_wait_for_deployment(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(
                _make_parsed_args(env='production'),
                _make_parsed_globals(),
            )
        _, kwargs = ctx.mock_deployer.wait_for_deployment.call_args
        self.assertEqual(kwargs.get('environment'), 'production')

    def test_does_not_start_log_streamer_without_logs_flag(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(_make_parsed_args(logs=False), _make_parsed_globals())
        ctx.mock_log_streamer_cls.assert_not_called()

    def test_reprints_summary_after_streamer_stops_with_logs(self):
        # With --logs the up-front URL summary scrolls out of view behind
        # the build output, so the resolved summary must be printed again
        # once the stream has stopped -- keeping the URLs the last thing on
        # screen. The reprint uses the deployment returned by the waiter.
        cmd, _ = _make_command()
        final_deployment = {
            'DeploymentId': _DEPLOYMENT_ID,
            'Status': 'SUCCEEDED',
        }
        with _PatchContext() as ctx:
            ctx.mock_deployer.wait_for_deployment.return_value = (
                final_deployment
            )
            cmd._deploy(_make_parsed_args(logs=True), _make_parsed_globals())
        # Called once up front (pending_ok=True) and once after the stream
        # stops.
        self.assertEqual(
            ctx.mock_deployer.print_deployment_summary.call_count, 2
        )
        reprint_args, _ = (
            ctx.mock_deployer.print_deployment_summary.call_args_list[-1]
        )
        self.assertIs(reprint_args[0], final_deployment)

    def test_reprint_happens_after_streamer_stops(self):
        # The reprint must come after the streamer is stopped, otherwise
        # trailing log lines would bury the URLs again.
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            order = []
            ctx.mock_log_streamer.stop.side_effect = lambda: order.append(
                'stop'
            )
            ctx.mock_deployer.print_deployment_summary.side_effect = (
                lambda *a, **k: order.append('summary') or True
            )
            cmd._deploy(_make_parsed_args(logs=True), _make_parsed_globals())
        # First 'summary' is the up-front announcement, then 'stop', then
        # the final reprint.
        self.assertEqual(order, ['summary', 'stop', 'summary'])

    def test_suppresses_waiter_announcement_when_logs_enabled(self):
        # Even on the first deploy (URL not ready up front), the waiter must
        # not announce when --logs is set; the reprint after the stream
        # stops handles it instead.
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            ctx.mock_deployer.print_deployment_summary.return_value = False
            cmd._deploy(_make_parsed_args(logs=True), _make_parsed_globals())
        _, kwargs = ctx.mock_deployer.wait_for_deployment.call_args
        self.assertFalse(kwargs['announce_url'])

    def test_does_not_reprint_summary_without_logs(self):
        # Without --logs the summary is printed only once (up front); the
        # waiter handles any end-of-deploy announcement, so _deploy must not
        # add an extra reprint.
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(_make_parsed_args(logs=False), _make_parsed_globals())
        self.assertEqual(
            ctx.mock_deployer.print_deployment_summary.call_count, 1
        )


class TestNewAppAutoCreation(unittest.TestCase):
    """Deploy provisions a missing app inline, without asking.

    An app named by the caller that does not exist yet is created as part
    of the deploy rather than being turned into a question. The one
    question, asked only with no amplify.jsonc and no --app, is covered by
    TestInferredAppNameConfirmation.
    """

    _EXPECTED_ROLE_ARNS = [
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
    ]

    def test_prompts_user_when_app_not_found(self):
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO) as mock_stdout,
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
                self.assertTrue(
                    len(mock_stdout.getvalue()) > 0,
                    'Expected prompt output to stdout',
                )
        ctx.mock_api.create_app.assert_called_once_with(
            _APP,
            role_arns=self._EXPECTED_ROLE_ARNS,
            build_config=_DEFAULT_DEPLOY_BLOCK,
            backend_config=None,
            tags=None,
        )

    def test_resolved_backend_config_forwarded_to_create_app(self):
        """When the existing amplify.jsonc carries a ``backend`` section, an
        inline deploy-time create asks for a backend with ``{}``: the
        section's ``auth`` and ``database`` are per-environment settings the
        service reads from the deployed amplify.jsonc, and the
        app-level shape has no member for them."""
        backend = {
            'auth': {'trustedOrigins': ['https://example.com']},
            'database': {'maxBackendCapacityUnits': 16},
        }
        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=False,
            config_file_exists=True,
            config_data={
                'name': _APP,
                'deploy': _DEFAULT_DEPLOY_BLOCK,
                'backend': backend,
            },
        ) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        self.assertEqual(
            ctx.mock_api.create_app.call_args.kwargs['backend_config'], {}
        )

    def test_a_backend_with_no_deploy_block_is_refused_before_the_app_is_created(
        self,
    ):
        """A backend and no web frontend (backend, no deploy) is not supported
        at launch: refused before roles, the app, the file or the upload."""
        from awscli.customizations.amplifygen3.exceptions import (
            ValidationError,
        )

        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=False,
            config_file_exists=True,
            config_data={'name': _APP, 'env': {}, 'backend': {'database': {}}},
        ) as ctx:
            with (
                patch('sys.stdout', new_callable=StringIO),
                self.assertRaises(ValidationError) as caught,
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        self.assertEqual(caught.exception.code, 'FRONTEND_REQUIRED')
        self.assertIn('every app needs a web frontend', str(caught.exception))
        self.assertIn('--prebuilt', caught.exception.hint)
        ctx.mock_create_iam_roles.assert_not_called()
        ctx.mock_api.create_app.assert_not_called()
        ctx.mock_config_writer.write.assert_not_called()
        ctx.mock_api.create_source_upload.assert_not_called()

    def _refusal(self, config, **args):
        from awscli.customizations.amplifygen3.exceptions import (
            ValidationError,
        )

        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=False, config_file_exists=True, config_data=config
        ) as ctx:
            with (
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
                self.assertRaises(ValidationError) as caught,
            ):
                cmd._deploy(_make_parsed_args(**args), _make_parsed_globals())
        ctx.mock_create_iam_roles.assert_not_called()
        ctx.mock_api.create_app.assert_not_called()
        return caught.exception

    def test_a_bare_prebuilt_is_refused_too(self):
        # A bare --prebuilt ('') uploads deploy.output_directory, which a
        # config with no deploy block cannot have.
        error = self._refusal({'name': _APP, 'backend': {}}, prebuilt='')
        self.assertEqual(error.code, 'FRONTEND_REQUIRED')

    def test_an_empty_deploy_block_is_refused_and_named(self):
        error = self._refusal({'name': _APP, 'backend': {}, 'deploy': {}})
        self.assertEqual(error.code, 'FRONTEND_REQUIRED')
        self.assertIn("no (or an empty) 'deploy' block", str(error))

    def test_a_legacy_build_block_is_a_frontend_build(self):
        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=True,
            config_file_exists=True,
            config_data={
                'name': _APP,
                'backend': {},
                'build': {'output_directory': 'dist'},
            },
        ) as ctx:
            with (
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_api.create_deployment.assert_called_once()

    def test_a_prebuilt_upload_is_the_frontend_so_is_not_refused(self):
        with tempfile.TemporaryDirectory() as site:
            cmd, _ = _make_command()
            with _PatchContext(
                app_exists=True,
                config_file_exists=True,
                config_data={'name': _APP, 'backend': {}},
            ) as ctx:
                with (
                    patch('sys.stdout', new_callable=StringIO),
                    patch('sys.stderr', new_callable=StringIO),
                ):
                    result = cmd._deploy(
                        _make_parsed_args(prebuilt=site),
                        _make_parsed_globals(),
                    )
        self.assertEqual(result, 0)
        ctx.mock_api.create_deployment.assert_called_once()

    def test_creates_app_on_yes_answer(self):
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False) as ctx:
            with (
                patch('builtins.input', return_value='Y'),
                patch('sys.stdout', new_callable=StringIO),
            ):
                result = cmd._deploy(
                    _make_parsed_args(), _make_parsed_globals()
                )
        self.assertEqual(result, 0)
        ctx.mock_api.create_app.assert_called_once_with(
            _APP,
            role_arns=self._EXPECTED_ROLE_ARNS,
            build_config=_DEFAULT_DEPLOY_BLOCK,
            backend_config=None,
            tags=None,
        )

    def test_passes_detected_framework_build_config_to_create_app(self):
        """When a framework is detected in cwd, CreateApp must be called
        with the matching build_config so that subsequent source deploys
        don't fail with 'This app does not have a build configuration.'"""
        cmd, _ = _make_command()
        detected = {
            'install': 'npm ci',
            'output_directory': '.amplify',
            'build': 'npx @aws-amplifygen3/adapter-nextjs',
        }
        with _PatchContext(
            app_exists=False,
            framework_result=('nextjs', (14, 2, 35)),
            build_config=detected,
        ) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                # The 'y' must not accept a real adapter install.
                patch.object(DeployCommand, '_offer_adapter_install'),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        # The detected config is forwarded to CreateApp verbatim.
        ctx.mock_api.create_app.assert_called_once_with(
            _APP,
            role_arns=self._EXPECTED_ROLE_ARNS,
            build_config=detected,
            backend_config=None,
            tags=None,
        )

    def test_uses_default_build_block_when_no_framework_detected(self):
        """When no framework is detected, CreateApp is still called with
        the standard npm build block -- never a null BuildConfig, which would
        make later source-code deploys fail. (The 'no framework' warning is
        emitted by resolve_build_config; see test_framework.)"""
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_api.create_app.assert_called_once_with(
            _APP,
            role_arns=self._EXPECTED_ROLE_ARNS,
            build_config=_DEFAULT_DEPLOY_BLOCK,
            backend_config=None,
            tags=None,
        )

    def test_falls_back_to_package_json_build_config_when_no_framework(self):
        """An npm project without a supported framework uses the
        package.json fallback block rather than the empty-directory
        default."""
        cmd, _ = _make_command()
        fallback = {
            'install': 'npm ci',
            'build': 'npm run build',
            'output_directory': 'dist',
        }
        with _PatchContext(
            config_file_exists=False, build_config=fallback
        ) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        written = ctx.mock_config_writer.write.call_args.args[0]
        self.assertEqual(written['deploy'], fallback)

    def test_existing_deploy_block_is_sent_to_create_app(self):
        """A configured deploy block is authoritative: CreateApp gets the
        user's commands, not freshly auto-detected ones."""
        cmd, _ = _make_command()
        configured = {
            'install': 'pnpm install --frozen-lockfile',
            'build': 'pnpm turbo build',
            'output_directory': 'apps/web/out',
        }
        with _PatchContext(
            app_exists=False,
            config_file_exists=True,
            config_data={'name': _APP, 'deploy': configured},
        ) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_api.create_app.assert_called_once_with(
            _APP,
            role_arns=self._EXPECTED_ROLE_ARNS,
            build_config=configured,
            backend_config=None,
            tags=None,
        )
        # Nothing was re-detected, so no framework warning is emitted.
        ctx.mock_resolve_build_config.assert_not_called()

    def test_deploy_block_without_output_directory_gets_the_detected_one(self):
        """A deploy block with no output_directory is sent to CreateApp with
        the detected framework's folder (here the Next.js adapter's), not a
        fixed one."""
        cmd, _ = _make_command()
        configured = {'install': 'pnpm i', 'build': 'pnpm build'}
        with (
            _PatchContext(
                app_exists=False,
                config_file_exists=True,
                config_data={'name': _APP, 'deploy': configured},
            ) as ctx,
            patch(
                'awscli.customizations.amplifygen3.framework.detect_framework',
                return_value=('nextjs', (16,)),
            ),
        ):
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        sent = ctx.mock_api.create_app.call_args.kwargs['build_config']
        self.assertEqual(
            sent.get('output_directory'),
            AMPLIFY_BUILD_OUTPUT_DIRECTORY,
            "'amplifygen3 deploy' sent the deploy block without "
            "output_directory, so CreateApp got api.create_app's fallback "
            "instead of the app's folder",
        )
        self.assertEqual(sent['build'], 'pnpm build')

    def test_a_partial_deploy_block_is_detected_in_the_filter_folder(self):
        """When 'amplifygen3 deploy' creates the app, the missing build
        settings are detected in the --filter folder."""
        cmd, _ = _make_command()
        configured = {'install': 'pnpm i', 'build': 'pnpm build'}
        with (
            _PatchContext(
                app_exists=False,
                config_file_exists=True,
                config_data={'name': _APP, 'deploy': configured},
            ) as ctx,
            patch(
                'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
                return_value=True,
            ),
            patch(
                'awscli.customizations.amplifygen3.framework.resolve_build_config',
                return_value=(
                    {
                        'install': 'pnpm i',
                        'build': 'pnpm build',
                        'output_directory': AMPLIFY_BUILD_OUTPUT_DIRECTORY,
                    },
                    None,
                ),
            ) as resolve,
        ):
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(
                    _make_parsed_args(filter='apps/www'),
                    _make_parsed_globals(),
                )
        resolve.assert_called_once_with(
            'apps/www',
            static_site=True,
            notice=False,
        )
        sent = ctx.mock_api.create_app.call_args.kwargs['build_config']
        self.assertEqual(
            sent['output_directory'], AMPLIFY_BUILD_OUTPUT_DIRECTORY
        )
        self.assertEqual(sent['root_directory'], 'apps/www')

    def test_legacy_build_block_is_not_forwarded_as_a_build_config(self):
        """A legacy top-level "build" block only carries output_directory, so
        it is not a BuildConfig. Forwarding it verbatim would leave
        install/build unset and fall back to api.create_app's hardcoded
        'npm ci', which ignores the lock-file rule. CreateApp gets a
        fully resolved config instead."""
        cmd, _ = _make_command()
        existing = {'name': _APP, 'build': {'output_directory': 'build'}}
        with _PatchContext(
            app_exists=False,
            config_file_exists=True,
            config_data=existing,
        ) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        build_config = ctx.mock_api.create_app.call_args.kwargs['build_config']
        self.assertEqual(build_config, _DEFAULT_DEPLOY_BLOCK)
        self.assertIn('install', build_config)
        self.assertIn('build', build_config)

    def test_legacy_build_block_is_left_in_place_for_the_upload(self):
        # No deploy key is injected next to the legacy block, so
        # build.output_directory still governs --prebuilt -- and, for a
        # source deploy, which directory is dropped from the upload.
        cmd, _ = _make_command()
        existing = {'name': _APP, 'build': {'output_directory': 'build'}}
        with _PatchContext(
            app_exists=False,
            config_file_exists=True,
            config_data=existing,
        ) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_uploader.upload_source.assert_called_once_with(
            output_directory='build',
            config_path='amplify.jsonc',
            config_arcname='amplify.jsonc',
            email_templates_dir=None,
        )
        ctx.mock_config_writer.write.assert_not_called()
        ctx.mock_config_writer.update_build.assert_not_called()

    def test_does_not_write_config_when_app_does_not_exist(self):
        """Deploying against a not-yet-created app must not write an
        amplify.jsonc -- that is `aws amplifygen3 create`'s job -- while the build
        config still reaches CreateApp."""
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False, config_file_exists=False) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_config_writer.write.assert_not_called()
        ctx.mock_config_writer.update_build.assert_not_called()
        ctx.mock_api.create_app.assert_called_once_with(
            _APP,
            role_arns=self._EXPECTED_ROLE_ARNS,
            build_config=_DEFAULT_DEPLOY_BLOCK,
            backend_config=None,
            tags=None,
        )

    def test_does_not_backfill_existing_config_when_app_is_new(self):
        # Same rule for an existing amplify.jsonc that has no deploy block:
        # no local write happens while the app is being created.
        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=False,
            config_file_exists=True,
            config_data={'name': _APP, 'env': {'preview': {}}},
        ) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_config_writer.write.assert_not_called()
        ctx.mock_config_writer.update_build.assert_not_called()

    def test_writes_no_config_on_the_new_app_path(self):
        # Unchanged by the removal of the prompt: when the app does not
        # exist, config authoring stays with ``amplifygen3 create`` and
        # deploy writes no amplify.jsonc. The build config still reaches
        # CreateApp, it just is not persisted locally. The branch is
        # an ``if need_new_app / elif need_fresh_config``, so the two
        # are mutually exclusive.
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False, config_file_exists=False) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                rc = cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        self.assertEqual(rc, 0)
        ctx.mock_config_writer.write.assert_not_called()
        ctx.mock_config_writer.update_build.assert_not_called()
        # ...but the app itself was created.
        ctx.mock_api.create_app.assert_called_once()

    def test_provisions_iam_roles_before_create_app(self):
        """CreateApp requires a role per environment in
        DefaultEnvironmentsConfiguration. The deploy prompt path must call
        create_iam_roles first and pass the resulting list of role ARNs to
        CreateApp."""
        cmd, session = _make_command()
        with _PatchContext(app_exists=False) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
            ):
                cmd._deploy(
                    _make_parsed_args(),
                    _make_parsed_globals(region='eu-west-1'),
                )
        ctx.mock_create_iam_roles.assert_called_once_with(
            session,
            _APP,
            region_name='eu-west-1',
            account_id='123456789012',
            parsed_globals=ANY,
            tags=None,
        )
        # The role_arns kwarg to CreateApp is exactly what create_iam_roles
        # returned — no filtering or truncation.
        _, kwargs = ctx.mock_api.create_app.call_args
        self.assertEqual(kwargs.get('role_arns'), self._EXPECTED_ROLE_ARNS)
        self.assertGreaterEqual(len(kwargs.get('role_arns', [])), 2)

    def test_creates_app_on_empty_enter(self):
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False) as ctx:
            with (
                patch('builtins.input', return_value=''),
                patch('sys.stdout', new_callable=StringIO),
            ):
                result = cmd._deploy(
                    _make_parsed_args(), _make_parsed_globals()
                )
        self.assertEqual(result, 0)
        ctx.mock_api.create_app.assert_called_once()

    def test_never_reads_stdin(self):
        # With an amplify.jsonc naming the app, creation is unconditional,
        # so nothing may block on stdin. A stray read would hang a piped
        # invocation.
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False):
            with (
                patch('builtins.input') as mock_input,
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        mock_input.assert_not_called()

    def test_creates_app_without_being_asked(self):
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False) as ctx:
            with (
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                rc = cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        self.assertEqual(rc, 0)
        ctx.mock_create_iam_roles.assert_called_once()
        ctx.mock_api.create_app.assert_called_once()

    def test_closed_stdin_does_not_fail_the_deploy(self):
        # The old EOFError branch turned a piped/closed stdin into an
        # AmplifyError. Nothing reads stdin now, so it is irrelevant.
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False) as ctx:
            with (
                patch('builtins.input', side_effect=EOFError),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                rc = cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        self.assertEqual(rc, 0)
        ctx.mock_api.create_app.assert_called_once()

    def test_announces_the_creation_with_app_name_and_account_id(self):
        # Not a prompt, but the creation must still be visible: it
        # provisions real IAM roles and an app.
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False):
            with (
                patch('sys.stdout', new_callable=StringIO) as mock_stdout,
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        output = mock_stdout.getvalue()
        self.assertIn(_APP, output)
        self.assertIn('123456789012', output)
        self.assertNotIn('Would you like to create', output)


class TestCIModeCreatesApp(unittest.TestCase):
    """CI mode takes the same create-if-absent path as an interactive run.

    The outcome does not depend on how the command was invoked. That
    matters most for agents: ``base._enable_ci_for_agentic_caller``
    defaults ``CI=true`` for agentic callers, so an agent-driven deploy
    provisions a new app this way.
    """

    def test_creates_app_in_ci_mode(self):
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False) as ctx:
            with (
                patch.dict(os.environ, {'CI': 'true'}),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                rc = cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        self.assertEqual(rc, 0)
        ctx.mock_api.create_app.assert_called_once()

    def test_does_not_raise_in_ci_mode_when_app_not_found(self):
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False):
            with (
                patch.dict(os.environ, {'CI': 'true'}),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                # Must not raise.
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())

    def test_never_reads_stdin_in_ci_mode(self):
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False):
            with (
                patch.dict(os.environ, {'CI': 'true'}),
                patch('builtins.input') as mock_input,
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        mock_input.assert_not_called()


class TestDeployingToAppLine(unittest.TestCase):
    """Every deploy prints the app it deploys to as its first line."""

    def _first_line(self, reply=None, yes=True, **ctx_kwargs):
        cmd, _ = _make_command()
        buf = StringIO()
        input_patch = (
            patch('builtins.input', return_value=reply)
            if reply is not None
            else patch('builtins.input')
        )
        # One buffer for both streams, so the line is first across them.
        with (
            _PatchContext(**ctx_kwargs),
            input_patch,
            patch('sys.stdout', buf),
            patch('sys.stderr', buf),
        ):
            cmd._deploy(_make_parsed_args(yes=yes), _make_parsed_globals())
        return buf.getvalue().splitlines()[0]

    def test_first_line_with_a_config_file(self):
        self.assertEqual(self._first_line(), f'Deploying to App "{_APP}"')

    def test_first_line_for_a_new_app(self):
        self.assertEqual(
            self._first_line(app_exists=False),
            f'Deploying to App "{_APP}"',
        )

    def test_first_line_comes_before_the_name_prompt(self):
        self.assertEqual(
            self._first_line(reply='y', yes=False, config_file_exists=False),
            f'Deploying to App "{_APP}"',
        )


_GIT_APP = {
    'AppName': _APP,
    'SourceConfig': {
        'GitHubSource': {'RepositoryUrl': 'https://github.com/acme/app'}
    },
}


class TestGitTrackedProductionWarning(unittest.TestCase):
    """A production deploy that is not the tracked branch's files says so.

    The environment builds commits; ``deploy`` uploads the local files. The
    note is advice: it goes to stderr before anything is uploaded and never
    stops or changes the deploy.
    """

    def _deploy(
        self,
        *,
        env='production',
        env_type='PRODUCTION',
        app=_GIT_APP,
        tree=('feature', 2),
        prebuilt=None,
        env_error=None,
    ):
        cmd, _ = _make_command()
        stderr = StringIO()
        with ExitStack() as stack:
            ctx = stack.enter_context(_PatchContext())
            state = stack.enter_context(
                patch(
                    'awscli.customizations.amplifygen3.deploy.git_tracking.'
                    'working_tree_state',
                    return_value=tree,
                )
            )
            stack.enter_context(patch('sys.stdout', StringIO()))
            stack.enter_context(patch('sys.stderr', stderr))
            if prebuilt is not None:
                stack.enter_context(
                    patch(
                        'awscli.customizations.amplifygen3.deploy.source.'
                        'os.path.isfile',
                        return_value=True,
                    )
                )
                stack.enter_context(
                    patch(
                        'awscli.customizations.amplifygen3.deploy.source.'
                        'os.path.abspath',
                        return_value='/abs/build.zip',
                    )
                )
            ctx.mock_api.get_app.return_value = app
            if env_error is not None:
                ctx.mock_api.get_environment.side_effect = env_error
            else:
                ctx.mock_api.get_environment.return_value = {
                    'EnvironmentName': env,
                    'Type': env_type,
                    'SourceConfig': {
                        'GitSource': {'BranchMatchPatterns': ['main']}
                    },
                }
            # What had been said when the upload began.
            before_upload = []
            ctx.mock_uploader.upload_source.side_effect = (
                lambda *a, **k: before_upload.append(stderr.getvalue())
                or ctx.upload_id
            )
            rc = cmd._deploy(
                _make_parsed_args(env=env, prebuilt=prebuilt, yes=True),
                _make_parsed_globals(),
            )
        return rc, ctx, state, stderr.getvalue(), before_upload

    def test_a_dirty_production_deploy_is_warned_about(self):
        rc, ctx, _, err, _ = self._deploy()
        self.assertEqual(rc, 0)
        self.assertIn(
            "Warning: environment 'production' tracks branch 'main' via git; "
            'this deploy uses your local working-tree files '
            "(on branch 'feature', not 'main'; 2 uncommitted changes).\n",
            err,
        )
        ctx.mock_api.create_deployment.assert_called_once()

    def test_the_warning_comes_before_the_upload(self):
        _, ctx, _, _, before_upload = self._deploy()
        self.assertEqual(len(before_upload), 1)
        self.assertIn('tracks branch', before_upload[0])

    def test_a_clean_tree_on_the_tracked_branch_is_not_warned_about(self):
        rc, _, _, err, _ = self._deploy(tree=('main', 0))
        self.assertEqual(rc, 0)
        self.assertNotIn('tracks branch', err)

    def test_a_preview_deploy_is_not_warned_about_and_git_is_not_run(self):
        rc, _, state, err, _ = self._deploy(env='preview', env_type='PREVIEW')
        self.assertEqual(rc, 0)
        state.assert_not_called()
        self.assertNotIn('tracks branch', err)

    def test_an_app_without_a_repository_reads_nothing_extra(self):
        rc, ctx, state, err, _ = self._deploy(app={'AppName': _APP})
        self.assertEqual(rc, 0)
        ctx.mock_api.get_environment.assert_not_called()
        state.assert_not_called()
        self.assertNotIn('tracks branch', err)

    def test_a_prebuilt_deploy_uploads_output_not_the_working_tree(self):
        rc, ctx, state, err, _ = self._deploy(prebuilt='build.zip')
        self.assertEqual(rc, 0)
        ctx.mock_api.get_environment.assert_not_called()
        state.assert_not_called()
        self.assertNotIn('tracks branch', err)

    def test_an_unreadable_environment_does_not_stop_the_deploy(self):
        rc, ctx, _, err, _ = self._deploy(env_error=AmplifyError('denied'))
        self.assertEqual(rc, 0)
        self.assertNotIn('tracks branch', err)
        ctx.mock_api.create_deployment.assert_called_once()

    def test_git_that_cannot_be_read_does_not_stop_the_deploy(self):
        rc, ctx, _, err, _ = self._deploy(tree=None)
        self.assertEqual(rc, 0)
        self.assertNotIn('tracks branch', err)
        ctx.mock_api.create_deployment.assert_called_once()


class TestInferredAppNameConfirmation(unittest.TestCase):
    """With no amplify.jsonc and no --app, the deploy says where the app
    name came from (package.json or the directory name) and asks before it
    deploys, whether or not the app exists yet."""

    def _deploy(self, reply='y', args=None, environ=None, **ctx_kwargs):
        ctx_kwargs.setdefault('config_file_exists', False)
        cmd, _ = _make_command()
        stdout, stderr = StringIO(), StringIO()
        input_patch = (
            patch('builtins.input', side_effect=reply)
            if isinstance(reply, type)
            else patch('builtins.input', return_value=reply)
        )
        # patch.dict only adds to os.environ, so clear CI here rather than
        # rely on conftest: an exported CI=true would skip the prompt.
        env = {'CI': ''}
        env.update(environ or {})
        with (
            _PatchContext(**ctx_kwargs) as ctx,
            patch.dict(os.environ, env),
            input_patch as mock_input,
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
        ):
            rc = cmd._deploy(
                args or _make_parsed_args(),
                _make_parsed_globals(),
            )
        return rc, ctx, cmd, mock_input, stdout.getvalue(), stderr.getvalue()

    def test_asks_and_names_package_json_for_an_existing_app(self):
        rc, ctx, _, mock_input, _, stderr = self._deploy(
            name_source=APP_NAME_FROM_PACKAGE_JSON,
        )
        self.assertEqual(rc, 0)
        mock_input.assert_called_once()
        self.assertEqual(
            stderr,
            'App name is taken from the "name" field in package.json.\n'
            '\n'
            f'Deploy to app "{_APP}"? [Y/n]: ',
        )
        ctx.mock_api.create_deployment.assert_called_once()

    def test_asks_and_names_the_directory(self):
        _, ctx, _, mock_input, _, stderr = self._deploy(
            name_source=APP_NAME_FROM_DIRECTORY,
        )
        mock_input.assert_called_once()
        self.assertIn(
            'App name is taken from the name of the current directory.\n',
            stderr,
        )
        ctx.mock_api.create_deployment.assert_called_once()

    def test_asks_for_a_new_app_too_and_says_it_is_created(self):
        rc, ctx, _, mock_input, _, stderr = self._deploy(app_exists=False)
        self.assertEqual(rc, 0)
        mock_input.assert_called_once()
        self.assertIn(
            f'App "{_APP}" does not exist yet, so this deploy creates it. '
            'App name is taken from the "name" field in package.json.\n'
            '\n'
            f'Deploy to app "{_APP}"? [Y/n]: ',
            stderr,
        )
        ctx.mock_api.create_app.assert_called_once()
        ctx.mock_api.create_deployment.assert_called_once()

    def test_a_bare_enter_accepts(self):
        _, ctx, _, _, _, _ = self._deploy(reply='')
        ctx.mock_api.create_deployment.assert_called_once()

    def _assert_nothing_done(self, ctx):
        ctx.mock_create_iam_roles.assert_not_called()
        ctx.mock_api.create_app.assert_not_called()
        ctx.mock_config_writer.write.assert_not_called()
        ctx.mock_config_writer.update_build.assert_not_called()
        ctx.mock_uploader.upload_source.assert_not_called()
        ctx.mock_api.create_deployment.assert_not_called()

    def test_declining_for_a_new_app_creates_and_deploys_nothing(self):
        rc, ctx, cmd, _, stdout, _ = self._deploy(
            reply='n',
            app_exists=False,
        )
        self.assertEqual(rc, 0)
        self._assert_nothing_done(ctx)
        self.assertIn(
            f'Deploy cancelled: nothing was deployed to app "{_APP}".',
            stdout,
        )
        self.assertIn('pass --app or set "name" in amplify.jsonc', stdout)
        self.assertEqual(cmd._result['Deployed'], False)
        self.assertEqual(cmd._result['AppName'], _APP)

    def test_declined_new_app_output(self):
        # stdout and stderr share one buffer, as on a terminal. The typed
        # answer and its newline are echoed by the terminal, not the CLI,
        # so they are absent here.
        cmd, _ = _make_command()
        buf = StringIO()
        with (
            _PatchContext(app_exists=False, config_file_exists=False),
            patch.dict(os.environ, {'CI': ''}),
            patch('builtins.input', return_value='n'),
            patch('sys.stdout', buf),
            patch('sys.stderr', buf),
        ):
            cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        self.assertEqual(
            buf.getvalue(),
            f'Deploying to App "{_APP}"\n'
            f'App "{_APP}" does not exist yet, so this deploy creates it. '
            'App name is taken from the "name" field in package.json.\n'
            '\n'
            f'Deploy to app "{_APP}"? [Y/n]: '
            f'Deploy cancelled: nothing was deployed to app "{_APP}". To '
            'deploy to another app, pass --app or set "name" in '
            'amplify.jsonc.\n',
        )

    def test_declining_for_an_existing_app_writes_and_deploys_nothing(self):
        rc, ctx, _, _, _, _ = self._deploy(reply='n')
        self.assertEqual(rc, 0)
        self._assert_nothing_done(ctx)

    def test_closed_stdin_declines(self):
        rc, ctx, _, _, _, _ = self._deploy(reply=EOFError, app_exists=False)
        self.assertEqual(rc, 0)
        self._assert_nothing_done(ctx)

    def _headless_error(self, app_exists):
        cmd, _ = _make_command()
        stdout = StringIO()
        with (
            _PatchContext(
                app_exists=app_exists,
                config_file_exists=False,
            ) as ctx,
            patch.dict(os.environ, {'CI': 'true'}),
            patch('builtins.input') as mock_input,
            patch('sys.stdout', stdout),
            patch('sys.stderr', new_callable=StringIO),
            self.assertRaises(ValidationError) as caught,
        ):
            cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        mock_input.assert_not_called()
        self._assert_nothing_done(ctx)
        self.assertEqual(stdout.getvalue(), f'Deploying to App "{_APP}"\n')
        return caught.exception

    def test_headless_without_yes_fails_before_anything_is_done(self):
        error = self._headless_error(app_exists=False)
        self.assertEqual(error.code, 'APP_NAME_NOT_CONFIRMED')
        self.assertEqual(
            str(error),
            f'Not deploying to app "{_APP}": with no amplify.jsonc and no '
            '--app, its name is taken from the "name" field in '
            'package.json, and a headless session (CI is set) cannot ask '
            f'you to confirm it. App "{_APP}" does not exist yet, so the '
            'deploy would create it. Nothing was deployed.',
        )
        self.assertEqual(
            error.hint,
            f'Pass --app {_APP} or --yes/-y to deploy to it, or --app <name> '
            'to deploy to another app.',
        )

    def test_headless_error_for_an_existing_app_says_nothing_of_creating(
        self,
    ):
        error = self._headless_error(app_exists=True)
        self.assertNotIn('does not exist yet', str(error))
        self.assertIn(
            'cannot ask you to confirm it. Nothing was deployed.', str(error)
        )

    def test_headless_with_yes_deploys_without_asking(self):
        _, ctx, _, mock_input, stdout, stderr = self._deploy(
            args=_make_parsed_args(yes=True),
            app_exists=False,
            environ={'CI': 'true'},
        )
        mock_input.assert_not_called()
        self.assertIn(f'Deploying to App "{_APP}"', stdout)
        self.assertNotIn('--yes has no effect', stderr)
        ctx.mock_api.create_app.assert_called_once()
        ctx.mock_api.create_deployment.assert_called_once()

    def test_headless_with_app_flag_deploys_without_asking(self):
        _, ctx, _, mock_input, _, _ = self._deploy(
            args=_make_parsed_args(app=_APP),
            app_exists=False,
            environ={'CI': 'true'},
            name_source=APP_NAME_FROM_ARG,
        )
        mock_input.assert_not_called()
        ctx.mock_api.create_deployment.assert_called_once()

    def test_yes_confirms_without_asking_interactively(self):
        _, ctx, _, mock_input, _, stderr = self._deploy(
            args=_make_parsed_args(yes=True),
        )
        mock_input.assert_not_called()
        self.assertNotIn('Deploy to app', stderr)
        self.assertNotIn('--yes has no effect', stderr)
        ctx.mock_api.create_deployment.assert_called_once()

    def test_app_flag_is_not_asked_about(self):
        _, ctx, _, mock_input, _, _ = self._deploy(
            args=_make_parsed_args(app=_APP),
            app_exists=False,
            name_source=APP_NAME_FROM_ARG,
        )
        mock_input.assert_not_called()
        ctx.mock_api.create_app.assert_called_once()

    def test_a_config_file_without_a_name_is_not_asked_about(self):
        # The file exists, so the prompt's condition (no amplify.jsonc)
        # does not hold, wherever the name came from.
        _, ctx, _, mock_input, _, _ = self._deploy(
            config_file_exists=True,
            config_data={'env': {}, 'deploy': _DEFAULT_DEPLOY_BLOCK},
            name_source=APP_NAME_FROM_PACKAGE_JSON,
        )
        mock_input.assert_not_called()
        ctx.mock_api.create_deployment.assert_called_once()

    def test_names_the_package_json_in_the_filter_dir(self):
        with patch(
            'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
            return_value=True,
        ):
            _, _, _, _, _, stderr = self._deploy(
                args=_make_parsed_args(filter='apps/www'),
                name_source=APP_NAME_FROM_PACKAGE_JSON,
                stored_root='apps/www',
            )
        self.assertIn(
            'App name is taken from the "name" field in '
            'apps/www/package.json.',
            stderr,
        )

    def test_names_the_filter_directory(self):
        with patch(
            'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
            return_value=True,
        ):
            _, _, _, _, _, stderr = self._deploy(
                args=_make_parsed_args(filter='apps/www'),
                name_source=APP_NAME_FROM_DIRECTORY,
                stored_root='apps/www',
            )
        self.assertIn(
            'App name is taken from the name of directory apps/www.',
            stderr,
        )

    def test_filter_dot_reads_as_the_current_directory(self):
        # resolve_filter keeps a bare '.', which must not print as
        # "directory ." or "./package.json".
        cases = (
            (
                APP_NAME_FROM_DIRECTORY,
                'App name is taken from the name of the current directory.\n',
            ),
            (
                APP_NAME_FROM_PACKAGE_JSON,
                'App name is taken from the "name" field in package.json.\n',
            ),
        )
        for name_source, expected in cases:
            with self.subTest(name_source=name_source):
                _, _, _, _, _, stderr = self._deploy(
                    args=_make_parsed_args(filter='.'),
                    name_source=name_source,
                )
                self.assertIn(expected, stderr)

    def test_an_invalid_new_app_name_is_refused_before_asking(self):
        cmd, _ = _make_command()
        with (
            _PatchContext(
                app_exists=False,
                config_file_exists=False,
                name_source=APP_NAME_FROM_DIRECTORY,
            ) as ctx,
            patch('builtins.input') as mock_input,
            patch('sys.stdout', new_callable=StringIO),
            patch('sys.stderr', new_callable=StringIO),
        ):
            ctx.mock_resolve_name.return_value = (
                'MyApp',
                APP_NAME_FROM_DIRECTORY,
            )
            with self.assertRaises(ValidationError):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        mock_input.assert_not_called()
        ctx.mock_api.create_app.assert_not_called()


class TestPrebuiltNoValue(unittest.TestCase):
    def test_calls_upload_output_dir_when_prebuilt_is_empty_string(self):
        config_data = {'deploy': {'output_directory': 'dist'}}
        cmd, _ = _make_command()
        with (
            _PatchContext(config_data=config_data) as ctx,
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.isdir',
                return_value=True,
            ),
        ):
            cmd._deploy(_make_parsed_args(prebuilt=''), _make_parsed_globals())
        ctx.mock_uploader.upload_output_dir.assert_called_once_with(
            'dist',
            'amplify.jsonc',
            migrations_dir=None,
            email_templates_dir=None,
        )

    def test_does_not_call_upload_source_when_prebuilt_empty(self):
        config_data = {'deploy': {'output_directory': 'dist'}}
        cmd, _ = _make_command()
        with (
            _PatchContext(config_data=config_data) as ctx,
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.isdir',
                return_value=True,
            ),
        ):
            cmd._deploy(_make_parsed_args(prebuilt=''), _make_parsed_globals())
        ctx.mock_uploader.upload_source.assert_not_called()

    def test_creates_deployment_with_upload_id_from_output_dir(self):
        config_data = {'deploy': {'output_directory': 'dist'}}
        cmd, _ = _make_command()
        with (
            _PatchContext(config_data=config_data) as ctx,
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.isdir',
                return_value=True,
            ),
        ):
            cmd._deploy(_make_parsed_args(prebuilt=''), _make_parsed_globals())
        ctx.mock_api.create_deployment.assert_called_once_with(
            _APP,
            _ENV,
            {
                'ManualUploadSource': {
                    'SourceUploadId': _UPLOAD_ID,
                    'SourceType': 'PREBUILT_ARTIFACT',
                }
            },
            _CLI_DEPLOYMENT_DESCRIPTION,
            branch_arn=None,
            publishable_key_action=None,
            tags=None,
        )

    def test_falls_back_to_build_output_directory(self):
        config_data = {'build': {'output_directory': 'build'}}
        cmd, _ = _make_command()
        with (
            _PatchContext(config_data=config_data) as ctx,
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.isdir',
                return_value=True,
            ),
        ):
            cmd._deploy(_make_parsed_args(prebuilt=''), _make_parsed_globals())
        ctx.mock_uploader.upload_output_dir.assert_called_once_with(
            'build',
            'amplify.jsonc',
            migrations_dir=None,
            email_templates_dir=None,
        )


class TestPrebuiltMigrationsDir(unittest.TestCase):
    """A prebuilt directory upload carries a backend app's migrations folder."""

    def _deploy(
        self,
        config_data,
        prebuilt='',
        cloud_backend='READY',
        missing_dirs=(os.path.join('dist', 'migrations'),),
    ):
        """Deploy with *config_data* as amplify.jsonc, against an app whose
        stored backend status is *cloud_backend* (None: no backend). Every
        folder exists except those in *missing_dirs*; by default the output
        has no migrations folder of its own. Returns the context, with the
        stderr text as ``ctx.stderr``."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        if prebuilt == '':
            for folder in (
                'dist',
                'migrations',
                os.path.join('dist', 'migrations'),
            ):
                if folder not in missing_dirs:
                    os.makedirs(folder, exist_ok=True)

        cmd, _ = _make_command()
        app = {'AppName': _APP}
        if cloud_backend:
            app['Backend'] = {'Status': cloud_backend}
        with _PatchContext(config_data=config_data) as ctx:
            ctx.mock_api.get_app.return_value = app
            with (
                patch(
                    'awscli.customizations.amplifygen3.deploy.source.os.path.isfile',
                    return_value=True,
                ),
                patch(
                    'awscli.customizations.amplifygen3.deploy.source.os.path.abspath',
                    return_value='/abs/out.zip',
                ),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO) as err,
            ):
                cmd._deploy(
                    _make_parsed_args(prebuilt=prebuilt),
                    _make_parsed_globals(),
                )
        ctx.stderr = err.getvalue()
        return ctx

    def test_backend_app_passes_the_migrations_folder(self):
        ctx = self._deploy(
            {
                'name': _APP,
                'deploy': {'output_directory': 'dist'},
                'backend': {},
            }
        )
        ctx.mock_uploader.upload_output_dir.assert_called_once_with(
            'dist',
            'amplify.jsonc',
            migrations_dir='migrations',
            email_templates_dir='email-templates',
        )
        self.assertNotIn('is not uploaded', ctx.stderr)

    def test_frontend_app_passes_no_migrations_folder(self):
        ctx = self._deploy(
            {'name': _APP, 'deploy': {'output_directory': 'dist'}},
            cloud_backend=None,
        )
        ctx.mock_uploader.upload_output_dir.assert_called_once_with(
            'dist',
            'amplify.jsonc',
            migrations_dir=None,
            email_templates_dir=None,
        )
        self.assertNotIn('is not uploaded', ctx.stderr)

    def test_kept_backend_the_file_drops_sends_no_migrations_and_warns(self):
        """amplify.jsonc declares no backend, but the app keeps one (no
        --allow-destroy): the file decides, and the skip is not silent."""
        ctx = self._deploy(
            {
                'name': _APP,
                'deploy': {'output_directory': 'dist'},
            }
        )
        ctx.mock_uploader.upload_output_dir.assert_called_once_with(
            'dist',
            'amplify.jsonc',
            migrations_dir=None,
            email_templates_dir=None,
        )
        self.assertIn(
            'has a backend but amplify.jsonc declares none', ctx.stderr
        )
        self.assertIn(
            'Warning: migrations/ is not uploaded, because amplify.jsonc '
            'declares no backend, so this deploy applies none of its '
            'migrations. Add the backend block back to apply them.',
            ctx.stderr,
        )

    def test_kept_backend_without_a_migrations_folder_does_not_warn(self):
        ctx = self._deploy(
            {'name': _APP, 'deploy': {'output_directory': 'dist'}},
            missing_dirs=('migrations', os.path.join('dist', 'migrations')),
        )
        self.assertNotIn('is not uploaded', ctx.stderr)

    def test_kept_backend_with_migrations_in_the_output_does_not_warn(self):
        """The output's own migrations/ is uploaded with it, so nothing is
        left out."""
        ctx = self._deploy(
            {'name': _APP, 'deploy': {'output_directory': 'dist'}},
            missing_dirs=(),
        )
        self.assertNotIn('is not uploaded', ctx.stderr)

    def test_zip_is_uploaded_as_it_is(self):
        ctx = self._deploy(
            {'name': _APP, 'backend': {}},
            prebuilt='out.zip',
        )
        ctx.mock_uploader.upload_zip.assert_called_once_with('/abs/out.zip')
        ctx.mock_uploader.upload_output_dir.assert_not_called()

    def test_migrations_folder_sits_beside_the_config_file(self):
        self.assertEqual(
            DeployCommand._prebuilt_migrations_dir(
                {'backend': {}}, os.path.join('apps', 'web', 'amplify.jsonc')
            ),
            os.path.join('apps', 'web', 'migrations'),
        )

    def test_no_config_means_no_migrations_folder(self):
        self.assertIsNone(
            DeployCommand._prebuilt_migrations_dir(None, 'amplify.jsonc')
        )


class TestEmailTemplatesDir(unittest.TestCase):
    """deploy uploads a backend's email-templates/ beside the config file, and
    refuses before uploading when the service would refuse a template."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.config = os.path.join(self._tmp.name, 'amplify.jsonc')
        self.dir = os.path.join(self._tmp.name, 'email-templates')

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, name, body):
        os.makedirs(self.dir, exist_ok=True)
        with open(os.path.join(self.dir, name), 'w', encoding='utf-8') as f:
            f.write(body)

    def test_a_backend_s_valid_templates_are_uploaded(self):
        self._write('verification.html', '{{confirmationUrl}}')
        self.assertEqual(
            DeployCommand._email_templates_dir({'backend': {}}, self.config),
            self.dir,
        )

    def test_a_frontend_only_app_uploads_none(self):
        self._write('verification.html', '{{confirmationUrl}}')
        self.assertIsNone(DeployCommand._email_templates_dir({}, self.config))

    def test_a_backend_without_the_folder_still_claims_the_archive_root(self):
        # The upload then leaves any other email-templates/ out of the root.
        self.assertEqual(
            DeployCommand._email_templates_dir({'backend': {}}, self.config),
            self.dir,
        )

    def test_a_backend_s_prebuilt_output_may_not_have_its_own_folder(self):
        output = os.path.join(self._tmp.name, 'dist')
        os.makedirs(os.path.join(output, 'email-templates'))
        with self.assertRaises(AmplifyError) as e:
            DeployCommand._refuse_output_email_templates(output)
        self.assertIn('cannot be deployed with a backend', str(e.exception))
        DeployCommand._refuse_output_email_templates(self._tmp.name)

    def test_templates_without_custom_smtp_deploy_with_a_warning(self):
        self._write('verification.html', '{{confirmationUrl}}')
        err = io.StringIO()
        with patch('sys.stderr', err):
            self.assertEqual(
                DeployCommand._email_templates_dir(
                    {'backend': {'auth': {}}}, self.config
                ),
                self.dir,
            )
        self.assertIn('are not used', err.getvalue())
        self.assertIn('backend.auth.platform.customEmail.smtp', err.getvalue())

    def test_templates_with_custom_smtp_deploy_without_a_warning(self):
        self._write('verification.html', '{{confirmationUrl}}')
        smtp = {
            'platform': {
                'customEmail': {
                    'smtp': {'host': 'smtp.example.com', 'port': 587}
                }
            }
        }
        err = io.StringIO()
        with patch('sys.stderr', err):
            DeployCommand._email_templates_dir(
                {'backend': {'auth': smtp}}, self.config
            )
        self.assertEqual(err.getvalue(), '')

    def test_smtp_only_in_another_environment_warns_for_the_one_deployed_to(
        self,
    ):
        self._write('verification.html', '{{confirmationUrl}}')
        smtp = {
            'platform': {
                'customEmail': {
                    'smtp': {'host': 'smtp.example.com', 'port': 587}
                }
            }
        }
        config = {
            'backend': {},
            'env': {'preview': {'backend': {'auth': smtp}}, 'production': {}},
        }
        for environment, expected in (
            ('preview', ''),
            ('production', 'not used in the production environment'),
        ):
            err = io.StringIO()
            with patch('sys.stderr', err):
                self.assertEqual(
                    DeployCommand._email_templates_dir(
                        config, self.config, environment
                    ),
                    self.dir,
                )
            if expected:
                self.assertIn(expected, err.getvalue(), environment)
            else:
                self.assertEqual(err.getvalue(), '', environment)

    def test_smtp_at_the_root_covers_the_environment_deployed_to(self):
        self._write('verification.html', '{{confirmationUrl}}')
        smtp = {
            'platform': {
                'customEmail': {
                    'smtp': {'host': 'smtp.example.com', 'port': 587}
                }
            }
        }
        err = io.StringIO()
        with patch('sys.stderr', err):
            DeployCommand._email_templates_dir(
                {'backend': {'auth': smtp}, 'env': {'preview': {}}},
                self.config,
                'preview',
            )
        self.assertEqual(err.getvalue(), '')

    def test_no_smtp_anywhere_keeps_the_whole_app_warning_for_an_environment(
        self,
    ):
        self._write('verification.html', '{{confirmationUrl}}')
        err = io.StringIO()
        with patch('sys.stderr', err):
            DeployCommand._email_templates_dir(
                {'backend': {}, 'env': {'preview': {}, 'production': {}}},
                self.config,
                'preview',
            )
        self.assertIn('are not used:', err.getvalue())

    def test_no_template_files_need_no_smtp(self):
        os.makedirs(self.dir)
        err = io.StringIO()
        with patch('sys.stderr', err):
            DeployCommand._email_templates_dir({'backend': {}}, self.config)
        self.assertEqual(err.getvalue(), '')

    def test_a_refused_template_s_hint_does_not_promise_the_built_in_emails(
        self,
    ):
        self._write('welcome.html', 'hi')
        with self.assertRaises(AmplifyError) as e:
            DeployCommand._email_templates_dir({'backend': {}}, self.config)
        self.assertNotIn('keep the built-in emails', str(e.exception.hint))
        self.assertIn(
            'does not remove the templates already deployed',
            str(e.exception.hint),
        )

    def test_a_template_the_service_would_refuse_fails_the_deploy(self):
        self._write('welcome.html', 'hi')
        with self.assertRaises(AmplifyError) as e:
            DeployCommand._email_templates_dir({'backend': {}}, self.config)
        self.assertIn(
            'welcome.html is not an email template', str(e.exception)
        )


class TestPrebuiltLocalZip(unittest.TestCase):
    def test_calls_upload_zip_with_resolved_path(self):
        cmd, _ = _make_command()
        with (
            _PatchContext() as ctx,
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.isfile',
                return_value=True,
            ),
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.abspath',
                return_value='/abs/build.zip',
            ),
        ):
            cmd._deploy(
                _make_parsed_args(prebuilt='build.zip'), _make_parsed_globals()
            )
        ctx.mock_uploader.upload_zip.assert_called_once_with('/abs/build.zip')

    def test_does_not_call_upload_source_when_zip_provided(self):
        cmd, _ = _make_command()
        with (
            _PatchContext() as ctx,
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.isfile',
                return_value=True,
            ),
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.abspath',
                return_value='/abs/build.zip',
            ),
        ):
            cmd._deploy(
                _make_parsed_args(prebuilt='build.zip'), _make_parsed_globals()
            )
        ctx.mock_uploader.upload_source.assert_not_called()

    def test_creates_deployment_with_upload_id_from_zip(self):
        cmd, _ = _make_command()
        with (
            _PatchContext() as ctx,
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.isfile',
                return_value=True,
            ),
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.abspath',
                return_value='/abs/build.zip',
            ),
        ):
            cmd._deploy(
                _make_parsed_args(prebuilt='build.zip'), _make_parsed_globals()
            )
        ctx.mock_api.create_deployment.assert_called_once_with(
            _APP,
            _ENV,
            {
                'ManualUploadSource': {
                    'SourceUploadId': _UPLOAD_ID,
                    'SourceType': 'PREBUILT_ARTIFACT',
                }
            },
            _CLI_DEPLOYMENT_DESCRIPTION,
            branch_arn=None,
            publishable_key_action=None,
            tags=None,
        )

    def test_file_uri_prefix_is_stripped(self):
        cmd, _ = _make_command()
        with (
            _PatchContext() as ctx,
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.isfile',
                return_value=True,
            ),
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.abspath',
                return_value='/abs/build.zip',
            ),
        ):
            cmd._deploy(
                _make_parsed_args(prebuilt='file:///abs/build.zip'),
                _make_parsed_globals(),
            )
        ctx.mock_uploader.upload_zip.assert_called_once_with('/abs/build.zip')


class TestPrebuiltFileUriParsing(unittest.TestCase):
    """``--prebuilt file://<path>`` reaches the deploy as the path it names.

    The AWS CLI replaces a ``file://`` value with the file's contents after
    argparse, so a directory failed with "Is a directory" and a zip with
    "use the fileb:// prefix". The command parses here against a real
    session with that reader registered, as the driver sets it up, and
    ``_run_main`` records what the deploy would have been given.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.out_dir = os.path.join(self.tmp, 'dist')
        os.mkdir(self.out_dir)
        self.archive = os.path.join(self.tmp, 'build.zip')
        with open(self.archive, 'wb') as f:
            # Not valid UTF-8, as a real zip is not.
            f.write(b'PK\x03\x04\xff\xfe\x00')

    def _parsed_prebuilt(self, *argv):
        from botocore.session import Session

        from awscli.paramfile import register_uri_param_handler

        session = Session()
        register_uri_param_handler(session)
        cmd = DeployCommand(session)
        with patch.object(cmd, '_run_main', return_value=0) as run_main:
            cmd(list(argv), _make_parsed_globals())
        return run_main.call_args[0][0].prebuilt

    def test_file_uri_of_a_directory_is_its_path(self):
        self.assertEqual(
            self._parsed_prebuilt('--prebuilt', 'file://' + self.out_dir),
            self.out_dir,
        )

    def test_file_uri_of_a_zip_is_its_path(self):
        self.assertEqual(
            self._parsed_prebuilt('--prebuilt', 'file://' + self.archive),
            self.archive,
        )

    def test_relative_file_uri_resolves_to_the_named_directory(self):
        original_dir = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, original_dir)
        prebuilt = self._parsed_prebuilt('--prebuilt', 'file://dist')
        self.assertEqual(prebuilt, 'dist')
        source = resolve_deployment_source(prebuilt, {})
        self.assertEqual(source, ('output', self.out_dir))

    def test_plain_path_and_no_value_are_unchanged(self):
        self.assertEqual(
            self._parsed_prebuilt('--prebuilt', self.out_dir), self.out_dir
        )
        self.assertEqual(self._parsed_prebuilt('--prebuilt'), '')
        self.assertIsNone(self._parsed_prebuilt())

    def test_file_uri_with_no_path_is_a_parameter_error(self):
        # Empty would mean deploy.output_directory: refused, not swapped in.
        with self.assertRaises(ArgParseException) as ctx:
            self._parsed_prebuilt('--prebuilt', 'file://')
        self.assertIn('names no path', str(ctx.exception))


class TestPrebuiltSkipsBuildConfig(unittest.TestCase):
    """A prebuilt deploy runs no build, so it detects no framework and
    writes no build commands into amplify.jsonc."""

    def _deploy_prebuilt_dir(self, **ctx_kwargs):
        cmd, _ = _make_command()
        with (
            _PatchContext(**ctx_kwargs) as ctx,
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.isdir',
                return_value=True,
            ),
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.abspath',
                return_value='/tmp/site',
            ),
            patch('builtins.input', return_value='y'),
            patch('sys.stdout', new_callable=StringIO),
            patch('sys.stderr', new_callable=StringIO),
        ):
            rc = cmd._deploy(
                _make_parsed_args(prebuilt='/tmp/site'), _make_parsed_globals()
            )
        return rc, ctx

    def test_writes_no_config_when_file_missing(self):
        rc, ctx = self._deploy_prebuilt_dir(config_file_exists=False)
        self.assertEqual(rc, 0)
        ctx.mock_resolve_build_config.assert_not_called()
        ctx.mock_config_writer.write.assert_not_called()
        ctx.mock_config_writer.update_build.assert_not_called()
        ctx.mock_uploader.upload_output_dir.assert_called_once_with(
            '/tmp/site',
            'amplify.jsonc',
            migrations_dir=None,
            email_templates_dir=None,
        )

    def test_does_not_backfill_deploy_block(self):
        rc, ctx = self._deploy_prebuilt_dir(
            config_file_exists=True,
            config_data={'name': _APP, 'env': {'preview': {}}},
        )
        self.assertEqual(rc, 0)
        ctx.mock_resolve_build_config.assert_not_called()
        ctx.mock_config_writer.write.assert_not_called()
        ctx.mock_config_writer.update_build.assert_not_called()

    def test_zip_writes_no_config_when_file_missing(self):
        cmd, _ = _make_command()
        with (
            _PatchContext(config_file_exists=False) as ctx,
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.isfile',
                return_value=True,
            ),
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.abspath',
                return_value='/abs/build.zip',
            ),
            patch('builtins.input', return_value='y'),
            patch('sys.stdout', new_callable=StringIO),
            patch('sys.stderr', new_callable=StringIO),
        ):
            cmd._deploy(
                _make_parsed_args(prebuilt='build.zip'), _make_parsed_globals()
            )
        ctx.mock_resolve_build_config.assert_not_called()
        ctx.mock_config_writer.write.assert_not_called()

    def test_new_app_still_gets_a_build_config(self):
        # CreateApp stores the build config that later source deploys of
        # the app build with, so a prebuilt deploy that creates the app
        # still resolves one. Nothing is written locally on this path.
        rc, ctx = self._deploy_prebuilt_dir(
            app_exists=False, config_file_exists=False
        )
        self.assertEqual(rc, 0)
        ctx.mock_resolve_build_config.assert_called_once_with('.')
        self.assertEqual(
            ctx.mock_api.create_app.call_args.kwargs['build_config'],
            _DEFAULT_DEPLOY_BLOCK,
        )
        ctx.mock_config_writer.write.assert_not_called()
        ctx.mock_config_writer.update_build.assert_not_called()


class TestUploadDurationReported(unittest.TestCase):
    """The upload completion line reports how long the upload took.

    The duration is measured with ``time.monotonic`` rather than
    ``time.time`` so a wall-clock adjustment landing mid-upload cannot
    produce a nonsensical (or negative) figure.
    """

    def _stdout_for(self, monotonic_values=None, **args_kwargs):
        cmd, _ = _make_command()
        buf = StringIO()
        with _PatchContext():
            stack = patch('sys.stdout', buf)
            if monotonic_values is not None:
                with (
                    patch(
                        'awscli.customizations.amplifygen3.deploy.command.time.monotonic',
                        side_effect=monotonic_values,
                    ),
                    stack,
                ):
                    cmd._deploy(
                        _make_parsed_args(**args_kwargs),
                        _make_parsed_globals(),
                    )
            else:
                with stack:
                    cmd._deploy(
                        _make_parsed_args(**args_kwargs),
                        _make_parsed_globals(),
                    )
        return buf.getvalue()

    def test_completion_line_includes_the_elapsed_seconds(self):
        # monotonic is called once before and once after the upload. The
        # duration uses the same compact clock as every other step line, so
        # this reads "2.4s" rather than spelling out "seconds" on its own.
        out = self._stdout_for(monotonic_values=[100.0, 102.4])
        self.assertIn('Files uploaded in 2.4s\n', out)

    def test_still_announces_the_upload_start(self):
        out = self._stdout_for(monotonic_values=[100.0, 102.4])
        self.assertIn('Uploading files\n', out)

    def test_sub_second_upload_renders_one_decimal(self):
        out = self._stdout_for(monotonic_values=[5.0, 5.04])
        self.assertIn('Files uploaded in 0.0s\n', out)

    def test_long_upload_renders_full_value(self):
        # Past a minute the clock switches to minutes and whole seconds: a
        # two-minute upload reads "2m 17s", not "137.3".
        out = self._stdout_for(monotonic_values=[0.0, 137.26])
        self.assertIn('Files uploaded in 2m 17s\n', out)

    def test_duration_is_reported_for_a_prebuilt_zip_too(self):
        with (
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.isfile',
                return_value=True,
            ),
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.abspath',
                return_value='/abs/build.zip',
            ),
        ):
            out = self._stdout_for(
                monotonic_values=[10.0, 11.5],
                prebuilt='build.zip',
            )
        self.assertIn('Files uploaded in 1.5s\n', out)


class TestFollowSymlinksFlag(unittest.TestCase):
    """--follow-symlinks reaches the uploader, and the uploader's symlink
    report is printed to stderr after the upload."""

    def _deploy(self, report=None, **args_kwargs):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            if report is not None:
                ctx.mock_uploader.symlinks = report
            with patch('sys.stderr', new_callable=StringIO) as err:
                result = cmd._deploy(
                    _make_parsed_args(**args_kwargs), _make_parsed_globals()
                )
        return ctx, result, err.getvalue()

    def test_symlinks_are_not_followed_by_default(self):
        ctx, _, _ = self._deploy()
        ctx.mock_uploader_cls.assert_called_once_with(
            ctx.mock_api, follow_symlinks=False
        )

    def test_flag_is_passed_to_the_uploader(self):
        ctx, _, _ = self._deploy(follow_symlinks=True)
        ctx.mock_uploader_cls.assert_called_once_with(
            ctx.mock_api, follow_symlinks=True
        )

    def test_skipped_outside_link_is_warned_and_deploy_succeeds(self):
        report = SymlinkReport()
        report.skipped_outside.append(('public/creds', '/home/u/.aws/creds'))
        _, result, err = self._deploy(report=report)
        self.assertEqual(result, 0)
        self.assertIn('Warning: skipped 1 symlink', err)
        self.assertIn('public/creds -> /home/u/.aws/creds', err)
        self.assertIn('--follow-symlinks', err)

    def test_followed_outside_link_is_confirmed(self):
        report = SymlinkReport()
        report.followed_outside.append(('public/shared.css', '/repo/x.css'))
        _, result, err = self._deploy(report=report, follow_symlinks=True)
        self.assertEqual(result, 0)
        self.assertIn('Uploaded 1 symlink', err)
        self.assertIn('public/shared.css -> /repo/x.css', err)

    def test_flag_is_declared_with_a_false_default(self):
        spec = {a['name']: a for a in DeployCommand.ARG_TABLE}[
            'follow-symlinks'
        ]
        self.assertEqual(spec['action'], 'store_true')
        self.assertIs(spec['default'], False)


class TestNoPromotionControlIsSent(unittest.TestCase):
    """``CreateDeployment`` carries no promotion control.

    None of the members ``CreateDeployment`` accepts controls promotion.
    Whether the environment's leader alias follows a deployment is decided
    by the service from the environment's
    ``EnvironmentAliasConfig.RoutingMode``, set via
    ``amplifygen3 env edit --auto-promote``. These tests pin that the CLI
    sends no promotion setting with a deployment.
    """

    def test_no_promotion_kwarg_is_passed_to_create_deployment(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        _, kwargs = ctx.mock_api.create_deployment.call_args
        for forbidden in ('promote', 'EnableAutoPromoteURL'):
            self.assertNotIn(forbidden, kwargs)


class TestCreatePublishableKeyFlag(unittest.TestCase):
    """``--create-publishable-key`` sets ``PublishableKeyAction`` to
    ``CREATE_NEW`` for this deployment, which mints a fresh key and
    moves every later deployment onto it. Without the flag the field is
    not sent at all, so the service keeps reusing the branch's current
    key and a plain deploy can never rotate one by accident.
    """

    def test_flag_is_declared(self):
        cmd, _ = _make_command()
        self.assertIn('create-publishable-key', cmd._build_arg_table())

    def test_flag_is_a_boolean_defaulting_off(self):
        cmd, _ = _make_command()
        arg = cmd._build_arg_table()['create-publishable-key']
        self.assertEqual(arg._action, 'store_true')
        self.assertFalse(arg._default)

    def test_absent_flag_sends_no_key_action(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        _, kwargs = ctx.mock_api.create_deployment.call_args
        self.assertIsNone(kwargs['publishable_key_action'])

    def test_flag_requests_a_new_key(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(
                _make_parsed_args(create_publishable_key=True),
                _make_parsed_globals(),
            )
        _, kwargs = ctx.mock_api.create_deployment.call_args
        self.assertEqual(kwargs['publishable_key_action'], 'CREATE_NEW')


class TestLogsFlag(unittest.TestCase):
    def test_starts_log_streamer_with_correct_group_and_stream(self):
        cmd, session = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(_make_parsed_args(logs=True), _make_parsed_globals())
        ctx.mock_log_streamer_cls.assert_called_once_with(
            session, region_name='us-east-1', parsed_globals=ANY
        )
        ctx.mock_log_streamer.start.assert_called_once_with(
            f'/aws/amplifygen3/{_APP}/build', _DEPLOYMENT_ID
        )

    def test_stops_log_streamer_after_deployment(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(_make_parsed_args(logs=True), _make_parsed_globals())
        ctx.mock_log_streamer.stop.assert_called_once()

    def test_stops_log_streamer_even_when_deployer_raises(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            ctx.mock_deployer.wait_for_deployment.side_effect = AmplifyError(
                'failed'
            )
            with self.assertRaises(AmplifyError):
                cmd._deploy(
                    _make_parsed_args(logs=True), _make_parsed_globals()
                )
        ctx.mock_log_streamer.stop.assert_called_once()

    def test_log_group_uses_app_name(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(_make_parsed_args(logs=True), _make_parsed_globals())
        log_group_arg = ctx.mock_log_streamer.start.call_args.args[0]
        self.assertIn(_APP, log_group_arg)

    def test_log_stream_is_deployment_id(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(_make_parsed_args(logs=True), _make_parsed_globals())
        log_stream_arg = ctx.mock_log_streamer.start.call_args.args[1]
        self.assertEqual(log_stream_arg, _DEPLOYMENT_ID)

    def test_waits_for_sentinel_before_stopping_streamer(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(_make_parsed_args(logs=True), _make_parsed_globals())
        ctx.mock_log_streamer.wait_for_sentinel.assert_called_once()
        self.assertLess(
            ctx.mock_log_streamer.wait_for_sentinel.call_args.kwargs[
                'timeout'
            ],
            300,
        )

    def test_waits_for_sentinel_even_when_deployer_raises(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            ctx.mock_deployer.wait_for_deployment.side_effect = AmplifyError(
                'failed'
            )
            with self.assertRaises(AmplifyError):
                cmd._deploy(
                    _make_parsed_args(logs=True), _make_parsed_globals()
                )
        ctx.mock_log_streamer.wait_for_sentinel.assert_called_once()


class TestAmplifyErrorHandling(unittest.TestCase):
    def test_amplify_error_writes_to_stderr_and_returns_1(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            ctx.mock_validate.side_effect = AmplifyError(
                'something went wrong'
            )
            with patch('sys.stderr', new_callable=StringIO) as mock_stderr:
                result = cmd._run_main(
                    _make_parsed_args(), _make_parsed_globals()
                )
        self.assertEqual(result, GENERAL_ERROR_RC)
        self.assertIn('something went wrong', mock_stderr.getvalue())

    def test_amplify_error_from_api_writes_to_stderr(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            ctx.mock_api.create_deployment.side_effect = AmplifyError(
                'API error'
            )
            with patch('sys.stderr', new_callable=StringIO) as mock_stderr:
                result = cmd._run_main(
                    _make_parsed_args(), _make_parsed_globals()
                )
        self.assertEqual(result, GENERAL_ERROR_RC)
        self.assertIn('API error', mock_stderr.getvalue())

    def test_amplify_error_from_deployer_writes_to_stderr(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            ctx.mock_deployer.wait_for_deployment.side_effect = AmplifyError(
                'Deploy failed'
            )
            with patch('sys.stderr', new_callable=StringIO) as mock_stderr:
                result = cmd._run_main(
                    _make_parsed_args(), _make_parsed_globals()
                )
        self.assertEqual(result, GENERAL_ERROR_RC)
        self.assertIn('Deploy failed', mock_stderr.getvalue())

    def test_error_message_ends_with_newline(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            ctx.mock_validate.side_effect = AmplifyError('oops')
            with patch('sys.stderr', new_callable=StringIO) as mock_stderr:
                cmd._run_main(_make_parsed_args(), _make_parsed_globals())
        self.assertTrue(mock_stderr.getvalue().endswith('\n'))


class TestBuildLogsHintOnFailure(unittest.TestCase):
    """On a failed source-code deploy, the error must point the user at
    the full deployment log via ``aws amplifygen3 logs get --log-type
    build``."""

    def test_source_deploy_failure_appends_build_logs_hint(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            ctx.mock_deployer.wait_for_deployment.side_effect = AmplifyError(
                'Deployment failed: build error (StatusReasonCode: BUILD_FAILED)'
            )
            with self.assertRaises(AmplifyError) as exc:
                cmd._deploy(
                    _make_parsed_args(env='production'),
                    _make_parsed_globals(),
                )
        msg = str(exc.exception)
        # Original failure message is preserved ...
        self.assertIn('Deployment failed', msg)
        # ... and the build-logs hint is appended, scoped to the failed
        # deployment so it keeps working after later deploys.
        self.assertIn(
            'For full details, run:\n'
            '  aws amplifygen3 logs get --log-type deployment '
            f'--deployment-id {_DEPLOYMENT_ID} --app {_APP} '
            '--env production',
            msg,
        )

    def test_hint_printed_to_stderr_with_rc_1(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            ctx.mock_deployer.wait_for_deployment.side_effect = AmplifyError(
                'Deployment failed'
            )
            with patch('sys.stderr', new_callable=StringIO) as mock_stderr:
                result = cmd._run_main(
                    _make_parsed_args(), _make_parsed_globals()
                )
        self.assertEqual(result, GENERAL_ERROR_RC)
        self.assertIn(
            'aws amplifygen3 logs get --log-type deployment',
            mock_stderr.getvalue(),
        )

    def test_prebuilt_deploy_failure_omits_build_logs_hint(self):
        # Prebuilt artifacts skip the server-side build, so build logs
        # would not exist -- the hint must not be shown.
        cmd, _ = _make_command()
        with (
            _PatchContext() as ctx,
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.isfile',
                return_value=True,
            ),
            patch(
                'awscli.customizations.amplifygen3.deploy.source.os.path.abspath',
                return_value='/abs/build.zip',
            ),
        ):
            ctx.mock_deployer.wait_for_deployment.side_effect = AmplifyError(
                'Deployment failed'
            )
            with self.assertRaises(AmplifyError) as exc:
                cmd._deploy(
                    _make_parsed_args(prebuilt='build.zip'),
                    _make_parsed_globals(),
                )
        msg = str(exc.exception)
        self.assertIn('Deployment failed', msg)
        self.assertNotIn('logs get', msg)

    def test_successful_deploy_has_no_hint(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            ctx.mock_deployer.wait_for_deployment.return_value = {
                'DeploymentId': _DEPLOYMENT_ID,
                'Status': 'SUCCEEDED',
            }
            with patch('sys.stderr', new_callable=StringIO) as mock_stderr:
                result = cmd._deploy(
                    _make_parsed_args(), _make_parsed_globals()
                )
        self.assertEqual(result, 0)
        self.assertNotIn('logs get', mock_stderr.getvalue())


class TestDeployErrorIds(unittest.TestCase):
    """A deploy error shows the deployment ID first, once one exists, and
    the failing call's request ID last."""

    def _run(self, ctx_setup, error_format=None):
        cmd, _ = _make_command()
        parsed_globals = _make_parsed_globals()
        parsed_globals.cli_error_format = error_format
        with _PatchContext() as ctx:
            ctx_setup(ctx)
            with patch('sys.stderr', new_callable=StringIO) as mock_stderr:
                result = cmd._run_main(_make_parsed_args(), parsed_globals)
        return result, mock_stderr.getvalue()

    def test_failure_before_a_deployment_says_none_was_created(self):
        def setup(ctx):
            ctx.mock_api.create_deployment.side_effect = (
                AmplifyResourceNotFoundError(
                    "Environment with name 'staging' not found in app "
                    "'my-app'",
                    request_id='req-1',
                    wire_code='ResourceNotFoundException',
                    status=404,
                )
            )

        result, stderr = self._run(setup)
        self.assertEqual(result, SERVICE_NOT_FOUND_RC)
        self.assertEqual(
            stderr,
            "Environment with name 'staging' not found in app 'my-app'\n"
            'No deployment was created. Request ID: req-1\n',
        )

    def test_local_failure_before_any_call_prints_message_only(self):
        def setup(ctx):
            ctx.mock_validate.side_effect = AmplifyError('oops')

        result, stderr = self._run(setup)
        self.assertEqual(result, GENERAL_ERROR_RC)
        self.assertEqual(stderr, 'oops\n')

    def test_failed_deployment_leads_with_the_deployment_id(self):
        def setup(ctx):
            ctx.mock_deployer.wait_for_deployment.side_effect = AmplifyError(
                'Deployment failed: build error '
                '(StatusReasonCode: BUILD_FAILED)'
            )

        result, stderr = self._run(setup)
        self.assertEqual(result, GENERAL_ERROR_RC)
        self.assertTrue(
            stderr.startswith(
                f'Deployment ID: {_DEPLOYMENT_ID}\n'
                'Deployment failed: build error '
                '(StatusReasonCode: BUILD_FAILED)\n\n'
                'For full details, run:\n'
            ),
            stderr,
        )
        self.assertNotIn('Request ID', stderr)

    def test_call_failing_after_creation_shows_both_ids(self):
        def setup(ctx):
            ctx.mock_deployer.wait_for_deployment.side_effect = (
                AmplifyThrottledError(
                    'Rate exceeded',
                    request_id='req-2',
                    wire_code='ThrottlingException',
                    status=429,
                )
            )

        result, stderr = self._run(setup)
        # The build-logs hint keeps the error's class and exit code.
        self.assertEqual(result, SERVICE_THROTTLED_RC)
        self.assertTrue(
            stderr.startswith(f'Deployment ID: {_DEPLOYMENT_ID}\n'), stderr
        )
        self.assertTrue(stderr.endswith('Request ID: req-2\n'), stderr)

    def test_json_error_carries_both_ids(self):
        def setup(ctx):
            ctx.mock_deployer.wait_for_deployment.side_effect = (
                AmplifyThrottledError(
                    'Rate exceeded',
                    request_id='req-2',
                    wire_code='ThrottlingException',
                    status=429,
                )
            )

        _, stderr = self._run(setup, error_format='json')
        payload = json.loads(stderr)
        self.assertEqual(payload['Code'], 'ThrottlingException')
        self.assertEqual(payload['DeploymentId'], _DEPLOYMENT_ID)
        self.assertEqual(payload['RequestId'], 'req-2')

    def test_json_error_before_a_deployment_has_no_deployment_id(self):
        def setup(ctx):
            ctx.mock_api.create_deployment.side_effect = (
                AmplifyResourceNotFoundError(
                    'not found',
                    request_id='req-1',
                    wire_code='ResourceNotFoundException',
                    status=404,
                )
            )

        _, stderr = self._run(setup, error_format='json')
        payload = json.loads(stderr)
        self.assertNotIn('DeploymentId', payload)
        self.assertEqual(payload['RequestId'], 'req-1')


class TestKeyboardInterruptHandling(unittest.TestCase):
    def test_keyboard_interrupt_writes_to_stderr_and_returns_130(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            ctx.mock_validate.side_effect = KeyboardInterrupt
            with patch('sys.stderr', new_callable=StringIO) as mock_stderr:
                result = cmd._run_main(
                    _make_parsed_args(), _make_parsed_globals()
                )
        self.assertEqual(result, 130)
        self.assertIn('interrupted', mock_stderr.getvalue().lower())

    def test_keyboard_interrupt_during_polling_returns_130(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            ctx.mock_deployer.wait_for_deployment.side_effect = (
                KeyboardInterrupt
            )
            with patch('sys.stderr', new_callable=StringIO) as mock_stderr:
                result = cmd._run_main(
                    _make_parsed_args(), _make_parsed_globals()
                )
        self.assertEqual(result, 130)

    def test_keyboard_interrupt_message_ends_with_newline(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            ctx.mock_validate.side_effect = KeyboardInterrupt
            with patch('sys.stderr', new_callable=StringIO) as mock_stderr:
                cmd._run_main(_make_parsed_args(), _make_parsed_globals())
        self.assertTrue(mock_stderr.getvalue().endswith('\n'))


class TestAliasUrlOnSuccessPath(unittest.TestCase):
    """Integration coverage for Task 9: the deploy success path must
    print the alias URL from GetAlias on stdout.

    These tests exercise the real AmplifyDeployer (not the MagicMock) so
    that the wiring between DeployCommand._deploy and the waiter is
    actually validated end-to-end.
    """

    _ALIAS_URL = 'https://preview.my-app.example.com'
    _DOMAIN_URL = 'https://d-abc123.example.com'

    def _succeeded_response(self):
        return {
            'DeploymentId': _DEPLOYMENT_ID,
            'Status': 'SUCCEEDED',
            'DomainName': self._DOMAIN_URL,
        }

    def test_alias_url_appears_on_stdout_when_get_environment_alias_returns_url(
        self,
    ):
        cmd, _ = _make_command()
        with _PatchContext(mock_deployer=False) as ctx:
            ctx.mock_api.get_deployment.return_value = (
                self._succeeded_response()
            )
            ctx.mock_api.get_environment_alias.return_value = {
                'AliasName': 'preview',
                'Url': self._ALIAS_URL,
            }
            with (
                patch('sys.stdout', new_callable=StringIO) as mock_stdout,
                patch('sys.stderr', new_callable=StringIO) as mock_stderr,
            ):
                result = cmd._deploy(
                    _make_parsed_args(), _make_parsed_globals()
                )
        self.assertEqual(result, 0)
        # Alias URL is what the user sees on stdout.
        self.assertIn(self._ALIAS_URL, mock_stdout.getvalue())
        # Domain fallback is NOT printed when the alias has a populated Url.
        self.assertNotIn(self._DOMAIN_URL, mock_stdout.getvalue())
        # No fallback note on stderr -- the alias URL was usable.
        self.assertNotIn('alias URL', mock_stderr.getvalue())
        ctx.mock_api.get_environment_alias.assert_called_once_with(_APP, _ENV)

    def test_alias_is_always_consulted_on_success(self):
        """Every successful deploy resolves the alias."""
        cmd, _ = _make_command()
        with _PatchContext(mock_deployer=False) as ctx:
            ctx.mock_api.get_deployment.return_value = (
                self._succeeded_response()
            )
            ctx.mock_api.get_environment_alias.return_value = {
                'AliasName': 'preview',
                'Url': self._ALIAS_URL,
            }
            with (
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                result = cmd._deploy(
                    _make_parsed_args(), _make_parsed_globals()
                )
        self.assertEqual(result, 0)
        ctx.mock_api.get_environment_alias.assert_called_once_with(_APP, _ENV)


class TestLeaderUrlPrintedFirst(unittest.TestCase):
    """The leader/alias URL is printed up front, right after the
    deployment is created and before any in-progress output."""

    def test_summary_printed_before_wait_for_deployment(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        # The summary is announced up front, and the waiter is told NOT
        # to re-announce it on completion.
        ctx.mock_deployer.print_deployment_summary.assert_called_once()
        _, kwargs = ctx.mock_deployer.wait_for_deployment.call_args
        self.assertIs(kwargs.get('announce_url'), False)
        # Ordering: print_deployment_summary happens before the waiter.
        method_names = [c[0] for c in ctx.mock_deployer.mock_calls]
        self.assertLess(
            method_names.index('print_deployment_summary'),
            method_names.index('wait_for_deployment'),
        )

    def test_reads_created_deployment_for_details(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_api.get_deployment.assert_any_call(_APP, _ENV, _DEPLOYMENT_ID)

    def test_leader_url_printed_end_to_end(self):
        cmd, _ = _make_command()
        alias_url = 'https://preview.my-app.example.com'
        with _PatchContext(mock_deployer=False) as ctx:
            ctx.mock_api.get_deployment.return_value = {
                'DeploymentId': _DEPLOYMENT_ID,
                'Status': 'SUCCEEDED',
                'DomainName': 'https://d-abc123.example.com',
            }
            ctx.mock_api.get_environment_alias.return_value = {
                'Url': alias_url
            }
            with (
                patch('sys.stdout', new_callable=StringIO) as mock_stdout,
                patch('sys.stderr', new_callable=StringIO),
            ):
                result = cmd._deploy(
                    _make_parsed_args(), _make_parsed_globals()
                )
        self.assertEqual(result, 0)
        self.assertIn(alias_url, mock_stdout.getvalue())


class TestNoWaitFlag(unittest.TestCase):
    """``--no-wait`` prints the leader URL then exits without polling."""

    def test_no_wait_skips_wait_for_deployment(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            result = cmd._deploy(
                _make_parsed_args(no_wait=True), _make_parsed_globals()
            )
        self.assertEqual(result, 0)
        ctx.mock_deployer.wait_for_deployment.assert_not_called()

    def test_no_wait_still_prints_leader_url(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(
                _make_parsed_args(no_wait=True), _make_parsed_globals()
            )
        ctx.mock_deployer.print_deployment_summary.assert_called_once()

    def test_no_wait_does_not_start_log_streamer(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(
                _make_parsed_args(no_wait=True, logs=True),
                _make_parsed_globals(),
            )
        ctx.mock_log_streamer_cls.assert_not_called()

    def test_no_wait_still_creates_deployment(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(
                _make_parsed_args(no_wait=True), _make_parsed_globals()
            )
        ctx.mock_api.create_deployment.assert_called_once()

    def test_no_wait_ends_with_the_command_that_waits_for_the_result(self):
        cmd, _ = _make_command()
        with _PatchContext(mock_deployer=False) as ctx:
            ctx.mock_api.get_deployment.return_value = {
                'DeploymentId': _DEPLOYMENT_ID,
                'Status': 'IN_PROGRESS',
            }
            with (
                patch('sys.stdout', new_callable=StringIO) as mock_stdout,
                patch('sys.stderr', new_callable=StringIO) as mock_stderr,
            ):
                result = cmd._deploy(
                    _make_parsed_args(no_wait=True), _make_parsed_globals()
                )
        self.assertEqual(result, 0)
        stdout = mock_stdout.getvalue()
        self.assertIn('  Monitor:  ', stdout)
        # Nothing serves the new deployment yet, so nothing propagates.
        self.assertNotIn(TRAFFIC_PROPAGATION_NOTE, stdout)
        self.assertNotIn(TRAFFIC_PROPAGATION_NOTE, mock_stderr.getvalue())
        self.assertTrue(
            stdout.endswith(
                '\nNext:\n'
                '  Wait for the result:\n'
                f'    aws amplifygen3 deployment get --id {_DEPLOYMENT_ID} '
                f'--app {_APP} --env {_ENV} --watch\n'
            )
        )

    def test_waiting_deploy_prints_no_watch_hint(self):
        cmd, _ = _make_command()
        with _PatchContext():
            with patch('sys.stdout', new_callable=StringIO) as mock_stdout:
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        self.assertNotIn('deployment get', mock_stdout.getvalue())


class TestDeploymentCommandAlias(unittest.TestCase):
    def test_deployment_command_name(self):
        self.assertEqual(DeploymentCommand.NAME, 'deployment')

    def test_deployment_command_has_create_subcommand(self):
        subcommand_names = [s['name'] for s in DeploymentCommand.SUBCOMMANDS]
        self.assertIn('create', subcommand_names)

    def test_deployment_command_has_list_subcommand(self):
        from awscli.customizations.amplifygen3.deploy.list import (
            DeploymentListCommand,
        )

        entry = next(
            s for s in DeploymentCommand.SUBCOMMANDS if s['name'] == 'list'
        )
        self.assertIs(entry['command_class'], DeploymentListCommand)

    def test_deployment_command_has_get_subcommand(self):
        from awscli.customizations.amplifygen3.deploy.get import (
            DeploymentGetCommand,
        )

        entry = next(
            s for s in DeploymentCommand.SUBCOMMANDS if s['name'] == 'get'
        )
        self.assertIs(entry['command_class'], DeploymentGetCommand)

    def test_create_subcommand_uses_deploy_command_class(self):
        create_entry = next(
            s for s in DeploymentCommand.SUBCOMMANDS if s['name'] == 'create'
        )
        self.assertIs(create_entry['command_class'], DeployCommand)


class TestFlagShortForms(unittest.TestCase):
    """``aws amplifygen3 deploy`` advertises ``-e``/``-p``/``-c``
    in its help text, so argparse must accept those short forms in
    addition to the long ``--env``/``--app``/``--config`` forms.
    """

    def _parse(self, *argv):
        import argparse

        cmd, _ = _make_command()
        parser = argparse.ArgumentParser()
        for arg in cmd.arg_table.values():
            arg.add_to_parser(parser)
        return parser.parse_args(list(argv))

    def test_long_form(self):
        ns = self._parse(
            '--app',
            'my-app',
            '--env',
            'production',
            '--config',
            'custom/amplify.jsonc',
        )
        self.assertEqual(ns.app, 'my-app')
        self.assertEqual(ns.env, 'production')
        self.assertEqual(ns.config, 'custom/amplify.jsonc')

    def test_short_form(self):
        ns = self._parse(
            '-a',
            'my-app',
            '-e',
            'production',
            '-c',
            'custom/amplify.jsonc',
        )
        self.assertEqual(ns.app, 'my-app')
        self.assertEqual(ns.env, 'production')
        self.assertEqual(ns.config, 'custom/amplify.jsonc')

    def test_env_short_form_only(self):
        ns = self._parse('-e', 'preview')
        self.assertEqual(ns.env, 'preview')

    def test_env_default_when_unspecified(self):
        ns = self._parse()
        self.assertEqual(ns.env, 'preview')
        self.assertEqual(ns.config, 'amplify.jsonc')

    def test_logs_flag_still_works(self):
        ns = self._parse('--logs')
        self.assertTrue(ns.logs)

    def test_prebuilt_with_value(self):
        ns = self._parse('--prebuilt', 'dist.zip')
        self.assertEqual(ns.prebuilt, 'dist.zip')

    def test_prebuilt_without_value(self):
        ns = self._parse('--prebuilt')
        self.assertEqual(ns.prebuilt, '')


def _make_role_not_assumable_error(message='cannot be assumed'):
    """Build an :class:`AmplifyError` whose ``__cause__`` chain matches the
    real wire shape -- the dozens of ``raise AmplifyError(...) from e``
    handlers in api.py always set ``__cause__`` to the underlying
    ``ClientError``. The retry helper inspects the error code from
    ``e.__cause__.response`` so the cause must be present for detection
    to fire.
    """
    from botocore.exceptions import ClientError

    cause = ClientError(
        {
            'Error': {'Code': 'RoleNotAssumableException', 'Message': message},
            'ResponseMetadata': {
                'HTTPStatusCode': 400,
                'RequestId': 'req-1234',
            },
        },
        'CreateDeployment',
    )
    err = AmplifyError(f'Failed to create deployment: {cause}')
    err.__cause__ = cause
    return err


def _make_other_service_error(code='InternalFailureException', message='boom'):
    from botocore.exceptions import ClientError

    cause = ClientError(
        {
            'Error': {'Code': code, 'Message': message},
            'ResponseMetadata': {'HTTPStatusCode': 500},
        },
        'CreateDeployment',
    )
    err = AmplifyError(f'Failed to create deployment: {cause}')
    err.__cause__ = cause
    return err


class TestCreateDeploymentRetry(unittest.TestCase):
    """``_create_deployment`` unconditionally retries
    ``RoleNotAssumableException`` (covering STS-side replication of a
    freshly created environment role, whether created by this ``deploy``
    invocation or an earlier, separate ``create``/``env create`` run) and
    passes through any other error immediately."""

    def _call(self, api):
        from awscli.customizations.amplifygen3.deploy.command import (
            _create_deployment,
        )

        return _create_deployment(
            api,
            _APP,
            _ENV,
            {
                'ManualUploadSource': {
                    'SourceUploadId': _UPLOAD_ID,
                    'SourceType': 'SOURCE_CODE',
                }
            },
        )

    def test_returns_deployment_on_first_attempt_no_sleep(self):
        api = MagicMock()
        api.create_deployment.return_value = _deployment_response()
        with patch(
            'awscli.customizations.amplifygen3.deploy.command.time.sleep',
        ) as mock_sleep:
            result = self._call(api)
        self.assertEqual(result['DeploymentId'], _DEPLOYMENT_ID)
        self.assertEqual(api.create_deployment.call_count, 1)
        mock_sleep.assert_not_called()

    def test_succeeds_after_one_role_not_assumable_retry(self):
        api = MagicMock()
        api.create_deployment.side_effect = [
            _make_role_not_assumable_error(),
            _deployment_response(),
        ]
        with patch(
            'awscli.customizations.amplifygen3.deploy.command.time.sleep',
        ) as mock_sleep:
            result = self._call(api)
        self.assertEqual(result['DeploymentId'], _DEPLOYMENT_ID)
        self.assertEqual(api.create_deployment.call_count, 2)
        mock_sleep.assert_called_once_with(2)

    def test_succeeds_on_last_attempt(self):
        api = MagicMock()
        api.create_deployment.side_effect = [
            _make_role_not_assumable_error(),
            _make_role_not_assumable_error(),
            _make_role_not_assumable_error(),
            _make_role_not_assumable_error(),
            _make_role_not_assumable_error(),
            _deployment_response(),
        ]
        with patch(
            'awscli.customizations.amplifygen3.deploy.command.time.sleep',
        ) as mock_sleep:
            result = self._call(api)
        self.assertEqual(result['DeploymentId'], _DEPLOYMENT_ID)
        self.assertEqual(api.create_deployment.call_count, 6)
        mock_sleep.assert_has_calls(
            [call(2), call(3), call(5), call(8), call(12)]
        )

    def test_reraises_when_all_attempts_exhausted(self):
        """When every retry attempt fails with RoleNotAssumableException,
        the original error is replaced with a friendlier "rerun the
        command" message. The cause chain still points at the final
        underlying ``ClientError`` so triage tooling can find the
        request id and original code."""
        api = MagicMock()
        final_error = _make_role_not_assumable_error('still not assumable')
        api.create_deployment.side_effect = [
            _make_role_not_assumable_error(),
            _make_role_not_assumable_error(),
            _make_role_not_assumable_error(),
            _make_role_not_assumable_error(),
            _make_role_not_assumable_error(),
            final_error,
        ]
        with patch(
            'awscli.customizations.amplifygen3.deploy.command.time.sleep'
        ):
            with self.assertRaises(AmplifyError) as ctx:
                self._call(api)
        # Wrapped, not the original.
        self.assertIsNot(ctx.exception, final_error)
        # Cause chain is preserved so support tools / printed traces
        # still reach the original error.
        self.assertIs(ctx.exception.__cause__, final_error)
        self.assertEqual(api.create_deployment.call_count, 6)

    def test_exhaustion_wrap_message_format(self):
        """The friendlier message names the propagation cause and points
        users at the rerun next step. Pin the recognizable substrings,
        not the full string, so wording can be polished without breaking
        tests."""
        api = MagicMock()
        api.create_deployment.side_effect = [
            _make_role_not_assumable_error()
        ] * 6
        with patch(
            'awscli.customizations.amplifygen3.deploy.command.time.sleep'
        ):
            with self.assertRaises(AmplifyError) as ctx:
                self._call(api)
        msg = str(ctx.exception)
        self.assertIn('IAM role', msg)
        self.assertIn('still propagating', msg)
        self.assertIn('after 6 attempts', msg)
        self.assertIn('rerun', msg)
        self.assertIn('aws amplifygen3 deploy', msg)
        self.assertIn(_ENV, msg)

    def test_exhaustion_wrap_includes_request_id(self):
        """The request id from the final underlying ClientError is
        embedded in the friendlier message so users can file a support
        ticket from the printed error alone, without re-running with
        ``--debug``."""
        api = MagicMock()
        api.create_deployment.side_effect = [
            _make_role_not_assumable_error()
        ] * 6
        with patch(
            'awscli.customizations.amplifygen3.deploy.command.time.sleep'
        ):
            with self.assertRaises(AmplifyError) as ctx:
                self._call(api)
        msg = str(ctx.exception)
        # _make_role_not_assumable_error builds a ClientError
        # carrying RequestId='req-1234' in ResponseMetadata.
        self.assertIn('RequestId: req-1234', msg)

    def test_exhaustion_wrap_omits_request_id_when_unavailable(self):
        """Defense in depth: when the underlying ClientError has
        no request id (e.g., header missing on the wire), the friendlier
        message still renders without a trailing parenthetical so the
        output stays tidy."""
        from botocore.exceptions import ClientError

        api = MagicMock()
        # Build a RoleNotAssumableException error chain with no request id.
        cause = ClientError(
            {
                'Error': {
                    'Code': 'RoleNotAssumableException',
                    'Message': 'cannot be assumed',
                },
                'ResponseMetadata': {'HTTPStatusCode': 400},
            },
            'CreateDeployment',
        )
        err = AmplifyError(f'Failed to create deployment: {cause}')
        err.__cause__ = cause
        api.create_deployment.side_effect = [err] * 6
        with patch(
            'awscli.customizations.amplifygen3.deploy.command.time.sleep'
        ):
            with self.assertRaises(AmplifyError) as ctx:
                self._call(api)
        msg = str(ctx.exception)
        self.assertIn('still propagating', msg)
        self.assertNotIn('RequestId', msg)

    def test_does_not_retry_other_error_codes(self):
        api = MagicMock()
        api.create_deployment.side_effect = _make_other_service_error(
            'InternalFailureException',
        )
        with patch(
            'awscli.customizations.amplifygen3.deploy.command.time.sleep',
        ) as mock_sleep:
            with self.assertRaises(AmplifyError) as ctx:
                self._call(api)
        self.assertEqual(api.create_deployment.call_count, 1)
        mock_sleep.assert_not_called()
        self.assertIn('InternalFailureException', str(ctx.exception))

    def test_does_not_retry_when_no_cause_chain(self):
        """Defense in depth: an ``AmplifyError`` raised without a chained
        ``ClientError`` (e.g., a future code path that builds a
        synthetic error) is not treated as RoleNotAssumableException."""
        api = MagicMock()
        api.create_deployment.side_effect = AmplifyError('synthetic failure')
        with patch(
            'awscli.customizations.amplifygen3.deploy.command.time.sleep',
        ) as mock_sleep:
            with self.assertRaises(AmplifyError):
                self._call(api)
        self.assertEqual(api.create_deployment.call_count, 1)
        mock_sleep.assert_not_called()

    def test_retry_message_written_to_stderr(self):
        api = MagicMock()
        api.create_deployment.side_effect = [
            _make_role_not_assumable_error(),
            _deployment_response(),
        ]
        captured = StringIO()
        with (
            patch(
                'awscli.customizations.amplifygen3.deploy.command.time.sleep'
            ),
            patch('sys.stderr', captured),
        ):
            self._call(api)
        msg = captured.getvalue()
        self.assertIn('IAM role still propagating', msg)
        self.assertIn('retrying in 2s', msg)
        self.assertIn('attempt 2/6', msg)


class TestDeployRetryWiring(unittest.TestCase):
    """``_deploy`` activates the retry path unconditionally, whether or
    not the app was provisioned in this run."""

    def test_pre_existing_app_still_retries(self):
        """A deploy against an already-existing app still retries
        RoleNotAssumableException -- the role may have been created by
        a separate, prior ``create``/``env create`` command and still be
        propagating through STS."""
        cmd, _ = _make_command()
        with _PatchContext(app_exists=True) as ctx:
            ctx.mock_api.create_deployment.side_effect = [
                _make_role_not_assumable_error(),
                _deployment_response(),
            ]
            with patch(
                'awscli.customizations.amplifygen3.deploy.command.time.sleep',
            ) as mock_sleep:
                result = cmd._run_main(
                    _make_parsed_args(),
                    _make_parsed_globals(),
                )
        self.assertEqual(result, 0)
        self.assertEqual(ctx.mock_api.create_deployment.call_count, 2)
        mock_sleep.assert_called_once_with(2)

    def test_freshly_provisioned_app_retries_role_not_assumable(self):
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False) as ctx:
            ctx.mock_api.create_deployment.side_effect = [
                _make_role_not_assumable_error(),
                _deployment_response(),
            ]
            with (
                patch('builtins.input', return_value='y'),
                patch(
                    'awscli.customizations.amplifygen3.deploy.command.time.sleep',
                ) as mock_sleep,
            ):
                result = cmd._deploy(
                    _make_parsed_args(),
                    _make_parsed_globals(),
                )
        self.assertEqual(result, 0)
        self.assertEqual(ctx.mock_api.create_deployment.call_count, 2)
        mock_sleep.assert_called_once_with(2)


class TestFilterFlag(unittest.TestCase):
    """--filter targets a subdirectory of a monorepo: the config is read
    from inside <path>, the server-side build is rooted there
    (RootDirectory), and the upload still runs from cwd (the workspace
    root). These tests exercise the flag end-to-end through _deploy, the
    same way the framework/new-app tests above do.
    """

    _EXPECTED_ROLE_ARNS = TestNewAppAutoCreation._EXPECTED_ROLE_ARNS

    def test_reads_config_from_filter_subdirectory(self):
        """The config file is resolved from <path>/amplify.jsonc, not the
        workspace-root amplify.jsonc."""
        cmd, _ = _make_command()
        with _PatchContext(
            config_data={'name': _APP},
            stored_root='apps/www',
        ) as ctx:
            with patch(
                'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
                return_value=True,
            ):
                cmd._deploy(
                    _make_parsed_args(filter='apps/www'),
                    _make_parsed_globals(),
                )
        # The second positional arg is the resolved config path.
        call_args, _ = ctx.mock_resolve_name.call_args
        self.assertEqual(
            call_args[1], os.path.join('apps/www', 'amplify.jsonc')
        )

    def test_rejects_path_escaping_cwd(self):
        """--filter must stay inside cwd: absolute paths and ones with a
        leading '..' escape the uploaded tree and are rejected (even when
        the path exists as a directory)."""
        cmd, _ = _make_command()
        for bad in ('../other', 'apps/../../etc', '/etc'):
            with _PatchContext() as ctx:
                with patch(
                    'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
                    return_value=True,
                ):
                    with self.assertRaises(AmplifyError) as cm:
                        cmd._deploy(
                            _make_parsed_args(filter=bad),
                            _make_parsed_globals(),
                        )
            self.assertIn('subdirectory of the current', str(cm.exception))
            ctx.mock_api.create_deployment.assert_not_called()

    def test_passes_filter_dir_to_resolve_app_name(self):
        """With --filter, the app subdirectory is threaded to
        resolve_app_name as project_dir so its package.json / dir-name
        fallbacks resolve against the app, not the workspace root (cwd). The
        explicit --name (name_arg) is left untouched -- the app-dir value is
        not put in the name_arg slot, where it would jump ahead of the
        app's package.json name."""
        cmd, _ = _make_command()
        with _PatchContext(  # app config has no name
            config_data={},
            stored_root='apps/www',
        ) as ctx:
            with patch(
                'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
                return_value=True,
            ):
                cmd._deploy(
                    _make_parsed_args(filter='apps/www'),
                    _make_parsed_globals(),
                )
        call_args, call_kwargs = ctx.mock_resolve_name.call_args
        # name_arg carries only the explicit --app (None here), NOT the
        # app-dir basename; the filter dir is passed as project_dir instead.
        self.assertIsNone(call_args[0])
        self.assertEqual(call_kwargs.get('project_dir'), 'apps/www')

    def test_config_name_wins_over_app_dir_fallback(self):
        """An explicit 'name' in the app config is used as-is; no app-dir
        fallback is computed."""
        cmd, _ = _make_command()
        with _PatchContext(
            config_data={'name': 'configured'},
            stored_root='apps/www',
        ) as ctx:
            with patch(
                'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
                return_value=True,
            ):
                cmd._deploy(
                    _make_parsed_args(filter='apps/www'),
                    _make_parsed_globals(),
                )
        # name_arg stays None -> resolve_app_name reads the config name.
        call_args, _ = ctx.mock_resolve_name.call_args
        self.assertIsNone(call_args[0])

    def test_fresh_config_written_to_filter_subdirectory(self):
        """When the app has no amplify.jsonc yet (existing app), the
        backfilled config is written to <path>/amplify.jsonc with the
        root_directory recorded -- not to the workspace root."""
        cmd, _ = _make_command()
        with _PatchContext(app_exists=True, config_file_exists=False) as ctx:
            # Stored root matches --filter (no mismatch), so the fresh config
            # legitimately records the root_directory.
            ctx.mock_api.get_app.return_value = {
                'AppName': _APP,
                'Web': {'BuildConfig': {'RootDirectory': 'apps/www'}},
            }
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stderr', new_callable=StringIO),
                patch(
                    'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
                    return_value=True,
                ),
            ):
                cmd._deploy(
                    _make_parsed_args(filter='apps/www'),
                    _make_parsed_globals(),
                )
        # The config writer was constructed against the subdir path...
        ctx.mock_config_cls.assert_any_call(
            os.path.join('apps/www', 'amplify.jsonc')
        )
        # ...and the config written there carries the filtered root_directory.
        written = ctx.mock_config_writer.write.call_args.args[0]
        self.assertEqual(written['deploy']['root_directory'], 'apps/www')

    def test_sets_root_directory_on_create_app(self):
        """--filter injects root_directory into the CreateApp build
        config so later source deploys build inside the subdirectory."""
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
                patch(
                    'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
                    return_value=True,
                ),
            ):
                cmd._deploy(
                    _make_parsed_args(filter='apps/www'),
                    _make_parsed_globals(),
                )
        ctx.mock_api.create_app.assert_called_once_with(
            _APP,
            role_arns=self._EXPECTED_ROLE_ARNS,
            build_config={
                **_DEFAULT_BUILD_CONFIG,
                'root_directory': 'apps/www',
            },
            backend_config=None,
            tags=None,
        )

    def test_configured_deploy_block_sent_to_create_app_with_root(self):
        """A new app whose amplify.jsonc already has a deploy block: that
        block is sent to CreateApp with the filter's root_directory
        injected -- and it is COPIED, not mutated in place."""
        cmd, _ = _make_command()
        configured = {
            'install': 'pnpm install --frozen-lockfile',
            'build': 'pnpm turbo build',
            'output_directory': 'out',
        }
        with _PatchContext(
            app_exists=False,
            config_data={'name': _APP, 'deploy': configured},
        ) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
                patch(
                    'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
                    return_value=True,
                ),
            ):
                cmd._deploy(
                    _make_parsed_args(filter='apps/www'),
                    _make_parsed_globals(),
                )
        ctx.mock_api.create_app.assert_called_once_with(
            _APP,
            role_arns=self._EXPECTED_ROLE_ARNS,
            build_config={**configured, 'root_directory': 'apps/www'},
            backend_config=None,
            tags=None,
        )
        # The configured block itself must not be mutated (copy, not in place).
        self.assertNotIn('root_directory', configured)
        # A configured block is authoritative -- no framework re-detection.
        ctx.mock_resolve_build_config.assert_not_called()

    def test_normalises_trailing_slash_in_root_directory(self):
        """A trailing slash on --filter is stripped before it is sent as
        RootDirectory."""
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
                patch(
                    'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
                    return_value=True,
                ),
            ):
                cmd._deploy(
                    _make_parsed_args(filter='apps/www/'),
                    _make_parsed_globals(),
                )
        _, kwargs = ctx.mock_api.create_app.call_args
        self.assertEqual(kwargs['build_config']['root_directory'], 'apps/www')

    def test_current_directory_filter_is_a_noop(self):
        """--filter . targets the workspace root itself, so no
        RootDirectory is sent and the build config is unchanged."""
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
                patch(
                    'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
                    return_value=True,
                ),
            ):
                cmd._deploy(
                    _make_parsed_args(filter='.'),
                    _make_parsed_globals(),
                )
        ctx.mock_api.create_app.assert_called_once_with(
            _APP,
            role_arns=self._EXPECTED_ROLE_ARNS,
            build_config=_DEFAULT_DEPLOY_BLOCK,
            backend_config=None,
            tags=None,
        )

    def test_detects_framework_in_filter_subdirectory(self):
        """Framework detection reads the filtered subdirectory's
        package.json, not the workspace root's."""
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
                patch(
                    'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
                    return_value=True,
                ),
            ):
                cmd._deploy(
                    _make_parsed_args(filter='apps/www'),
                    _make_parsed_globals(),
                )
        ctx.mock_resolve_build_config.assert_called_once_with('apps/www')

    def test_default_build_config_under_filter(self):
        """With no framework and no package.json, the deploy still produces a
        standard build config. get_default_build_config takes no directory --
        the install command's lockfile is always the upload root (cwd) -- so
        --filter doesn't change how it is called."""
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False) as ctx:
            # No framework detected (the default _PatchContext resolve result
            # is the standard npm block with framework_result None); the deploy
            # still produces a build config, resolved against the filter dir.
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
                patch(
                    'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
                    return_value=True,
                ),
            ):
                cmd._deploy(
                    _make_parsed_args(filter='apps/www'),
                    _make_parsed_globals(),
                )
        ctx.mock_resolve_build_config.assert_called_once_with('apps/www')

    def test_detected_framework_build_config_under_filter(self):
        """A detected framework still produces its build config under --filter.
        get_build_config is called with just the framework/version; the install
        command's lockfile is resolved from the upload root (cwd), not the app
        subdirectory."""
        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=False,
            framework_result=('nextjs', '16'),
            build_config={
                'install': 'npm ci',
                'build': 'npx @aws-amplifygen3/adapter-nextjs',
                'output_directory': '.amplify',
            },
        ) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
                patch(
                    'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
                    return_value=True,
                ),
            ):
                cmd._deploy(
                    _make_parsed_args(filter='apps/www'),
                    _make_parsed_globals(),
                )
        ctx.mock_resolve_build_config.assert_called_once_with('apps/www')

    def _refused(self, stored_root, filter_arg='apps/www', **ctx_kwargs):
        """Run a --filter deploy against an existing app whose stored root
        differs; return (the ValidationError, the patch context)."""
        cmd, _ = _make_command()
        with _PatchContext(stored_root=stored_root, **ctx_kwargs) as ctx:
            with (
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
                patch(
                    'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
                    return_value=True,
                ),
            ):
                with self.assertRaises(ValidationError) as cm:
                    cmd._deploy(
                        _make_parsed_args(filter=filter_arg),
                        _make_parsed_globals(),
                    )
        return cm.exception, ctx

    def test_refuses_existing_app_root_directory_mismatch(self):
        """A deploy can't change an existing app's stored RootDirectory, so
        a --filter naming another one is refused (exit 252) with the app
        edit that changes it, not built in the stored root."""
        error, _ = self._refused('apps/old')
        self.assertEqual(
            str(error),
            'App "my-app" builds in apps/old, but --filter names apps/www. '
            "A deploy can't change an app's root directory, so nothing was "
            'deployed. Change it, then deploy again.',
        )
        self.assertEqual(
            error.hint,
            'aws amplifygen3 app edit --app my-app --root-dir apps/www',
        )
        self.assertEqual(error.code, 'ROOT_DIRECTORY_MISMATCH')
        self.assertEqual(error.exit_code, PARAM_VALIDATION_ERROR_RC)

    def test_refuses_filter_on_an_app_with_no_stored_root(self):
        """The app builds in the upload root (no RootDirectory, as an app
        first deployed without --filter has): --filter apps/www is refused,
        rather than building the workspace root."""
        error, _ = self._refused(None)
        self.assertIn(
            'App "my-app" builds in the root of the upload, but --filter '
            'names apps/www.',
            str(error),
        )
        self.assertEqual(
            error.hint,
            'aws amplifygen3 app edit --app my-app --root-dir apps/www',
        )

    def test_mismatch_is_refused_before_anything_is_written_or_uploaded(self):
        """The config has no deploy block, so the deploy would backfill one:
        a refused deploy writes nothing, uploads nothing and creates
        nothing."""
        _, ctx = self._refused(
            'apps/old',
            config_file_exists=True,
            config_data={'name': _APP, 'env': {'preview': {}}},
        )
        ctx.mock_config_writer.write.assert_not_called()
        ctx.mock_config_writer.update_build.assert_not_called()
        ctx.mock_api.create_source_upload.assert_not_called()
        ctx.mock_uploader.upload_source.assert_not_called()
        ctx.mock_api.create_app.assert_not_called()
        ctx.mock_api.create_deployment.assert_not_called()

    def test_no_refusal_when_existing_root_directory_matches(self):
        """The stored RootDirectory is the one --filter names, however it
        is spelled: the deploy goes ahead."""
        for stored in ('apps/www', 'apps/www/', './apps/www', 'apps\\www'):
            with self.subTest(stored=stored):
                cmd, _ = _make_command()
                with _PatchContext(stored_root=stored) as ctx:
                    with (
                        patch('sys.stderr', new_callable=StringIO),
                        patch(
                            'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
                            return_value=True,
                        ),
                    ):
                        cmd._deploy(
                            _make_parsed_args(filter='apps/www'),
                            _make_parsed_globals(),
                        )
                ctx.mock_api.create_deployment.assert_called_once()

    def test_rejects_missing_directory(self):
        """A --filter path that is not a directory fails fast, before any
        upload or deployment."""
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            with patch(
                'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
                return_value=False,
            ):
                with self.assertRaises(AmplifyError) as cm:
                    cmd._deploy(
                        _make_parsed_args(filter='apps/missing'),
                        _make_parsed_globals(),
                    )
        self.assertIn('not a directory', str(cm.exception))
        ctx.mock_api.create_deployment.assert_not_called()

    def test_app_flag_with_existing_app_rooted_elsewhere(self):
        """--app naming an existing app whose stored root differs from
        --filter: refused, naming the STORED root, and the app is never
        re-created or repointed by a deploy.

        Scenario: `deploy --filter apps/web --app my-app` where my-app
        already exists rooted at apps/admin.
        """
        cmd, _ = _make_command()
        with _PatchContext(stored_root='apps/admin') as ctx:
            with (
                patch('sys.stderr', new_callable=StringIO),
                patch(
                    'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
                    return_value=True,
                ),
            ):
                with self.assertRaises(ValidationError) as cm:
                    cmd._deploy(
                        _make_parsed_args(app='my-app', filter='apps/web'),
                        _make_parsed_globals(),
                    )
        self.assertIn('builds in apps/admin', str(cm.exception))
        self.assertEqual(
            cm.exception.hint,
            'aws amplifygen3 app edit --app my-app --root-dir apps/web',
        )
        ctx.mock_api.create_app.assert_not_called()
        ctx.mock_api.update_app.assert_not_called()
        ctx.mock_api.create_deployment.assert_not_called()

    def test_new_name_at_filter_root_is_created_without_claim_check(self):
        """A --filter deploy to a name that does not exist creates the
        app rooted at the filter path. Deploy resolves purely by app
        NAME and never checks whether another app already claims that
        directory -- so nothing here prevents two apps targeting the
        same app dir. This pins the current (unguarded) behavior; if a
        "directory already claimed" guard is added, update this test.

        Scenario: `deploy --filter apps/web --app my-app` where my-app
        does not exist yet (and, conceptually, apps/web is already owned by
        another app).
        """
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
                patch(
                    'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
                    return_value=True,
                ),
            ):
                cmd._deploy(
                    _make_parsed_args(app='my-app', filter='apps/web'),
                    _make_parsed_globals(),
                )
        # Created at the filter path, no collision check upstream.
        ctx.mock_api.create_app.assert_called_once_with(
            _APP,
            role_arns=self._EXPECTED_ROLE_ARNS,
            build_config={
                **_DEFAULT_BUILD_CONFIG,
                'root_directory': 'apps/web',
            },
            backend_config=None,
            tags=None,
        )
        # The only app lookup was by the resolved name -- there is no
        # reverse "is apps/web already claimed?" query. This is the gap.
        for call in ctx.mock_api.get_app.call_args_list:
            self.assertEqual(call.args[0], _APP)

    def test_rejects_combination_with_prebuilt(self):
        """--filter and --prebuilt are mutually exclusive: prebuilt skips
        the server-side build, leaving nothing for --filter to act on. The
        combination is rejected before any upload or deployment."""
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            with self.assertRaises(AmplifyError) as cm:
                cmd._deploy(
                    _make_parsed_args(filter='apps/www', prebuilt=''),
                    _make_parsed_globals(),
                )
        self.assertIn('cannot be combined with --prebuilt', str(cm.exception))
        ctx.mock_api.create_deployment.assert_not_called()


class TestBackendReadinessGate(unittest.TestCase):
    """Deploy refuses a backend in a failure state and otherwise sends the
    deployment immediately -- the service applies it once the backend is
    ready, so the CLI does no waiting.

    The gate reads ``Backend.Status`` from GetApp: PAUSED/DELETING block
    the deploy; anything else (no backend, READY, or a still-provisioning
    status) proceeds.
    """

    def test_non_failure_statuses_deploy_immediately(self):
        # None (frontend-only), READY, and a still-provisioning CREATING all
        # proceed straight to the deployment with no waiting.
        for backend_config in (
            None,
            {'Status': 'READY'},
            {'Status': 'CREATING'},
        ):
            cmd, _ = _make_command()
            app = {'AppName': _APP}
            if backend_config is not None:
                app['Backend'] = backend_config
            with _PatchContext(app_exists=True) as ctx:
                ctx.mock_api.get_app.return_value = app
                with patch('sys.stdout', new_callable=StringIO):
                    result = cmd._deploy(
                        _make_parsed_args(), _make_parsed_globals()
                    )
            self.assertEqual(result, 0)
            ctx.mock_api.create_deployment.assert_called_once()

    def test_new_app_with_backend_deploys(self):
        # The new-app branch derives CREATING from a configured backend
        # section, which is not a failure state, so the deploy proceeds.
        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=False,
            config_file_exists=True,
            config_data={
                'name': _APP,
                'deploy': _DEFAULT_DEPLOY_BLOCK,
                'backend': {'Database': {'MaxMemoryGiB': 8}},
            },
        ) as ctx:
            with patch('sys.stdout', new_callable=StringIO):
                result = cmd._deploy(
                    _make_parsed_args(), _make_parsed_globals()
                )
        self.assertEqual(result, 0)
        ctx.mock_api.create_deployment.assert_called_once()

    def test_terminal_backend_status_blocks_deploy_before_upload(self):
        # A backend in a failure state fails the gate before the upload, so
        # neither the upload nor the deployment runs.
        for status in ('PAUSED', 'DELETING'):
            cmd, _ = _make_command()
            with _PatchContext(app_exists=True) as ctx:
                ctx.mock_api.get_app.return_value = {
                    'AppName': _APP,
                    'Backend': {'Status': status},
                }
                with patch('sys.stdout', new_callable=StringIO):
                    with self.assertRaises(AmplifyError) as cm:
                        cmd._deploy(
                            _make_parsed_args(), _make_parsed_globals()
                        )
            self.assertIn(status, str(cm.exception))
            ctx.mock_api.create_source_upload.assert_not_called()
            ctx.mock_api.create_deployment.assert_not_called()


class TestBackendOnExistingApp(unittest.TestCase):
    """When an app already exists but has no backend, a deploy whose local
    amplify.jsonc declares a ``backend`` section adds the backend to the
    existing app via UpdateApp -- the deploy-time analogue of create-time
    backend provisioning."""

    _BACKEND = {
        'auth': {'trustedOrigins': ['https://example.com']},
        'database': {'maxBackendCapacityUnits': 16},
    }

    def _config(self, backend):
        data = {'name': _APP, 'deploy': _DEFAULT_DEPLOY_BLOCK}
        if backend is not None:
            data['backend'] = backend
        return data

    def test_adds_backend_when_cloud_app_has_none(self):
        # Existing app with no Backend (stored status None) + a local
        # backend section -> UpdateApp asks for a backend with {}; the
        # section's auth and database go with each deployment instead.
        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=True,
            config_file_exists=True,
            config_data=self._config(self._BACKEND),
        ) as ctx:
            # get_app default is {'AppName': _APP}: no backend.
            with patch('sys.stdout', new_callable=StringIO):
                result = cmd._deploy(
                    _make_parsed_args(), _make_parsed_globals()
                )
        self.assertEqual(result, 0)
        ctx.mock_api.update_app.assert_called_once_with(
            _APP, backend_config={}
        )
        # The deploy still proceeds after provisioning the backend.
        ctx.mock_api.create_deployment.assert_called_once()

    def test_empty_backend_section_still_adds_backend(self):
        # Presence of the key is what counts: {} is "add an empty backend".
        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=True,
            config_file_exists=True,
            config_data=self._config({}),
        ) as ctx:
            with patch('sys.stdout', new_callable=StringIO):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_api.update_app.assert_called_once_with(
            _APP, backend_config={}
        )

    def test_no_backend_section_leaves_app_untouched(self):
        # No local backend -> frontend-only, no UpdateApp.
        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=True,
            config_file_exists=True,
            config_data=self._config(None),
        ) as ctx:
            with patch('sys.stdout', new_callable=StringIO):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_api.update_app.assert_not_called()

    def test_does_not_add_backend_when_cloud_app_already_has_one(self):
        # The cloud app already carries a backend: UpdateApp can only add,
        # never remove or replace, so a local backend section is a no-op here.
        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=True,
            config_file_exists=True,
            config_data=self._config(self._BACKEND),
        ) as ctx:
            ctx.mock_api.get_app.return_value = {
                'AppName': _APP,
                'Backend': {'Status': 'READY'},
            }
            with patch('sys.stdout', new_callable=StringIO):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_api.update_app.assert_not_called()

    def test_backend_not_added_on_new_app_path(self):
        # A brand-new app gets its backend through CreateApp (create path),
        # not UpdateApp, so the existing-app branch never fires.
        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=False,
            config_file_exists=True,
            config_data=self._config(self._BACKEND),
        ) as ctx:
            with patch('sys.stdout', new_callable=StringIO):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_api.update_app.assert_not_called()
        ctx.mock_api.create_app.assert_called_once()


class TestBackendDeleteOnExistingApp(unittest.TestCase):
    """--allow-destroy deletes an app's backend only when the cloud app has
    one and amplify.jsonc no longer declares it, and only after listing what
    the deletion destroys and getting a confirmation (or --yes). In every
    other case the flag has no effect, and the deploy says so on stderr
    rather than ignoring it silently."""

    _READY_APP = {'AppName': _APP, 'Backend': {'Status': 'READY'}}
    _ENVIRONMENTS = [
        {'EnvironmentName': 'preview'},
        {'EnvironmentName': 'production'},
        {'EnvironmentName': 'staging'},
    ]
    _CI_MODE = 'awscli.customizations.amplifygen3.app.utils._is_ci_mode'

    def _frontend_only_config(self):
        return {'name': _APP, 'deploy': _DEFAULT_DEPLOY_BLOCK}

    def _backend_config(self):
        return {
            'name': _APP,
            'deploy': _DEFAULT_DEPLOY_BLOCK,
            'backend': {'Database': {'MaxMemoryGiB': 32}},
        }

    def _deploy(
        self,
        config_data,
        *,
        cloud_app=None,
        app_exists=True,
        ci_mode=False,
        reply=None,
        environments=None,
        list_error=None,
        **arg_overrides,
    ):
        """Run _deploy; return (result, ctx, stdout, stderr)."""
        cmd, _ = _make_command()
        input_patch = (
            patch('builtins.input', return_value=reply)
            if reply is not None
            else patch(
                'builtins.input',
                side_effect=AssertionError('unexpected confirmation prompt'),
            )
        )
        with _PatchContext(
            app_exists=app_exists,
            config_file_exists=True,
            config_data=config_data,
        ) as ctx:
            if cloud_app is not None:
                ctx.mock_api.get_app.return_value = dict(cloud_app)
            if list_error is not None:
                ctx.mock_api.list_environments.side_effect = list_error
            else:
                ctx.mock_api.list_environments.return_value = list(
                    self._ENVIRONMENTS
                    if environments is None
                    else environments
                )
            with (
                patch('sys.stdout', new_callable=StringIO) as out,
                patch('sys.stderr', new_callable=StringIO) as err,
                patch(self._CI_MODE, return_value=ci_mode),
                input_patch,
            ):
                result = cmd._deploy(
                    _make_parsed_args(**arg_overrides),
                    _make_parsed_globals(),
                )
        return result, ctx, out.getvalue(), err.getvalue()

    # -- the destructive case: cloud has a backend, file declares none ----

    def test_yes_deletes_backend_without_prompting_then_deploys(self):
        result, ctx, _, err = self._deploy(
            self._frontend_only_config(),
            cloud_app=self._READY_APP,
            allow_destroy=True,
            yes=True,
        )
        self.assertEqual(result, 0)
        ctx.mock_api.delete_backend_from_app.assert_called_once_with(_APP)
        ctx.mock_api.create_deployment.assert_called_once()
        self.assertIn('will delete the backend of app "my-app"', err)

    def test_lists_every_environment_and_flags_production(self):
        _, _, _, err = self._deploy(
            self._frontend_only_config(),
            cloud_app=self._READY_APP,
            allow_destroy=True,
            yes=True,
        )
        self.assertIn('whatever --env says', err)
        self.assertIn('- preview: its database and sign-in users', err)
        self.assertIn(
            '- production (production): its database and sign-in users', err
        )
        self.assertIn('- staging: its database and sign-in users', err)
        self.assertIn('cannot be undone', err)

    def test_summary_is_written_before_the_delete_call(self):
        cmd, _ = _make_command()
        seen = {}
        with _PatchContext(
            app_exists=True,
            config_file_exists=True,
            config_data=self._frontend_only_config(),
        ) as ctx:
            ctx.mock_api.get_app.return_value = dict(self._READY_APP)
            ctx.mock_api.list_environments.return_value = list(
                self._ENVIRONMENTS
            )
            with (
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO) as err,
                patch(self._CI_MODE, return_value=False),
            ):
                ctx.mock_api.delete_backend_from_app.side_effect = (
                    lambda _app: seen.setdefault('stderr', err.getvalue())
                )
                cmd._deploy(
                    _make_parsed_args(allow_destroy=True, yes=True),
                    _make_parsed_globals(),
                )
        self.assertIn('production', seen['stderr'])

    def test_interactive_yes_reply_deletes_backend(self):
        result, ctx, _, err = self._deploy(
            self._frontend_only_config(),
            cloud_app=self._READY_APP,
            allow_destroy=True,
            reply='y',
        )
        self.assertEqual(result, 0)
        self.assertIn('[y/N]', err)
        ctx.mock_api.delete_backend_from_app.assert_called_once_with(_APP)
        ctx.mock_api.create_deployment.assert_called_once()

    def test_declined_prompt_deletes_nothing_and_deploys_nothing(self):
        for reply in ('n', '', 'no', 'maybe'):
            with self.subTest(reply=reply):
                result, ctx, out, _ = self._deploy(
                    self._frontend_only_config(),
                    cloud_app=self._READY_APP,
                    allow_destroy=True,
                    reply=reply,
                )
                self.assertEqual(result, 0)
                ctx.mock_api.delete_backend_from_app.assert_not_called()
                ctx.mock_api.create_deployment.assert_not_called()
                ctx.mock_uploader.upload_source.assert_not_called()
                self.assertIn('Deploy cancelled', out)
                self.assertIn('nothing was deployed', out)

    def test_declined_prompt_sets_structured_result(self):
        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=True,
            config_file_exists=True,
            config_data=self._frontend_only_config(),
        ) as ctx:
            ctx.mock_api.get_app.return_value = dict(self._READY_APP)
            ctx.mock_api.list_environments.return_value = []
            with (
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
                patch(self._CI_MODE, return_value=False),
                patch('builtins.input', return_value='n'),
            ):
                cmd._deploy(
                    _make_parsed_args(allow_destroy=True),
                    _make_parsed_globals(),
                )
        self.assertEqual(cmd._result['AppName'], _APP)
        self.assertFalse(cmd._result['Deployed'])
        self.assertFalse(cmd._result['BackendDeleted'])
        self.assertIn('Deploy cancelled', cmd._result['Message'])

    def test_ci_mode_without_yes_fails_before_deleting_or_uploading(self):
        from awscli.customizations.amplifygen3.exceptions import (
            ValidationError,
        )

        with self.assertRaises(ValidationError) as raised:
            self._deploy(
                self._frontend_only_config(),
                cloud_app=self._READY_APP,
                allow_destroy=True,
                ci_mode=True,
            )
        self.assertIn('--yes', str(raised.exception.hint))

    def test_ci_mode_without_yes_makes_no_destructive_call(self):
        from awscli.customizations.amplifygen3.exceptions import (
            ValidationError,
        )

        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=True,
            config_file_exists=True,
            config_data=self._frontend_only_config(),
        ) as ctx:
            ctx.mock_api.get_app.return_value = dict(self._READY_APP)
            ctx.mock_api.list_environments.return_value = []
            with (
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
                patch(self._CI_MODE, return_value=True),
            ):
                with self.assertRaises(ValidationError):
                    cmd._deploy(
                        _make_parsed_args(allow_destroy=True),
                        _make_parsed_globals(),
                    )
        ctx.mock_api.delete_backend_from_app.assert_not_called()
        ctx.mock_api.create_deployment.assert_not_called()
        ctx.mock_uploader.upload_source.assert_not_called()

    def test_unreadable_environment_list_still_warns_for_every_environment(
        self,
    ):
        result, ctx, _, err = self._deploy(
            self._frontend_only_config(),
            cloud_app=self._READY_APP,
            allow_destroy=True,
            yes=True,
            list_error=AmplifyError('Failed to list environments: boom'),
        )
        self.assertEqual(result, 0)
        self.assertIn('every environment, production included', err)
        self.assertIn('could not be read', err)
        ctx.mock_api.delete_backend_from_app.assert_called_once_with(_APP)

    def test_empty_environment_list_does_not_claim_a_read_failure(self):
        _, _, _, err = self._deploy(
            self._frontend_only_config(),
            cloud_app=self._READY_APP,
            allow_destroy=True,
            yes=True,
            environments=[],
        )
        self.assertIn('every environment, production included', err)
        self.assertNotIn('could not be read', err)

    def test_does_not_delete_backend_without_allow_destroy(self):
        # The default: a drift that would remove the backend is ignored and
        # the deploy proceeds normally, leaving the backend in place.
        result, ctx, _, err = self._deploy(
            self._frontend_only_config(),
            cloud_app=self._READY_APP,
        )
        self.assertEqual(result, 0)
        ctx.mock_api.delete_backend_from_app.assert_not_called()
        ctx.mock_api.list_environments.assert_not_called()
        ctx.mock_api.create_deployment.assert_called_once()
        # The ignored drift is surfaced so it isn't silent.
        self.assertIn('--allow-destroy', err)

    # -- no-effect cases: the flag must say so, never prompt or delete -----

    def test_backend_still_declared_says_flag_has_no_effect(self):
        # An ordinary deploy that still declares the backend says so.
        result, ctx, _, err = self._deploy(
            self._backend_config(),
            cloud_app=self._READY_APP,
            allow_destroy=True,
        )
        self.assertEqual(result, 0)
        ctx.mock_api.delete_backend_from_app.assert_not_called()
        ctx.mock_api.update_app.assert_not_called()
        ctx.mock_api.create_deployment.assert_called_once()
        self.assertIn('--allow-destroy has no effect', err)
        self.assertIn('amplify.jsonc still declares a backend', err)
        self.assertIn('nothing will be deleted', err)
        # The edited block isn't applied either; say so.
        self.assertIn("edits to the backend block's settings", err)

    def test_frontend_only_app_says_flag_has_no_effect(self):
        result, ctx, _, err = self._deploy(
            self._frontend_only_config(),
            allow_destroy=True,
        )
        self.assertEqual(result, 0)
        ctx.mock_api.delete_backend_from_app.assert_not_called()
        self.assertIn('--allow-destroy has no effect', err)
        self.assertIn('has no backend', err)

    def test_backend_being_added_says_flag_has_no_effect(self):
        result, ctx, _, err = self._deploy(
            self._backend_config(),
            allow_destroy=True,
        )
        self.assertEqual(result, 0)
        ctx.mock_api.delete_backend_from_app.assert_not_called()
        ctx.mock_api.update_app.assert_called_once()
        self.assertIn('--allow-destroy has no effect', err)
        self.assertIn('creates one from amplify.jsonc', err)

    def test_new_app_says_flag_has_no_effect(self):
        result, ctx, _, err = self._deploy(
            self._frontend_only_config(),
            app_exists=False,
            allow_destroy=True,
        )
        self.assertEqual(result, 0)
        ctx.mock_api.delete_backend_from_app.assert_not_called()
        self.assertIn('--allow-destroy has no effect', err)
        self.assertIn('does not exist yet', err)

    def test_no_note_without_the_flag(self):
        _, _, _, err = self._deploy(
            self._backend_config(),
            cloud_app=self._READY_APP,
        )
        self.assertNotIn('--allow-destroy', err)

    def test_yes_without_allow_destroy_says_it_has_no_effect(self):
        result, ctx, _, err = self._deploy(
            self._frontend_only_config(),
            cloud_app=self._READY_APP,
            yes=True,
        )
        self.assertEqual(result, 0)
        ctx.mock_api.delete_backend_from_app.assert_not_called()
        self.assertIn(
            'Note: --yes has no effect: there is no app name or backend '
            'deletion (--allow-destroy) to confirm.',
            err,
        )


class TestNewAppRoleCleanup(unittest.TestCase):
    """A deploy that creates the app deletes the IAM roles it made for it
    when CreateApp fails, instead of orphaning them."""

    _ROLES = [
        'Amplify-proj-production-role-aabb0011',
        'Amplify-proj-preview-role-ccdd2233',
    ]

    def _deploy(self, create_app_error):
        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=False,
            config_file_exists=True,
            config_data={'name': _APP, 'deploy': _DEFAULT_DEPLOY_BLOCK},
        ) as ctx:
            ctx.mock_api.create_app.side_effect = create_app_error
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO) as err,
            ):
                with self.assertRaises(type(create_app_error)):
                    cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        return ctx, err.getvalue()

    def test_failed_create_app_deletes_both_roles(self):
        ctx, _ = self._deploy(AmplifyError('Conflict'))
        self.assertEqual(
            [c.args[1] for c in ctx.mock_delete_iam_role.call_args_list],
            self._ROLES,
        )
        ctx.mock_api.create_deployment.assert_not_called()

    def test_ctrl_c_during_create_app_deletes_both_roles(self):
        ctx, _ = self._deploy(KeyboardInterrupt())
        self.assertEqual(ctx.mock_delete_iam_role.call_count, 2)

    def test_a_role_that_cannot_be_deleted_is_named_and_the_error_kept(self):
        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=False,
            config_file_exists=True,
            config_data={'name': _APP, 'deploy': _DEFAULT_DEPLOY_BLOCK},
        ) as ctx:
            ctx.mock_api.create_app.side_effect = AmplifyError('Conflict')
            ctx.mock_delete_iam_role.side_effect = [
                AmplifyError('AccessDenied'),
                True,
            ]
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO) as err,
            ):
                with self.assertRaises(AmplifyError) as raised:
                    cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        self.assertEqual(str(raised.exception), 'Conflict')
        self.assertIn(
            'could not delete IAM role Amplify-proj-production-role-aabb0011',
            err.getvalue(),
        )
        self.assertEqual(ctx.mock_delete_iam_role.call_count, 2)

    def test_successful_create_app_keeps_the_roles(self):
        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=False,
            config_file_exists=True,
            config_data={'name': _APP, 'deploy': _DEFAULT_DEPLOY_BLOCK},
        ) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        ctx.mock_delete_iam_role.assert_not_called()


class TestNewAppNameValidation(unittest.TestCase):
    """A deploy that creates the app rejects a name the deployment service
    would reject (``/name violates "pattern"``) before creating anything; a
    deploy of an existing app never checks its name."""

    def _deploy(self, name, *, app_exists):
        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=app_exists,
            config_file_exists=True,
            config_data={'name': name, 'deploy': _DEFAULT_DEPLOY_BLOCK},
        ) as ctx:
            ctx.mock_resolve_name.return_value = (name, APP_NAME_FROM_CONFIG)
            ctx.mock_api.get_app.return_value = (
                {'AppName': name} if app_exists else None
            )
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                try:
                    result = cmd._deploy(
                        _make_parsed_args(), _make_parsed_globals()
                    )
                    error = None
                except AmplifyError as e:
                    result, error = None, e
        return result, error, ctx

    def test_invalid_new_app_name_fails_before_creating_anything(self):
        from awscli.customizations.amplifygen3.exceptions import (
            ValidationError,
        )

        _, error, ctx = self._deploy('MyApp', app_exists=False)
        self.assertIsInstance(error, ValidationError)
        self.assertIn('App name "MyApp" is invalid', str(error))
        self.assertIn('Try "myapp"', error.hint)
        self.assertIn('--app', error.hint)
        ctx.mock_create_iam_roles.assert_not_called()
        ctx.mock_api.create_app.assert_not_called()
        ctx.mock_uploader.upload_source.assert_not_called()
        ctx.mock_api.create_deployment.assert_not_called()

    def test_valid_new_app_name_creates_and_deploys(self):
        result, error, ctx = self._deploy('sample-app', app_exists=False)
        self.assertIsNone(error)
        self.assertEqual(result, 0)
        ctx.mock_api.create_app.assert_called_once()
        ctx.mock_api.create_deployment.assert_called_once()

    def test_existing_app_with_an_invalid_name_is_not_blocked(self):
        # Apps created before the check (e.g. "MyApp") must stay
        # reachable; the deploy itself is the service's to accept or not.
        result, error, ctx = self._deploy('MyApp', app_exists=True)
        self.assertIsNone(error)
        self.assertEqual(result, 0)
        ctx.mock_api.create_app.assert_not_called()
        ctx.mock_api.create_deployment.assert_called_once()


class TestSourceUploadConfigFile(unittest.TestCase):
    """deploy hands the uploader the config it read and the name the
    server-side build reads it from: ``amplify.jsonc`` in the build's root
    directory, whatever ``--config`` named the local file. That root is the
    app's stored RootDirectory for an existing app (a deploy cannot change
    it), and --filter's for an app the deploy creates."""

    def _deploy(
        self,
        *,
        stored_root=None,
        app_exists=True,
        config_on_disk=False,
        **arg_overrides,
    ):
        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=app_exists,
            config_file_exists=True,
            config_data={'name': _APP, 'deploy': _DEFAULT_DEPLOY_BLOCK},
        ) as ctx:
            if app_exists:
                app = {'AppName': _APP}
                if stored_root is not None:
                    app['Web'] = {
                        'BuildConfig': {'RootDirectory': stored_root}
                    }
                ctx.mock_api.get_app.return_value = app
            with (
                patch(
                    'awscli.customizations.amplifygen3.deploy.command.'
                    'os.path.isdir',
                    return_value=True,
                ),
                patch(
                    'awscli.customizations.amplifygen3.deploy.command.'
                    'os.path.isfile',
                    return_value=config_on_disk,
                ),
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO) as err,
            ):
                cmd._deploy(
                    _make_parsed_args(**arg_overrides),
                    _make_parsed_globals(),
                )
        kwargs = ctx.mock_uploader.upload_source.call_args.kwargs
        return (
            kwargs['config_path'],
            kwargs['config_arcname'],
        ), err.getvalue()

    def test_default_config(self):
        uploaded, _ = self._deploy()
        self.assertEqual(uploaded, ('amplify.jsonc', 'amplify.jsonc'))

    def test_config_flag(self):
        uploaded, _ = self._deploy(config='amplify1.jsonc')
        self.assertEqual(uploaded, ('amplify1.jsonc', 'amplify.jsonc'))

    def test_filter_matching_the_stored_root(self):
        uploaded, _ = self._deploy(
            filter='apps/web',
            config='staging.jsonc',
            stored_root='apps/web',
        )
        self.assertEqual(
            uploaded,
            (
                os.path.join('apps/web', 'staging.jsonc'),
                'apps/web/amplify.jsonc',
            ),
        )

    def test_no_filter_on_an_app_with_a_stored_root(self):
        # No --filter, so nothing to refuse, but the build still runs in
        # the stored root and reads its config there.
        uploaded, _ = self._deploy(stored_root='apps/web')
        self.assertEqual(uploaded, ('amplify.jsonc', 'apps/web/amplify.jsonc'))

    def test_stored_root_is_normalized(self):
        for stored, expected in (
            ('./apps/web/', 'apps/web/amplify.jsonc'),
            ('apps\\web', 'apps/web/amplify.jsonc'),
            ('.', 'amplify.jsonc'),
            ('', 'amplify.jsonc'),
        ):
            with self.subTest(stored=stored):
                uploaded, _ = self._deploy(stored_root=stored)
                self.assertEqual(uploaded[1], expected)

    def test_new_app_uses_the_filter_root(self):
        # CreateApp stores --filter's directory as the app's root.
        uploaded, _ = self._deploy(
            filter='apps/web',
            config='staging.jsonc',
            app_exists=False,
        )
        self.assertEqual(uploaded[1], 'apps/web/amplify.jsonc')


class TestSourceUploadOutputDirectory(unittest.TestCase):
    """Which build output directory a source deploy tells the uploader to
    drop. Resolution mirrors resolve_deployment_source, so a source deploy
    excludes exactly what a --prebuilt deploy would have uploaded."""

    def _passed_output_dir(self, ctx):
        return ctx.mock_uploader.upload_source.call_args.kwargs[
            'output_directory'
        ]

    def test_uses_the_configured_deploy_block(self):
        cmd, _ = _make_command()
        deploy_block = dict(_DEFAULT_DEPLOY_BLOCK)
        deploy_block['output_directory'] = '.amplify'
        config = {'name': _APP, 'deploy': deploy_block}
        with _PatchContext(config_data=config) as ctx:
            with (
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        self.assertEqual(self._passed_output_dir(ctx), '.amplify')

    def test_resolves_a_detected_block_with_no_config_file(self):
        """The case `local init` can never cover: a frontend-only app
        with no amplify.jsonc at all still gets its detected output
        directory dropped from the upload."""
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False, config_file_exists=False) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        self.assertEqual(
            self._passed_output_dir(ctx),
            _DEFAULT_BUILD_CONFIG['output_directory'],
        )
        # And nothing was written to disk to achieve it.
        ctx.mock_config_writer.write.assert_not_called()

    def test_prefixes_the_filter_directory(self):
        """A source upload is rooted at cwd while output_directory is
        relative to the config file, so under --filter the two differ."""
        cmd, _ = _make_command()
        config = {'name': _APP, 'deploy': dict(_DEFAULT_DEPLOY_BLOCK)}
        with _PatchContext(config_data=config, stored_root='apps/www') as ctx:
            with (
                patch(
                    'awscli.customizations.amplifygen3.deploy.command.os.path.isdir',
                    return_value=True,
                ),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(
                    _make_parsed_args(filter='apps/www'),
                    _make_parsed_globals(),
                )
        self.assertEqual(
            self._passed_output_dir(ctx),
            os.path.join('apps/www', 'dist'),
        )

    def test_tolerates_a_non_dict_build_block(self):
        """A hand-written amplify.jsonc can put anything under ``build``;
        only ``deploy`` is type-checked upfront."""
        cmd, _ = _make_command()
        config = {
            'name': _APP,
            'deploy': dict(_DEFAULT_DEPLOY_BLOCK),
            'build': 'npm run build',
        }
        with _PatchContext(config_data=config) as ctx:
            with (
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        self.assertEqual(self._passed_output_dir(ctx), 'dist')

    def test_is_none_when_nothing_configures_an_output_directory(self):
        cmd, _ = _make_command()
        config = {'name': _APP, 'deploy': {'build': 'npm run build'}}
        with _PatchContext(config_data=config) as ctx:
            with (
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        self.assertIsNone(self._passed_output_dir(ctx))

    def test_prebuilt_deploy_does_not_pass_an_output_dir(self):
        """--prebuilt takes a different uploader entry point; the source
        exclusion must not leak into it (the output dir IS the payload)."""
        cmd, _ = _make_command()
        config = {
            'name': _APP,
            'deploy': dict(_DEFAULT_DEPLOY_BLOCK),
        }
        with _PatchContext(config_data=config) as ctx:
            with (
                patch(
                    'awscli.customizations.amplifygen3.deploy.source.os.path.isdir',
                    return_value=True,
                ),
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                cmd._deploy(
                    _make_parsed_args(prebuilt=''), _make_parsed_globals()
                )
        ctx.mock_uploader.upload_source.assert_not_called()
        ctx.mock_uploader.upload_output_dir.assert_called_once()


_SITE_URL = 'https://preview-x--my-app.amplify.app'
_DOMAIN_URL = 'https://d-abc123--my-app.amplify.app'
_BACKEND_URL = 'https://abc123.backend.example'
_HEALTH_URL = _BACKEND_URL + '/health'
_APPLIED_TWO = {
    'Status': 'SUCCEEDED',
    'AppliedMigrationNames': [
        '20261101000000_create_slots.sql',
        '20261102000000_add_owner.sql',
    ],
    'SkippedMigrationNames': ['20261001000000_base.sql'],
}


class TestReadinessAfterDeploy(unittest.TestCase):
    """After a waited deploy succeeds, deploy says whether the backend is
    READY, which migrations the deployment applied, and whether the URL it
    printed answers. None of it changes the exit code."""

    def _run(
        self,
        *,
        backend=True,
        codes=None,
        execution=_APPLIED_TWO,
        alias_url=_SITE_URL,
        parsed_args=None,
        output=None,
        app_backend_status='READY',
        get_app_error=None,
        config=None,
        ca_bundle=None,
        http_open=None,
    ):
        deployment = {
            'DeploymentId': _DEPLOYMENT_ID,
            'Status': 'SUCCEEDED',
            'DomainName': _DOMAIN_URL,
        }
        if backend:
            if execution is not None:
                deployment['Steps'] = {'Migration': execution}
            deployment['EnvironmentVariables'] = [
                {
                    'Key': 'AMPLIFY_BACKEND_URL',
                    'Value': _BACKEND_URL,
                    'Type': 'PLAINTEXT',
                },
                {
                    'Key': 'AMPLIFY_BACKEND_PUBLISHABLE_KEY',
                    'Value': 'hpk_x',
                    'Type': 'PLAINTEXT',
                },
            ]
        if config is None:
            config = {'name': _APP, 'deploy': dict(_DEFAULT_DEPLOY_BLOCK)}
            if backend:
                config['backend'] = {}
        app = {'AppName': _APP}
        if backend:
            app['Backend'] = {'Status': app_backend_status}
        cmd, session = _make_command()
        session.get_config_variable.side_effect = lambda name: (
            ca_bundle if name == 'ca_bundle' else None
        )
        with _PatchContext(mock_deployer=False, config_data=config) as ctx:
            ctx.session = session
            ctx.mock_api.get_deployment.return_value = deployment
            ctx.mock_api.get_environment_alias.return_value = (
                {'AliasName': _ENV, 'Url': alias_url} if alias_url else None
            )
            reads = [app]
            if get_app_error is not None:
                reads.append(get_app_error)
            ctx.mock_api.get_app.side_effect = reads + [app] * 5
            ctx.mock_http_open.side_effect = http_open or _http_answers(
                codes or {}
            )
            with (
                patch('sys.stdout', new_callable=StringIO) as out,
                patch('sys.stderr', new_callable=StringIO) as err,
            ):
                globals_ = _make_parsed_globals(output=output)
                ctx.parsed_globals = globals_
                args = parsed_args or _make_parsed_args()
                if output:
                    rc = cmd._execute(args, globals_)
                else:
                    rc = cmd._deploy(args, globals_)
        return rc, out.getvalue(), err.getvalue(), ctx

    def test_names_backend_ready_and_the_migrations_the_deployment_applied(
        self,
    ):
        rc, out, _, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertIn(
            '✓ Backend READY: 2 migrations applied (newest '
            '20261102000000_add_owner), 1 already applied; '
            '/health answers 200\n',
            out,
        )

    def test_says_the_url_answers_200(self):
        rc, out, _, ctx = self._run()
        self.assertEqual(rc, 0)
        self.assertIn(f'✓ {_SITE_URL} answers 200\n', out)
        self.assertEqual(
            sorted(_probed_urls(ctx.mock_http_open)),
            sorted([_HEALTH_URL, _SITE_URL]),
        )

    def test_reads_the_backend_status_after_the_deployment(self):
        _, out, _, ctx = self._run(app_backend_status='READY')
        # Once to find the app before the deploy, once for its status after.
        self.assertEqual(ctx.mock_api.get_app.call_count, 2)
        self.assertIn('✓ Backend READY: ', out)

    def test_no_new_migrations(self):
        _, out, _, _ = self._run(
            execution={
                'Status': 'SUCCEEDED',
                'AppliedMigrationNames': [],
                'SkippedMigrationNames': ['20261001000000_base.sql'],
            }
        )
        self.assertIn(
            '✓ Backend READY: no new migrations, 1 already applied; '
            '/health answers 200\n',
            out,
        )

    def test_a_refused_url_is_reported_as_refused_and_not_retried(self):
        rc, out, _, ctx = self._run(codes={_SITE_URL: 403})
        self.assertEqual(rc, 0)
        self.assertIn(
            f'✓ {_SITE_URL} answers 403 (refused: access control or '
            'a firewall rule)\n',
            out,
        )
        self.assertEqual(_probed_urls(ctx.mock_http_open).count(_SITE_URL), 1)

    def test_a_redirect_is_an_answer_and_is_not_followed(self):
        _, out, _, ctx = self._run(codes={_SITE_URL: 302})
        self.assertIn(f'✓ {_SITE_URL} answers 302 (redirect)\n', out)
        self.assertEqual(_probed_urls(ctx.mock_http_open).count(_SITE_URL), 1)

    def test_a_deploy_that_applied_migrations_runs_the_security_lint(self):
        rc, _, _, ctx = self._run()
        self.assertEqual(rc, 0)
        # The command's session mints the relay's Sign-In token, in the
        # region its parsed globals name.
        ctx.mock_warn_security.assert_called_once_with(
            ctx.mock_api,
            ctx.session,
            ctx.parsed_globals,
            _APP,
            _ENV,
            _DEPLOYMENT_ID,
        )

    def test_a_deploy_that_applied_no_migration_skips_the_security_lint(self):
        _, _, _, ctx = self._run(
            execution={
                'Status': 'SUCCEEDED',
                'AppliedMigrationNames': [],
                'SkippedMigrationNames': ['20261001000000_base.sql'],
            }
        )
        ctx.mock_warn_security.assert_not_called()

    def test_frontend_only_app_gets_only_the_url_line(self):
        rc, out, _, ctx = self._run(backend=False)
        self.assertEqual(rc, 0)
        ctx.mock_warn_security.assert_not_called()
        self.assertNotIn('Backend', out)
        self.assertIn(f'✓ {_SITE_URL} answers 200\n', out)
        self.assertEqual(_probed_urls(ctx.mock_http_open), [_SITE_URL])
        # A frontend-only app's status needs no second read.
        self.assertEqual(ctx.mock_api.get_app.call_count, 1)

    def test_probes_the_deployment_url_the_summary_falls_back_to(self):
        _, out, _, ctx = self._run(backend=False, alias_url=None)
        self.assertIn(f'✓ {_DOMAIN_URL} answers 200\n', out)
        self.assertEqual(_probed_urls(ctx.mock_http_open), [_DOMAIN_URL])

    def test_no_wait_probes_nothing(self):
        rc, out, _, ctx = self._run(
            parsed_args=_make_parsed_args(no_wait=True),
        )
        self.assertEqual(rc, 0)
        ctx.mock_http_open.assert_not_called()
        self.assertNotIn('answers', out)
        self.assertNotIn('Backend READY', out)

    def test_backend_status_read_failure_still_reports_and_exits_zero(self):
        rc, out, _, _ = self._run(
            get_app_error=AmplifyError('throttled'),
        )
        self.assertEqual(rc, 0)
        self.assertIn(
            '… Backend status unknown (throttled): 2 migrations applied',
            out,
        )
        self.assertIn(f'✓ {_SITE_URL} answers 200\n', out)

    def test_output_json_prints_one_document_with_the_readiness(self):
        rc, out, err, _ = self._run(output='json')
        self.assertEqual(rc, 0)
        self.assertTrue(
            out.lstrip().startswith('{'),
            f'stdout is not one JSON document: {out!r}',
        )
        payload = json.loads(out)
        self.assertEqual(payload['DeploymentId'], _DEPLOYMENT_ID)
        self.assertEqual(payload['Status'], 'SUCCEEDED')
        self.assertEqual(
            payload['Steps']['Migration']['AppliedMigrationNames'],
            _APPLIED_TWO['AppliedMigrationNames'],
        )
        readiness = payload['Readiness']
        self.assertEqual(readiness['Backend']['Status'], 'READY')
        self.assertEqual(
            readiness['Backend']['Health'],
            {
                'Url': _HEALTH_URL,
                'Status': 'SERVING',
                'HttpStatus': 200,
                'WaitedSeconds': 0,
            },
        )
        self.assertEqual(
            readiness['Site'],
            {
                'Url': _SITE_URL,
                'Status': 'SERVING',
                'HttpStatus': 200,
                'WaitedSeconds': 0,
            },
        )
        # The progress a person reads moves to stderr, out of the document.
        self.assertIn('Deployment succeeded', err)
        self.assertIn('Backend READY', err)

    def test_output_json_frontend_only_has_no_backend_block(self):
        _, out, _, _ = self._run(backend=False, output='json')
        self.assertTrue(
            out.lstrip().startswith('{'),
            f'stdout is not one JSON document: {out!r}',
        )
        readiness = json.loads(out)['Readiness']
        self.assertIsNone(readiness['Backend'])
        self.assertEqual(readiness['Site']['Status'], 'SERVING')

    def test_probes_with_the_configured_ca_bundle(self):
        with patch(
            'awscli.customizations.amplifygen3.deploy.readiness.opener_for',
            return_value=urllib.request.build_opener(),
        ) as opener_for:
            _, out, _, _ = self._run(ca_bundle='/etc/corp/ca.pem')
        opener_for.assert_called_once_with('/etc/corp/ca.pem')
        self.assertIn(f'✓ {_SITE_URL} answers 200\n', out)

    def test_ctrl_c_during_the_check_still_exits_zero_with_the_document(self):
        def interrupted(*args, **kwargs):
            raise KeyboardInterrupt

        rc, out, err, _ = self._run(output='json', http_open=interrupted)
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload['DeploymentId'], _DEPLOYMENT_ID)
        self.assertIsNone(payload['Readiness'])
        self.assertIn('Readiness check stopped', err)

    def test_output_json_no_wait_prints_the_created_deployment(self):
        rc, out, err, ctx = self._run(
            output='json',
            parsed_args=_make_parsed_args(no_wait=True),
        )
        self.assertEqual(rc, 0)
        self.assertTrue(
            out.lstrip().startswith('{'),
            f'stdout is not one JSON document: {out!r}',
        )
        payload = json.loads(out)
        self.assertEqual(payload['DeploymentId'], _DEPLOYMENT_ID)
        self.assertNotIn('Readiness', payload)
        self.assertIn('deployment get', err)
        ctx.mock_http_open.assert_not_called()


_PROD_ENV = 'production'


def _rollout_alias(target, source, status='IN_PROGRESS'):
    """A GetAlias record with a rollout, in the shape read live on 2026-11-06.

    The alias RoutingConfig reads stable 100 / canary 0 for the whole canary
    stage; only the rollout state names the deployment moving in.
    """
    return {
        'AliasName': 'production',
        'Type': 'ENVIRONMENT',
        'Url': 'https://my-app.amplify.app',
        'RoutingConfig': [
            {'DeploymentId': source, 'Weight': 100},
            {'DeploymentId': target, 'Weight': 0},
        ],
        'GradualRolloutConfig': {
            'PresetConfig': {'Preset': 'CANARY_10_PERCENT_5_MINUTES'},
        },
        'GradualRolloutState': {
            'Status': status,
            'SourceRoutingConfig': [{'DeploymentId': source, 'Weight': 100}],
            'TargetRoutingConfig': [{'DeploymentId': target, 'Weight': 100}],
            'Schedule': [
                {'Weight': 10, 'EffectiveAt': '2026-11-06T23:34:52Z'},
                {'Weight': 100, 'EffectiveAt': '2026-11-06T23:39:52Z'},
            ],
            'CurrentStageIndex': 0,
            'StartedAt': '2026-11-06T23:34:52Z',
        },
    }


# A repeat deploy: the environment URL is already published.
_DEFAULT_ENV_ALIAS = {
    'AliasName': 'production',
    'Url': 'https://my-app.amplify.app',
}


class TestRolloutHintAfterDeploy(unittest.TestCase):
    """On an environment with a gradual rollout, a succeeded
    deployment does not serve all traffic yet. deploy names the command that
    follows the rollout instead of ending on "Deployment succeeded!"."""

    def _run(
        self,
        alias,
        output=None,
        alias_error=None,
        environment_alias=_DEFAULT_ENV_ALIAS,
    ):
        deployment = {
            'DeploymentId': _DEPLOYMENT_ID,
            'Status': 'SUCCEEDED',
            'DomainName': _DOMAIN_URL,
            'CreatedAt': '2026-11-06T23:34:57Z',
            'EndedAt': '2026-11-06T23:35:08Z',
        }
        cmd, _ = _make_command()
        with _PatchContext(
            mock_deployer=False,
            config_data={
                'name': _APP,
                'deploy': dict(_DEFAULT_DEPLOY_BLOCK),
            },
        ) as ctx:
            ctx.mock_api.get_deployment.return_value = deployment
            ctx.mock_api.get_environment_alias.return_value = environment_alias
            if alias_error is not None:
                ctx.mock_api.get_alias.side_effect = alias_error
            else:
                ctx.mock_api.get_alias.return_value = alias
            with (
                patch('sys.stdout', new_callable=StringIO) as out,
                patch('sys.stderr', new_callable=StringIO) as err,
            ):
                args = _make_parsed_args(env=_PROD_ENV)
                globals_ = _make_parsed_globals(output=output)
                if output:
                    rc = cmd._execute(args, globals_)
                else:
                    rc = cmd._deploy(args, globals_)
        return rc, out.getvalue(), err.getvalue(), ctx

    def _hint(self, comment):
        return (
            '\nNext:\n'
            f'  Wait for the result ({comment}):\n'
            f'    aws amplifygen3 deployment get --id {_DEPLOYMENT_ID} '
            f'--app {_APP} --env {_PROD_ENV} --watch\n'
        )

    def test_its_own_rollout_ends_the_output_with_the_watch_hint(self):
        rc, out, _, _ = self._run(_rollout_alias(_DEPLOYMENT_ID, 'd-stable'))
        self.assertEqual(rc, 0)
        self.assertTrue(
            out.endswith(
                self._hint('traffic moves to it in stages, canary-10pct-5m')
            ),
            out,
        )

    def test_queued_behind_another_rollout_says_it_gets_no_traffic(self):
        rc, out, _, _ = self._run(_rollout_alias('d-canary', 'd-stable'))
        self.assertEqual(rc, 0)
        self.assertTrue(
            out.endswith(
                self._hint(
                    'd-canary is still rolling out; this deployment gets no traffic '
                    'until it ends'
                )
            ),
            out,
        )

    def test_the_handover_second_says_its_own_rollout_comes_next(self):
        # The other rollout has just completed; this one's starts next, so
        # "still rolling out" would be false.
        alias = _rollout_alias('d-canary', 'd-stable', status='COMPLETED')
        alias['GradualRolloutState']['EndedAt'] = '2026-11-06T23:39:52Z'
        alias['RoutingConfig'] = [{'DeploymentId': 'd-canary', 'Weight': 100}]
        with patch(
            'awscli.customizations.amplifygen3.deploy.control._now_utc',
            return_value=datetime.datetime(
                2026,
                11,
                6,
                23,
                39,
                53,
                tzinfo=datetime.timezone.utc,
            ),
        ):
            _, out, _, _ = self._run(alias)
        self.assertTrue(
            out.endswith(
                self._hint('traffic moves to it in stages, canary-10pct-5m')
            ),
            out,
        )

    def test_no_rollout_in_progress_prints_no_hint(self):
        alias = _rollout_alias(_DEPLOYMENT_ID, 'd-stable', status='COMPLETED')
        _, out, _, _ = self._run(alias)
        self.assertNotIn('Next:', out)

    def test_taking_all_traffic_notes_the_propagation_window_on_stderr(self):
        alias = _rollout_alias(_DEPLOYMENT_ID, 'd-stable', status='COMPLETED')
        rc, out, err, _ = self._run(alias)
        self.assertEqual(rc, 0)
        self.assertNotIn(TRAFFIC_PROPAGATION_NOTE, out)
        self.assertEqual(err.count(TRAFFIC_PROPAGATION_NOTE), 1)
        self.assertTrue(err.endswith(TRAFFIC_PROPAGATION_NOTE + '\n'), err)

    def test_a_held_back_rollout_prints_no_propagation_note(self):
        for alias in (
            _rollout_alias(_DEPLOYMENT_ID, 'd-stable'),
            _rollout_alias('d-canary', 'd-stable'),
        ):
            with self.subTest(alias=alias):
                _, out, err, _ = self._run(alias)
                self.assertIn('Next:', out)
                self.assertNotIn(TRAFFIC_PROPAGATION_NOTE, out + err)

    def test_a_first_deploy_prints_no_propagation_note(self):
        # A new URL gets its own note; no earlier deployment served it.
        _, _, err, _ = self._run(None, environment_alias=None)
        self.assertIn('A new URL can take up to a minute', err)
        self.assertNotIn(TRAFFIC_PROPAGATION_NOTE, err)

    def test_reads_the_alias_it_already_found_without_listing_again(self):
        _, _, _, ctx = self._run(_rollout_alias(_DEPLOYMENT_ID, 'd-stable'))
        ctx.mock_api.get_environment_alias.assert_called_once_with(
            _APP,
            _PROD_ENV,
        )
        ctx.mock_api.get_alias.assert_called_once_with(
            _APP,
            _PROD_ENV,
            'production',
        )

    def test_a_failed_alias_read_prints_no_hint_and_exits_zero(self):
        rc, out, _, _ = self._run(None, alias_error=AmplifyError('throttled'))
        self.assertEqual(rc, 0)
        self.assertNotIn('Next:', out)

    def test_output_json_carries_the_rollout_and_the_hint_goes_to_stderr(self):
        rc, out, err, _ = self._run(
            _rollout_alias(_DEPLOYMENT_ID, 'd-stable'),
            output='json',
        )
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(
            payload['Rollout']['TargetRoutingConfig'],
            [{'DeploymentId': _DEPLOYMENT_ID, 'Weight': 100}],
        )
        self.assertIn('traffic moves to it in stages', err)

    def test_output_json_keeps_the_propagation_note_off_stdout(self):
        alias = _rollout_alias(_DEPLOYMENT_ID, 'd-stable', status='COMPLETED')
        rc, out, err, _ = self._run(alias, output='json')
        self.assertEqual(rc, 0)
        json.loads(out)
        self.assertNotIn(TRAFFIC_PROPAGATION_NOTE, out)
        self.assertIn(TRAFFIC_PROPAGATION_NOTE, err)


_BRANCH_ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/'
    'environment/preview/branch/feature-x'
)
_BACKEND_APP = {'AppName': _APP, 'Backend': {'Status': 'READY'}}


class TestBranchArnFlag(unittest.TestCase):
    """``--branch-arn`` sends ``CreateDeployment.BranchArn``.

    With it the deployment runs against that branch and the service never
    creates one; without it the service picks the branch. The rules that
    need no call, and the branch's existence (one ``GetBranch``), are
    checked before anything is created, written or uploaded.
    """

    def _deploy(
        self,
        branch_arn=_BRANCH_ARN,
        env=_ENV,
        app_dict=_BACKEND_APP,
        app_exists=True,
        allow_destroy=False,
        get_branch_error=None,
    ):
        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=app_exists,
            config_data={
                'name': _APP,
                'backend': {},
                'deploy': dict(_DEFAULT_DEPLOY_BLOCK),
            },
        ) as ctx:
            if app_exists:
                ctx.mock_api.get_app.return_value = app_dict
            if get_branch_error is not None:
                ctx.mock_api.get_branch.side_effect = get_branch_error
            args = _make_parsed_args(
                env=env,
                branch_arn=branch_arn,
                allow_destroy=allow_destroy,
            )
            with (
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO),
            ):
                try:
                    rc = cmd._deploy(args, _make_parsed_globals())
                except AmplifyError as e:
                    return None, e, ctx
        return rc, None, ctx

    def _assert_nothing_done(self, ctx):
        ctx.mock_uploader.upload_source.assert_not_called()
        ctx.mock_api.create_deployment.assert_not_called()
        ctx.mock_api.create_app.assert_not_called()
        ctx.mock_api.update_app.assert_not_called()
        ctx.mock_create_iam_roles.assert_not_called()

    def test_flag_is_declared(self):
        cmd, _ = _make_command()
        self.assertIn('branch-arn', cmd._build_arg_table())

    def test_sends_the_branch_arn(self):
        rc, error, ctx = self._deploy()
        self.assertIsNone(error)
        self.assertEqual(rc, 0)
        _, kwargs = ctx.mock_api.create_deployment.call_args
        self.assertEqual(kwargs['branch_arn'], _BRANCH_ARN)

    def test_checks_the_branch_exists_before_the_upload(self):
        _, _, ctx = self._deploy()
        ctx.mock_api.get_branch.assert_called_once_with(
            _APP,
            _ENV,
            'feature-x',
        )

    def test_surrounding_spaces_are_stripped(self):
        _, error, ctx = self._deploy(branch_arn=f'  {_BRANCH_ARN} ')
        self.assertIsNone(error)
        _, kwargs = ctx.mock_api.create_deployment.call_args
        self.assertEqual(kwargs['branch_arn'], _BRANCH_ARN)

    def test_without_the_flag_no_branch_is_sent_or_read(self):
        _, error, ctx = self._deploy(branch_arn=None)
        self.assertIsNone(error)
        _, kwargs = ctx.mock_api.create_deployment.call_args
        self.assertIsNone(kwargs['branch_arn'])
        ctx.mock_api.get_branch.assert_not_called()

    def test_missing_branch_fails_before_the_upload(self):
        _, error, ctx = self._deploy(
            get_branch_error=AmplifyResourceNotFoundError('not found'),
        )
        self.assertIsInstance(error, AmplifyResourceNotFoundError)
        self.assertIn('feature-x', str(error))
        self.assertIn('never creates one', str(error))
        self.assertIn('branch list', str(error))
        self._assert_nothing_done(ctx)

    def test_other_branch_read_failure_is_left_to_create_deployment(self):
        rc, error, ctx = self._deploy(
            get_branch_error=AmplifyThrottledError('slow down'),
        )
        self.assertIsNone(error)
        self.assertEqual(rc, 0)
        ctx.mock_api.create_deployment.assert_called_once()

    def test_rejects_a_backend_branch_arn(self):
        _, error, ctx = self._deploy(
            branch_arn=(
                'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/'
                'environment/preview/backend-branch/br-abc_feature-x'
            )
        )
        self.assertIn('is not a branch ARN', str(error))
        ctx.mock_api_cls.assert_not_called()

    def test_rejects_a_value_that_is_not_a_branch_arn(self):
        for value in (
            'feature-x',
            '',
            'arn:aws:amplifygen3:us-east-1:1:app/my-app',
        ):
            with self.subTest(value=value):
                _, error, ctx = self._deploy(branch_arn=value)
                self.assertIn('is not a branch ARN', str(error))
                ctx.mock_api_cls.assert_not_called()

    def test_rejects_a_branch_of_another_app(self):
        _, error, ctx = self._deploy(
            branch_arn=_BRANCH_ARN.replace('app/my-app/', 'app/other/'),
        )
        self.assertIn('app "other"', str(error))
        self.assertIn('its own app and environment', str(error))
        ctx.mock_api_cls.assert_not_called()

    def test_rejects_a_branch_of_another_environment(self):
        _, error, ctx = self._deploy(env='staging')
        self.assertIn('environment "preview"', str(error))
        self.assertIn('environment "staging"', str(error))
        ctx.mock_api_cls.assert_not_called()

    def test_production_accepts_only_the_production_branch(self):
        arn = _BRANCH_ARN.replace(
            'environment/preview/',
            'environment/production/',
        )
        _, error, ctx = self._deploy(env='production', branch_arn=arn)
        self.assertIn('only against the "production" branch', str(error))
        ctx.mock_api_cls.assert_not_called()

    def test_production_branch_in_production_is_sent(self):
        arn = (
            'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/'
            'environment/production/branch/production'
        )
        _, error, ctx = self._deploy(env='production', branch_arn=arn)
        self.assertIsNone(error)
        _, kwargs = ctx.mock_api.create_deployment.call_args
        self.assertEqual(kwargs['branch_arn'], arn)

    def test_refused_with_allow_destroy(self):
        _, error, ctx = self._deploy(allow_destroy=True)
        self.assertIn('cannot be combined with --allow-destroy', str(error))
        ctx.mock_api_cls.assert_not_called()

    def test_new_app_is_refused_before_it_is_created(self):
        _, error, ctx = self._deploy(app_exists=False)
        self.assertIn('does not exist yet', str(error))
        self._assert_nothing_done(ctx)
        ctx.mock_api.get_branch.assert_not_called()

    def test_frontend_only_app_is_refused_before_a_backend_is_added(self):
        _, error, ctx = self._deploy(app_dict={'AppName': _APP})
        self.assertIn('has no backend', str(error))
        self._assert_nothing_done(ctx)
        ctx.mock_api.get_branch.assert_not_called()


class TestEmailTemplatesCheckedBeforeAnyChange(unittest.TestCase):
    """A backend's email templates are checked before the app, its roles or
    its backend are created, so a refused template changes nothing."""

    def test_a_refused_template_creates_nothing(self):
        cmd, _ = _make_command()
        config = {
            'name': _APP,
            'backend': {},
            'deploy': dict(_DEFAULT_DEPLOY_BLOCK),
        }
        refused = AmplifyError('refused', code='INVALID_TEMPLATE')
        with (
            _PatchContext(app_exists=False, config_data=config) as ctx,
            patch.object(
                DeployCommand, '_email_templates_dir', side_effect=refused
            ),
            patch('sys.stdout', new_callable=StringIO),
        ):
            with self.assertRaises(AmplifyError) as e:
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        self.assertEqual(e.exception.code, 'INVALID_TEMPLATE')
        ctx.mock_api.create_app.assert_not_called()
        ctx.mock_create_iam_roles.assert_not_called()
        ctx.mock_uploader.upload_source.assert_not_called()


class TestBackendAuthCheckedBeforeUpload(unittest.TestCase):
    """A deploy refuses a backend.auth that breaks the schema before it creates,
    writes or uploads anything, instead of failing in the cloud after the build."""

    def _deploy(
        self,
        auth,
        app_exists=True,
        app_dict=None,
        env_config=None,
        stored_env=None,
        **arg_overrides,
    ):
        cmd, _ = _make_command()
        config = {
            'name': _APP,
            'backend': {'auth': auth},
            'deploy': dict(_DEFAULT_DEPLOY_BLOCK),
        }
        if env_config is not None:
            config['env'] = env_config
        with _PatchContext(app_exists=app_exists, config_data=config) as ctx:
            if app_dict is not None:
                ctx.mock_api.get_app.return_value = app_dict
            ctx.mock_api.get_environment.return_value = stored_env or {}
            with patch('sys.stdout', new_callable=StringIO):
                try:
                    result = cmd._deploy(
                        _make_parsed_args(**arg_overrides),
                        _make_parsed_globals(),
                    )
                except ValidationError as e:
                    return ctx, e
        self.assertEqual(result, 0)
        return ctx, None

    def test_an_invalid_app_name_refuses_the_deploy_before_any_change(self):
        ctx, error = self._deploy({'appName': 'My: App'}, app_exists=False)
        self.assertIsNotNone(error)
        self.assertEqual(error.code, 'INVALID_AUTH_CONFIG')
        self.assertIn('backend.auth in amplify.jsonc', str(error))
        self.assertIn('appName', str(error))
        self.assertIn('nothing was deployed', str(error))
        # The value is never echoed: a pattern can guard a secret.
        self.assertNotIn('My: App', str(error))
        ctx.mock_api.create_app.assert_not_called()
        ctx.mock_create_iam_roles.assert_not_called()
        ctx.mock_uploader.upload_source.assert_not_called()
        ctx.mock_api.create_deployment.assert_not_called()

    def test_an_app_name_with_spaces_deploys(self):
        ctx, error = self._deploy({'appName': 'Vite React App'})
        self.assertIsNone(error)
        ctx.mock_api.create_deployment.assert_called_once()

    def test_a_wrong_type_names_the_member(self):
        ctx, error = self._deploy({'appName': 12345})
        self.assertIsNotNone(error)
        self.assertIn('appName', str(error))
        ctx.mock_api.create_deployment.assert_not_called()

    def test_an_auth_that_is_not_an_object_is_refused(self):
        _, error = self._deploy('not an object')
        self.assertIsNotNone(error)
        self.assertIn('expected a JSON object', str(error))

    def test_an_empty_or_null_auth_is_the_default_and_deploys(self):
        for auth in ({}, None):
            with self.subTest(auth=auth):
                _, error = self._deploy(auth)
                self.assertIsNone(error)

    def test_an_empty_auth_warns_that_users_see_app_and_no_auth_does_not(self):
        # An empty block resets the environment to the default settings ("App"); no block keeps
        # the environment's current settings, which may name the app.
        with patch('sys.stderr', new_callable=StringIO) as stderr:
            _, error = self._deploy({})
        self.assertIsNone(error)
        self.assertIn('Warning: backend.auth in ', stderr.getvalue())
        self.assertIn('sets nothing', stderr.getvalue())
        with patch('sys.stderr', new_callable=StringIO) as stderr:
            _, error = self._deploy(None, app_dict=_BACKEND_APP)
        self.assertIsNone(error)
        self.assertNotIn('appName', stderr.getvalue())

    def test_a_new_backend_with_no_auth_warns_that_users_see_app(self):
        # A new backend starts on the default settings, which name the app
        # "App": for an app this deploy creates, and for an existing app that
        # gets its first backend.
        for app_exists in (False, True):
            with self.subTest(app_exists=app_exists):
                with patch('sys.stderr', new_callable=StringIO) as stderr:
                    _, error = self._deploy(None, app_exists=app_exists)
                self.assertIsNone(error)
                self.assertIn(
                    f'Warning: amplify.jsonc {NEW_BACKEND_DEFAULT_AUTH}',
                    stderr.getvalue(),
                )

    def test_a_new_backend_with_auth_for_its_environment_does_not_warn(self):
        env_config = {
            _ENV: {
                'backend': {
                    'auth': {
                        'appName': 'Acme Notes',
                        'emailAndPassword': {'enabled': True},
                    }
                }
            }
        }
        with patch('sys.stderr', new_callable=StringIO) as stderr:
            _, error = self._deploy(
                None, app_exists=False, env_config=env_config
            )
        self.assertIsNone(error)
        self.assertNotIn(NEW_BACKEND_DEFAULT_AUTH, stderr.getvalue())

    def test_a_new_backend_with_a_named_auth_does_not_warn(self):
        with patch('sys.stderr', new_callable=StringIO) as stderr:
            _, error = self._deploy(
                {
                    'appName': 'Acme Notes',
                    'emailAndPassword': {'enabled': True},
                },
                app_exists=False,
            )
        self.assertIsNone(error)
        self.assertEqual(stderr.getvalue(), '')

    def test_a_password_block_without_enabled_deploys_with_a_warning(self):
        with patch('sys.stderr', new_callable=StringIO) as stderr:
            _, error = self._deploy(
                {
                    'appName': 'Acme Notes',
                    'emailAndPassword': {'minPasswordLength': 10},
                }
            )
        self.assertIsNone(error)
        self.assertIn(
            f'Warning: backend.auth in amplify.jsonc {PASSWORD_SIGN_IN_OFF}',
            stderr.getvalue(),
        )

    def test_an_env_auth_for_its_environment_is_warned_about(self):
        # env.<env>.backend.auth replaces the root block for that environment.
        env_config = {
            _ENV: {
                'backend': {
                    'auth': {
                        'appName': 'Acme Notes',
                        'emailAndPassword': {'minPasswordLength': 10},
                    }
                }
            },
            'other': {'backend': {'auth': {'emailAndPassword': {}}}},
        }
        with patch('sys.stderr', new_callable=StringIO) as stderr:
            _, error = self._deploy(
                {
                    'appName': 'Acme Notes',
                    'emailAndPassword': {'enabled': True},
                },
                env_config=env_config,
            )
        self.assertIsNone(error)
        self.assertEqual(
            stderr.getvalue(),
            f'Warning: env.{_ENV}.backend.auth in amplify.jsonc '
            f'{PASSWORD_SIGN_IN_OFF}\n',
        )

    def test_an_env_that_is_not_an_object_deploys(self):
        for env_config in (['dev'], 'dev'):
            with self.subTest(env_config=env_config):
                _, error = self._deploy(
                    None, app_exists=False, env_config=env_config
                )
                self.assertIsNone(error)

    def test_a_root_auth_replaced_by_an_env_auth_is_not_warned_about(self):
        # The root block is not what this environment runs, so only the
        # env-level one gets the warnings.
        env_config = {
            _ENV: {
                'backend': {
                    'auth': {
                        'appName': 'Acme Notes',
                        'emailAndPassword': {'enabled': True},
                    }
                }
            }
        }
        with patch('sys.stderr', new_callable=StringIO) as stderr:
            _, error = self._deploy({}, env_config=env_config)
        self.assertIsNone(error)
        self.assertEqual(stderr.getvalue(), '')

    def test_a_root_auth_replaced_by_an_env_auth_is_still_validated(self):
        env_config = {_ENV: {'backend': {'auth': {'appName': 'Acme Notes'}}}}
        _, error = self._deploy({'appName': 7}, env_config=env_config)
        self.assertIsInstance(error, ValidationError)
        self.assertIn('backend.auth', str(error))

    def test_an_auth_that_replaces_a_different_stored_one_warns(self):
        auth = {'appName': 'Acme Notes', 'emailAndPassword': {'enabled': True}}
        stored = {
            'Backend': {
                'Auth': json.dumps(
                    {'appName': 'Acme', 'emailAndPassword': {'enabled': True}}
                )
            }
        }
        with patch('sys.stderr', new_callable=StringIO) as stderr:
            _, error = self._deploy(
                auth, app_dict=_BACKEND_APP, stored_env=stored
            )
        self.assertIsNone(error)
        self.assertIn(
            'Warning: backend.auth in amplify.jsonc '
            + STORED_AUTH_REPLACED.format(environment=_ENV),
            stderr.getvalue(),
        )

    def test_an_env_auth_that_replaces_a_different_stored_one_names_it(self):
        env_config = {
            _ENV: {
                'backend': {
                    'auth': {
                        'appName': 'Acme Notes',
                        'emailAndPassword': {'enabled': True},
                    }
                }
            }
        }
        stored = {'Backend': {'Auth': '{"appName": "Acme"}'}}
        with patch('sys.stderr', new_callable=StringIO) as stderr:
            _, error = self._deploy(
                None,
                app_dict=_BACKEND_APP,
                env_config=env_config,
                stored_env=stored,
            )
        self.assertIsNone(error)
        self.assertIn(
            f'Warning: env.{_ENV}.backend.auth in amplify.jsonc replaces',
            stderr.getvalue(),
        )

    def test_an_auth_that_matches_the_stored_one_does_not_warn(self):
        auth = {'appName': 'Acme Notes', 'emailAndPassword': {'enabled': True}}
        for stored in (
            {'Backend': {'Auth': json.dumps(auth)}},
            {'Backend': {}},
            {'Backend': {'Auth': 'not json'}},
            {},
        ):
            with self.subTest(stored=stored):
                with patch('sys.stderr', new_callable=StringIO) as stderr:
                    _, error = self._deploy(
                        auth, app_dict=_BACKEND_APP, stored_env=stored
                    )
                self.assertIsNone(error)
                self.assertEqual(stderr.getvalue(), '')

    def test_a_failed_read_of_the_stored_auth_does_not_warn(self):
        auth = {'appName': 'Acme Notes', 'emailAndPassword': {'enabled': True}}
        cmd, _ = _make_command()
        config = {
            'name': _APP,
            'backend': {'auth': auth},
            'deploy': dict(_DEFAULT_DEPLOY_BLOCK),
        }
        with _PatchContext(config_data=config) as ctx:
            ctx.mock_api.get_app.return_value = _BACKEND_APP
            ctx.mock_api.get_environment.side_effect = RuntimeError('boom')
            with (
                patch('sys.stdout', new_callable=StringIO),
                patch('sys.stderr', new_callable=StringIO) as stderr,
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        self.assertNotIn('replaces the auth config', stderr.getvalue())

    def test_the_default_app_name_deploys_with_a_warning(self):
        with patch('sys.stderr', new_callable=StringIO) as stderr:
            _, error = self._deploy(
                {'appName': 'App', 'emailAndPassword': {'enabled': True}}
            )
        self.assertIsNone(error)
        self.assertIn('sets appName to "App"', stderr.getvalue())

    def test_an_auth_without_an_app_name_deploys_with_a_warning(self):
        with patch('sys.stderr', new_callable=StringIO) as stderr:
            _, error = self._deploy({'emailAndPassword': {'enabled': True}})
        self.assertIsNone(error)
        self.assertIn('Warning: backend.auth in ', stderr.getvalue())
        self.assertIn('sets no appName', stderr.getvalue())

    def test_no_backend_deploys(self):
        cmd, _ = _make_command()
        with _PatchContext(config_data={'name': _APP}) as ctx:
            with patch('sys.stdout', new_callable=StringIO):
                result = cmd._deploy(
                    _make_parsed_args(), _make_parsed_globals()
                )
        self.assertEqual(result, 0)
        ctx.mock_api.create_deployment.assert_called_once()

    def test_a_prebuilt_directory_carries_amplify_jsonc_so_is_checked(self):
        with tempfile.TemporaryDirectory() as out_dir:
            ctx, error = self._deploy({'appName': 'ab'}, prebuilt=out_dir)
        self.assertIsNotNone(error)
        ctx.mock_uploader.upload_output_dir.assert_not_called()

    def test_a_prebuilt_archive_carries_its_own_config_so_is_not_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = os.path.join(tmp, 'build.zip')
            open(archive, 'wb').close()
            for prebuilt in (archive, 'file://' + archive):
                with self.subTest(prebuilt=prebuilt):
                    ctx, error = self._deploy(
                        {'appName': 'ab'}, prebuilt=prebuilt
                    )
                    self.assertIsNone(error)
                    ctx.mock_uploader.upload_zip.assert_called_once()


class TestStaticSiteDeploysPrebuilt(unittest.TestCase):
    """A static site (index.html, no package.json) has nothing to build: a
    source deploy refuses before it creates, writes or uploads anything and
    names --prebuilt, which deploys only the folder it is given."""

    def _deploy(
        self, app_exists=False, app=None, config=None, **arg_overrides
    ):
        cmd, _ = _make_command()
        with _PatchContext(
            app_exists=app_exists, config_data=config or {'name': _APP}
        ) as ctx:
            ctx.mock_resolve_build_config.return_value = (None, None)
            if app is not None:
                ctx.mock_api.get_app.return_value = app
            with (
                patch(
                    'awscli.customizations.amplifygen3.deploy.command.is_static_site',
                    return_value=True,
                ),
                patch('sys.stdout', new_callable=StringIO),
            ):
                try:
                    result = cmd._deploy(
                        _make_parsed_args(**arg_overrides),
                        _make_parsed_globals(),
                    )
                except ValidationError as e:
                    return ctx, e
        self.assertEqual(result, 0)
        return ctx, None

    def _assert_nothing_made(self, ctx):
        ctx.mock_create_iam_roles.assert_not_called()
        ctx.mock_api.create_app.assert_not_called()
        ctx.mock_config_writer.write.assert_not_called()
        ctx.mock_config_writer.update_build.assert_not_called()
        ctx.mock_api.create_source_upload.assert_not_called()
        ctx.mock_api.create_deployment.assert_not_called()

    def test_a_source_deploy_of_a_new_app_refuses_before_any_change(self):
        ctx, error = self._deploy()
        self.assertIsNotNone(error)
        self.assertEqual(error.code, 'NOTHING_TO_BUILD')
        self.assertIn('--prebuilt public', error.hint)
        self._assert_nothing_made(ctx)

    def test_an_app_that_stores_no_build_is_refused_too(self):
        ctx, error = self._deploy(app_exists=True, app={'AppName': _APP})
        self.assertEqual(error.code, 'NOTHING_TO_BUILD')
        self._assert_nothing_made(ctx)

    def test_an_app_that_stores_a_build_keeps_it(self):
        app = {
            'AppName': _APP,
            'Web': {
                'BuildConfig': {
                    'InstallCommand': 'true',
                    'BuildCommand': 'true',
                    'OutputDirectory': 'site',
                }
            },
        }
        ctx, error = self._deploy(app_exists=True, app=app)
        self.assertIsNone(error)
        ctx.mock_api.create_deployment.assert_called_once()

    def test_a_legacy_build_block_does_not_stop_the_refusal(self):
        ctx, error = self._deploy(
            config={'name': _APP, 'build': {'command': 'x'}}
        )
        self.assertEqual(error.code, 'NOTHING_TO_BUILD')
        self._assert_nothing_made(ctx)

    def test_a_filter_app_is_told_to_deploy_from_its_directory(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, 'apps', 'site'))
            cwd = os.getcwd()
            os.chdir(root)
            try:
                _, error = self._deploy(filter='apps/site')
            finally:
                os.chdir(cwd)
        self.assertEqual(
            error.hint,
            'cd apps/site && aws amplifygen3 deploy --prebuilt public',
        )

    def test_a_backend_app_is_refused_for_its_missing_frontend_not_as_a_static_site(
        self,
    ):
        ctx, error = self._deploy(config={'name': _APP, 'backend': {}})
        self.assertEqual(error.code, 'FRONTEND_REQUIRED')

    def test_a_configured_deploy_block_is_not_refused(self):
        ctx, error = self._deploy(
            config={
                'name': _APP,
                'deploy': {
                    'install': 'true',
                    'build': 'true',
                    'output_directory': 'site',
                },
            }
        )
        self.assertIsNone(error)
        ctx.mock_api.create_deployment.assert_called_once()

    def test_prebuilt_deploys_the_folder_and_sends_no_build(self):
        with tempfile.TemporaryDirectory() as site:
            ctx, error = self._deploy(prebuilt=site)
        self.assertIsNone(error)
        self.assertIsNone(
            ctx.mock_api.create_app.call_args.kwargs.get('build_config')
        )
        ctx.mock_uploader.upload_output_dir.assert_called_once()
        ctx.mock_api.create_deployment.assert_called_once()


class TestDeployNamesTheAgentSkill(unittest.TestCase):
    """A deploy that creates the app sets it up, so it names the agent skill
    as create and local init do, after its next steps rather than among
    them; a deploy to an existing app does not, and --output keeps its
    document on stdout."""

    _TIP = (
        'Using an AI coding agent? Install the Amplify Gen 3 skill so the '
        'agent knows the Gen 3 commands and config:\n'
        '  aws agent-toolkit add-skill --skill-name aws-amplify\n'
    )

    def _deploy(self, app_exists, output=None, **arg_overrides):
        cmd, _ = _make_command()
        with _PatchContext(app_exists=app_exists):
            with (
                patch.dict(os.environ, {'CI': 'true'}),
                patch('sys.stdout', new_callable=StringIO) as mock_stdout,
                patch('sys.stderr', new_callable=StringIO) as mock_stderr,
            ):
                rc = cmd._execute(
                    _make_parsed_args(**arg_overrides),
                    _make_parsed_globals(output=output),
                )
        self.assertEqual(rc, 0)
        return mock_stdout.getvalue(), mock_stderr.getvalue()

    def test_a_deploy_that_creates_the_app_ends_with_the_agent_skill(self):
        stdout, _ = self._deploy(app_exists=False)
        self.assertTrue(stdout.endswith('\n' + self._TIP), stdout)
        self.assertNotIn('Next:', stdout)

    def test_a_deploy_to_an_existing_app_does_not_name_it(self):
        stdout, stderr = self._deploy(app_exists=True)
        self.assertNotIn('agent-toolkit add-skill', stdout + stderr)

    def test_no_wait_to_an_existing_app_does_not_name_it(self):
        stdout, stderr = self._deploy(app_exists=True, no_wait=True)
        self.assertIn(' --watch\n', stdout)
        self.assertNotIn('agent-toolkit add-skill', stdout + stderr)

    def test_no_wait_names_it_after_the_watch_command(self):
        stdout, _ = self._deploy(app_exists=False, no_wait=True)
        self.assertEqual(stdout.count('Next:'), 1, stdout)
        self.assertTrue(stdout.endswith(' --watch\n\n' + self._TIP), stdout)

    def test_structured_output_keeps_it_off_stdout(self):
        stdout, stderr = self._deploy(app_exists=False, output='json')
        self.assertNotIn('agent-toolkit add-skill', stdout)
        self.assertIn('agent-toolkit add-skill', stderr)
        json.loads(stdout)




_INJECTED_URL = 'https://abc123.data.amplify.aws'
_INJECTED_DEPLOYMENT = {
    'DeploymentId': _DEPLOYMENT_ID,
    'Status': 'SUCCEEDED',
    'EnvironmentVariables': [
        {'Key': 'AMPLIFY_BACKEND_URL', 'Value': _INJECTED_URL},
    ],
}


class TestPrebuiltWithoutTheBackendUrl(unittest.TestCase):
    """A --prebuilt upload keeps what the local build inlined, so once the
    deployment names the backend URL it injected, deploy warns when no file
    of the upload holds it."""

    def _deploy(
        self,
        bundle,
        app_dict=_BACKEND_APP,
        prebuilt=True,
        backend=True,
        created=_INJECTED_DEPLOYMENT,
        left_out=None,
        **args,
    ):
        config_data = {'name': _APP, 'deploy': dict(_DEFAULT_DEPLOY_BLOCK)}
        if backend:
            config_data['backend'] = {}
        with tempfile.TemporaryDirectory() as site:
            with open(os.path.join(site, 'app.js'), 'w') as f:
                f.write(bundle)
            # ``left_out``: a file in the site the upload did not archive.
            if left_out is not None:
                with open(os.path.join(site, 'ignored.js'), 'w') as f:
                    f.write(left_out)
            cmd, _ = _make_command()
            with _PatchContext(config_data=config_data) as ctx:
                ctx.mock_api.get_app.return_value = app_dict
                ctx.mock_api.get_deployment.return_value = created
                ctx.mock_uploader.archived = [
                    ('app.js', os.path.join(site, 'app.js'))
                ]
                ctx.mock_deployer.wait_for_deployment.return_value = (
                    _INJECTED_DEPLOYMENT
                )
                with (
                    patch('sys.stdout', new_callable=StringIO),
                    patch('sys.stderr', new_callable=StringIO) as stderr,
                ):
                    rc = cmd._deploy(
                        _make_parsed_args(
                            prebuilt=site if prebuilt else None,
                            **args,
                        ),
                        _make_parsed_globals(),
                    )
        return rc, stderr.getvalue()

    def test_WHEN_the_bundle_lacks_the_url_THEN_the_deploy_warns(self):
        # The created deployment names no URL yet, so a warning proves the
        # waited path reads the final one.
        rc, stderr = self._deploy(
            'createClient("", "")',
            created={'DeploymentId': _DEPLOYMENT_ID, 'Status': 'PENDING'},
        )
        self.assertEqual(rc, 0)
        self.assertIn(
            "contains this deployment's backend URL (abc123.data.amplify.aws)",
            stderr,
        )
        self.assertIn('--app my-app --env preview --query BackendUrl', stderr)

    def test_WHEN_the_bundle_inlines_the_url_THEN_no_warning(self):
        rc, stderr = self._deploy(f'createClient("{_INJECTED_URL}", "k")')
        self.assertEqual(rc, 0)
        self.assertNotIn('backend URL', stderr)

    def test_WHEN_no_wait_THEN_it_checks_the_created_deployment(self):
        rc, stderr = self._deploy('createClient("", "")', no_wait=True)
        self.assertEqual(rc, 0)
        self.assertIn("contains this deployment's backend URL", stderr)

    def test_WHEN_deployed_against_a_branch_THEN_the_fix_names_it(self):
        _, stderr = self._deploy('', branch_arn=_BRANCH_ARN)
        self.assertIn(f'backend info --branch-arn {_BRANCH_ARN} ', stderr)

    def test_WHEN_only_a_file_the_upload_left_out_has_it_THEN_it_warns(self):
        # The search reads what the uploader archived, on both paths.
        for no_wait in (False, True):
            with self.subTest(no_wait=no_wait):
                _, stderr = self._deploy(
                    '', left_out=_INJECTED_URL, no_wait=no_wait
                )
                self.assertIn("deployment's backend URL", stderr)

    def test_WHEN_a_source_deploy_THEN_no_warning(self):
        _, stderr = self._deploy('', prebuilt=False)
        self.assertNotIn('backend URL', stderr)

    def test_WHEN_the_app_has_no_backend_THEN_no_warning(self):
        _, stderr = self._deploy(
            '',
            app_dict={'AppName': _APP},
            backend=False,
        )
        self.assertNotIn('backend URL', stderr)


class TestTagFlag(unittest.TestCase):
    """``--tags`` reaches ``CreateDeployment`` as ``Tags``, and also
    ``CreateApp`` when the deploy creates the app.
    """

    def test_tags_reach_create_deployment(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            cmd._deploy(
                _make_parsed_args(tags={'commit': 'abc123'}),
                _make_parsed_globals(),
            )
        kwargs = ctx.mock_api.create_deployment.call_args.kwargs
        self.assertEqual(kwargs['tags'], {'commit': 'abc123'})
        # The app exists, so it is not created and not tagged.
        ctx.mock_api.create_app.assert_not_called()

    def test_an_app_the_deploy_creates_is_tagged_too(self):
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
            ):
                cmd._deploy(
                    _make_parsed_args(tags={'commit': 'abc123'}),
                    _make_parsed_globals(),
                )
        app_kwargs = ctx.mock_api.create_app.call_args.kwargs
        self.assertEqual(app_kwargs['tags'], {'commit': 'abc123'})
        role_kwargs = ctx.mock_create_iam_roles.call_args.kwargs
        self.assertEqual(role_kwargs['tags'], {'commit': 'abc123'})
        kwargs = ctx.mock_api.create_deployment.call_args.kwargs
        self.assertEqual(kwargs['tags'], {'commit': 'abc123'})

    def test_a_new_app_gets_no_tags_without_the_flag(self):
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False) as ctx:
            with (
                patch('builtins.input', return_value='y'),
                patch('sys.stdout', new_callable=StringIO),
            ):
                cmd._deploy(_make_parsed_args(), _make_parsed_globals())
        self.assertIsNone(ctx.mock_api.create_app.call_args.kwargs['tags'])

    def test_bad_tag_fails_before_a_new_app_or_its_roles(self):
        cmd, _ = _make_command()
        with _PatchContext(app_exists=False) as ctx:
            with self.assertRaises(ValidationError):
                cmd._deploy(
                    _make_parsed_args(tags={'aws:commit': 'abc123'}),
                    _make_parsed_globals(),
                )
        ctx.mock_create_iam_roles.assert_not_called()
        ctx.mock_api.create_app.assert_not_called()

    def test_bad_tag_fails_before_anything_is_uploaded(self):
        cmd, _ = _make_command()
        with _PatchContext() as ctx:
            with self.assertRaises(ValidationError) as caught:
                cmd._deploy(
                    _make_parsed_args(tags={'commit': 'abc,123'}),
                    _make_parsed_globals(),
                )
        self.assertIn("tag 'commit' has a character", str(caught.exception))
        ctx.mock_uploader_cls.assert_not_called()
        ctx.mock_api.create_deployment.assert_not_called()




if __name__ == '__main__':
    unittest.main()
