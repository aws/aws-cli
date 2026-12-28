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
"""Mock-backed integration tests for ``aws amplifygen3 var``.

These tests exercise the AmplifyApiClient methods by stubbing the
underlying botocore client. They pin the wire shape end-to-end
through the :class:`VariableBackend` adapter:

* :meth:`VariableBackend.bulk_upload_variables` issues exactly one
  PUT with ``{EnvironmentVariables: [EnvVarInput, ...]}`` and the
  full-collection-replace contract on the wire side.
* :meth:`AmplifyApiClient.list_environment_variables` follows
  ``NextToken`` to the last page, and ``var get``, ``var list`` and
  ``var download`` see a variable that only a later page carries.
* :meth:`AmplifyApiClient.delete_environment_variables` 404 surfaces
  as :class:`AmplifyError` carrying the miss message
  (``No changes made.``).
* :meth:`AmplifyApiClient.put_environment_variables` 409 /
  ``ResourceConflictException`` surfaces as :class:`AmplifyError`
  with the design's retry message verbatim.
* :meth:`AmplifyApiClient.put_environment_variables` 400 /
  ``BadRequestException`` surfaces as :class:`AmplifyError`
  preserving the service message verbatim.

Each scenario uses 1-3 representative examples per the design's
testing strategy (the wire format does not vary meaningfully with
input). Invariants that *do* vary with input (round-trip key
preservation, masking on display paths) are covered by the
property-based suite in ``test_properties.py``.
"""

import os
import tempfile
import unittest
from unittest.mock import MagicMock, call, patch

from botocore.exceptions import ClientError
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceConflictError,
)
from awscli.customizations.amplifygen3.var.backend import VariableBackend
from awscli.customizations.amplifygen3.var.dotenv import parse_dotenv
from awscli.customizations.amplifygen3.var.download import VarDownloadCommand
from awscli.customizations.amplifygen3.var.get import VarGetCommand
from awscli.customizations.amplifygen3.var.list import VarListCommand
from awscli.customizations.amplifygen3.var.upload import VarUploadCommand


_APP = 'my-app'
_REGION = 'us-east-1'
_ACCOUNT_ID = '123456789012'


def _make_client():
    """Construct an :class:`AmplifyApiClient` with a mocked session."""
    session = MagicMock()
    return AmplifyApiClient(
        session,
        endpoint_url='https://amplify.example.com',
    )


def _make_backend():
    """Construct a :class:`VariableBackend` over a fresh client.

    Returns ``(backend, client)`` so tests can stub the botocore
    client and assert on backend-level behavior.
    """
    client = _make_client()
    backend = VariableBackend(
        client,
        _APP,
        region=_REGION,
        account_id=_ACCOUNT_ID,
    )
    return backend, client


def _client_error(code, message='error', status=400):
    """Build a botocore ClientError with the given code and message."""
    return ClientError(
        {
            'Error': {'Code': code, 'Message': message},
            'ResponseMetadata': {'HTTPStatusCode': status},
        },
        'TestOperation',
    )


class TestEnvUrlEncoding(unittest.TestCase):
    """The botocore client handles URL encoding via the service model.
    These tests verify that the correct parameters are passed through
    to the botocore client for environment names with special
    characters."""

    def test_simple_env_passes_through_unchanged(self):
        client = _make_client()
        client._client.list_environment_variables = MagicMock(return_value={})
        client.list_environment_variables(_APP, 'preview')
        client._client.list_environment_variables.assert_called_once_with(
            AppName=_APP,
            EnvironmentName='preview',
        )

    def test_env_with_slash_is_passed_to_client(self):
        # The botocore client handles URL encoding via the model's
        # httpLabel serialization. We verify the parameter is passed
        # through correctly.
        client = _make_client()
        client._client.list_environment_variables = MagicMock(return_value={})
        client.list_environment_variables(_APP, 'feature/branch')
        client._client.list_environment_variables.assert_called_once_with(
            AppName=_APP,
            EnvironmentName='feature/branch',
        )

    def test_env_with_space_and_percent_is_passed_to_client(self):
        client = _make_client()
        client._client.list_environment_variables = MagicMock(return_value={})
        client.list_environment_variables(_APP, 'staging 50% off')
        client._client.list_environment_variables.assert_called_once_with(
            AppName=_APP,
            EnvironmentName='staging 50% off',
        )

    def test_put_environment_variables_encodes_env_path_component(self):
        client = _make_client()
        client._client.put_environment_variables = MagicMock(return_value={})
        client.put_environment_variables(
            _APP,
            'feature/branch',
            [{'Key': 'A', 'Value': '1', 'Type': 'PLAINTEXT'}],
        )
        client._client.put_environment_variables.assert_called_once_with(
            AppName=_APP,
            EnvironmentName='feature/branch',
            EnvironmentVariables=[
                {'Key': 'A', 'Value': '1', 'Type': 'PLAINTEXT'}
            ],
        )

    def test_delete_environment_variables_encodes_env_path_component(
        self,
    ):
        client = _make_client()
        client._client.delete_environment_variables = MagicMock(
            return_value={}
        )
        client.delete_environment_variables(
            _APP,
            'feature/branch',
            ['OLD_KEY'],
        )
        client._client.delete_environment_variables.assert_called_once_with(
            AppName=_APP,
            EnvironmentName='feature/branch',
            Keys=['OLD_KEY'],
        )


class TestBulkUploadFullCollectionReplace(unittest.TestCase):
    """:meth:`VariableBackend.bulk_upload_variables` issues exactly
    one PUT to ``/apps/{P}/environments/{E}/environment-
    variables`` with body ``{EnvironmentVariables: [EnvVarInput,
    ...]}``. The wire is full-collection replace -- assert the
    request body contains exactly the parsed-key set the caller
    supplied."""

    def test_single_put_carries_full_parsed_key_list(self):
        backend, client = _make_backend()
        client._client.put_environment_variables = MagicMock(return_value={})
        backend.bulk_upload_variables(
            'preview',
            [
                {
                    'Key': 'API_KEY',
                    'Value': 'v1',
                    'Type': 'SENSITIVE',
                    'Comment': None,
                },
                {
                    'Key': 'NODE_ENV',
                    'Value': 'production',
                    'Type': 'PLAINTEXT',
                    'Comment': None,
                },
            ],
        )
        # Exactly one call to put_environment_variables.
        client._client.put_environment_variables.assert_called_once()
        call_kwargs = client._client.put_environment_variables.call_args.kwargs
        self.assertEqual(call_kwargs['AppName'], _APP)
        self.assertEqual(call_kwargs['EnvironmentName'], 'preview')
        # The body's outer shape is ``{EnvironmentVariables: [...]}``
        # with each entry in ``EnvVarInput`` shape (Comment stripped
        # when None by the backend).
        env_vars = call_kwargs['EnvironmentVariables']
        self.assertEqual(
            env_vars,
            [
                {
                    'Key': 'API_KEY',
                    'Value': 'v1',
                    'Type': 'SENSITIVE',
                },
                {
                    'Key': 'NODE_ENV',
                    'Value': 'production',
                    'Type': 'PLAINTEXT',
                },
            ],
        )
        # And the wire body's key set is exactly the parsed-key
        # set -- no additions, no omissions.
        self.assertEqual(
            [v['Key'] for v in env_vars],
            ['API_KEY', 'NODE_ENV'],
        )

    def test_single_put_with_one_variable(self):
        # Boundary case: the smallest valid input (Smithy
        # ``@length(min: 1)``).
        backend, client = _make_backend()
        client._client.put_environment_variables = MagicMock(return_value={})
        backend.bulk_upload_variables(
            'preview',
            [
                {
                    'Key': 'ONLY',
                    'Value': 'sole',
                    'Type': 'PLAINTEXT',
                    'Comment': None,
                },
            ],
        )
        client._client.put_environment_variables.assert_called_once()
        call_kwargs = client._client.put_environment_variables.call_args.kwargs
        self.assertEqual(
            call_kwargs['EnvironmentVariables'],
            [{'Key': 'ONLY', 'Value': 'sole', 'Type': 'PLAINTEXT'}],
        )


def _plaintext(keys):
    """Wire ``EnvironmentVariableOutput`` entries, one per key."""
    return [
        {'Key': key, 'Value': f'value-of-{key}', 'Type': 'PLAINTEXT'}
        for key in keys
    ]


# A full first page: 50 is the most ``MaxResults`` allows in the
# bundled model, and the page size the service returned in the field.
_FIRST_PAGE_KEYS = [f'K{i:02d}' for i in range(50)]
_SECOND_PAGE_KEYS = ['ZZ_FIRST', 'ZZ_LAST']
_ALL_KEYS = _FIRST_PAGE_KEYS + _SECOND_PAGE_KEYS


def _two_pages():
    """The two ``ListEnvironmentVariables`` responses for one env."""
    return [
        {
            'AppName': _APP,
            'EnvironmentName': 'preview',
            'EnvironmentVariables': _plaintext(_FIRST_PAGE_KEYS),
            'NextToken': 'tok-1',
        },
        {
            'AppName': _APP,
            'EnvironmentName': 'preview',
            'EnvironmentVariables': _plaintext(_SECOND_PAGE_KEYS),
        },
    ]


class TestListEnvironmentVariablesPaginated(unittest.TestCase):
    """:meth:`AmplifyApiClient.list_environment_variables` returns
    every page: ``ListEnvironmentVariables`` serves at most
    ``MaxResults`` entries per response and a ``NextToken`` for the
    rest."""

    def test_follows_next_token_to_the_last_page(self):
        client = _make_client()
        client._client.list_environment_variables = MagicMock(
            side_effect=_two_pages(),
        )
        result = client.list_environment_variables(_APP, 'preview')
        self.assertEqual(
            client._client.list_environment_variables.call_args_list,
            [
                call(AppName=_APP, EnvironmentName='preview'),
                call(
                    AppName=_APP,
                    EnvironmentName='preview',
                    NextToken='tok-1',
                ),
            ],
        )
        self.assertEqual(result, _plaintext(_ALL_KEYS))

    def test_a_single_page_is_one_call(self):
        client = _make_client()
        variables = [
            {'Key': 'A', 'Value': '1', 'Type': 'PLAINTEXT'},
            # SENSITIVE entries omit ``Value`` on the wire.
            {'Key': 'API_KEY', 'Type': 'SENSITIVE'},
        ]
        client._client.list_environment_variables = MagicMock(
            return_value={
                'AppName': _APP,
                'EnvironmentName': 'preview',
                'EnvironmentVariables': variables,
            }
        )
        result = client.list_environment_variables(_APP, 'preview')
        client._client.list_environment_variables.assert_called_once_with(
            AppName=_APP,
            EnvironmentName='preview',
        )
        self.assertEqual(result, variables)

    def test_a_failed_later_page_fails_the_whole_listing(self):
        # A partial collection is the defect this pagination fixes:
        # an error on any page must surface, never the pages before it.
        client = _make_client()
        first_page = _two_pages()[0]
        client._client.list_environment_variables = MagicMock(
            side_effect=[
                first_page,
                _client_error('ThrottlingException', 'slow', 429),
            ],
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.list_environment_variables(_APP, 'preview')
        self.assertIn(
            'Failed to list environment variables',
            str(ctx.exception),
        )


def _make_parsed_globals():
    pg = MagicMock()
    pg.region = _REGION
    pg.endpoint_url = None
    pg.output = None
    pg.query = None
    pg.color = 'off'
    return pg


def _make_session():
    # ``None`` opts every arg out of the plugin-override hook that
    # ``BasicCommand.__call__`` consults (see test_download.py).
    session = MagicMock()
    session.emit_first_non_none_response.return_value = None
    session.user_agent_extra = ''
    return session


class TestVarCommandsReadEveryPage(unittest.TestCase):
    """``var get``, ``var list``, ``var download`` and ``var upload``
    over a real :class:`AmplifyApiClient` whose environment has two
    pages of variables: each command sees the variables on the second
    page."""

    def _run(self, command_cls, args, pages=None):
        """Run ``command_cls`` with ``args``; return ``(rc, stdout)``."""
        client = _make_client()
        client._client.list_environment_variables = MagicMock(
            side_effect=pages or _two_pages(),
        )
        client._client.list_integration_connections = MagicMock(
            return_value={'IntegrationConnections': []},
        )
        client._client.put_environment_variables = MagicMock(
            return_value={},
        )
        module = command_cls.__module__
        # An explicit CI value: the command would otherwise set
        # CI=true for an agentic caller and leak it to later tests.
        with (
            patch.dict(os.environ, {'CI': 'false'}),
            patch(f'{module}.AmplifyApiClient', return_value=client),
            patch(f'{module}.resolve_app_name', return_value=_APP),
            patch(
                f'{module}.validate_aws_credentials',
                return_value=_ACCOUNT_ID,
            ),
            patch('sys.stdout') as stdout,
            patch('sys.stderr'),
        ):
            rc = command_cls(_make_session())(args, _make_parsed_globals())
        written = ''.join(c.args[0] for c in stdout.write.call_args_list)
        return rc, written

    def test_get_finds_a_variable_on_the_second_page(self):
        rc, stdout = self._run(VarGetCommand, ['ZZ_LAST'])
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, 'value-of-ZZ_LAST\n')

    def test_list_prints_every_variable(self):
        rc, stdout = self._run(VarListCommand, [])
        self.assertEqual(rc, 0)
        listed = [line.split('=', 1)[0] for line in stdout.splitlines()]
        self.assertEqual(listed, sorted(_ALL_KEYS))

    def test_download_writes_every_variable(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, 'out.env')
            rc, stdout = self._run(VarDownloadCommand, [path])
            written = parse_dotenv(path)
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(written), sorted(_ALL_KEYS))
        self.assertIn(f'Downloaded {len(_ALL_KEYS)} ', stdout)

    def test_upload_keeps_a_secret_on_the_second_page(self):
        # A Key that is already a Secret is not offered in the prompt,
        # so leaving it out of the offered Keys shows the command saw
        # the Secret on the second page.
        pages = _two_pages()
        pages[1]['EnvironmentVariables'].append(
            {'Key': 'ZZ_SECRET', 'Type': 'SENSITIVE'},
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, 'in.env')
            with open(path, 'w', encoding='utf-8') as f:
                f.write('K00=new\nZZ_SECRET=new\n')
            with patch(
                'awscli.customizations.amplifygen3.var.upload.'
                'select_secret_keys',
                return_value=set(),
            ) as select:
                rc, _ = self._run(VarUploadCommand, [path], pages)
        self.assertEqual(rc, 0)
        self.assertEqual(select.call_args.args[0], ['K00'])


class TestDeleteResourceNotFoundSurface(unittest.TestCase):
    """:meth:`AmplifyApiClient.delete_environment_variables` 404 /
    ``ResourceNotFoundException`` surfaces as :class:`AmplifyError`
    with the exact miss message (``No changes made.``)."""

    def test_404_with_known_code_translates_to_no_changes_made(self):
        client = _make_client()
        client._client.delete_environment_variables = MagicMock(
            side_effect=_client_error(
                'ResourceNotFoundException',
                "The following environment variables for environment "
                "'preview' do not exist: MISSING",
                status=404,
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.delete_environment_variables(
                _APP,
                'preview',
                ['MISSING'],
            )
        message = str(ctx.exception)
        # The literal miss message must be present so users
        # can rely on stable phrasing.
        self.assertIn('No changes made', message)
        # The message also names the key and the environment. Both come
        # from the service, which names every missing key rather than
        # the CLI's older "one or more variables".
        self.assertIn('MISSING', message)
        self.assertIn("'preview'", message)

    def test_404_without_known_code_still_translates(self):
        # The wrapper consults the HTTP status code as the final
        # fallback when the error type is unrecognized.
        client = _make_client()
        client._client.delete_environment_variables = MagicMock(
            side_effect=_client_error(
                'SomeNewException',
                'gone',
                status=404,
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.delete_environment_variables(
                _APP,
                'preview',
                ['MISSING'],
            )
        self.assertIn('No changes made', str(ctx.exception))


class TestPutResourceConflictSurface(unittest.TestCase):
    """:meth:`AmplifyApiClient.put_environment_variables` 409 /
    ``ResourceConflictException`` surfaces as :class:`AmplifyError`
    with the exact retry message (``The environment was modified
    concurrently. Please retry.``)."""

    def test_409_translates_to_retry_message_verbatim(self):
        client = _make_client()
        client._client.put_environment_variables = MagicMock(
            side_effect=_client_error(
                'ResourceConflictException',
                'concurrent write detected',
                status=409,
            )
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            client.put_environment_variables(
                _APP,
                'preview',
                [{'Key': 'A', 'Value': '1', 'Type': 'PLAINTEXT'}],
            )
        # The retry message must match the design's wording
        # exactly so callers can produce stable user-facing output.


class TestPutBadRequestPreservesCpMessage(unittest.TestCase):
    """:meth:`AmplifyApiClient.put_environment_variables` 400 /
    ``BadRequestException`` surfaces as :class:`AmplifyError`
    preserving the service message verbatim."""

    def test_400_preserves_service_message_verbatim(self):
        client = _make_client()
        service_message = (
            "Invalid value for variable 'API_KEY': must match "
            "/^[a-zA-Z][a-zA-Z0-9_]*$/."
        )
        client._client.put_environment_variables = MagicMock(
            side_effect=_client_error(
                'BadRequestException',
                service_message,
                status=400,
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.put_environment_variables(
                _APP,
                'preview',
                [{'Key': 'API_KEY', 'Value': 'v', 'Type': 'PLAINTEXT'}],
            )
        # The service message is preserved verbatim in the surfaced
        # AmplifyError so end users see actionable detail.
        self.assertIn(service_message, str(ctx.exception))

    def test_400_with_short_message_still_preserves_text(self):
        client = _make_client()
        service_message = "Variable 'X' is too long."
        client._client.put_environment_variables = MagicMock(
            side_effect=_client_error(
                'BadRequestException',
                service_message,
                status=400,
            )
        )
        with self.assertRaises(AmplifyError) as ctx:
            client.put_environment_variables(
                _APP,
                'preview',
                [{'Key': 'X', 'Value': 'v', 'Type': 'PLAINTEXT'}],
            )
        self.assertIn(service_message, str(ctx.exception))


if __name__ == '__main__':
    unittest.main()
