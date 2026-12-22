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
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError

import botocore.exceptions as botocore_exceptions
from awscli.customizations.amplifygen3.api import git_connect_url
from awscli.customizations.amplifygen3.config import (
    AMPLIFY_BUILD_OUTPUT_DIRECTORY,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyQuotaExceededError,
    AuthError,
    ConfigError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_CONFLICT_RC,
    SERVICE_QUOTA_RC,
)
from awscli.customizations.amplifygen3.app.utils import (
    APP_NAME_FROM_ARG,
    APP_NAME_FROM_CONFIG,
    APP_NAME_FROM_DIRECTORY,
    APP_NAME_FROM_PACKAGE_JSON,
    resolve_app_name,
    resolve_app_name_and_source,
    validate_aws_credentials,
)


class TestResolveAppName(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._orig_cwd = os.getcwd()
        os.chdir(self._tmpdir)
        self._config_path = os.path.join(self._tmpdir, 'amplify.jsonc')

    def tearDown(self):
        os.chdir(self._orig_cwd)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write_config(self, data):
        with open(self._config_path, 'w', encoding='utf-8') as f:
            json.dump(data, f)

    def _write_package_json(self, data):
        path = os.path.join(self._tmpdir, 'package.json')
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f)

    # ------------------------------------------------------------------
    # Priority 1: --name arg
    # ------------------------------------------------------------------

    def test_name_arg_returned_immediately(self):
        # Even if config and package.json exist, --name wins
        self._write_config({'name': 'config-name'})
        self._write_package_json({'name': 'pkg-name'})
        result = resolve_app_name(
            name_arg='explicit-name', config_path=self._config_path
        )
        self.assertEqual(result, 'explicit-name')

    def test_name_arg_does_not_read_files(self):
        # Verify no file I/O happens when name_arg is provided
        # Files are read through the file-system layer (os.open), so both
        # entry points are watched.
        with patch('builtins.open') as mock_open, patch(
            'awscli.localfs.core.LocalFS.open_read'
        ) as mock_open_read:
            result = resolve_app_name(
                name_arg='other-app', config_path=self._config_path
            )
        mock_open.assert_not_called()
        mock_open_read.assert_not_called()
        self.assertEqual(result, 'other-app')

    # ------------------------------------------------------------------
    # Priority 2: amplify.jsonc name field
    # ------------------------------------------------------------------

    def test_config_name_returned_when_no_name_arg(self):
        self._write_config({'name': 'from-config'})
        result = resolve_app_name(config_path=self._config_path)
        self.assertEqual(result, 'from-config')

    def test_a_non_string_config_name_is_rejected(self):
        # It becomes AppName as it is, so a number would surface as a
        # botocore type error, which telemetry counts as a CLI defect.
        for value, kind in ((2024, 'a number'), (['app'], 'an array')):
            with self.subTest(value=value):
                self._write_config({'name': value})
                with self.assertRaises(ValidationError) as ctx:
                    resolve_app_name(config_path=self._config_path)
                self.assertIn("'name' in", str(ctx.exception))
                self.assertIn(
                    f'must be a string, got {kind}.', str(ctx.exception)
                )

    def test_a_config_that_is_not_an_object_is_a_config_error(self):
        # A top-level array would otherwise escape as an AttributeError on
        # .get('name'), which telemetry counts as a CLI defect.
        self._write_config(['not', 'an', 'object'])
        with self.assertRaises(ConfigError) as ctx:
            resolve_app_name(config_path=self._config_path)
        self.assertIn(
            'must contain a JSON object, got an array.', str(ctx.exception)
        )

    def test_a_non_string_package_json_name_falls_back_to_the_directory(
        self,
    ):
        self._write_package_json({'name': 123})
        result = resolve_app_name(config_path=self._config_path)
        self.assertEqual(result, os.path.basename(self._tmpdir))

    def test_config_name_beats_package_json(self):
        self._write_config({'name': 'config-name'})
        self._write_package_json({'name': 'pkg-name'})
        result = resolve_app_name(config_path=self._config_path)
        self.assertEqual(result, 'config-name')

    # ------------------------------------------------------------------
    # Priority 3: package.json name field
    # ------------------------------------------------------------------

    def test_package_json_name_returned_when_no_config(self):
        self._write_package_json({'name': 'my-app'})
        result = resolve_app_name(config_path=self._config_path)
        self.assertEqual(result, 'my-app')

    def test_scoped_package_name_strips_scope(self):
        self._write_package_json({'name': '@org/my-app'})
        result = resolve_app_name(config_path=self._config_path)
        self.assertEqual(result, 'my-app')

    def test_deeply_scoped_name_strips_only_first_segment(self):
        self._write_package_json({'name': '@org/sub/deep'})
        result = resolve_app_name(config_path=self._config_path)
        self.assertEqual(result, 'sub/deep')

    def test_package_json_without_name_field_falls_through(self):
        self._write_package_json({'version': '1.0.0'})
        result = resolve_app_name(config_path=self._config_path)
        self.assertEqual(result, os.path.basename(self._tmpdir))

    def test_malformed_package_json_falls_through(self):
        path = os.path.join(self._tmpdir, 'package.json')
        with open(path, 'w', encoding='utf-8') as f:
            f.write('not valid json {{{')
        result = resolve_app_name(config_path=self._config_path)
        self.assertEqual(result, os.path.basename(self._tmpdir))

    # ------------------------------------------------------------------
    # Priority 4: directory basename
    # ------------------------------------------------------------------

    def test_directory_basename_returned_when_no_files(self):
        result = resolve_app_name(config_path=self._config_path)
        self.assertEqual(result, os.path.basename(self._tmpdir))

    # ------------------------------------------------------------------
    # Full priority ordering
    # ------------------------------------------------------------------

    def test_priority_name_arg_over_all(self):
        self._write_config({'name': 'config-name'})
        self._write_package_json({'name': 'pkg-name'})
        result = resolve_app_name(
            name_arg='winner', config_path=self._config_path
        )
        self.assertEqual(result, 'winner')

    def test_priority_config_over_package_json_and_dirname(self):
        self._write_config({'name': 'config-name'})
        self._write_package_json({'name': 'pkg-name'})
        result = resolve_app_name(config_path=self._config_path)
        self.assertEqual(result, 'config-name')

    def test_priority_package_json_over_dirname(self):
        self._write_package_json({'name': 'pkg-name'})
        result = resolve_app_name(config_path=self._config_path)
        self.assertEqual(result, 'pkg-name')

    # ------------------------------------------------------------------
    # project_dir: package.json / basename resolve there, not in cwd
    # ------------------------------------------------------------------

    def _make_subdir(self, name):
        path = os.path.join(self._tmpdir, name)
        os.makedirs(path)
        return path

    def test_package_json_read_from_project_dir_not_cwd(self):
        # A package.json in cwd must be ignored when project_dir points
        # elsewhere; the app dir's package.json is what counts.
        self._write_package_json({'name': 'root-pkg'})
        app_dir = self._make_subdir('web')
        with open(os.path.join(app_dir, 'package.json'), 'w') as f:
            json.dump({'name': 'app-pkg'}, f)
        result = resolve_app_name(
            config_path=self._config_path, project_dir=app_dir
        )
        self.assertEqual(result, 'app-pkg')

    def test_basename_from_project_dir_not_cwd(self):
        # With no package.json, the basename fallback uses project_dir.
        app_dir = self._make_subdir('web')
        result = resolve_app_name(
            config_path=self._config_path, project_dir=app_dir
        )
        self.assertEqual(result, 'web')

    def test_project_dir_package_json_beats_its_basename(self):
        # The bug this guards: the app-dir package.json name must win over
        # the app-dir basename (priority 3 before priority 4), even when
        # project_dir is supplied.
        app_dir = self._make_subdir('web')
        with open(os.path.join(app_dir, 'package.json'), 'w') as f:
            json.dump({'name': 'storefront'}, f)
        result = resolve_app_name(
            config_path=self._config_path, project_dir=app_dir
        )
        self.assertEqual(result, 'storefront')

    def test_project_dir_defaults_to_cwd_when_none(self):
        # Without project_dir the name resolves against cwd.
        self._write_package_json({'name': 'cwd-pkg'})
        result = resolve_app_name(config_path=self._config_path)
        self.assertEqual(result, 'cwd-pkg')

    # ------------------------------------------------------------------
    # resolve_app_name_and_source: the same chain, naming the source
    # ------------------------------------------------------------------

    def test_source_names_each_level_of_the_chain(self):
        self.assertEqual(
            resolve_app_name_and_source(
                'explicit',
                config_path=self._config_path,
            ),
            ('explicit', APP_NAME_FROM_ARG),
        )
        self.assertEqual(
            resolve_app_name_and_source(config_path=self._config_path),
            (os.path.basename(self._tmpdir), APP_NAME_FROM_DIRECTORY),
        )
        self._write_package_json({'name': '@org/pkg-name'})
        self.assertEqual(
            resolve_app_name_and_source(config_path=self._config_path),
            ('pkg-name', APP_NAME_FROM_PACKAGE_JSON),
        )
        self._write_config({'name': 'config-name'})
        self.assertEqual(
            resolve_app_name_and_source(config_path=self._config_path),
            ('config-name', APP_NAME_FROM_CONFIG),
        )

    def test_a_config_with_no_name_falls_through_to_package_json(self):
        self._write_config({'env': {}})
        self._write_package_json({'name': 'pkg-name'})
        self.assertEqual(
            resolve_app_name_and_source(config_path=self._config_path),
            ('pkg-name', APP_NAME_FROM_PACKAGE_JSON),
        )


class TestValidateAwsCredentials(unittest.TestCase):
    def _make_session(self, side_effect=None, return_value=None):
        mock_sts = MagicMock()
        if side_effect:
            mock_sts.get_caller_identity.side_effect = side_effect
        else:
            mock_sts.get_caller_identity.return_value = return_value or {
                'UserId': 'AIDAEXAMPLE',
                'Account': '123456789012',
                'Arn': 'arn:aws:iam::123456789012:user/test',
            }
        mock_session = MagicMock()
        mock_session.create_client.return_value = mock_sts
        return mock_session

    def test_valid_credentials_raises_no_exception(self):
        session = self._make_session()
        validate_aws_credentials(session)  # should not raise

    def test_returns_account_id_from_get_caller_identity(self):
        """The account ID is read from the GetCallerIdentity response so
        callers can reuse it instead of making a second STS call."""
        session = self._make_session()
        self.assertEqual(validate_aws_credentials(session), '123456789012')

    def test_returns_empty_string_when_account_absent(self):
        """A response that validates but omits Account yields '' — callers
        decide how to handle a missing account."""
        session = self._make_session(
            return_value={'UserId': 'AIDAEXAMPLE'},
        )
        self.assertEqual(validate_aws_credentials(session), '')

    def test_no_credentials_error_raises_auth_error(self):
        session = self._make_session(
            side_effect=botocore_exceptions.NoCredentialsError()
        )
        with self.assertRaises(AuthError):
            validate_aws_credentials(session)

    def test_partial_credentials_error_raises_auth_error(self):
        session = self._make_session(
            side_effect=botocore_exceptions.PartialCredentialsError(
                provider='env', cred_var='AWS_SECRET_ACCESS_KEY'
            )
        )
        with self.assertRaises(AuthError) as ctx:
            validate_aws_credentials(session)
        self.assertIn('not found', str(ctx.exception))

    def test_token_retrieval_error_raises_auth_error_with_sso_message(self):
        session = self._make_session(
            side_effect=botocore_exceptions.TokenRetrievalError(
                provider='sso', error_msg='token expired'
            )
        )
        with self.assertRaises(AuthError) as ctx:
            validate_aws_credentials(session)
        self.assertIn('aws sso login', str(ctx.exception))

    def test_unauthorized_sso_token_error_raises_auth_error_with_sso_message(
        self,
    ):
        session = self._make_session(
            side_effect=botocore_exceptions.UnauthorizedSSOTokenError()
        )
        with self.assertRaises(AuthError) as ctx:
            validate_aws_credentials(session)
        self.assertIn('aws sso login', str(ctx.exception))

    def test_invalid_token_client_error_raises_auth_error(self):
        error_response = {
            'Error': {'Code': 'InvalidClientTokenId', 'Message': 'invalid'}
        }
        session = self._make_session(
            side_effect=ClientError(error_response, 'GetCallerIdentity')
        )
        with self.assertRaises(AuthError) as ctx:
            validate_aws_credentials(session)
        self.assertIn('invalid or expired', str(ctx.exception))

    def test_auth_failure_raises_auth_error(self):
        error_response = {
            'Error': {'Code': 'AuthFailure', 'Message': 'auth failure'}
        }
        session = self._make_session(
            side_effect=ClientError(error_response, 'GetCallerIdentity')
        )
        with self.assertRaises(AuthError) as ctx:
            validate_aws_credentials(session)
        self.assertIn('invalid or expired', str(ctx.exception))

    def test_expired_token_raises_auth_error(self):
        error_response = {
            'Error': {'Code': 'ExpiredTokenException', 'Message': 'expired'}
        }
        session = self._make_session(
            side_effect=ClientError(error_response, 'GetCallerIdentity')
        )
        with self.assertRaises(AuthError) as ctx:
            validate_aws_credentials(session)
        self.assertIn('invalid or expired', str(ctx.exception))

    def test_non_auth_client_error_is_reraised(self):
        error_response = {
            'Error': {'Code': 'ServiceUnavailable', 'Message': 'down'}
        }
        session = self._make_session(
            side_effect=ClientError(error_response, 'GetCallerIdentity')
        )
        with self.assertRaises(ClientError):
            validate_aws_credentials(session)

    def test_access_denied_propagates_as_client_error(self):
        error_response = {
            'Error': {'Code': 'AccessDenied', 'Message': 'denied'}
        }
        session = self._make_session(
            side_effect=ClientError(error_response, 'GetCallerIdentity')
        )
        with self.assertRaises(ClientError):
            validate_aws_credentials(session)

    # The codes and messages below are what STS returned for real calls
    # (GetCallerIdentity) with each kind of bad credential or clock.

    def _sts_error(self, code, message='', date=None):
        response = {
            'Error': {'Code': code, 'Message': message},
            'ResponseMetadata': {'HTTPStatusCode': 403, 'HTTPHeaders': {}},
        }
        if date is not None:
            response['ResponseMetadata']['HTTPHeaders']['date'] = date
        return ClientError(response, 'GetCallerIdentity')

    def _raised(self, error, now=None):
        session = self._make_session(side_effect=error)
        if now is None:
            with self.assertRaises(AuthError) as ctx:
                validate_aws_credentials(session)
            return ctx.exception
        with patch(
            'awscli.customizations.amplifygen3.app.utils.datetime'
        ) as dt:
            import datetime as real_datetime

            dt.datetime.now.return_value = now
            dt.timezone = real_datetime.timezone
            with self.assertRaises(AuthError) as ctx:
                validate_aws_credentials(session)
        return ctx.exception

    def test_an_expired_session_token_is_invalid_or_expired(self):
        # What STS says for temporary credentials past their expiry.
        error = self._raised(
            self._sts_error(
                'ExpiredToken',
                'The security token included in the request is expired',
            )
        )
        self.assertIn('invalid or expired', str(error))
        self.assertEqual(error.exit_code, 253)

    def test_a_wrong_secret_is_invalid_or_expired(self):
        # The right access key with another secret, the clock right.
        error = self._raised(
            self._sts_error(
                'SignatureDoesNotMatch',
                'The request signature we calculated does not match',
                date='Fri, 20 Nov 2026 22:00:30 GMT',
            ),
            now=self._utc(2026, 11, 20, 22, 0),
        )
        self.assertIn('invalid or expired', str(error))
        self.assertEqual(error.exit_code, 253)

    def test_a_wrong_secret_with_no_date_is_still_invalid_or_expired(self):
        error = self._raised(
            self._sts_error('SignatureDoesNotMatch', 'does not match')
        )
        self.assertIn('invalid or expired', str(error))

    def _utc(self, *parts):
        import datetime

        return datetime.datetime(*parts, tzinfo=datetime.timezone.utc)

    def test_a_clock_20_minutes_slow_names_the_clock(self):
        # STS answers a request signed 20 minutes off with SignatureDoesNotMatch
        # ("Signature expired: ... is now earlier than ...") and its own Date.
        error = self._raised(
            self._sts_error(
                'SignatureDoesNotMatch',
                'Signature expired: 20261120T214000Z is now earlier than ...',
                date='Fri, 20 Nov 2026 22:00:00 GMT',
            ),
            now=self._utc(2026, 11, 20, 21, 40),
        )
        self.assertIn('about 20 minutes behind', str(error))
        self.assertIn('date and time', error.hint)
        self.assertEqual(error.code, 'CLOCK_SKEW')
        self.assertEqual(error.exit_code, 253)
        self.assertNotIn('invalid or expired', str(error))

    def test_a_clock_20_minutes_fast_names_the_clock(self):
        error = self._raised(
            self._sts_error(
                'SignatureDoesNotMatch',
                'Signature not yet current',
                date='Fri, 20 Nov 2026 22:00:00 GMT',
            ),
            now=self._utc(2026, 11, 20, 22, 20),
        )
        self.assertIn('about 20 minutes ahead of', str(error))

    def test_a_small_skew_is_not_blamed_on_the_clock(self):
        error = self._raised(
            self._sts_error(
                'SignatureDoesNotMatch',
                'does not match',
                date='Fri, 20 Nov 2026 22:00:00 GMT',
            ),
            now=self._utc(2026, 11, 20, 22, 5),
        )
        self.assertIn('invalid or expired', str(error))

    def test_request_expired_is_the_clock(self):
        error = self._raised(
            self._sts_error('RequestExpired', 'Request has expired.')
        )
        self.assertIn("This machine's clock is too far from AWS's", str(error))
        self.assertEqual(error.code, 'CLOCK_SKEW')

    def test_the_original_error_is_kept_as_the_cause(self):
        original = self._sts_error('ExpiredToken', 'expired')
        self.assertIs(self._raised(original).__cause__, original)

    def test_auth_error_message_is_descriptive(self):
        session = self._make_session(
            side_effect=botocore_exceptions.NoCredentialsError()
        )
        with self.assertRaises(AuthError) as ctx:
            validate_aws_credentials(session)
        self.assertIn('Configure credentials', str(ctx.exception))


class TestCreateCommandRunMain(unittest.TestCase):
    """Integration-style tests for CreateCommand._run_main."""

    def _make_parsed_args(self, **kwargs):
        args = MagicMock()
        args.name = kwargs.get('name', 'test-app')
        args.git = kwargs.get('git', None)
        args.git_owner = kwargs.get('git_owner', None)
        args.git_branch = kwargs.get('git_branch', None)
        args.config = kwargs.get('config', 'amplify.jsonc')
        args.filter = kwargs.get('filter', None)
        args.role_permissions_mode = kwargs.get('role_permissions_mode', None)
        # Set explicitly: left off a MagicMock, `yes` reads as a truthy
        # Mock, which would skip the adapter-install prompt and shell out
        # to the package manager instead of printing the setup steps.
        args.yes = kwargs.get('yes', False)
        # The map the CLI parsed from --tags, or None when it is absent.
        args.tags = kwargs.get('tags', None)
        return args

    def _make_parsed_globals(self, region='us-east-1'):
        g = MagicMock()
        g.region = region
        # Real parsed_globals always carry these; a bare MagicMock would
        # make `output` and `query` truthy Mocks and select structured
        # output.
        g.output = None
        g.query = None
        g.color = 'off'
        return g

    def _make_session(self):
        return MagicMock()

    def _all_patches(self):
        """Return a dict of all dependency patches for the happy path."""
        return {
            'resolve_app_name': patch(
                'awscli.customizations.amplifygen3.app.create.resolve_app_name',
                return_value='test-app',
            ),
            'validate_aws_credentials': patch(
                'awscli.customizations.amplifygen3.app.create.validate_aws_credentials',
            ),
            'AmplifyApiClient': patch(
                'awscli.customizations.amplifygen3.app.create.AmplifyApiClient',
            ),
            'resolve_asset_source': patch(
                'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
                return_value={'type': 'local'},
            ),
            'resolve_build_config': patch(
                'awscli.customizations.amplifygen3.app.create.resolve_build_config',
                return_value=(
                    {
                        'install': 'npm install',
                        'build': 'npm run build',
                        'output_directory': 'dist',
                    },
                    None,
                ),
            ),
            'create_iam_roles': patch(
                'awscli.customizations.amplifygen3.app.create.create_iam_roles',
                return_value=[
                    {
                        'environment_type': 'production',
                        'role_arn': 'arn:prod',
                        'role_name': 'Amplify-proj-production-role-aabb0011',
                    },
                    {
                        'environment_type': 'preview',
                        'role_arn': 'arn:preview',
                        'role_name': 'Amplify-proj-preview-role-ccdd2233',
                    },
                ],
            ),
            # read() returns {} (a fresh/absent file) by default; tests that
            # need an existing config override this via _with_existing_and_reader.
            'AmplifyConfigWriter': patch(
                'awscli.customizations.amplifygen3.app.create.AmplifyConfigWriter',
                **{'return_value.read.return_value': {}},
            ),
            'os_path_exists': patch(
                'awscli.customizations.amplifygen3.app.create.exists',
                return_value=False,
            ),
            # The config writer is mocked, so the .gitignore next to it must
            # not be written either (TestCreateGitignoresBuildOutput covers it).
            'gitignore_build_output': patch(
                'awscli.customizations.amplifygen3.app.create._gitignore_build_output',
                return_value='',
            ),
        }

    def _run_with_patches(
        self, patches, parsed_args=None, parsed_globals=None
    ):
        """Apply all patches and run _run_main, returning (rc, mocks)."""
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        session = self._make_session()
        cmd = CreateCommand(session)
        parsed_args = parsed_args or self._make_parsed_args()
        parsed_globals = parsed_globals or self._make_parsed_globals()

        active = {}
        for key, p in patches.items():
            active[key] = p.start()

        # api.get_app returns None (app doesn't exist)
        active['AmplifyApiClient'].return_value.get_app.return_value = None

        try:
            rc = cmd._run_main(parsed_args, parsed_globals)
        finally:
            for p in patches.values():
                p.stop()

        return rc, active

    def test_happy_path_returns_rc_0(self):
        rc, _ = self._run_with_patches(self._all_patches())
        self.assertEqual(rc, 0)

    def test_happy_path_calls_validate_credentials(self):
        _, mocks = self._run_with_patches(self._all_patches())
        mocks['validate_aws_credentials'].assert_called_once()

    def test_happy_path_calls_create_app(self):
        _, mocks = self._run_with_patches(self._all_patches())
        mocks['AmplifyApiClient'].return_value.create_app.assert_called_once()

    def test_tags_forwarded_to_create_app(self):
        _, mocks = self._run_with_patches(
            self._all_patches(),
            parsed_args=self._make_parsed_args(
                tags={'team': 'web', 'env': ''}
            ),
        )
        create_app = mocks['AmplifyApiClient'].return_value.create_app
        self.assertEqual(
            create_app.call_args.kwargs['tags'], {'team': 'web', 'env': ''}
        )
        self.assertEqual(
            mocks['create_iam_roles'].call_args.kwargs['tags'],
            {'team': 'web', 'env': ''},
        )

    def test_no_tags_without_the_flag(self):
        _, mocks = self._run_with_patches(self._all_patches())
        create_app = mocks['AmplifyApiClient'].return_value.create_app
        self.assertIsNone(create_app.call_args.kwargs['tags'])
        self.assertIsNone(mocks['create_iam_roles'].call_args.kwargs['tags'])

    def test_a_bad_tag_is_refused_before_roles_or_the_app(self):
        with patch('sys.stderr', new_callable=io.StringIO) as stderr:
            rc, mocks = self._run_with_patches(
                self._all_patches(),
                parsed_args=self._make_parsed_args(
                    tags={'team': 'web', 'aws:team': 'api'}
                ),
            )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn("Tag key 'aws:team' starts with aws:", stderr.getvalue())
        mocks['create_iam_roles'].assert_not_called()
        mocks['AmplifyApiClient'].return_value.create_app.assert_not_called()

    def test_resolved_backend_config_forwarded_to_create_app(self):
        """A backend section in amplify.jsonc creates the app WITH a backend,
        sent as ``{}``: its ``auth`` and ``database`` are per-environment
        settings the service reads from the deployed amplify.jsonc."""
        backend = {
            'auth': {'trustedOrigins': ['https://example.com']},
            'database': {'maxBackendCapacityUnits': 16},
        }
        _, mocks = self._run_with_patches(
            self._with_existing_and_reader(
                {
                    'name': 'app',
                    'env': {},
                    'deploy': {
                        'install': 'npm ci',
                        'build': 'npm run build',
                        'output_directory': 'dist',
                    },
                    'backend': backend,
                }
            )
        )
        create_app = mocks['AmplifyApiClient'].return_value.create_app
        self.assertEqual(create_app.call_args.kwargs['backend_config'], {})

    _DETECTED_BUILD_CONFIG = {
        'install': 'npm install',
        'build': 'npm run build',
        'output_directory': 'dist',
    }

    def test_web_config_sent_when_no_config_file(self):
        """No amplify.jsonc yet: we author a default one with a detected
        `deploy` block, so that same detected build_config is sent as the
        CreateApp Web config."""
        _, mocks = self._run_with_patches(self._all_patches())
        create_app = mocks['AmplifyApiClient'].return_value.create_app
        self.assertEqual(
            create_app.call_args.kwargs['build_config'],
            self._DETECTED_BUILD_CONFIG,
        )

    def test_web_config_sent_when_existing_config_has_neither_section(self):
        """Existing amplify.jsonc with neither `deploy` nor `backend`: the
        file update adds the detected deploy block, so Web config must carry the
        same detected config -- otherwise the local file and cloud app would
        disagree."""
        _, mocks = self._run_with_patches(
            self._with_existing_and_reader(
                {'name': 'app', 'customKey': 'keep-me'}
            )
        )
        create_app = mocks['AmplifyApiClient'].return_value.create_app
        self.assertEqual(
            create_app.call_args.kwargs['build_config'],
            self._DETECTED_BUILD_CONFIG,
        )

    def test_a_backend_with_no_deploy_block_is_refused_before_roles_or_the_app(
        self,
    ):
        """Existing amplify.jsonc with `backend` and no `deploy`: a backend with
        no web frontend is not supported at launch, so create refuses it."""
        rc, mocks = self._run_with_patches(
            self._with_existing_and_reader(
                {'name': 'app', 'env': {}, 'backend': {}}
            )
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        mocks['create_iam_roles'].assert_not_called()
        mocks['AmplifyApiClient'].return_value.create_app.assert_not_called()

    def test_web_config_forwarded_from_existing_deploy_block(self):
        """An existing amplify.jsonc's `deploy` block is forwarded verbatim as
        the CreateApp Web config."""
        deploy = {
            'install': 'npm ci',
            'build': 'npm run build',
            'output_directory': '.next',
        }
        _, mocks = self._run_with_patches(
            self._with_existing_and_reader(
                {'name': 'app', 'env': {}, 'deploy': deploy}
            )
        )
        create_app = mocks['AmplifyApiClient'].return_value.create_app
        self.assertEqual(create_app.call_args.kwargs['build_config'], deploy)

    def test_deploy_block_without_output_directory_gets_the_detected_one(self):
        """A hand-written deploy block with no output_directory gets the
        detected framework's folder (here the Next.js adapter's), not a fixed
        one."""
        deploy = {'install': 'npm ci', 'build': 'npm run build'}
        patches = self._with_existing_and_reader(
            {'name': 'app', 'env': {}, 'deploy': deploy}
        )
        patches['detect_framework'] = patch(
            'awscli.customizations.amplifygen3.framework.detect_framework',
            return_value=('nextjs', (16,)),
        )
        _, mocks = self._run_with_patches(patches)
        create_app = mocks['AmplifyApiClient'].return_value.create_app
        sent = create_app.call_args.kwargs['build_config']
        self.assertEqual(
            sent.get('output_directory'),
            AMPLIFY_BUILD_OUTPUT_DIRECTORY,
            "'amplifygen3 app create' sent the deploy block without "
            "output_directory, so CreateApp got api.create_app's fallback "
            "instead of the app's folder",
        )
        self.assertEqual(sent['build'], 'npm run build')

    def test_non_dict_deploy_fails_before_creating_roles(self):
        """A non-object `deploy` value is rejected (ValidationError RC) before
        any IAM roles or the app are created, rather than raising a traceback
        from inside create_app."""
        rc, mocks = self._run_with_patches(
            self._with_existing_and_reader(
                {'name': 'app', 'env': {}, 'deploy': 'oops'}
            )
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        mocks['create_iam_roles'].assert_not_called()
        mocks['AmplifyApiClient'].return_value.create_app.assert_not_called()

    def test_a_non_string_deploy_value_fails_before_creating_roles(self):
        # An explicit null replaces the CLI's default rather than falling
        # back to it, so it would reach CreateApp as a botocore type error.
        rc, mocks = self._run_with_patches(
            self._with_existing_and_reader(
                {
                    'name': 'app',
                    'env': {},
                    'deploy': {'install': None, 'build': 'npm run build'},
                }
            )
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        mocks['create_iam_roles'].assert_not_called()
        mocks['AmplifyApiClient'].return_value.create_app.assert_not_called()

    def test_written_config_includes_a_deploy_block(self):
        patches = self._all_patches()
        _, mocks = self._run_with_patches(patches)
        writer = mocks['AmplifyConfigWriter'].return_value
        writer.write.assert_called_once()
        written = writer.write.call_args.args[0]
        self.assertIn('deploy', written)

    def test_happy_path_calls_create_iam_roles(self):
        _, mocks = self._run_with_patches(self._all_patches())
        mocks['create_iam_roles'].assert_called_once()

    def test_happy_path_writes_config_when_not_exists(self):
        _, mocks = self._run_with_patches(self._all_patches())
        mocks['AmplifyConfigWriter'].return_value.write.assert_called_once()

    def test_existing_config_updates_name(self):
        patches = self._all_patches()
        patches['os_path_exists'] = patch(
            'awscli.customizations.amplifygen3.app.create.exists',
            return_value=True,
        )
        patches['resolve_app_name'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_app_name',
            return_value='new-name',
        )
        args = self._make_parsed_args(name='new-name')
        _, mocks = self._run_with_patches(patches, parsed_args=args)
        mocks[
            'AmplifyConfigWriter'
        ].return_value.update_name.assert_called_once_with('new-name')

    def test_existing_config_does_not_rewrite_env(self):
        """On an existing amplify.jsonc, `create` refreshes only the name
        (in place, preserving comments) and must NOT re-seed `env` -- doing so
        would strip comments and could clobber the user's environment edits."""
        patches = self._all_patches()
        patches['os_path_exists'] = patch(
            'awscli.customizations.amplifygen3.app.create.exists',
            return_value=True,
        )
        patches['resolve_app_name'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_app_name',
            return_value='new-name',
        )
        args = self._make_parsed_args(name='new-name')
        _, mocks = self._run_with_patches(patches, parsed_args=args)
        writer = mocks['AmplifyConfigWriter'].return_value
        writer.update_env.assert_not_called()
        writer.write.assert_not_called()

    def _with_existing_and_reader(self, existing_config):
        """Happy-path patches for an EXISTING amplify.jsonc that parses to
        ``existing_config``. `create` reads the file once via the writer's
        read(), so that single stub drives both the Web config/backend decision
        and the file update."""
        patches = self._all_patches()
        patches['os_path_exists'] = patch(
            'awscli.customizations.amplifygen3.app.create.exists',
            return_value=True,
        )
        writer_class = MagicMock()
        writer_class.return_value.read.return_value = existing_config
        patches['AmplifyConfigWriter'] = patch(
            'awscli.customizations.amplifygen3.app.create.AmplifyConfigWriter',
            new=writer_class,
        )
        return patches

    def test_a_backend_with_no_frontend_is_refused_before_credentials_are_checked(
        self,
    ):
        rc, mocks = self._run_with_patches(
            self._with_existing_and_reader(
                {'name': 'app', 'backend': {}, 'deploy': {}}
            )
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        mocks['validate_aws_credentials'].assert_not_called()

    def test_a_legacy_build_block_with_a_backend_is_not_refused(self):
        rc, mocks = self._run_with_patches(
            self._with_existing_and_reader(
                {
                    'name': 'app',
                    'env': {},
                    'backend': {},
                    'build': {'output_directory': 'dist'},
                }
            )
        )
        self.assertEqual(rc, 0)
        create_app = mocks['AmplifyApiClient'].return_value.create_app
        # A ``build`` block is not a BuildConfig: the app gets the detected one.
        self.assertIsNotNone(create_app.call_args.kwargs['build_config'])

    def test_a_refused_config_is_left_unchanged(self):
        """Refused before the file is touched: no deploy block is added."""
        _, mocks = self._run_with_patches(
            self._with_existing_and_reader(
                {'name': 'app', 'env': {}, 'backend': {}}
            )
        )
        writer = mocks['AmplifyConfigWriter'].return_value
        writer.update_name.assert_not_called()
        writer.update_build.assert_not_called()
        writer.write.assert_not_called()

    def test_neither_section_existing_config_updates_build(self):
        """Existing config with neither `deploy` nor `backend`: no backend,
        so create adds the detected deploy block, matching the Web config sent."""
        _, mocks = self._run_with_patches(
            self._with_existing_and_reader(
                {'name': 'app', 'customKey': 'keep-me'}
            )
        )
        mocks[
            'AmplifyConfigWriter'
        ].return_value.update_build.assert_called_once()

    def test_fullstack_existing_config_still_updates_build(self):
        """Fullstack app (active deploy + backend): create still merges the
        build config as before."""
        _, mocks = self._run_with_patches(
            self._with_existing_and_reader(
                {
                    'name': 'app',
                    'env': {},
                    'deploy': {
                        'install': 'npm ci',
                        'build': 'npm run build',
                        'output_directory': 'dist',
                    },
                    'backend': {},
                }
            )
        )
        mocks[
            'AmplifyConfigWriter'
        ].return_value.update_build.assert_called_once()

    def test_existing_frontend_only_config_updates_build(self):
        """Frontend-only app (active deploy, no backend): it has a frontend, so
        create merges the build config as before."""
        _, mocks = self._run_with_patches(
            self._with_existing_and_reader(
                {'name': 'app', 'env': {}, 'deploy': {}}
            )
        )
        mocks[
            'AmplifyConfigWriter'
        ].return_value.update_build.assert_called_once()

    def test_always_calls_get_app(self):
        patches = self._all_patches()
        args = self._make_parsed_args()
        _, mocks = self._run_with_patches(patches, parsed_args=args)
        mocks['AmplifyApiClient'].return_value.get_app.assert_called_once()

    def test_ci_mode_existing_app_returns_rc_1(self):
        patches = self._all_patches()
        with patch.dict('os.environ', {'CI': 'true'}):
            from awscli.customizations.amplifygen3.app.create import (
                CreateCommand,
            )

            session = self._make_session()
            cmd = CreateCommand(session)
            args = self._make_parsed_args()
            globals_ = self._make_parsed_globals()

            active = {}
            for key, p in patches.items():
                active[key] = p.start()
            # App already exists
            active['AmplifyApiClient'].return_value.get_app.return_value = {
                'AppName': 'test-app'
            }
            try:
                rc = cmd._run_main(args, globals_)
            finally:
                for p in patches.values():
                    p.stop()

        self.assertEqual(rc, SERVICE_CONFLICT_RC)

    def _run_existing_app(self, *, ci, name='test-app', input_fn=None):
        """Run _run_main against an already-existing app.

        Returns ``(rc, stderr_text, prompted)``. ``prompted`` records whether
        ``input()`` was consulted, which is how the hard-error path is
        distinguished from the interactive rename loop.
        """
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        patches = self._all_patches()
        env = {'CI': 'true'} if ci else {}
        prompted = []

        def fake_input():
            prompted.append(True)
            raise EOFError

        with (
            patch.dict('os.environ', env, clear=not ci),
            patch('builtins.input', side_effect=input_fn or fake_input),
            patch('sys.stderr', new_callable=io.StringIO) as err,
        ):
            session = self._make_session()
            cmd = CreateCommand(session)
            args = self._make_parsed_args(name=name)
            globals_ = self._make_parsed_globals()
            active = {}
            for key, p in patches.items():
                active[key] = p.start()
            active['AmplifyApiClient'].return_value.get_app.return_value = {
                'AppName': name or 'test-app'
            }
            try:
                rc = cmd._run_main(args, globals_)
            finally:
                for p in patches.values():
                    p.stop()
            return rc, err.getvalue(), bool(prompted)

    def test_explicit_name_collision_errors_without_prompting(self):
        # Interactive terminal, but --name was explicit: the collision is a
        # hard error rather than a rename prompt.
        rc, err, prompted = self._run_existing_app(ci=False)
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertIn('already exists', err)
        self.assertFalse(prompted)

    def test_explicit_name_collision_same_error_in_ci(self):
        rc, err, prompted = self._run_existing_app(ci=True)
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertIn('already exists', err)
        self.assertFalse(prompted)

    def test_explicit_name_collision_identical_in_both_modes(self):
        # Same message and same exit code whether or not CI is set, so a
        # pipeline and a terminal behave identically.
        rc_interactive, err_interactive, _ = self._run_existing_app(ci=False)
        rc_ci, err_ci, _ = self._run_existing_app(ci=True)
        self.assertEqual(rc_interactive, rc_ci)
        self.assertEqual(err_interactive, err_ci)

    def test_collision_raises_resource_conflict_error(self):
        from awscli.customizations.amplifygen3.exceptions import (
            AmplifyResourceConflictError,
        )
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        patches = self._all_patches()
        session = self._make_session()
        cmd = CreateCommand(session)
        args = self._make_parsed_args(name='test-app')
        globals_ = self._make_parsed_globals()
        active = {}
        for key, p in patches.items():
            active[key] = p.start()
        active['AmplifyApiClient'].return_value.get_app.return_value = {
            'AppName': 'test-app'
        }
        try:
            with self.assertRaises(AmplifyResourceConflictError) as ctx:
                cmd._execute(args, globals_)
        finally:
            for p in patches.values():
                p.stop()
        self.assertIn('already exists', str(ctx.exception))
        self.assertEqual(ctx.exception.exit_code, SERVICE_CONFLICT_RC)

    def test_collision_does_not_create_anything(self):
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        patches = self._all_patches()
        session = self._make_session()
        cmd = CreateCommand(session)
        args = self._make_parsed_args(name='test-app')
        globals_ = self._make_parsed_globals()
        active = {}
        for key, p in patches.items():
            active[key] = p.start()
        active['AmplifyApiClient'].return_value.get_app.return_value = {
            'AppName': 'test-app'
        }
        try:
            cmd._run_main(args, globals_)
        finally:
            for p in patches.values():
                p.stop()
        # No IAM roles, no CreateApp, no amplify.jsonc write.
        active['create_iam_roles'].assert_not_called()
        active['AmplifyApiClient'].return_value.create_app.assert_not_called()
        active['AmplifyConfigWriter'].return_value.write.assert_not_called()

    def test_amplify_error_returns_rc_1(self):
        patches = self._all_patches()
        patches['validate_aws_credentials'] = patch(
            'awscli.customizations.amplifygen3.app.create.validate_aws_credentials',
            side_effect=AmplifyError('credentials error'),
        )
        rc, _ = self._run_with_patches(patches)
        self.assertEqual(rc, GENERAL_ERROR_RC)

    def test_keyboard_interrupt_returns_rc_130(self):
        patches = self._all_patches()
        patches['validate_aws_credentials'] = patch(
            'awscli.customizations.amplifygen3.app.create.validate_aws_credentials',
            side_effect=KeyboardInterrupt,
        )
        rc, _ = self._run_with_patches(patches)
        self.assertEqual(rc, 130)

    def test_rename_loop_empty_input_preserves_original_name(self):
        """Empty input on the rename prompt should not overwrite the current name."""
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        session = self._make_session()
        cmd = CreateCommand(session)
        # name=None: the rename loop is only offered when the name was
        # inferred. An explicit --name collision is a hard error.
        args = self._make_parsed_args(name=None)
        globals_ = self._make_parsed_globals()

        patches = self._all_patches()
        # Override resolve_app_name so we can control the initial name
        patches['resolve_app_name'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_app_name',
            return_value='existing-app',
        )
        prompts_seen = []

        def fake_stderr_write(msg):
            prompts_seen.append(msg)

        # Flow: initial get_app returns existing → loop iter 1 gets ''
        # (no api call, continue) → loop iter 2 gets 'new-name' → get_app
        # returns None, exit loop.
        get_app_returns = [
            {'AppName': 'existing-app'},  # initial check
            None,  # after 'new-name'
        ]

        active = {}
        for key, p in patches.items():
            active[key] = p.start()

        api_mock = active['AmplifyApiClient'].return_value
        api_mock.get_app.side_effect = get_app_returns

        try:
            with patch('builtins.input', side_effect=['', 'new-name']):
                with patch('sys.stderr') as mock_stderr:
                    mock_stderr.write = fake_stderr_write
                    cmd._run_main(args, globals_)
        finally:
            for p in patches.values():
                p.stop()

        # The "already exists" message should mention 'existing-app' both times,
        # never an empty name.
        existence_prompts = [p for p in prompts_seen if 'already exists' in p]
        self.assertTrue(
            len(existence_prompts) >= 2,
            'Should prompt at least twice (once per loop iteration)',
        )
        for prompt in existence_prompts:
            self.assertIn("'existing-app'", prompt)
            self.assertNotIn("''", prompt)

    def test_iam_roles_rolled_back_on_create_app_failure(self):
        """IAM roles for production and preview are deleted when create_app fails."""
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        session = self._make_session()
        cmd = CreateCommand(session)
        args = self._make_parsed_args()
        globals_ = self._make_parsed_globals()

        patches = self._all_patches()
        delete_calls = []

        active = {}
        for key, p in patches.items():
            active[key] = p.start()

        active['AmplifyApiClient'].return_value.get_app.return_value = None
        active[
            'AmplifyApiClient'
        ].return_value.create_app.side_effect = AmplifyError(
            'create_app failed'
        )

        with patch(
            'awscli.customizations.amplifygen3.app.create.delete_iam_role_for_env',
            side_effect=lambda sess, role_name, **kw: delete_calls.append(
                role_name
            ),
        ):
            try:
                rc = cmd._run_main(args, globals_)
            finally:
                for p in patches.values():
                    p.stop()

        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Amplify-proj-production-role-aabb0011', delete_calls)
        self.assertIn('Amplify-proj-preview-role-ccdd2233', delete_calls)

    def test_iam_roles_not_deleted_on_success(self):
        """delete_iam_role_for_env is never called on a successful create."""
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        session = self._make_session()
        cmd = CreateCommand(session)
        args = self._make_parsed_args()
        globals_ = self._make_parsed_globals()

        patches = self._all_patches()
        active = {}
        for key, p in patches.items():
            active[key] = p.start()

        active['AmplifyApiClient'].return_value.get_app.return_value = None

        with patch(
            'awscli.customizations.amplifygen3.app.create.delete_iam_role_for_env',
        ) as mock_delete:
            try:
                rc = cmd._run_main(args, globals_)
            finally:
                for p in patches.values():
                    p.stop()

        self.assertEqual(rc, 0)
        mock_delete.assert_not_called()

    def test_iam_roles_not_rolled_back_when_create_iam_roles_raises(self):
        """KeyboardInterrupt from create_iam_roles itself means role_arns
        was never assigned, so rollback cannot run (no role names known)."""
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        session = self._make_session()
        cmd = CreateCommand(session)
        args = self._make_parsed_args()
        globals_ = self._make_parsed_globals()

        patches = self._all_patches()
        # Override create_iam_roles to raise KeyboardInterrupt (simulates
        # Ctrl-C during the 15s propagation sleep).
        patches['create_iam_roles'] = patch(
            'awscli.customizations.amplifygen3.app.create.create_iam_roles',
            side_effect=KeyboardInterrupt(),
        )

        active = {}
        for key, p in patches.items():
            active[key] = p.start()

        active['AmplifyApiClient'].return_value.get_app.return_value = None

        with patch(
            'awscli.customizations.amplifygen3.app.create.delete_iam_role_for_env',
        ) as mock_delete:
            try:
                rc = cmd._run_main(args, globals_)
            finally:
                for p in patches.values():
                    p.stop()

        self.assertEqual(rc, 130)
        mock_delete.assert_not_called()

    def test_both_entry_points_invoke_same_run_main(self):
        """amplifygen3 app create and amplifygen3 create both use CreateCommand."""
        from awscli.customizations.amplifygen3.amplify_command import (
            AmplifyCommand,
        )
        from awscli.customizations.amplifygen3.app.command import AppCommand
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        session = MagicMock()
        amplify = AmplifyCommand(session)
        amplify._subcommand_table = amplify._build_subcommand_table()

        create_cmd = amplify._subcommand_table['create']
        app_cmd = amplify._subcommand_table['app']
        app_cmd._subcommand_table = app_cmd._build_subcommand_table()
        app_create_cmd = app_cmd._subcommand_table['create']

        self.assertIsInstance(create_cmd, CreateCommand)
        self.assertIsInstance(app_create_cmd, CreateCommand)

    def test_role_arns_forwarded_unchanged_to_create_app(self):
        """The exact role_arns object returned by the provisioner
        is passed unchanged to api.create_app."""
        rc, mocks = self._run_with_patches(
            self._all_patches(),
            parsed_args=self._make_parsed_args(),
        )
        self.assertEqual(rc, 0)
        returned_role_arns = mocks['create_iam_roles'].return_value
        create_app_args, _ = mocks[
            'AmplifyApiClient'
        ].return_value.create_app.call_args
        # role_arns is the second positional argument (name, role_arns, ...).
        self.assertIs(create_app_args[1], returned_role_arns)

    # ------------------------------------------------------------------
    # --role-permissions-mode
    # ------------------------------------------------------------------

    def _run_with_mode(self, mode):
        """Run the happy path with the flag set, capturing stderr."""
        stderr = io.StringIO()
        with patch('sys.stderr', stderr):
            rc, mocks = self._run_with_patches(
                self._all_patches(),
                parsed_args=self._make_parsed_args(role_permissions_mode=mode),
            )
        return rc, mocks, stderr.getvalue()

    def test_mode_lowercase_normalized_to_uppercase(self):
        rc, mocks, _ = self._run_with_mode('full')
        self.assertEqual(rc, 0)
        create_app = mocks['AmplifyApiClient'].return_value.create_app
        self.assertEqual(
            create_app.call_args.kwargs['role_permissions_mode'],
            'FULL',
        )

    def test_mode_uppercase_forwarded(self):
        rc, mocks, _ = self._run_with_mode('SCOPED')
        self.assertEqual(rc, 0)
        create_app = mocks['AmplifyApiClient'].return_value.create_app
        self.assertEqual(
            create_app.call_args.kwargs['role_permissions_mode'],
            'SCOPED',
        )

    def test_mode_omitted_forwards_none(self):
        rc, mocks = self._run_with_patches(self._all_patches())
        self.assertEqual(rc, 0)
        create_app = mocks['AmplifyApiClient'].return_value.create_app
        self.assertIsNone(create_app.call_args.kwargs['role_permissions_mode'])

    def test_invalid_mode_returns_rc_2_with_pinned_message(self):
        rc, _, stderr = self._run_with_mode('scope')
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            stderr,
            '--role-permissions-mode must be SCOPED or FULL.\n'
            'Nothing was created: no app, no IAM roles and no amplify.jsonc.\n',
        )

    def test_invalid_mode_creates_nothing(self):
        """Validation runs before IAM roles and the service call."""
        rc, mocks, _ = self._run_with_mode('bogus')
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(mocks['create_iam_roles'].call_count, 0)
        self.assertEqual(
            mocks['AmplifyApiClient'].return_value.create_app.call_count, 0
        )

    # ---- --filter (monorepo app targeting) ----

    def _filter_patches(self):
        """Happy-path patches plus os.path.isdir=True, so resolve_filter
        accepts the app subdirectory without touching a real filesystem."""
        patches = self._all_patches()
        patches['isdir'] = patch(
            'awscli.customizations.amplifygen3.app.create.os.path.isdir',
            return_value=True,
        )
        return patches

    def test_filter_sets_root_directory_on_create_app(self):
        """--filter injects root_directory into the CreateApp build
        config, so the app is created rooted at the app subdirectory."""
        patches = self._filter_patches()
        patches['resolve_build_config'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_build_config',
            return_value=(
                {
                    'install': 'npm ci',
                    'build': 'npx @aws-amplifygen3/adapter-nextjs',
                    'output_directory': '.amplify',
                },
                ('nextjs', (16, 0, 0)),
            ),
        )
        # CI, so the Next.js adapter offer does not prompt.
        patches['environ'] = patch.dict(os.environ, {'CI': 'true'})
        args = self._make_parsed_args(filter='apps/www')
        _, mocks = self._run_with_patches(patches, parsed_args=args)
        create_app = mocks['AmplifyApiClient'].return_value.create_app
        build_config = create_app.call_args.kwargs['build_config']
        self.assertEqual(build_config['root_directory'], 'apps/www')

    def test_filter_resolves_name_and_config_in_app_dir(self):
        """resolve_app_name gets the app dir (project_dir) and the app's
        config path, so a monorepo app resolves its own name."""
        patches = self._filter_patches()
        args = self._make_parsed_args(name=None, filter='apps/www')
        _, mocks = self._run_with_patches(patches, parsed_args=args)
        mocks['resolve_app_name'].assert_called_once_with(
            None,
            os.path.join('apps/www', 'amplify.jsonc'),
            project_dir='apps/www',
        )

    def test_filter_detects_framework_in_app_dir(self):
        """Build-config resolution (framework detection + fallback) runs in
        the app subdirectory, not cwd."""
        patches = self._filter_patches()
        args = self._make_parsed_args(filter='apps/www')
        _, mocks = self._run_with_patches(patches, parsed_args=args)
        mocks['resolve_build_config'].assert_called_once_with(
            'apps/www', static_site=True
        )

    def test_a_partial_deploy_block_is_detected_in_the_filter_folder(self):
        """With --filter, the missing build settings are detected in that
        folder, as for a local app (static_site=True), and the folder is sent
        to CreateApp as root_directory."""
        patches = self._filter_patches()
        patches.update(
            self._with_existing_and_reader(
                {'name': 'app', 'env': {}, 'deploy': {'build': 'pnpm build'}}
            )
        )
        patches['framework_resolve'] = patch(
            'awscli.customizations.amplifygen3.framework.resolve_build_config',
            return_value=(
                {
                    'install': 'pnpm install --frozen-lockfile',
                    'build': 'pnpm exec adapter build',
                    'output_directory': AMPLIFY_BUILD_OUTPUT_DIRECTORY,
                },
                ('nextjs', (16,)),
            ),
        )
        args = self._make_parsed_args(filter='apps/www')
        _, mocks = self._run_with_patches(patches, parsed_args=args)
        mocks['framework_resolve'].assert_called_once_with(
            'apps/www',
            static_site=True,
            notice=False,
        )
        sent = mocks[
            'AmplifyApiClient'
        ].return_value.create_app.call_args.kwargs['build_config']
        self.assertEqual(
            sent['output_directory'], AMPLIFY_BUILD_OUTPUT_DIRECTORY
        )
        self.assertEqual(sent['build'], 'pnpm build')
        self.assertEqual(sent['root_directory'], 'apps/www')

    def test_filter_writes_config_into_app_dir(self):
        """The amplify.jsonc is created in the app subdirectory."""
        patches = self._filter_patches()
        args = self._make_parsed_args(filter='apps/www')
        _, mocks = self._run_with_patches(patches, parsed_args=args)
        mocks['AmplifyConfigWriter'].assert_called_with(
            os.path.join('apps/www', 'amplify.jsonc')
        )

    def test_filter_success_summary_reports_app_dir_config_path(self):
        """The success summary names the path the config was actually written
        to (inside the app dir), not the bare --config filename."""
        patches = self._filter_patches()
        args = self._make_parsed_args(filter='apps/www')
        writes = []
        with patch('sys.stdout') as mock_stdout:
            mock_stdout.write = writes.append
            self._run_with_patches(patches, parsed_args=args)
        self.assertIn(
            os.path.join('apps/www', 'amplify.jsonc'), ''.join(writes)
        )

    def test_filter_current_directory_stores_no_root(self):
        """--filter . is a no-op: no root_directory is stored, so the
        app is created exactly like a plain create."""
        patches = self._filter_patches()
        args = self._make_parsed_args(filter='.')
        _, mocks = self._run_with_patches(patches, parsed_args=args)
        create_app = mocks['AmplifyApiClient'].return_value.create_app
        build_config = create_app.call_args.kwargs['build_config']
        self.assertNotIn('root_directory', build_config)

    def test_filter_coexists_with_git_source(self):
        """--filter and --git are compatible: the app is created with a
        git source AND rooted at the app subdirectory."""
        patches = self._filter_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={
                'type': 'git',
                'git_url': 'https://example.com/repo.git',
            },
        )
        args = self._make_parsed_args(
            filter='apps/www', git='https://example.com/repo.git'
        )
        _, mocks = self._run_with_patches(patches, parsed_args=args)
        kwargs = mocks[
            'AmplifyApiClient'
        ].return_value.create_app.call_args.kwargs
        self.assertEqual(kwargs['git_source'], 'https://example.com/repo.git')
        self.assertEqual(kwargs['build_config']['root_directory'], 'apps/www')

    def test_resolve_filter_normalizes_path(self):
        """resolve_filter strips a trailing slash and returns None when unset;
        get_root_directory maps the current-directory no-op to None."""
        from awscli.customizations.amplifygen3.app.utils import (
            get_root_directory,
            resolve_filter,
        )

        # Unset short-circuits before any filesystem check.
        self.assertIsNone(resolve_filter(None))
        self.assertIsNone(resolve_filter(''))
        with patch(
            'awscli.customizations.amplifygen3.app.utils.os.path.isdir',
            return_value=True,
        ):
            self.assertEqual(resolve_filter('apps/www/'), 'apps/www')
            # '.' is a valid directory; the no-op mapping to None happens in
            # get_root_directory, not resolve_filter.
            self.assertEqual(resolve_filter('.'), '.')
        self.assertIsNone(get_root_directory('.'))
        self.assertIsNone(get_root_directory(None))
        self.assertEqual(get_root_directory('apps/www'), 'apps/www')

    def test_resolve_filter_rejects_missing_directory(self):
        from awscli.customizations.amplifygen3.app.utils import resolve_filter

        with patch(
            'awscli.customizations.amplifygen3.app.utils.os.path.isdir',
            return_value=False,
        ):
            with self.assertRaises(AmplifyError):
                resolve_filter('apps/missing')

    def test_resolve_filter_rejects_absolute_and_escaping_paths(self):
        from awscli.customizations.amplifygen3.app.utils import resolve_filter

        with patch(
            'awscli.customizations.amplifygen3.app.utils.os.path.isdir',
            return_value=True,
        ):
            for bad in ('/etc', '../other', '..'):
                with self.assertRaises(AmplifyError):
                    resolve_filter(bad)

    def test_resolve_filter_rejects_rooted_and_drive_paths_on_windows(self):
        # Python 3.13+ does not count '\etc' as absolute on Windows, and no
        # version counts 'D:apps'. Run with Windows path rules on any host.
        import ntpath
        import types

        from awscli.customizations.amplifygen3.app import utils

        windows_os = types.SimpleNamespace(
            sep='\\',
            path=types.SimpleNamespace(
                isdir=lambda path: True,
                normpath=ntpath.normpath,
                isabs=ntpath.isabs,
                splitdrive=ntpath.splitdrive,
            ),
        )
        # The existence check goes through the file-system layer, which
        # uses the real os module, so it is stubbed separately.
        with patch.object(utils, 'os', windows_os), patch(
            'awscli.localfs.core.LocalFS.is_dir', return_value=True
        ):
            for bad in ('/etc', '\\etc', 'C:\\other', 'D:apps', '..\\up'):
                with self.subTest(path=bad):
                    with self.assertRaises(AmplifyError):
                        utils.resolve_filter(bad)
            self.assertEqual(utils.resolve_filter('apps\\web'), 'apps/web')


class TestCreateAppNameValidation(unittest.TestCase):
    """create rejects a name every deploy would reject, before any side
    effect, and the interactive rename prompt re-asks for an invalid one."""

    # Reuse the happy-path scaffolding without re-running its tests.
    _make_parsed_args = TestCreateCommandRunMain._make_parsed_args
    _make_parsed_globals = TestCreateCommandRunMain._make_parsed_globals
    _make_session = TestCreateCommandRunMain._make_session
    _all_patches = TestCreateCommandRunMain._all_patches

    def _run(
        self, *, resolved_name, name_arg, get_app_side_effect=None, inputs=None
    ):
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        patches = self._all_patches()
        patches['resolve_app_name'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_app_name',
            return_value=resolved_name,
        )
        cmd = CreateCommand(self._make_session())
        active = {key: p.start() for key, p in patches.items()}
        api = active['AmplifyApiClient'].return_value
        if get_app_side_effect is not None:
            api.get_app.side_effect = get_app_side_effect
        else:
            api.get_app.return_value = None
        try:
            with (
                patch.dict('os.environ', {}, clear=True),
                patch('builtins.input', side_effect=inputs or []),
                patch('sys.stderr', new_callable=io.StringIO) as err,
            ):
                rc = cmd._run_main(
                    self._make_parsed_args(name=name_arg),
                    self._make_parsed_globals(),
                )
        finally:
            for p in patches.values():
                p.stop()
        return rc, err.getvalue(), active

    def test_invalid_name_fails_before_any_side_effect(self):
        rc, err, mocks = self._run(
            resolved_name='MyApp',
            name_arg='MyApp',
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('App name "MyApp" is invalid', err)
        self.assertIn('Try "myapp"', err)
        mocks['validate_aws_credentials'].assert_not_called()
        mocks['AmplifyApiClient'].return_value.get_app.assert_not_called()
        mocks['create_iam_roles'].assert_not_called()
        mocks['AmplifyApiClient'].return_value.create_app.assert_not_called()
        mocks['AmplifyConfigWriter'].return_value.write.assert_not_called()

    def test_inferred_invalid_name_is_rejected_too(self):
        # A capitalized directory name (e.g. "TestAmplifyGen3") is the common way
        # to end up here without passing --name.
        rc, err, mocks = self._run(
            resolved_name='TestAmplifyGen3', name_arg=None
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('Try "testamplifygen3"', err)
        mocks['AmplifyApiClient'].return_value.create_app.assert_not_called()

    def test_too_long_name_is_rejected(self):
        rc, err, mocks = self._run(resolved_name='x' * 41, name_arg='x' * 41)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('maximum is 40', err)
        mocks['create_iam_roles'].assert_not_called()

    def test_valid_name_creates_the_app(self):
        rc, _, mocks = self._run(
            resolved_name='other-app',
            name_arg='other-app',
        )
        self.assertEqual(rc, 0)
        create_app = mocks['AmplifyApiClient'].return_value.create_app
        self.assertEqual(create_app.call_args.args[0], 'other-app')

    def test_rename_prompt_rejects_an_invalid_name_and_asks_again(self):
        rc, err, mocks = self._run(
            resolved_name='existing-app',
            name_arg=None,
            # Initial check finds the app; then only the valid name is
            # looked up -- the invalid reply never reaches the service.
            get_app_side_effect=[{'AppName': 'existing-app'}, None],
            inputs=['Bad Name', 'good-name'],
        )
        self.assertEqual(rc, 0)
        self.assertIn('App name "Bad Name" is invalid', err)
        api = mocks['AmplifyApiClient'].return_value
        self.assertEqual(
            [c.args[0] for c in api.get_app.call_args_list],
            ['existing-app', 'good-name'],
        )
        self.assertEqual(api.create_app.call_args.args[0], 'good-name')


class TestPostCreateMessaging(unittest.TestCase):
    """Tests for the post-create summary output (Task 10)."""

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

    def test_success_output_contains_app_name(self):
        output = self._run_happy_path()
        self.assertIn('other-app', output)

    def test_success_output_contains_created_successfully(self):
        output = self._run_happy_path()
        self.assertIn('created successfully', output)

    def test_success_output_names_the_created_config_file(self):
        # A fresh directory: the file is newly written, so say "created"
        # and name the path the user can go open.
        output = self._run_happy_path(config_exists=False)
        self.assertIn('Configuration file created', output)
        self.assertIn('amplify.jsonc', output)

    def test_success_output_says_updated_when_config_already_existed(self):
        # Re-running init over an existing config updates it in place.
        # Reporting that as "created" would imply the previous contents
        # were replaced wholesale.
        with patch(
            'awscli.customizations.amplifygen3.app.create._file_bytes',
            side_effect=[b'{"name": "old"}', b'{"name": "other-app"}'],
        ):
            output = self._run_happy_path(config_exists=True)
        self.assertIn('Configuration file updated', output)
        self.assertIn('amplify.jsonc', output)
        self.assertNotIn('Configuration file created', output)

    def test_success_output_says_unchanged_when_nothing_was_written(self):
        # A re-run whose name and deploy block are already in the file
        # changes nothing, so it must not claim to have updated it.
        with patch(
            'awscli.customizations.amplifygen3.app.create._file_bytes',
            side_effect=[b'{"name": "other-app"}', b'{"name": "other-app"}'],
        ):
            output = self._run_happy_path(config_exists=True)
        self.assertIn('Configuration file unchanged', output)
        self.assertNotIn('Configuration file updated', output)

    def test_config_line_uses_the_custom_config_path(self):
        # --config points at a non-default path; the summary must name
        # that path rather than the hardcoded default.
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        session = MagicMock()
        cmd = CreateCommand(session)
        args = MagicMock()
        args.name = 'other-app'
        args.git = None
        args.git_owner = None
        args.git_branch = None
        args.config = 'config/custom.jsonc'
        args.filter = None
        args.role_permissions_mode = None
        args.yes = False
        globals_ = MagicMock()
        globals_.region = 'us-east-1'
        # A bare MagicMock would make `output` and `query` truthy Mocks
        # and select structured output.
        globals_.output = None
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
                    None,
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
                return_value=False,
            ),
        ]
        mocks = [p.start() for p in patches]
        mocks[2].return_value.get_app.return_value = None
        mocks[6].return_value.read.return_value = {}  # AmplifyConfigWriter
        stdout_capture = MagicMock()
        with patch('sys.stdout') as mock_stdout:
            mock_stdout.write = stdout_capture
            cmd._run_main(args, globals_)
        for p in patches:
            p.stop()
        output = ''.join(c.args[0] for c in stdout_capture.call_args_list)
        self.assertIn('config/custom.jsonc', output)

    def test_success_output_mentions_website_url_after_first_deploy(self):
        output = self._run_happy_path()
        self.assertIn(
            'Website URL will be created after the first deployment', output
        )

    def test_success_output_mentions_preview_as_default(self):
        output = self._run_happy_path()
        self.assertIn('preview', output)
        self.assertIn('default', output)

    def test_success_output_mentions_production(self):
        output = self._run_happy_path()
        self.assertIn('production', output)

    def test_success_output_contains_deploy_command(self):
        output = self._run_happy_path()
        self.assertIn('aws amplifygen3 deploy', output)

    def test_success_output_contains_production_deploy_flag(self):
        output = self._run_happy_path()
        self.assertIn('-e production', output)

    def test_success_output_points_to_app_edit_for_settings(self):
        output = self._run_happy_path()
        self.assertIn('Change app settings', output)
        self.assertIn('aws amplifygen3 app edit', output)

    def test_success_output_lists_next_steps_as_every_command_does(self):
        # The shared Next: format: what each step is for, the command
        # under it.
        output = self._run_happy_path()
        self.assertIn(
            'Next:\n'
            '  Deploy to preview:\n'
            '    aws amplifygen3 deploy\n'
            '  Deploy to production:\n'
            '    aws amplifygen3 deploy -e production\n'
            '  Change app settings (build commands, WAF):\n'
            '    aws amplifygen3 app edit\n',
            output,
        )
        self.assertNotIn('To deploy to', output)

    def test_structured_output_keeps_the_agent_skill_off_stdout(self):
        stdout, stderr = self._run_happy_path(output='json')
        self.assertEqual(json.loads(stdout)['AppName'], 'other-app')
        self.assertNotIn('agent-toolkit add-skill', stdout)
        self.assertTrue(
            stderr.endswith(
                '    aws agent-toolkit add-skill --skill-name aws-amplify\n'
            ),
            stderr,
        )

    def test_success_output_ends_with_the_agent_skill(self):
        output = self._run_happy_path()
        self.assertTrue(
            output.endswith(
                '\nUsing an AI coding agent? Install the Amplify Gen 3 skill '
                'so the agent knows the Gen 3 commands and config:\n'
                '    aws agent-toolkit add-skill --skill-name aws-amplify\n'
            ),
            output,
        )

    def test_no_framework_warning_printed_during_detection_not_after(self):
        """The 'no framework' warning is printed in step 6, not after app creation."""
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
        globals_.output = None
        globals_.query = None

        # Single shared timeline of events — function calls and stdout writes
        call_order = []

        def fake_create_app(*a, **kw):
            call_order.append('create_app')

        # Leave resolve_build_config unmocked so the "No supported framework"
        # warning is emitted by real production code (framework.py), not by a
        # fake -- otherwise the warning-before-create ordering would be hard-
        # coded by the test. detect_framework=None drives the no-framework
        # (fallback) branch that produces the warning.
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
                'awscli.customizations.amplifygen3.framework.detect_framework',
                return_value=None,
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
                return_value=False,
            ),
        ]

        mocks = [p.start() for p in patches]
        mocks[2].return_value.get_app.return_value = None
        mocks[6].return_value.read.return_value = {}  # AmplifyConfigWriter
        mocks[2].return_value.create_app.side_effect = fake_create_app

        with patch('sys.stdout') as mock_stdout:
            mock_stdout.write = lambda s: call_order.append(('stdout', s))
            with patch('sys.stderr') as mock_stderr:
                mock_stderr.write = lambda s: call_order.append(('stderr', s))
                mock_stderr.flush = lambda: None
                cmd._run_main(args, globals_)

        for p in patches:
            p.stop()

        # Find the warning and create_app positions in the unified timeline
        warning_pos = next(
            (
                i
                for i, entry in enumerate(call_order)
                if isinstance(entry, tuple)
                and 'No supported framework' in entry[1]
            ),
            None,
        )
        create_pos = call_order.index('create_app')

        self.assertIsNotNone(warning_pos, 'Warning should be printed')
        # The warning (emitted by real resolve_build_config) fires before the
        # app is created, not after -- this is real production ordering,
        # since resolve_build_config is not mocked here.
        self.assertLess(warning_pos, create_pos)

    def test_a_static_site_writes_no_build_and_says_deploy_prebuilt(self):
        """An index.html with no package.json: CreateApp gets no build, the file
        no deploy block, and the next steps name --prebuilt."""
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        cmd = CreateCommand(MagicMock())
        args = MagicMock()
        args.name = 'my-site'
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
        globals_.output = None
        globals_.query = None
        module = 'awscli.customizations.amplifygen3'
        with (
            tempfile.TemporaryDirectory() as site,
            patch(
                f'{module}.app.create.resolve_app_name', return_value='my-site'
            ),
            patch(f'{module}.app.create.validate_aws_credentials'),
            patch(f'{module}.app.create.AmplifyApiClient') as api_cls,
            patch(
                f'{module}.app.create.resolve_asset_source',
                return_value={'type': 'local'},
            ),
            patch(f'{module}.app.create.create_iam_roles', return_value=[]),
            patch(f'{module}.app.create.AmplifyConfigWriter') as writer_cls,
            patch(f'{module}.app.create.exists', return_value=False),
            patch('sys.stdout', new_callable=io.StringIO) as out,
            patch('sys.stderr', new_callable=io.StringIO) as err,
        ):
            open(os.path.join(site, 'index.html'), 'w').close()
            cwd = os.getcwd()
            os.chdir(site)
            try:
                api_cls.return_value.get_app.return_value = None
                writer_cls.return_value.read.return_value = {}
                cmd._run_main(args, globals_)
            finally:
                os.chdir(cwd)
        self.assertIsNone(
            api_cls.return_value.create_app.call_args.kwargs['build_config']
        )
        written = writer_cls.return_value.write.call_args.args[0]
        self.assertNotIn('deploy', written)
        self.assertIn('deploy --prebuilt public', err.getvalue())
        self.assertIn(
            'aws amplifygen3 deploy --prebuilt public\n', out.getvalue()
        )
        self.assertIn(
            'aws amplifygen3 deploy -e production --prebuilt public\n',
            out.getvalue(),
        )


def _git_failure(code):
    """The GitConnectionError api.find_git_repository raises for *code*."""
    from awscli.customizations.amplifygen3.exceptions import (
        GitConnectionError,
    )

    return GitConnectionError('raw', code=code)


class TestCreateCommandGitLabOwner(unittest.TestCase):
    """Tests for GitLab owner resolution wired into _create (Step 5a)."""

    def _make_parsed_args(self, **kwargs):
        args = MagicMock()
        args.name = kwargs.get('name', 'test-app')
        args.git = kwargs.get('git', None)
        args.git_owner = kwargs.get('git_owner', None)
        args.git_branch = kwargs.get('git_branch', None)
        args.config = kwargs.get('config', 'amplify.jsonc')
        args.filter = kwargs.get('filter', None)
        args.role_permissions_mode = kwargs.get('role_permissions_mode', None)
        # Set explicitly: left off a MagicMock, `yes` reads as a truthy
        # Mock, which would skip the adapter-install prompt and shell out
        # to the package manager instead of printing the setup steps.
        args.yes = kwargs.get('yes', False)
        return args

    def _make_parsed_globals(self, region='us-east-1'):
        g = MagicMock()
        g.region = region
        # Real parsed_globals always carry these; a bare MagicMock would
        # make `output` and `query` truthy Mocks and select structured
        # output.
        g.output = None
        g.query = None
        g.color = 'off'
        return g

    def _base_patches(self):
        return {
            'resolve_app_name': patch(
                'awscli.customizations.amplifygen3.app.create.resolve_app_name',
                return_value='test-app',
            ),
            'validate_aws_credentials': patch(
                'awscli.customizations.amplifygen3.app.create.validate_aws_credentials',
            ),
            'AmplifyApiClient': patch(
                'awscli.customizations.amplifygen3.app.create.AmplifyApiClient',
            ),
            'resolve_build_config': patch(
                'awscli.customizations.amplifygen3.app.create.resolve_build_config',
                return_value=(
                    {
                        'install': 'npm install',
                        'build': 'npm run build',
                        'output_directory': 'dist',
                    },
                    None,
                ),
            ),
            'create_iam_roles': patch(
                'awscli.customizations.amplifygen3.app.create.create_iam_roles',
                return_value=[
                    {
                        'environment_type': 'production',
                        'role_arn': 'arn:prod',
                        'role_name': 'Amplify-proj-production-role-aabb0011',
                    },
                    {
                        'environment_type': 'preview',
                        'role_arn': 'arn:preview',
                        'role_name': 'Amplify-proj-preview-role-ccdd2233',
                    },
                ],
            ),
            'AmplifyConfigWriter': patch(
                'awscli.customizations.amplifygen3.app.create.AmplifyConfigWriter',
                **{'return_value.read.return_value': {}},
            ),
            'os_path_exists': patch(
                'awscli.customizations.amplifygen3.app.create.exists',
                return_value=False,
            ),
        }

    def _run(
        self,
        patches,
        git_url,
        user_input=None,
        git_owner=None,
        gitlab_accounts=None,
        git_branch=None,
    ):
        """Run _run_main with --git set to *git_url*. Returns (rc, api_mock).

        *gitlab_accounts* stubs ``list_git_accounts``, which the real
        resolver calls to check a ``--git-owner`` value.
        """
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        session = MagicMock()
        cmd = CreateCommand(session)
        args = self._make_parsed_args(
            git=git_url,
            git_owner=git_owner,
            git_branch=git_branch,
        )
        globals_ = self._make_parsed_globals()

        active = {}
        for key, p in patches.items():
            active[key] = p.start()
        active['AmplifyApiClient'].return_value.get_app.return_value = None
        if gitlab_accounts is not None:
            active[
                'AmplifyApiClient'
            ].return_value.list_git_accounts.return_value = gitlab_accounts

        try:
            if user_input is not None:
                with patch('builtins.input', return_value=user_input):
                    rc = cmd._run_main(args, globals_)
            else:
                rc = cmd._run_main(args, globals_)
        finally:
            for p in patches.values():
                p.stop()

        return rc, active['AmplifyApiClient'].return_value

    def test_github_url_does_not_resolve_owner(self):
        """For a GitHub URL no list_git_accounts call is made."""
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={
                'type': 'git',
                'git_url': 'https://github.com/org/repo.git',
            },
        )
        patches['is_gitlab_url'] = patch(
            'awscli.customizations.amplifygen3.app.create.is_gitlab_url',
            return_value=False,
        )
        patches['resolve_gitlab_owner'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_gitlab_owner',
        )
        rc, api = self._run(patches, 'https://github.com/org/repo.git')
        self.assertEqual(rc, 0)
        patches[
            'resolve_gitlab_owner'
        ].stop()  # already stopped in _run, but harmless
        # owner should be None → not passed to create_app as Owner field
        _, kwargs = api.create_app.call_args
        self.assertIsNone(kwargs.get('owner'))

    def test_a_partial_deploy_block_of_a_git_app_is_not_judged_a_static_site(
        self,
    ):
        """An app connected to git builds from its repository, not from this
        folder. So the detection that fills in its deploy block runs with
        static_site=False, as the rest of 'amplifygen3 app create' does."""
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={
                'type': 'git',
                'git_url': 'https://github.com/org/repo.git',
            },
        )
        patches['is_gitlab_url'] = patch(
            'awscli.customizations.amplifygen3.app.create.is_gitlab_url',
            return_value=False,
        )
        patches['AmplifyConfigWriter'] = patch(
            'awscli.customizations.amplifygen3.app.create.AmplifyConfigWriter',
            **{
                'return_value.read.return_value': {
                    'name': 'app',
                    'deploy': {'build': 'npm run build'},
                }
            },
        )
        resolve = MagicMock(
            return_value=(
                {
                    'install': 'npm ci',
                    'build': 'x',
                    'output_directory': 'dist',
                },
                None,
            )
        )
        patches['framework_resolve'] = patch(
            'awscli.customizations.amplifygen3.framework.resolve_build_config',
            new=resolve,
        )
        rc, api = self._run(patches, 'https://github.com/org/repo.git')
        self.assertEqual(rc, 0)
        resolve.assert_called_once_with('.', static_site=False, notice=False)
        self.assertEqual(
            api.create_app.call_args.kwargs['build_config'][
                'output_directory'
            ],
            'dist',
        )

    def test_gitlab_personal_namespace_single_account_no_prompt(self):
        """Single connected GitLab account → auto-selected, no prompt."""
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={
                'type': 'git',
                'git_url': 'https://gitlab.com/account-one/my-repo.git',
            },
        )
        patches['resolve_gitlab_owner'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_gitlab_owner',
            return_value='account-one',
        )
        rc, api = self._run(
            patches, 'https://gitlab.com/account-one/my-repo.git'
        )
        self.assertEqual(rc, 0)
        _, kwargs = api.create_app.call_args
        self.assertEqual(kwargs.get('owner'), 'account-one')

    def test_gitlab_group_repo_owner_passed_to_create_app(self):
        """Group/subgroup GitLab URL → resolved owner forwarded to create_app."""
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={
                'type': 'git',
                'git_url': 'https://gitlab.com/my-group/my-subgroup/my-repo.git',
            },
        )
        patches['resolve_gitlab_owner'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_gitlab_owner',
            return_value='account-two',
        )
        rc, api = self._run(
            patches, 'https://gitlab.com/my-group/my-subgroup/my-repo.git'
        )
        self.assertEqual(rc, 0)
        _, kwargs = api.create_app.call_args
        self.assertEqual(kwargs.get('owner'), 'account-two')

    def test_gitlab_inaccessible_repo_keeps_the_configuration_code(self):
        """Rewording for GitLab must not downgrade the exit code.

        ``create_app`` raises ``GitConnectionError`` for both forges.
        The GitLab branch replaces the GitHub-flavoured message, and must
        do so with ``with_message`` so the class -- and therefore
        ``CONFIGURATION_ERROR_RC`` -- survives. A bare ``AmplifyError``
        here reported ``GENERAL_ERROR_RC``, so the same condition got a
        different code depending only on the forge in the URL.
        """
        from awscli.customizations.amplifygen3.api import (
            GIT_REPOSITORY_ACCESS_DENIED,
        )
        from awscli.customizations.amplifygen3.exceptions import (
            GitConnectionError,
        )

        url = 'https://gitlab.com/my-group/my-repo.git'
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        patches['resolve_gitlab_owner'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_gitlab_owner',
            return_value='my-group',
        )
        patches['AmplifyApiClient'] = patch(
            'awscli.customizations.amplifygen3.app.create.AmplifyApiClient',
            **{
                'return_value.create_app.side_effect': GitConnectionError(
                    'raw',
                    code=GIT_REPOSITORY_ACCESS_DENIED,
                ),
                'return_value.region_name': 'us-east-2',
            },
        )
        # CI, so no browser is opened from a unit test.
        patches['environ'] = patch.dict(os.environ, {'CI': 'true'})
        stderr = io.StringIO()
        with patch('sys.stderr', stderr):
            rc, api = self._run(patches, url)
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        text = stderr.getvalue()
        # The same wording as the pre-check that runs before IAM roles.
        self.assertIn(
            "GitLab account 'my-group' can't access the repository "
            "'my-group/my-repo'.",
            text,
        )
        self.assertIn(git_connect_url('gitlab', 'us-east-2'), text)

    def test_github_rejected_by_create_app_gets_the_pre_check_wording(self):
        # Reached when the pre-check could not run (e.g. a missing
        # ListGitBranches permission).
        from awscli.customizations.amplifygen3.api import (
            GIT_REPOSITORY_ACCESS_DENIED,
        )
        from awscli.customizations.amplifygen3.exceptions import (
            GitConnectionError,
        )

        url = 'https://github.com/acme/app.git'
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        patches['check_github_access'] = patch(
            'awscli.customizations.amplifygen3.app.create.check_github_access',
        )
        patches['AmplifyApiClient'] = patch(
            'awscli.customizations.amplifygen3.app.create.AmplifyApiClient',
            **{
                'return_value.create_app.side_effect': GitConnectionError(
                    'raw',
                    code=GIT_REPOSITORY_ACCESS_DENIED,
                ),
            },
        )
        patches['environ'] = patch.dict(os.environ, {'CI': 'true'})
        stderr = io.StringIO()
        with patch('sys.stderr', stderr):
            rc, _ = self._run(patches, url)
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        text = stderr.getvalue()
        self.assertIn(
            "Amplify can't access the GitHub repository 'acme/app'.", text
        )
        self.assertIn(
            "If the AWS Amplify GitHub App is installed on 'acme', give it "
            'access to this repository',
            text,
        )

    def test_gitlab_no_connected_account_uses_the_configuration_code(self):
        """GitLabConnectionError surfaces as CONFIGURATION_ERROR_RC."""
        from awscli.customizations.amplifygen3.exceptions import (
            GitLabConnectionError,
        )

        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={
                'type': 'git',
                'git_url': 'https://gitlab.com/g/r.git',
            },
        )
        patches['resolve_gitlab_owner'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_gitlab_owner',
            side_effect=GitLabConnectionError('No GitLab account connected.'),
        )
        rc, api = self._run(patches, 'https://gitlab.com/g/r.git')
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        api.create_app.assert_not_called()

    def test_non_git_source_skips_gitlab_resolution(self):
        """Local (no --git) asset source skips owner resolution entirely."""
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'local'},
        )
        patches['resolve_gitlab_owner'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_gitlab_owner',
        )
        rc, api = self._run(patches, None)
        self.assertEqual(rc, 0)
        patches['resolve_gitlab_owner'].stop()
        _, kwargs = api.create_app.call_args
        self.assertIsNone(kwargs.get('owner'))


class TestCreateCommandGitOwnerFlag(unittest.TestCase):
    """--git-owner: skip the GitLab account picker (Step 5a).

    The flag exists so `amplifygen3 create --git <url>` can run with CI=true and
    several connected GitLab accounts, where the interactive picker is
    unavailable and the CI fallback is a hard error.
    """

    # Reuse the fixtures from the owner-resolution suite; the flag is a
    # variation on the same Step 5a path, not a separate mechanism.
    _make_parsed_args = TestCreateCommandGitLabOwner._make_parsed_args
    _make_parsed_globals = TestCreateCommandGitLabOwner._make_parsed_globals
    _base_patches = TestCreateCommandGitLabOwner._base_patches
    _run = TestCreateCommandGitLabOwner._run

    def test_flag_declared_in_arg_table(self):
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        names = [a['name'] for a in CreateCommand.ARG_TABLE]
        self.assertIn('git-owner', names)
        entry = next(
            a for a in CreateCommand.ARG_TABLE if a['name'] == 'git-owner'
        )
        # Must take a value and be optional -- a store_true or a required
        # flag would both change the meaning of every existing invocation.
        self.assertNotIn('action', entry)
        self.assertIsNone(entry['default'])
        self.assertFalse(entry['required'])

    def test_owner_forwarded_to_resolve_gitlab_owner(self):
        """The flag reaches the resolver as the `owner` keyword."""
        url = 'https://gitlab.com/my-group/my-subgroup/repo.git'
        captured = {}

        def fake_resolver(api, git_url, ci_mode=False, owner=None):
            captured['git_url'] = git_url
            captured['ci_mode'] = ci_mode
            captured['owner'] = owner
            return 'account-two'

        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        patches['resolve_gitlab_owner'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_gitlab_owner',
            side_effect=fake_resolver,
        )
        rc, api = self._run(patches, url, git_owner='account-two')
        self.assertEqual(rc, 0)
        self.assertEqual(captured['owner'], 'account-two')
        self.assertEqual(captured['git_url'], url)

    def test_owner_reaches_create_app(self):
        """End to end: --git-owner lands in the CreateApp Owner field."""
        url = 'https://gitlab.com/my-group/my-subgroup/repo.git'
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        # Deliberately NOT patching resolve_gitlab_owner: the real helper
        # must honour the flag. It checks the flag against the connected
        # accounts, and never shows the menu.
        patches['menu'] = patch(
            'awscli.customizations.amplifygen3.git._arrow_key_menu',
            side_effect=AssertionError(
                'must not prompt when --git-owner is set'
            ),
        )
        rc, api = self._run(
            patches,
            url,
            git_owner='account-two',
            gitlab_accounts=[
                {'Username': 'account-one'},
                {'Username': 'account-two'},
            ],
        )
        self.assertEqual(rc, 0)
        _, kwargs = api.create_app.call_args
        self.assertEqual(kwargs.get('owner'), 'account-two')
        api.list_git_accounts.assert_called_once_with(provider='gitlab')

    def test_unconnected_owner_fails_before_iam_roles_created(self):
        """An owner that is not connected stops the command early.

        Before the check, CreateApp rejected it only after both IAM roles
        were created and then rolled back.
        """
        url = 'https://gitlab.com/my-group/repo.git'
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        # CI so no browser is attempted from a unit test.
        patches['environ'] = patch.dict(os.environ, {'CI': 'true'})
        roles_mock = MagicMock(return_value=[])
        patches['create_iam_roles'] = patch(
            'awscli.customizations.amplifygen3.app.create.create_iam_roles',
            new=roles_mock,
        )
        stderr = io.StringIO()
        with patch('sys.stderr', stderr):
            rc, api = self._run(
                patches,
                url,
                git_owner='not-connected',
                gitlab_accounts=[{'Username': 'account-one'}],
            )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        roles_mock.assert_not_called()
        api.create_app.assert_not_called()
        self.assertIn(
            "GitLab account 'not-connected' is not connected to Amplify.",
            stderr.getvalue(),
        )

    def test_owner_without_repository_access_says_to_pass_the_new_account(
        self,
    ):
        url = 'https://gitlab.com/my-group/repo.git'
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        patches['environ'] = patch.dict(os.environ, {'CI': 'true'})
        roles_mock = MagicMock(return_value=[])
        patches['create_iam_roles'] = patch(
            'awscli.customizations.amplifygen3.app.create.create_iam_roles',
            new=roles_mock,
        )
        api = MagicMock()
        api.get_app.return_value = None
        api.list_git_accounts.return_value = [{'Username': 'account-two'}]
        api.can_access_git_repository.return_value = False
        patches['AmplifyApiClient'] = patch(
            'awscli.customizations.amplifygen3.app.create.AmplifyApiClient',
            return_value=api,
        )
        stderr = io.StringIO()
        with patch('sys.stderr', stderr):
            rc, _ = self._run(patches, url, git_owner='account-two')
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        roles_mock.assert_not_called()
        self.assertIn(
            'Set --git-owner to the account you connected.', stderr.getvalue()
        )

    def test_owner_whitespace_stripped_end_to_end(self):
        url = 'https://gitlab.com/my-group/repo.git'
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        rc, api = self._run(
            patches,
            url,
            git_owner='  account-two ',
            gitlab_accounts=[{'Username': 'account-two'}],
        )
        self.assertEqual(rc, 0)
        _, kwargs = api.create_app.call_args
        self.assertEqual(kwargs.get('owner'), 'account-two')

    def test_no_prompt_in_ci_with_multiple_accounts(self):
        """The motivating case: CI=true, several accounts, no prompt, rc 0."""
        url = 'https://gitlab.com/my-group/repo.git'
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        patches['environ'] = patch.dict(os.environ, {'CI': 'true'})
        # Any attempt to open the picker is a failure, not a fallback.
        patches['menu'] = patch(
            'awscli.customizations.amplifygen3.git._arrow_key_menu',
            side_effect=AssertionError(
                'must not prompt when --git-owner is set'
            ),
        )
        rc, api = self._run(
            patches,
            url,
            git_owner='account-two',
            gitlab_accounts=[
                {'Username': 'account-one'},
                {'Username': 'account-two'},
            ],
        )
        self.assertEqual(rc, 0)
        _, kwargs = api.create_app.call_args
        self.assertEqual(kwargs.get('owner'), 'account-two')

    def test_empty_owner_rejected(self):
        url = 'https://gitlab.com/my-group/repo.git'
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        rc, api = self._run(patches, url, git_owner='   ')
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)

    def test_empty_owner_rejected_before_iam_roles_created(self):
        """Validation runs before side effects, so nothing needs rollback."""
        url = 'https://gitlab.com/my-group/repo.git'
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        roles_mock = MagicMock(return_value=[])
        patches['create_iam_roles'] = patch(
            'awscli.customizations.amplifygen3.app.create.create_iam_roles',
            new=roles_mock,
        )
        rc, api = self._run(patches, url, git_owner='')
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        roles_mock.assert_not_called()
        api.create_app.assert_not_called()

    def test_owner_without_git_source_rejected(self):
        """--git-owner alone has no effect, so it is an error, not a no-op."""
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'local'},
        )
        rc, api = self._run(patches, None, git_owner='account-two')
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        api.create_app.assert_not_called()

    def test_owner_with_github_url_warns_and_succeeds(self):
        """Inert for GitHub: warn on stderr but do not fail the command."""
        url = 'https://github.com/org/repo.git'
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        stderr = io.StringIO()
        with patch('sys.stderr', stderr):
            rc, api = self._run(patches, url, git_owner='account-two')
        self.assertEqual(rc, 0)
        self.assertIn('--git-owner', stderr.getvalue())
        self.assertIn('GitLab', stderr.getvalue())
        # No Owner is sent for GitHub even though the flag was supplied.
        _, kwargs = api.create_app.call_args
        self.assertIsNone(kwargs.get('owner'))

    def test_github_without_access_fails_before_iam_roles_created(self):
        """GitHub is checked up front, like GitLab.

        Before the check, CreateApp rejected an unreachable GitHub
        repository only after both IAM roles were created and then
        rolled back.
        """
        url = 'https://github.com/acme/app.git'
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        roles_mock = MagicMock(return_value=[])
        patches['create_iam_roles'] = patch(
            'awscli.customizations.amplifygen3.app.create.create_iam_roles',
            new=roles_mock,
        )
        from awscli.customizations.amplifygen3.api import (
            GIT_ACCOUNT_NOT_CONNECTED,
        )

        api = MagicMock()
        api.get_app.return_value = None
        api.find_git_repository.side_effect = _git_failure(
            GIT_ACCOUNT_NOT_CONNECTED,
        )
        patches['AmplifyApiClient'] = patch(
            'awscli.customizations.amplifygen3.app.create.AmplifyApiClient',
            return_value=api,
        )
        # Interactive run: the console's GitHub page is opened. Stubbed so
        # the test never launches a real browser.
        browser_mock = MagicMock(return_value=True)
        patches['browser'] = patch(
            'awscli.customizations.amplifygen3.git._open_in_browser',
            new=browser_mock,
        )
        stderr = io.StringIO()
        with patch('sys.stderr', stderr):
            rc, _ = self._run(patches, url)
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        roles_mock.assert_not_called()
        api.create_app.assert_not_called()
        api.find_git_repository.assert_called_once_with(
            'github',
            'acme',
            'acme/app',
        )
        self.assertIn(
            "GitHub account 'acme' is not connected to Amplify.",
            stderr.getvalue(),
        )
        self.assertIn('Use the page that just opened', stderr.getvalue())
        browser_mock.assert_called_once()
        self.assertIn('provider=github', browser_mock.call_args[0][0])

    def test_github_repository_left_out_of_the_installation_is_rejected(self):
        """Matches the console, which only offers covered repositories.

        CreateApp alone accepts a public repository the installation
        leaves out (it only checks read access), and its pushes never
        deploy.
        """
        from awscli.customizations.amplifygen3.api import (
            GIT_REPOSITORY_ACCESS_DENIED,
        )

        url = 'https://github.com/example-org/test.git'
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        roles_mock = MagicMock(return_value=[])
        patches['create_iam_roles'] = patch(
            'awscli.customizations.amplifygen3.app.create.create_iam_roles',
            new=roles_mock,
        )
        api = MagicMock()
        api.get_app.return_value = None
        api.find_git_repository.side_effect = _git_failure(
            GIT_REPOSITORY_ACCESS_DENIED,
        )
        patches['AmplifyApiClient'] = patch(
            'awscli.customizations.amplifygen3.app.create.AmplifyApiClient',
            return_value=api,
        )
        patches['environ'] = patch.dict(os.environ, {'CI': 'true'})
        stderr = io.StringIO()
        with patch('sys.stderr', stderr):
            rc, _ = self._run(patches, url)
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        roles_mock.assert_not_called()
        api.create_app.assert_not_called()
        self.assertIn(
            "Amplify can't access the GitHub repository "
            "'example-org/test'.",
            stderr.getvalue(),
        )
        self.assertIn(
            "If the AWS Amplify GitHub App is installed on 'example-org', "
            'give it access to this repository',
            stderr.getvalue(),
        )

    def test_github_with_access_creates_the_app(self):
        url = 'https://github.com/acme/app.git'
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        patches['AmplifyApiClient'] = patch(
            'awscli.customizations.amplifygen3.app.create.AmplifyApiClient',
            **{
                'return_value.get_app.return_value': None,
                'return_value.find_git_repository.return_value': {
                    'RepositoryPath': 'acme/app',
                    'DefaultBranch': 'main',
                },
            },
        )
        rc, api = self._run(patches, url)
        self.assertEqual(rc, 0)
        api.find_git_repository.assert_called_once_with(
            'github',
            'acme',
            'acme/app',
        )
        api.can_access_git_repository.assert_not_called()
        api.create_app.assert_called_once()

    def test_gitlab_access_is_checked_with_the_resolved_owner(self):
        # CreateApp checks access with the token stored for Owner and the
        # full namespace path, so the pre-check uses the same values.
        url = 'https://gitlab.com/my-group/my-subgroup/repo.git'
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        patches['resolve_gitlab_owner'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_gitlab_owner',
            return_value='account-one',
        )
        rc, api = self._run(patches, url)
        self.assertEqual(rc, 0)
        api.can_access_git_repository.assert_called_once_with(
            'gitlab',
            'account-one',
            'repo',
            'my-group/my-subgroup/repo',
        )
        api.create_app.assert_called_once()

    def test_gitlab_without_access_fails_before_iam_roles_created(self):
        """A connected account that can't reach the repository stops early.

        Before the check, CreateApp rejected it only after both IAM roles
        were created and then rolled back.
        """
        url = 'https://gitlab.com/my-group/repo.git'
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        patches['resolve_gitlab_owner'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_gitlab_owner',
            return_value='account-one',
        )
        roles_mock = MagicMock(return_value=[])
        patches['create_iam_roles'] = patch(
            'awscli.customizations.amplifygen3.app.create.create_iam_roles',
            new=roles_mock,
        )
        api = MagicMock()
        api.get_app.return_value = None
        api.can_access_git_repository.return_value = False
        patches['AmplifyApiClient'] = patch(
            'awscli.customizations.amplifygen3.app.create.AmplifyApiClient',
            return_value=api,
        )
        # CI so no browser is attempted from a unit test.
        patches['environ'] = patch.dict(os.environ, {'CI': 'true'})
        stderr = io.StringIO()
        with patch('sys.stderr', stderr):
            rc, _ = self._run(patches, url)
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        roles_mock.assert_not_called()
        api.create_app.assert_not_called()
        self.assertIn(
            "GitLab account 'account-one' can't access the repository "
            "'my-group/repo'.",
            stderr.getvalue(),
        )

    def test_gitlab_url_does_not_run_the_github_check(self):
        url = 'https://gitlab.com/account-one/repo.git'
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        patches['resolve_gitlab_owner'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_gitlab_owner',
            return_value='account-one',
        )
        github_check = MagicMock()
        patches['check_github_access'] = patch(
            'awscli.customizations.amplifygen3.app.create.check_github_access',
            new=github_check,
        )
        rc, _ = self._run(patches, url)
        self.assertEqual(rc, 0)
        github_check.assert_not_called()

    def test_github_url_does_not_run_the_gitlab_check(self):
        url = 'https://github.com/acme/app.git'
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        gitlab_check = MagicMock()
        patches['check_gitlab_access'] = patch(
            'awscli.customizations.amplifygen3.app.create.check_gitlab_access',
            new=gitlab_check,
        )
        rc, _ = self._run(patches, url)
        self.assertEqual(rc, 0)
        gitlab_check.assert_not_called()

    def test_omitting_the_flag_keeps_interactive_resolution(self):
        """Absent flag must not change existing behaviour."""
        url = 'https://gitlab.com/account-one/repo.git'
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        patches['resolve_gitlab_owner'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_gitlab_owner',
            return_value='account-one',
        )
        rc, api = self._run(patches, url)
        self.assertEqual(rc, 0)
        _, kwargs = api.create_app.call_args
        self.assertEqual(kwargs.get('owner'), 'account-one')


class TestCreateCommandGitBranchFlag(unittest.TestCase):
    """--git-branch sets the app's production branch on create."""

    _make_parsed_args = TestCreateCommandGitLabOwner._make_parsed_args
    _make_parsed_globals = TestCreateCommandGitLabOwner._make_parsed_globals
    _base_patches = TestCreateCommandGitLabOwner._base_patches
    _run = TestCreateCommandGitLabOwner._run

    _URL = 'https://github.com/acme/app.git'

    def _git_patches(self, url=_URL):
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'git', 'git_url': url},
        )
        return patches

    def test_flag_declared_in_arg_table(self):
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        entry = next(
            a for a in CreateCommand.ARG_TABLE if a['name'] == 'git-branch'
        )
        self.assertNotIn('action', entry)
        self.assertIsNone(entry['default'])
        self.assertFalse(entry['required'])
        self.assertIn(
            "Defaults to the repository's default branch, or main if it "
            "can't be read.",
            entry['help_text'],
        )

    def test_branch_reaches_create_app(self):
        rc, api = self._run(
            self._git_patches(), self._URL, git_branch='develop'
        )
        self.assertEqual(rc, 0)
        _, kwargs = api.create_app.call_args
        self.assertEqual(kwargs['production_branch'], 'develop')
        self.assertEqual(kwargs['git_source'], self._URL)

    def test_branch_whitespace_is_stripped(self):
        rc, api = self._run(
            self._git_patches(),
            self._URL,
            git_branch='  develop ',
        )
        self.assertEqual(rc, 0)
        _, kwargs = api.create_app.call_args
        self.assertEqual(kwargs['production_branch'], 'develop')

    def _run_with_output(self, patches, url, **kwargs):
        """_run, also returning what the command wrote to stdout."""
        stdout = io.StringIO()
        with patch('sys.stdout', stdout):
            rc, api = self._run(patches, url, **kwargs)
        return rc, api, stdout.getvalue()

    def _github_patches(self, entry):
        """Git patches whose ListRepositories lookup answers *entry*."""
        patches = self._git_patches()
        patches['AmplifyApiClient'] = patch(
            'awscli.customizations.amplifygen3.app.create.AmplifyApiClient',
            **{
                'return_value.get_app.return_value': None,
                'return_value.find_git_repository.return_value': entry,
            },
        )
        return patches

    def test_omitting_the_flag_uses_the_github_default_branch(self):
        rc, api, stdout = self._run_with_output(
            self._github_patches(
                {'RepositoryPath': 'acme/app', 'DefaultBranch': 'develop'},
            ),
            self._URL,
        )
        self.assertEqual(rc, 0)
        _, kwargs = api.create_app.call_args
        self.assertEqual(kwargs['production_branch'], 'develop')
        # The installation check's entry carries the default branch, so
        # there is no second lookup.
        api.find_git_repository.assert_called_once_with(
            'github',
            'acme',
            'acme/app',
        )
        self.assertIn(
            "Git repository:\n    https://github.com/acme/app.git\n"
            "    Production branch: develop (the repository's default "
            "branch)\n",
            stdout,
        )

    def test_omitting_the_flag_uses_the_gitlab_default_branch(self):
        url = 'https://gitlab.com/my-group/sub/repo.git'
        patches = self._git_patches(url)
        patches['resolve_gitlab_owner'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_gitlab_owner',
            return_value='account-one',
        )
        patches['AmplifyApiClient'] = patch(
            'awscli.customizations.amplifygen3.app.create.AmplifyApiClient',
            **{
                'return_value.get_app.return_value': None,
                'return_value.can_access_git_repository.return_value': True,
                'return_value.find_git_repository.return_value': {
                    'RepositoryPath': 'my-group/sub/repo',
                    'DefaultBranch': 'master',
                },
            },
        )
        rc, api = self._run(patches, url)
        self.assertEqual(rc, 0)
        # GitLab lists the projects the connected account can reach.
        api.find_git_repository.assert_called_once_with(
            'gitlab',
            'account-one',
            'my-group/sub/repo',
        )
        _, kwargs = api.create_app.call_args
        self.assertEqual(kwargs['production_branch'], 'master')
        self.assertEqual(kwargs['owner'], 'account-one')

    def test_unreadable_default_branch_falls_back_to_main(self):
        # None: the installation check couldn't run, so no branch is known.
        rc, api, stdout = self._run_with_output(
            self._github_patches(None),
            self._URL,
        )
        self.assertEqual(rc, 0)
        _, kwargs = api.create_app.call_args
        self.assertEqual(kwargs['production_branch'], 'main')
        self.assertIn(
            "    Production branch: main (the repository's default branch "
            "couldn't be read; change it with 'aws amplifygen3 app edit "
            "--git-branch')\n",
            stdout,
        )

    def test_gitlab_lookup_failure_falls_back_to_main(self):
        from awscli.customizations.amplifygen3.exceptions import (
            AmplifyServiceError,
        )

        url = 'https://gitlab.com/my-group/repo.git'
        patches = self._git_patches(url)
        patches['resolve_gitlab_owner'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_gitlab_owner',
            return_value='account-one',
        )
        patches['AmplifyApiClient'] = patch(
            'awscli.customizations.amplifygen3.app.create.AmplifyApiClient',
            **{
                'return_value.get_app.return_value': None,
                'return_value.can_access_git_repository.return_value': True,
                'return_value.find_git_repository.side_effect': (
                    AmplifyServiceError('throttled')
                ),
            },
        )
        rc, api = self._run(patches, url)
        self.assertEqual(rc, 0)
        _, kwargs = api.create_app.call_args
        self.assertEqual(kwargs['production_branch'], 'main')

    def test_explicit_branch_skips_the_default_branch_lookup(self):
        url = 'https://gitlab.com/my-group/repo.git'
        patches = self._git_patches(url)
        patches['resolve_gitlab_owner'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_gitlab_owner',
            return_value='account-one',
        )
        rc, api, stdout = self._run_with_output(
            patches,
            url,
            git_branch='release',
        )
        self.assertEqual(rc, 0)
        api.find_git_repository.assert_not_called()
        self.assertIn('    Production branch: release\n', stdout)

    def test_default_branch_is_read_before_iam_roles_are_created(self):
        order = []
        patches = self._github_patches(
            {'RepositoryPath': 'acme/app', 'DefaultBranch': 'develop'},
        )
        patches['create_iam_roles'] = patch(
            'awscli.customizations.amplifygen3.app.create.create_iam_roles',
            side_effect=lambda *a, **kw: order.append('roles') or [],
        )
        patches['default_production_branch'] = patch(
            'awscli.customizations.amplifygen3.app.create.'
            'default_production_branch',
            side_effect=lambda *a, **kw: (
                order.append('branch')
                or (
                    'develop',
                    True,
                )
            ),
        )
        rc, _ = self._run(patches, self._URL)
        self.assertEqual(rc, 0)
        self.assertEqual(order, ['branch', 'roles'])

    def _assert_rejected_before_iam_roles(self, patches, url, **kwargs):
        """Run with create_iam_roles mocked; return (api, stderr) after
        asserting the run stopped with a validation error and created
        no roles and no app."""
        roles_mock = MagicMock(return_value=[])
        patches['create_iam_roles'] = patch(
            'awscli.customizations.amplifygen3.app.create.create_iam_roles',
            new=roles_mock,
        )
        stderr = io.StringIO()
        with patch('sys.stderr', stderr):
            rc, api = self._run(patches, url, **kwargs)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        roles_mock.assert_not_called()
        api.create_app.assert_not_called()
        return api, stderr.getvalue()

    def test_branch_production_would_reject_fails_before_iam_roles(self):
        # CreateApp doesn't check the characters, so the branch would be
        # stored as a production pattern UpdateEnvironment refuses.
        for branch in ('release/*', '!main', 'feat+x', 'a b'):
            with self.subTest(branch=branch):
                api, stderr = self._assert_rejected_before_iam_roles(
                    self._github_patches(
                        {
                            'RepositoryPath': 'acme/app',
                            'DefaultBranch': 'main',
                        },
                    ),
                    self._URL,
                    git_branch=branch,
                )
                self.assertIn(
                    f"The production environment can't track the branch "
                    f"'{branch}'.",
                    stderr,
                )
                self.assertIn(
                    'Pass --git-branch with a different branch.', stderr
                )
                # Rejected before the repository lookup, as in app edit.
                api.find_git_repository.assert_not_called()

    def test_default_branch_production_would_reject_fails_before_iam_roles(
        self,
    ):
        _, stderr = self._assert_rejected_before_iam_roles(
            self._github_patches(
                {'RepositoryPath': 'acme/app', 'DefaultBranch': 'feat+x'},
            ),
            self._URL,
        )
        self.assertIn(
            "The production environment can't track the branch 'feat+x' "
            "(the repository's default branch).",
            stderr,
        )
        self.assertIn('Pass --git-branch with a different branch.', stderr)

    def test_ordinary_branch_names_are_accepted(self):
        for branch in ('main', 'release/1.2', 'feature_x-y.z'):
            with self.subTest(branch=branch):
                rc, api = self._run(
                    self._git_patches(),
                    self._URL,
                    git_branch=branch,
                )
                self.assertEqual(rc, 0)
                self.assertEqual(
                    api.create_app.call_args.kwargs['production_branch'],
                    branch,
                )

    def test_local_source_prints_no_git_summary(self):
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'local'},
        )
        rc, api, stdout = self._run_with_output(patches, None)
        self.assertEqual(rc, 0)
        api.find_git_repository.assert_not_called()
        self.assertIsNone(api.create_app.call_args.kwargs['production_branch'])
        self.assertNotIn('Git repository:', stdout)

    def test_branch_reaches_create_app_for_gitlab(self):
        url = 'https://gitlab.com/my-group/repo.git'
        patches = self._git_patches(url)
        patches['resolve_gitlab_owner'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_gitlab_owner',
            return_value='account-one',
        )
        rc, api = self._run(patches, url, git_branch='release')
        self.assertEqual(rc, 0)
        _, kwargs = api.create_app.call_args
        self.assertEqual(kwargs['production_branch'], 'release')
        self.assertEqual(kwargs['owner'], 'account-one')

    def test_empty_branch_rejected_before_iam_roles_created(self):
        for value in ('', '   '):
            with self.subTest(value=value):
                patches = self._git_patches()
                roles_mock = MagicMock(return_value=[])
                patches['create_iam_roles'] = patch(
                    'awscli.customizations.amplifygen3.app.create.create_iam_roles',
                    new=roles_mock,
                )
                stderr = io.StringIO()
                with patch('sys.stderr', stderr):
                    rc, api = self._run(patches, self._URL, git_branch=value)
                self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
                self.assertIn(
                    '--git-branch must be a non-empty branch name.',
                    stderr.getvalue(),
                )
                roles_mock.assert_not_called()
                api.create_app.assert_not_called()

    def test_branch_without_git_source_rejected(self):
        """--git-branch alone has no effect, so it is an error, not a no-op."""
        patches = self._base_patches()
        patches['resolve_asset_source'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_asset_source',
            return_value={'type': 'local'},
        )
        roles_mock = MagicMock(return_value=[])
        patches['create_iam_roles'] = patch(
            'awscli.customizations.amplifygen3.app.create.create_iam_roles',
            new=roles_mock,
        )
        stderr = io.StringIO()
        with patch('sys.stderr', stderr):
            rc, api = self._run(patches, None, git_branch='develop')
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            '--git-branch requires a git asset source', stderr.getvalue()
        )
        roles_mock.assert_not_called()
        api.create_app.assert_not_called()

    def test_create_succeeds_without_git_branch_attribute(self):
        """Callers that build parsed_args without the attribute still work."""
        patches = self._git_patches()
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        args = self._make_parsed_args(git=self._URL)
        del args.git_branch
        active = {key: p.start() for key, p in patches.items()}
        active['AmplifyApiClient'].return_value.get_app.return_value = None
        try:
            rc = CreateCommand(MagicMock())._run_main(
                args,
                self._make_parsed_globals(),
            )
        finally:
            for p in patches.values():
                p.stop()
        self.assertEqual(rc, 0)
        _, kwargs = active[
            'AmplifyApiClient'
        ].return_value.create_app.call_args
        # No default branch can be read from the bare mock, so main.
        self.assertEqual(kwargs['production_branch'], 'main')

    def test_github_page_url_is_sent_in_the_form_create_app_accepts(self):
        # CreateApp rejects .../tree/main as "not a supported format".
        patches = self._base_patches()
        patches['AmplifyApiClient'] = patch(
            'awscli.customizations.amplifygen3.app.create.AmplifyApiClient',
            **{
                'return_value.get_app.return_value': None,
                'return_value.find_git_repository.return_value': {
                    'RepositoryPath': 'acme/app',
                    'DefaultBranch': 'main',
                },
            },
        )
        rc, api = self._run(patches, 'https://github.com/acme/app/tree/main')
        self.assertEqual(rc, 0)
        _, kwargs = api.create_app.call_args
        self.assertEqual(kwargs['git_source'], 'https://github.com/acme/app')
        api.find_git_repository.assert_called_once_with(
            'github',
            'acme',
            'acme/app',
        )

    def test_gitlab_page_url_is_sent_in_the_form_create_app_accepts(self):
        # CreateApp would read .../-/tree/main as owner grp/sub/app/-/tree
        # and repository main.
        patches = self._base_patches()
        patches['resolve_gitlab_owner'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_gitlab_owner',
            return_value='grp',
        )
        patches['AmplifyApiClient'] = patch(
            'awscli.customizations.amplifygen3.app.create.AmplifyApiClient',
            **{
                'return_value.get_app.return_value': None,
                'return_value.can_access_git_repository.return_value': True,
                'return_value.find_git_repository.return_value': {
                    'RepositoryPath': 'grp/sub/app',
                    'DefaultBranch': 'main',
                },
            },
        )
        rc, api = self._run(
            patches,
            'https://gitlab.com/grp/sub/app/-/tree/main',
        )
        self.assertEqual(rc, 0)
        _, kwargs = api.create_app.call_args
        self.assertEqual(
            kwargs['git_source'], 'https://gitlab.com/grp/sub/app'
        )
        api.can_access_git_repository.assert_called_once_with(
            'gitlab',
            'grp',
            'app',
            'grp/sub/app',
        )

    def test_gitlab_url_without_a_repository_rejected_before_prompting(self):
        patches = self._base_patches()
        owner_mock = MagicMock(return_value='grp')
        patches['resolve_gitlab_owner'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_gitlab_owner',
            new=owner_mock,
        )
        roles_mock = MagicMock(return_value=[])
        patches['create_iam_roles'] = patch(
            'awscli.customizations.amplifygen3.app.create.create_iam_roles',
            new=roles_mock,
        )
        stderr = io.StringIO()
        with patch('sys.stderr', stderr):
            rc, api = self._run(patches, 'https://gitlab.com/grp')
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            'Pass --git https://gitlab.com/<namespace>/<repo>.',
            stderr.getvalue(),
        )
        owner_mock.assert_not_called()
        roles_mock.assert_not_called()
        api.create_app.assert_not_called()

    def test_github_url_without_a_repository_rejected_before_roles(self):
        patches = self._base_patches()
        roles_mock = MagicMock(return_value=[])
        patches['create_iam_roles'] = patch(
            'awscli.customizations.amplifygen3.app.create.create_iam_roles',
            new=roles_mock,
        )
        stderr = io.StringIO()
        with patch('sys.stderr', stderr):
            rc, api = self._run(patches, 'https://github.com/acme')
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            'Pass --git https://github.com/<owner>/<repo>.',
            stderr.getvalue(),
        )
        roles_mock.assert_not_called()
        api.create_app.assert_not_called()


class TestCreateGitignoresBuildOutput(unittest.TestCase):
    """create adds .amplify/ to the .gitignore next to amplify.jsonc when the
    deploy block it writes builds there. Runs in a temporary
    directory with the real config writer, so the files are real."""

    NEXTJS_BUILD = {
        'install': 'npm ci',
        'build': 'npx @aws-amplifygen3/adapter-nextjs',
        'output_directory': '.amplify',
    }
    ADDED = 'Added /.amplify/ to '

    def setUp(self):
        self._dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._dir)
        orig = os.getcwd()
        os.chdir(self._dir)
        self.addCleanup(os.chdir, orig)

    def _run(self, build_config=None, config='amplify.jsonc', filter_arg=None):
        """Run create; return (rc, stdout, stderr)."""
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        build_config = build_config or self.NEXTJS_BUILD
        args = MagicMock()
        args.name = 'my-app'
        args.git = None
        args.git_owner = None
        args.git_branch = None
        args.config = config
        args.filter = filter_arg
        args.role_permissions_mode = None
        parsed_globals = MagicMock()
        parsed_globals.region = 'us-east-1'
        parsed_globals.output = None
        parsed_globals.query = None
        parsed_globals.color = 'off'
        module = 'awscli.customizations.amplifygen3.app.create'
        patches = [
            patch(f'{module}.resolve_app_name', return_value='my-app'),
            patch(f'{module}.validate_aws_credentials'),
            patch(f'{module}.AmplifyApiClient'),
            patch(
                f'{module}.resolve_asset_source',
                return_value={'type': 'local'},
            ),
            patch(
                f'{module}.resolve_build_config',
                return_value=(dict(build_config), None),
            ),
            patch(f'{module}.create_iam_roles', return_value=[]),
        ]
        mocks = [p.start() for p in patches]
        mocks[2].return_value.get_app.return_value = None
        try:
            with (
                patch('sys.stdout', new_callable=io.StringIO) as out,
                patch('sys.stderr', new_callable=io.StringIO) as err,
            ):
                rc = CreateCommand(MagicMock())._run_main(args, parsed_globals)
        finally:
            for p in patches:
                p.stop()
        return rc, out.getvalue(), err.getvalue()

    def _read(self, path):
        with open(path, 'rb') as f:
            return f.read()

    def test_adds_the_folder_to_an_existing_gitignore(self):
        with open('.gitignore', 'wb') as f:
            f.write(b'/node_modules\n/.next/\n')
        rc, out, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._read('.gitignore'), b'/node_modules\n/.next/\n/.amplify/\n'
        )
        self.assertIn('Added /.amplify/ to .gitignore (build output).', out)

    def test_creates_the_gitignore_when_there_is_none(self):
        rc, out, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual(self._read('.gitignore'), b'/.amplify/\n')
        self.assertIn(self.ADDED, out)

    def test_a_folder_already_ignored_is_left_alone_and_not_reported(self):
        with open('.gitignore', 'wb') as f:
            f.write(b'.amplify\n')
        rc, out, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual(self._read('.gitignore'), b'.amplify\n')
        self.assertNotIn(self.ADDED, out)

    def test_another_output_directory_adds_nothing(self):
        rc, out, _ = self._run(
            build_config={
                'install': 'npm ci',
                'build': 'npm run build',
                'output_directory': 'dist',
            }
        )
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists('.gitignore'))
        self.assertNotIn(self.ADDED, out)

    def test_an_existing_config_is_updated_and_the_folder_ignored(self):
        with open('amplify.jsonc', 'w') as f:
            f.write('{"name": "old-name"}')
        rc, out, _ = self._run()
        self.assertEqual(rc, 0)
        with open('amplify.jsonc') as f:
            self.assertEqual(
                json.load(f)['deploy']['output_directory'], '.amplify'
            )
        self.assertEqual(self._read('.gitignore'), b'/.amplify/\n')

    def test_a_deploy_block_naming_no_folder_is_ignored_where_it_builds(self):
        """When the deploy block sets no output folder, the app builds into
        the detected one, so that folder goes into .gitignore too."""
        with open('amplify.jsonc', 'w') as f:
            f.write('{"name": "my-app", "deploy": {"build": "npm run build"}}')
        with patch(
            'awscli.customizations.amplifygen3.framework.detect_framework',
            return_value=('nextjs', (16,)),
        ):
            rc, out, _ = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual(self._read('.gitignore'), b'/.amplify/\n')
        self.assertIn(self.ADDED, out)

    def test_a_config_in_another_folder_gets_the_gitignore_beside_it(self):
        os.makedirs('web')
        rc, out, _ = self._run(config=os.path.join('web', 'amplify.jsonc'))
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._read(os.path.join('web', '.gitignore')), b'/.amplify/\n'
        )
        self.assertFalse(os.path.exists('.gitignore'))
        self.assertIn(
            f"Added /.amplify/ to {os.path.join('web', '.gitignore')}", out
        )

    def test_filter_puts_the_gitignore_in_the_app_folder(self):
        os.makedirs(os.path.join('apps', 'www'))
        rc, _, _ = self._run(filter_arg='apps/www')
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._read(os.path.join('apps', 'www', '.gitignore')),
            b'/.amplify/\n',
        )
        self.assertFalse(os.path.exists('.gitignore'))

    def test_a_gitignore_that_cannot_be_written_is_a_warning(self):
        # A directory where the file should be: the open fails. The app
        # already exists by then, so create still succeeds.
        os.makedirs('.gitignore')
        rc, out, err = self._run()
        self.assertEqual(rc, 0)
        self.assertIn('Warning: could not add /.amplify/ to .gitignore', err)
        self.assertIn('Add it yourself', err)
        self.assertNotIn(self.ADDED, out)
        self.assertIn('created successfully', out)

    def test_an_existing_deploy_block_decides_not_the_detected_one(self):
        # update_build keeps a deploy block already in amplify.jsonc, so the
        # block in the file decides, whatever framework detection found.
        with open('amplify.jsonc', 'w') as f:
            f.write(
                '{"name": "old", "deploy": {"build": "next build && '
                'next export", "output_directory": "out"}}'
            )
        rc, out, _ = self._run()  # detection says Next.js -> .amplify
        self.assertEqual(rc, 0)
        with open('amplify.jsonc') as f:
            self.assertEqual(json.load(f)['deploy']['output_directory'], 'out')
        self.assertFalse(os.path.exists('.gitignore'))
        self.assertNotIn(self.ADDED, out)

    def test_an_existing_amplify_deploy_block_is_ignored_whatever_was_detected(
        self,
    ):
        with open('amplify.jsonc', 'w') as f:
            f.write(
                '{"name": "old", "deploy": {"build": "npx '
                '@aws-amplifygen3/adapter-nextjs", "output_directory": '
                '".amplify"}}'
            )
        rc, out, _ = self._run(
            build_config={
                'install': 'npm ci',
                'build': 'npm run build',
                'output_directory': 'dist',
            }
        )
        self.assertEqual(rc, 0)
        self.assertEqual(self._read('.gitignore'), b'/.amplify/\n')
        self.assertIn(self.ADDED, out)


class TestCreateReportsWhatExistsAfterAFailure(unittest.TestCase):
    """A failed ``create`` says what it made and what is still there.

    The failure can come before anything exists, after IAM roles were made and
    deleted, with roles the cleanup could not delete, after the app was made, or
    with the app's fate unknown. Each is a different state in the account, so
    each gets its own lines.
    """

    PROD = 'Amplify-proj-production-role-aabb0011'
    PREVIEW = 'Amplify-proj-preview-role-ccdd2233'

    def _run(
        self,
        *,
        name='proj',
        create_app=None,
        iam_error=None,
        undeletable=(),
        write_error=None,
        error_format='legacy',
    ):
        """Run ``create`` to a failure. Returns ``(rc, stderr, deleted, mocks)``
        where ``deleted`` is the roles the cleanup deleted."""
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        helper = TestCreateCommandRunMain()
        deleted = []

        def fake_delete(session, role_name, **_):
            if role_name in undeletable:
                raise AmplifyError(
                    f'Failed to delete role {role_name}: AccessDenied'
                )
            deleted.append(role_name)
            return True

        patches = helper._all_patches()
        patches['resolve_app_name'] = patch(
            'awscli.customizations.amplifygen3.app.create.resolve_app_name',
            return_value=name,
        )
        patches['create_iam_roles'] = patch(
            'awscli.customizations.amplifygen3.app.create.create_iam_roles',
            side_effect=iam_error,
            return_value=[
                {
                    'environment_type': 'production',
                    'role_arn': 'arn:prod',
                    'role_name': self.PROD,
                },
                {
                    'environment_type': 'preview',
                    'role_arn': 'arn:preview',
                    'role_name': self.PREVIEW,
                },
            ],
        )
        patches['delete'] = patch(
            'awscli.customizations.amplifygen3.app.create.delete_iam_role_for_env',
            side_effect=fake_delete,
        )
        globals_ = helper._make_parsed_globals()
        globals_.cli_error_format = error_format
        active = {key: p.start() for key, p in patches.items()}
        active['AmplifyApiClient'].return_value.get_app.return_value = None
        if create_app is not None:
            active[
                'AmplifyApiClient'
            ].return_value.create_app.side_effect = create_app
        if write_error is not None:
            active[
                'AmplifyConfigWriter'
            ].return_value.write.side_effect = write_error
        try:
            with (
                patch.dict('os.environ', {}, clear=True),
                patch('sys.stderr', new_callable=io.StringIO) as err,
            ):
                rc = CreateCommand(MagicMock())._run_main(
                    helper._make_parsed_args(name=name),
                    globals_,
                )
        finally:
            for p in patches.values():
                p.stop()
        return rc, err.getvalue(), deleted, active

    def _lines(self, stderr):
        return stderr.splitlines()

    def test_a_failure_before_anything_is_made_says_nothing_was_created(self):
        rc, err, deleted, mocks = self._run(name='MyApp')
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertEqual(
            self._lines(err)[-1],
            'Nothing was created: no app, no IAM roles and no amplify.jsonc.',
        )
        mocks['create_iam_roles'].assert_not_called()

    def test_a_rejected_app_names_the_roles_it_deleted(self):
        rc, err, deleted, _ = self._run(
            create_app=AmplifyError('The build settings are not valid.'),
        )
        self.assertEqual(rc, 255)
        # The cleanup is unchanged: both roles are deleted.
        self.assertEqual(deleted, [self.PROD, self.PREVIEW])
        self.assertEqual(
            self._lines(err),
            [
                'The build settings are not valid.',
                'The app was not created. The IAM roles made for it '
                f'({self.PROD}, {self.PREVIEW}) were deleted. No '
                'amplify.jsonc was written.',
            ],
        )

    def test_a_role_that_cannot_be_deleted_is_warned_about_and_named(self):
        rc, err, deleted, _ = self._run(
            create_app=AmplifyError('The build settings are not valid.'),
            undeletable={self.PREVIEW},
        )
        self.assertEqual(deleted, [self.PROD])
        lines = self._lines(err)
        # The warning comes when the deletion fails, with the commands that
        # work for a role that still has PowerUserAccess attached.
        self.assertIn(
            f'Warning: could not delete IAM role {self.PREVIEW}', lines[0]
        )
        self.assertIn(
            f'aws iam detach-role-policy --role-name {self.PREVIEW} --policy-arn '
            f'arn:aws:iam::aws:policy/PowerUserAccess && aws iam delete-role '
            f'--role-name {self.PREVIEW}',
            lines[0],
        )
        self.assertEqual(lines[1], 'The build settings are not valid.')
        self.assertEqual(
            lines[2:],
            [
                'The app was not created and no amplify.jsonc was written.',
                'These IAM roles could not be deleted and are still in your '
                f'account: {self.PREVIEW}. The warning above has the commands '
                'to delete them.',
            ],
        )

    def test_roles_left_by_the_role_step_itself_are_named(self):
        failure = AmplifyError(
            'Failed to attach PowerUserAccess: AccessDenied'
        )
        failure.left_behind_roles = [self.PROD]
        rc, err, deleted, mocks = self._run(iam_error=failure)
        self.assertEqual(rc, 255)
        mocks['AmplifyApiClient'].return_value.create_app.assert_not_called()
        self.assertIn(
            f'still in your account: {self.PROD}.',
            self._lines(err)[-1],
        )

    def test_a_roles_quota_failure_exits_with_the_quota_code(self):
        rc, err, deleted, mocks = self._run(
            iam_error=AmplifyQuotaExceededError(
                'Failed to create app role: Cannot exceed quota for '
                'RolesPerAccount: 1200',
                hint='Delete apps you no longer need.',
            ),
        )
        self.assertEqual(rc, SERVICE_QUOTA_RC)
        mocks['AmplifyApiClient'].return_value.create_app.assert_not_called()
        self.assertEqual(deleted, [])
        self.assertEqual(
            self._lines(err),
            [
                'Failed to create app role: Cannot exceed quota for '
                'RolesPerAccount: 1200',
                'Hint: Delete apps you no longer need.',
                'Nothing was created: no app, no IAM roles and no amplify.jsonc.',
            ],
        )

    def test_a_role_step_that_cleaned_up_after_itself_says_nothing_was_created(
        self,
    ):
        rc, err, _, _ = self._run(
            iam_error=AmplifyError('Failed to create role: AccessDenied'),
        )
        self.assertEqual(
            self._lines(err),
            [
                'Failed to create role: AccessDenied',
                'Nothing was created: no app, no IAM roles and no amplify.jsonc.',
            ],
        )

    def test_an_unwritable_config_after_the_app_exists_says_so(self):
        rc, err, deleted, _ = self._run(
            write_error=PermissionError(13, 'Permission denied'),
        )
        self.assertEqual(rc, 255)
        # Report only: nothing is rolled back once the app exists.
        self.assertEqual(deleted, [])
        self.assertEqual(
            self._lines(err),
            [
                'Could not write amplify.jsonc: Permission denied.',
                f"The app 'proj' and its IAM roles ({self.PROD}, {self.PREVIEW}) "
                'were created.',
                "amplify.jsonc was not written. Write it with: 'aws "
                "amplifygen3 local init --app proj'",
                "To delete the app instead: 'aws amplifygen3 app delete --app "
                "proj'",
            ],
        )

    def test_an_unknown_outcome_says_the_app_may_exist(self):
        from awscli.customizations.amplifygen3.exceptions import (
            UnknownOutcomeError,
        )

        rc, err, deleted, _ = self._run(
            create_app=UnknownOutcomeError(
                'The request may have been received.'
            ),
        )
        self.assertEqual(rc, 243)
        # The cleanup is unchanged: the roles are deleted either way.
        self.assertEqual(deleted, [self.PROD, self.PREVIEW])
        lines = self._lines(err)
        self.assertEqual(lines[0], 'The request may have been received.')
        # The error's own hint comes first; the report follows it.
        self.assertTrue(lines[1].startswith('Hint: '), lines[1])
        self.assertIn("The app 'proj' may exist", lines[2])
        self.assertIn('no answer was received', lines[2])
        self.assertIn('Its IAM roles were deleted', lines[2])
        self.assertEqual(
            lines[3], "Check with: 'aws amplifygen3 app get --app proj'"
        )
        self.assertEqual(
            lines[4],
            "If it exists, delete it ('aws amplifygen3 app delete --app "
            "proj') and run create again.",
        )

    def test_ctrl_c_while_the_app_is_being_created_says_the_app_may_exist(
        self,
    ):
        rc, err, deleted, _ = self._run(create_app=KeyboardInterrupt())
        self.assertEqual(rc, 130)
        self.assertEqual(deleted, [self.PROD, self.PREVIEW])
        lines = self._lines(err)
        self.assertEqual(lines[0], 'Cancelled.')
        self.assertIn("The app 'proj' may exist", lines[1])

    def test_ctrl_c_before_the_request_does_not_claim_the_app_may_exist(self):
        rc, err, _, _ = self._run(iam_error=KeyboardInterrupt())
        self.assertEqual(rc, 130)
        self.assertEqual(
            self._lines(err),
            [
                'Cancelled.',
                'Nothing was created: no app, no IAM roles and no amplify.jsonc.',
            ],
        )

    def test_an_unreachable_service_is_a_definite_not_created(self):
        from awscli.customizations.amplifygen3.exceptions import NetworkError

        rc, err, deleted, _ = self._run(
            create_app=NetworkError(
                'Could not reach Amplify.', retryable=True
            ),
        )
        self.assertEqual(deleted, [self.PROD, self.PREVIEW])
        lines = self._lines(err)
        self.assertEqual(lines[0], 'Could not reach Amplify.')
        self.assertTrue(lines[1].startswith('The app was not created.'))
        # What was made comes before the advice to retry.
        self.assertEqual(
            lines[2],
            'This error may be transient; retrying the command may succeed.',
        )

    def test_the_structured_error_carries_the_same_lines(self):
        rc, err, _, _ = self._run(
            create_app=AmplifyError('The build settings are not valid.'),
            error_format='json',
        )
        payload = json.loads(err)
        self.assertEqual(
            payload['Message'], 'The build settings are not valid.'
        )
        self.assertEqual(len(payload['Notes']), 1)
        self.assertTrue(
            payload['Notes'][0].startswith('The app was not created.')
        )

    def test_a_successful_create_prints_no_report(self):
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        helper = TestCreateCommandRunMain()
        patches = helper._all_patches()
        active = {key: p.start() for key, p in patches.items()}
        active['AmplifyApiClient'].return_value.get_app.return_value = None
        try:
            with (
                patch.dict('os.environ', {}, clear=True),
                patch('sys.stdout', new_callable=io.StringIO),
                patch('sys.stderr', new_callable=io.StringIO) as err,
            ):
                rc = CreateCommand(MagicMock())._run_main(
                    helper._make_parsed_args(),
                    helper._make_parsed_globals(),
                )
        finally:
            for p in patches.values():
                p.stop()
        self.assertEqual(rc, 0)
        self.assertNotIn('Nothing was created', err.getvalue())
        self.assertNotIn('was not created', err.getvalue())


if __name__ == '__main__':
    unittest.main()


class TestCreateStructuredOutput(unittest.TestCase):
    """``--output`` / ``--query`` print one document naming the app that was
    created on stdout; the progress and summary a person reads go to
    stderr, as ``deploy`` does it."""

    def _run(self, *, git=None, production_branch=None):
        from awscli.customizations.amplifygen3.app.create import CreateCommand

        session = MagicMock()
        # A real session resolves an unset ``output`` config to None.
        session.get_config_variable.return_value = None
        cmd = CreateCommand(session)
        args = MagicMock()
        args.name = 'other-app'
        args.git = git
        args.git_owner = None
        args.git_branch = production_branch
        args.config = 'amplify.jsonc'
        args.filter = None
        args.role_permissions_mode = None
        args.yes = False
        globals_ = MagicMock()
        globals_.region = 'us-east-1'
        globals_.output = 'json'
        globals_.query = None
        globals_.color = 'off'
        source = {'type': 'git', 'git_url': git} if git else {'type': 'local'}
        module = 'awscli.customizations.amplifygen3.app.create'
        patches = [
            patch(f'{module}.resolve_app_name', return_value='other-app'),
            patch(f'{module}.validate_aws_credentials'),
            patch(f'{module}.AmplifyApiClient'),
            patch(f'{module}.resolve_asset_source', return_value=source),
            patch(
                f'{module}.resolve_build_config',
                return_value=(
                    {
                        'install': 'npm install',
                        'build': 'npm run build',
                        'output_directory': 'dist',
                    },
                    None,
                ),
            ),
            patch(f'{module}.create_iam_roles', return_value=[]),
            patch(f'{module}.AmplifyConfigWriter'),
            patch(f'{module}.exists', return_value=False),
            patch(f'{module}.check_github_access', return_value=None),
            patch(f'{module}.check_production_branch'),
        ]
        mocks = [p.start() for p in patches]
        try:
            api = mocks[2].return_value
            api.get_app.return_value = None
            api.create_app.return_value = {
                'AppArn': 'arn:aws:amplifygen3:us-east-1:1:app/other-app',
                'ResponseMetadata': {'HTTPStatusCode': 200},
            }
            mocks[6].return_value.read.return_value = {}
            out, err = io.StringIO(), io.StringIO()
            with patch('sys.stdout', out), patch('sys.stderr', err):
                rc = cmd._run_main(args, globals_)
        finally:
            for p in patches:
                p.stop()
        return rc, out.getvalue(), err.getvalue()

    def test_stdout_is_one_document(self):
        rc, stdout, stderr = self._run()
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(stdout),
            {
                'AppName': 'other-app',
                'AppArn': 'arn:aws:amplifygen3:us-east-1:1:app/other-app',
                'Environments': ['preview', 'production'],
                'ConfigFile': 'amplify.jsonc',
                'ConfigFileStatus': 'created',
            },
        )
        # The summary a person reads is still printed, on stderr.
        self.assertIn("App 'other-app' created successfully.", stderr)

    def test_git_app_names_its_repository_and_branch(self):
        rc, stdout, _ = self._run(
            git='https://github.com/acme/site',
            production_branch='main',
        )
        self.assertEqual(rc, 0)
        document = json.loads(stdout)
        self.assertEqual(
            document['GitRepository'],
            'https://github.com/acme/site',
        )
        self.assertEqual(document['ProductionBranch'], 'main')
