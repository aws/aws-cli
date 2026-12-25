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
"""Tests for :mod:`awscli.customizations.amplifygen3.var.backend`.

Covers:

* ``list_variables`` normalizes missing ``Value`` and ``Comment`` to
  ``None``.
* ``get_variable`` returns the matching entry or ``None`` and issues
  exactly one ``list_environment_variables`` call.
* ``set_variable`` issues a SINGLE ``put_environment_variables``
  call carrying exactly one ``EnvVarInput`` -- the wire's PUT is
  merge/upsert keyed by Variable Key, so the CLI does NOT call
  ``list_environment_variables`` first to merge sibling entries.
  ``Type`` is ``'SENSITIVE'`` when ``sensitive=True`` and
  ``'PLAINTEXT'`` otherwise; ``Comment`` is forwarded.
* ``unset_variable`` issues exactly one ``delete_environment_variables``
  call with ``keys=[key]`` (single-element list).
* ``bulk_upload_variables`` translates in-memory dicts to the
  ``EnvVarInput`` shape and issues exactly one
  ``put_environment_variables`` call (merge/upsert; full-replacement
  is composed by the upload command via ``delete_missing_variables``
  before the PUT).
* ``delete_missing_variables`` lists, diffs against ``keep_keys``,
  and DELETEs the difference (skipping the wire call entirely when
  the diff is empty so the Smithy ``@length(min: 1)`` constraint
  on ``Keys`` is not violated).
* ``list_integration_variables`` is a pass-through to
  ``var.integration_vars.compute_integration_variables`` -- asserted
  by patching the symbol on the backend module.
* :class:`AmplifyError` from the underlying 404 translation in
  ``unset_variable`` propagates unchanged.
"""

import unittest
from unittest.mock import MagicMock, call, patch

from botocore.exceptions import ClientError

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import (
    build_amplify_error_payload,
    format_unstructured_error,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceConflictError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import SERVICE_CONFLICT_RC
from awscli.customizations.amplifygen3.var.backend import VariableBackend


_APP = 'my-app'
_ENV = 'preview'
_REGION = 'us-east-1'
_ACCOUNT_ID = '123456789012'
_EXPECTED_ENV_ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/environment/preview'
)


def _make_backend(api=None, *, region=_REGION, account_id=_ACCOUNT_ID):
    return VariableBackend(
        api or MagicMock(),
        _APP,
        region=region,
        account_id=account_id,
    )


class TestListVariables(unittest.TestCase):
    def test_list_returns_normalized_entries(self):
        api = MagicMock()
        api.list_environment_variables.return_value = [
            {
                'Key': 'NODE_ENV',
                'Value': 'production',
                'Type': 'PLAINTEXT',
                'Comment': 'runtime mode',
            },
            # Wire omits ``Value`` for SENSITIVE entries; backend
            # normalizes the absent field to None.
            {'Key': 'API_KEY', 'Type': 'SENSITIVE'},
            # Optional ``Comment`` omitted -> normalized to None.
            {
                'Key': 'DB_URL',
                'Value': 'postgres://...',
                'Type': 'PLAINTEXT',
            },
        ]
        backend = _make_backend(api)

        result = backend.list_variables(_ENV)

        api.list_environment_variables.assert_called_once_with(
            _APP,
            _ENV,
        )
        self.assertEqual(
            result,
            [
                {
                    'Key': 'NODE_ENV',
                    'Value': 'production',
                    'Type': 'PLAINTEXT',
                    'Comment': 'runtime mode',
                    'Scope': 'ALL',
                },
                {
                    'Key': 'API_KEY',
                    'Value': None,
                    'Type': 'SENSITIVE',
                    'Comment': None,
                    'Scope': 'ALL',
                },
                {
                    'Key': 'DB_URL',
                    'Value': 'postgres://...',
                    'Type': 'PLAINTEXT',
                    'Comment': None,
                    'Scope': 'ALL',
                },
            ],
        )

    def test_list_of_an_empty_env_is_empty(self):
        api = MagicMock()
        api.list_environment_variables.return_value = []
        backend = _make_backend(api)
        self.assertEqual(backend.list_variables(_ENV), [])

    def test_list_propagates_amplify_error(self):
        api = MagicMock()
        api.list_environment_variables.side_effect = AmplifyError(
            "Environment 'preview' not found for app 'my-app'."
        )
        backend = _make_backend(api)
        with self.assertRaises(AmplifyError):
            backend.list_variables(_ENV)


class TestGetVariable(unittest.TestCase):
    def test_get_returns_matching_entry(self):
        api = MagicMock()
        api.list_environment_variables.return_value = [
            {'Key': 'A', 'Value': '1', 'Type': 'PLAINTEXT'},
            {'Key': 'B', 'Type': 'SENSITIVE'},
            {'Key': 'C', 'Value': '3', 'Type': 'PLAINTEXT'},
        ]
        backend = _make_backend(api)

        result = backend.get_variable(_ENV, 'B')

        self.assertEqual(
            result,
            {
                'Key': 'B',
                'Value': None,
                'Type': 'SENSITIVE',
                'Comment': None,
                'Scope': 'ALL',
            },
        )
        # The API client reads every page, so one call to it
        # satisfies the per-key get.
        api.list_environment_variables.assert_called_once_with(
            _APP,
            _ENV,
        )

    def test_get_returns_none_when_absent(self):
        api = MagicMock()
        api.list_environment_variables.return_value = [
            {'Key': 'A', 'Value': '1', 'Type': 'PLAINTEXT'},
        ]
        backend = _make_backend(api)

        result = backend.get_variable(_ENV, 'MISSING')

        self.assertIsNone(result)
        api.list_environment_variables.assert_called_once_with(
            _APP,
            _ENV,
        )


class TestSetVariable(unittest.TestCase):
    """``set_variable`` issues a single PUT carrying one EnvVarInput.

    The wire's PutEnvironmentVariables is merge/upsert keyed by
    Variable Key, so the CLI does NOT need to list-then-merge
    siblings. Each test below asserts both:

      * that ``put_environment_variables`` was called with a
        single-element payload of the expected shape, AND
      * that ``list_environment_variables`` was NEVER called (no
        preceding LIST round-trip).

    The "no LIST" assertion is the load-bearing one. It confirms
    that sibling entries -- including SENSITIVE entries whose
    Value the wire would redact on List -- are untouched precisely
    because they are not part of the submitted body.
    """

    def test_set_issues_single_put_with_one_envvar_input(self):
        api = MagicMock()
        backend = _make_backend(api)

        backend.set_variable('preview', 'NEW_KEY', 'new-value')

        api.list_environment_variables.assert_not_called()
        api.put_environment_variables.assert_called_once_with(
            _APP,
            _ENV,
            [
                {
                    'Key': 'NEW_KEY',
                    'Value': 'new-value',
                    'Type': 'PLAINTEXT',
                },
            ],
        )

    def test_set_does_not_list_before_put(self):
        # Pin the absence of a preceding LIST explicitly. Even if a
        # sibling SENSITIVE entry exists in the env, set_variable
        # MUST NOT consult list_environment_variables -- the wire's
        # merge/upsert means the sibling is left alone because it
        # is not in the submitted body.
        api = MagicMock()
        backend = _make_backend(api)

        backend.set_variable('preview', 'NODE_ENV', 'production')

        api.list_environment_variables.assert_not_called()
        api.put_environment_variables.assert_called_once()

    def test_set_marks_entry_sensitive_when_flag_true(self):
        api = MagicMock()
        backend = _make_backend(api)

        backend.set_variable(_ENV, 'TOKEN', 'secret', sensitive=True)

        api.list_environment_variables.assert_not_called()
        _, _, payload = api.put_environment_variables.call_args.args
        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]['Type'], 'SENSITIVE')
        self.assertEqual(payload[0]['Value'], 'secret')

    def test_set_defaults_to_plaintext_when_flag_false(self):
        api = MagicMock()
        backend = _make_backend(api)

        backend.set_variable(_ENV, 'NAME', 'value')

        _, _, payload = api.put_environment_variables.call_args.args
        self.assertEqual(payload[0]['Type'], 'PLAINTEXT')

    def test_set_forwards_comment(self):
        api = MagicMock()
        backend = _make_backend(api)

        backend.set_variable(
            _ENV,
            'NAME',
            'value',
            comment='runtime override',
        )

        _, _, payload = api.put_environment_variables.call_args.args
        self.assertEqual(payload[0]['Comment'], 'runtime override')

    def test_set_omits_comment_field_when_none(self):
        api = MagicMock()
        backend = _make_backend(api)

        backend.set_variable(_ENV, 'NAME', 'value')

        _, _, payload = api.put_environment_variables.call_args.args
        # Smithy ``EnvVarComment`` is optional; omit it from the wire
        # payload when not supplied so the service's @length(max:1024)
        # validation is not triggered.
        self.assertNotIn('Comment', payload[0])

    def test_set_with_sensitive_sibling_does_not_re_supply_it(self):
        # The most important behavioral test: an env that already
        # contains a SENSITIVE entry whose Value the wire would
        # redact on List must not block a plain set on a different
        # Key. The CLI only submits the new entry; the wire's
        # merge/upsert leaves the sensitive sibling untouched.
        api = MagicMock()
        backend = _make_backend(api)

        backend.set_variable(_ENV, 'NODE_ENV', 'production')

        api.list_environment_variables.assert_not_called()
        api.put_environment_variables.assert_called_once_with(
            _APP,
            _ENV,
            [
                {
                    'Key': 'NODE_ENV',
                    'Value': 'production',
                    'Type': 'PLAINTEXT',
                },
            ],
        )

    def test_set_overwrites_existing_record_with_submitted_type(
        self,
    ):
        # Type semantics on update: when a Key already exists, the
        # submitted record's Type fully replaces the existing
        # record's Type via the service's merge/upsert. The CLI does not
        # need any local logic for the downgrade / promotion -- the
        # wire handles it. This test pins the request body shape so
        # an accidental "preserve existing Type" regression would
        # fail loudly.
        api = MagicMock()
        backend = _make_backend(api)

        # PLAINTEXT submission, regardless of what the env already
        # has under DB_PASSWORD.
        backend.set_variable(_ENV, 'DB_PASSWORD', 'newvalue')

        api.list_environment_variables.assert_not_called()
        _, _, payload = api.put_environment_variables.call_args.args
        self.assertEqual(
            payload,
            [
                {
                    'Key': 'DB_PASSWORD',
                    'Value': 'newvalue',
                    'Type': 'PLAINTEXT',
                },
            ],
        )


_MODIFIED_CONCURRENTLY = (
    'Environment variables for preview were modified concurrently. '
    'Retry the request.'
)
_BACKEND = 'awscli.customizations.amplifygen3.var.backend'


def _conflict(message=_MODIFIED_CONCURRENTLY):
    return AmplifyResourceConflictError(
        f'Failed to put environment variables: {message}'
    )


class TestSetVariableRetriesAConcurrentWrite(unittest.TestCase):
    """A write that lost the race for the environment's variables is retried.

    The service keeps all of an environment's variables in one record, so
    writers to different keys still race, and it answers the loser with a
    conflict. The write is an upsert of one key, so repeating it is safe.
    """

    def setUp(self):
        sleep = patch(f'{_BACKEND}.time.sleep')
        # The top of each jittered wait, so a test can see how long it was.
        uniform = patch(
            f'{_BACKEND}.random.uniform', side_effect=lambda low, high: high
        )
        self.sleep = sleep.start()
        self.uniform = uniform.start()
        self.addCleanup(sleep.stop)
        self.addCleanup(uniform.stop)

    def _set(self, outcomes):
        api = MagicMock()
        api.put_environment_variables.side_effect = outcomes
        backend = _make_backend(api)
        return api, backend

    def test_a_lost_race_is_retried_with_the_same_write(self):
        api, backend = self._set([_conflict(), None])
        backend.set_variable(
            _ENV, 'K', 'v', sensitive=True, comment='c', scope='BACKEND'
        )
        self.assertEqual(api.put_environment_variables.call_count, 2)
        first, second = api.put_environment_variables.call_args_list
        self.assertEqual(first, second)
        self.assertEqual(self.sleep.call_count, 1)

    def test_it_gives_up_after_four_attempts_with_the_last_conflict(self):
        errors = [_conflict() for _ in range(4)]
        api, backend = self._set(errors)
        with self.assertRaises(AmplifyResourceConflictError) as raised:
            backend.set_variable(_ENV, 'K', 'v')
        self.assertEqual(str(raised.exception), str(errors[-1]))
        self.assertEqual(api.put_environment_variables.call_count, 4)
        self.assertEqual(self.sleep.call_count, 3)

    def test_the_conflict_it_gives_up_on_is_retryable_and_says_it_retried(
        self,
    ):
        api, backend = self._set([_conflict() for _ in range(4)])
        with self.assertRaises(AmplifyResourceConflictError) as raised:
            backend.set_variable(_ENV, 'K', 'v')
        error = raised.exception
        self.assertIs(error.retryable, True)
        self.assertIn('already retried this write 3 times', error.hint)
        # What an agent reads, and what a person sees.
        payload = build_amplify_error_payload(error)
        self.assertIs(payload['Retryable'], True)
        self.assertIn('already retried', payload['Hint'])
        text = format_unstructured_error(payload)
        self.assertIn('This error may be transient', text)
        self.assertIn('Hint: The CLI already retried', text)

    def test_the_conflict_it_gives_up_on_keeps_what_the_service_sent(self):
        # Through the real API client, from the botocore error: the request
        # id, wire code, status, exit code and cause are the service's.
        api = AmplifyApiClient(MagicMock())
        conflict = ClientError(
            {
                'Error': {
                    'Code': 'ConflictException',
                    'Message': _MODIFIED_CONCURRENTLY,
                },
                'ResponseMetadata': {
                    'HTTPStatusCode': 409,
                    'RequestId': 'req-1',
                },
            },
            'PutEnvironmentVariables',
        )
        api._client.put_environment_variables = MagicMock(side_effect=conflict)
        backend = _make_backend(api)
        with self.assertRaises(AmplifyResourceConflictError) as raised:
            backend.set_variable(_ENV, 'K', 'v')
        error = raised.exception
        self.assertEqual(api._client.put_environment_variables.call_count, 4)
        self.assertIs(error.retryable, True)
        self.assertEqual(error.request_id, 'req-1')
        self.assertEqual(error.wire_code, 'ConflictException')
        self.assertEqual(error.status, 409)
        self.assertEqual(error.exit_code, SERVICE_CONFLICT_RC)
        self.assertIs(error.__cause__, conflict)
        self.assertIn(_MODIFIED_CONCURRENTLY, str(error))

    def test_the_waits_grow_and_are_jittered_within_bounds(self):
        _, backend = self._set([_conflict()] * 3 + [None])
        backend.set_variable(_ENV, 'K', 'v')
        # With the jitter at its top each wait is the full delay; at its
        # bottom (below) it is half of it.
        self.assertEqual(
            self.sleep.call_args_list, [call(0.25), call(0.5), call(1.0)]
        )
        self.uniform.side_effect = lambda low, high: low
        self.sleep.reset_mock()
        _, backend = self._set([_conflict()] * 3 + [None])
        backend.set_variable(_ENV, 'K', 'v')
        self.assertEqual(
            self.sleep.call_args_list, [call(0.125), call(0.25), call(0.5)]
        )

    def test_a_write_that_succeeds_at_once_never_waits(self):
        api, backend = self._set([None])
        backend.set_variable(_ENV, 'K', 'v')
        self.assertEqual(api.put_environment_variables.call_count, 1)
        self.sleep.assert_not_called()

    def test_other_conflicts_are_not_retried(self):
        for message in (
            "Environment 'preview' is being deleted.",
            'Another request changed environment preview while this '
            'request was checked against its backend auth config. '
            'Retry the request.',
        ):
            with self.subTest(message):
                error = _conflict(message)
                api, backend = self._set([error])
                with self.assertRaises(AmplifyResourceConflictError) as raised:
                    backend.set_variable(_ENV, 'K', 'v')
                self.assertIs(raised.exception, error)
                self.assertIs(raised.exception.retryable, False)
                self.assertEqual(api.put_environment_variables.call_count, 1)
        self.sleep.assert_not_called()

    def test_other_errors_are_not_retried(self):
        for error in (
            AmplifyError('boom'),
            ValidationError('bad key'),
            RuntimeError('unexpected'),
        ):
            with self.subTest(type(error).__name__):
                api, backend = self._set([error])
                with self.assertRaises(type(error)):
                    backend.set_variable(_ENV, 'K', 'v')
                self.assertEqual(api.put_environment_variables.call_count, 1)
        self.sleep.assert_not_called()

    def test_a_retry_that_hits_another_error_raises_that_error(self):
        api, backend = self._set([_conflict(), AmplifyError('gone')])
        with self.assertRaises(AmplifyError) as raised:
            backend.set_variable(_ENV, 'K', 'v')
        self.assertEqual(str(raised.exception), 'gone')
        self.assertEqual(api.put_environment_variables.call_count, 2)

    def test_the_real_translated_error_is_the_one_that_is_retried(self):
        # Through the real API client, from the botocore error the service
        # sends, so the match is on the message the CLI actually sees.
        api = AmplifyApiClient(MagicMock())
        conflict = ClientError(
            {
                'Error': {
                    'Code': 'ConflictException',
                    'Message': _MODIFIED_CONCURRENTLY,
                },
                'ResponseMetadata': {'HTTPStatusCode': 409},
            },
            'PutEnvironmentVariables',
        )
        api._client.put_environment_variables = MagicMock(
            side_effect=[conflict, conflict, {'EnvironmentVariables': []}]
        )
        backend = _make_backend(api)
        backend.set_variable(_ENV, 'K', 'v')
        self.assertEqual(api._client.put_environment_variables.call_count, 3)

    def test_the_real_translated_error_for_another_conflict_is_not(self):
        api = AmplifyApiClient(MagicMock())
        other = ClientError(
            {
                'Error': {
                    'Code': 'ConflictException',
                    'Message': "Environment 'preview' is being deleted.",
                },
                'ResponseMetadata': {'HTTPStatusCode': 409},
            },
            'PutEnvironmentVariables',
        )
        api._client.put_environment_variables = MagicMock(side_effect=other)
        backend = _make_backend(api)
        with self.assertRaises(AmplifyResourceConflictError) as raised:
            backend.set_variable(_ENV, 'K', 'v')
        self.assertIs(raised.exception.retryable, False)
        self.assertEqual(api._client.put_environment_variables.call_count, 1)

    def test_unset_is_retried_through_the_real_delete_wrapper(self):
        # The delete wrapper words its errors differently from the put one;
        # the match is on the service's message, which both keep.
        api = AmplifyApiClient(MagicMock())
        conflict = ClientError(
            {
                'Error': {
                    'Code': 'ConflictException',
                    'Message': _MODIFIED_CONCURRENTLY,
                },
                'ResponseMetadata': {'HTTPStatusCode': 409},
            },
            'DeleteEnvironmentVariables',
        )
        api._client.delete_environment_variables = MagicMock(
            side_effect=[conflict, conflict, {}]
        )
        backend = _make_backend(api)
        backend.unset_variable(_ENV, 'K')
        self.assertEqual(
            api._client.delete_environment_variables.call_count, 3
        )


#: Every write to an environment's variables: its name, the API call it makes
#: and how to run it. They take one record under one lock, so they lose the
#: same race.
_WRITES = (
    (
        'set',
        'put_environment_variables',
        lambda b: b.set_variable(_ENV, 'K', 'v'),
    ),
    (
        'unset',
        'delete_environment_variables',
        lambda b: b.unset_variable(_ENV, 'K'),
    ),
    (
        'upload',
        'put_environment_variables',
        lambda b: b.bulk_upload_variables(
            _ENV, [{'Key': 'K', 'Value': 'v', 'Type': 'PLAINTEXT'}]
        ),
    ),
)


class TestEveryWriteRetriesAConcurrentWrite(unittest.TestCase):
    """Set, unset and upload write the environment's one variables record,
    so parallel callers of any of them lose the same race."""

    def setUp(self):
        sleep = patch(f'{_BACKEND}.time.sleep')
        uniform = patch(
            f'{_BACKEND}.random.uniform', side_effect=lambda low, high: high
        )
        self.sleep = sleep.start()
        uniform.start()
        self.addCleanup(sleep.stop)
        self.addCleanup(uniform.stop)

    def _backend(self, method, outcomes):
        api = MagicMock()
        getattr(api, method).side_effect = outcomes
        return api, _make_backend(api)

    def test_a_lost_race_is_retried_with_the_same_write(self):
        for name, method, run in _WRITES:
            with self.subTest(name):
                self.sleep.reset_mock()
                api, backend = self._backend(method, [_conflict(), None])
                run(backend)
                calls = getattr(api, method).call_args_list
                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[0], calls[1])
                self.assertEqual(self.sleep.call_count, 1)

    def test_it_gives_up_with_a_retryable_conflict_that_says_it_retried(self):
        for name, method, run in _WRITES:
            with self.subTest(name):
                api, backend = self._backend(
                    method, [_conflict() for _ in range(4)]
                )
                with self.assertRaises(AmplifyResourceConflictError) as raised:
                    run(backend)
                self.assertEqual(getattr(api, method).call_count, 4)
                self.assertIs(raised.exception.retryable, True)
                self.assertIn(
                    'already retried this write 3 times', raised.exception.hint
                )

    def test_other_conflicts_are_not_retried_or_marked_retryable(self):
        for name, method, run in _WRITES:
            with self.subTest(name):
                self.sleep.reset_mock()
                error = _conflict("Environment 'preview' is being deleted.")
                api, backend = self._backend(method, [error])
                with self.assertRaises(AmplifyResourceConflictError) as raised:
                    run(backend)
                self.assertIs(raised.exception, error)
                self.assertIs(raised.exception.retryable, False)
                self.assertEqual(getattr(api, method).call_count, 1)
                self.sleep.assert_not_called()


class TestUnsetVariable(unittest.TestCase):
    def test_unset_calls_delete_with_single_element_keys_list(self):
        api = MagicMock()
        backend = _make_backend(api)

        backend.unset_variable(_ENV, 'OLD_KEY')

        api.delete_environment_variables.assert_called_once_with(
            _APP,
            _ENV,
            ['OLD_KEY'],
        )

    def test_unset_propagates_404_amplify_error(self):
        api = MagicMock()
        api.delete_environment_variables.side_effect = AmplifyError(
            "The following environment variables for environment "
            "'preview' do not exist: OLD_KEY. No changes made."
        )
        backend = _make_backend(api)

        with self.assertRaises(AmplifyError) as ctx:
            backend.unset_variable(_ENV, 'OLD_KEY')

        self.assertIn('No changes made', str(ctx.exception))


class TestBulkUploadVariables(unittest.TestCase):
    """``bulk_upload_variables`` issues a single merge/upsert PUT.

    The wire's ``PutEnvironmentVariables`` is merge/upsert keyed by
    Variable Key -- it adds or replaces the submitted Keys, but
    Keys that exist in the env and are NOT in the request body are
    LEFT UNCHANGED. Full-collection replacement (the user-visible
    contract of ``amplifygen3 var upload``) is composed by the upload
    command via a preceding :meth:`delete_missing_variables` call;
    this method only handles the PUT half of that composition.
    """

    def test_bulk_upload_translates_to_envvar_input_shape(self):
        api = MagicMock()
        backend = _make_backend(api)
        variables = [
            {
                'Key': 'A',
                'Value': '1',
                'Type': 'PLAINTEXT',
                'Comment': 'note',
            },
            {
                'Key': 'B',
                'Value': 'secret-value',
                'Type': 'SENSITIVE',
                'Comment': None,
            },
        ]

        backend.bulk_upload_variables(_ENV, variables)

        api.put_environment_variables.assert_called_once()
        proj, env, payload = api.put_environment_variables.call_args.args
        self.assertEqual(proj, _APP)
        self.assertEqual(env, _ENV)
        self.assertEqual(
            payload,
            [
                {
                    'Key': 'A',
                    'Value': '1',
                    'Type': 'PLAINTEXT',
                    'Comment': 'note',
                },
                {
                    # ``Comment`` is None -> field omitted from the
                    # wire payload.
                    'Key': 'B',
                    'Value': 'secret-value',
                    'Type': 'SENSITIVE',
                },
            ],
        )

    def test_bulk_upload_defaults_missing_type_to_plaintext(self):
        api = MagicMock()
        backend = _make_backend(api)

        backend.bulk_upload_variables(
            _ENV,
            [{'Key': 'A', 'Value': '1'}],
        )

        _, _, payload = api.put_environment_variables.call_args.args
        self.assertEqual(payload[0]['Type'], 'PLAINTEXT')


class TestDeleteMissingVariables(unittest.TestCase):
    """``delete_missing_variables`` removes the diff against
    ``keep_keys``.

    The wire's ``PutEnvironmentVariables`` is merge/upsert, so the
    upload flow needs an explicit DELETE for any Key that exists in
    the env but is absent from the upload. This helper lists the
    env, computes the diff, and issues the DELETE only when there
    is something to delete (the Smithy ``@length(min: 1)``
    constraint on the DELETE ``Keys`` list means an empty DELETE
    cannot be sent -- the helper handles that as a no-op so the
    caller does not need to special-case it).
    """

    def test_delete_missing_skips_wire_call_when_diff_is_empty(self):
        api = MagicMock()
        api.list_environment_variables.return_value = [
            {'Key': 'A', 'Value': '1', 'Type': 'PLAINTEXT'},
            {'Key': 'B', 'Value': '2', 'Type': 'PLAINTEXT'},
        ]
        backend = _make_backend(api)

        removed = backend.delete_missing_variables(
            _ENV,
            keep_keys={'A', 'B', 'C'},
        )

        self.assertEqual(removed, [])
        api.delete_environment_variables.assert_not_called()

    def test_delete_missing_removes_keys_not_in_keep_set(self):
        api = MagicMock()
        api.list_environment_variables.return_value = [
            {'Key': 'KEEP', 'Value': '1', 'Type': 'PLAINTEXT'},
            {'Key': 'STALE', 'Value': '2', 'Type': 'PLAINTEXT'},
            {'Key': 'ALSO_STALE', 'Type': 'SENSITIVE'},
        ]
        backend = _make_backend(api)

        removed = backend.delete_missing_variables(
            _ENV,
            keep_keys={'KEEP', 'NEW_FROM_FILE'},
        )

        self.assertEqual(set(removed), {'STALE', 'ALSO_STALE'})
        api.delete_environment_variables.assert_called_once()
        proj, env, keys = api.delete_environment_variables.call_args.args
        self.assertEqual(proj, _APP)
        self.assertEqual(env, _ENV)
        self.assertEqual(set(keys), {'STALE', 'ALSO_STALE'})

    def test_delete_missing_handles_empty_env(self):
        # Edge case: env is already empty. Nothing to delete; no
        # wire call.
        api = MagicMock()
        api.list_environment_variables.return_value = []
        backend = _make_backend(api)

        removed = backend.delete_missing_variables(
            _ENV,
            keep_keys={'NEW_FROM_FILE'},
        )

        self.assertEqual(removed, [])
        api.delete_environment_variables.assert_not_called()

    def test_delete_missing_preserves_list_call_count(self):
        # The helper performs exactly one LIST + at most one
        # DELETE per invocation; pin both call counts so an
        # accidental double-LIST regression would fail.
        api = MagicMock()
        api.list_environment_variables.return_value = [
            {'Key': 'STALE', 'Value': '1', 'Type': 'PLAINTEXT'},
        ]
        backend = _make_backend(api)

        backend.delete_missing_variables(_ENV, keep_keys=set())

        api.list_environment_variables.assert_called_once()
        api.delete_environment_variables.assert_called_once()


class TestListIntegrationVariables(unittest.TestCase):
    def test_list_integration_variables_passes_through(self):
        api = MagicMock()
        backend = _make_backend(api)
        expected = {
            'DATABASE_HOST': {
                'Key': 'DATABASE_HOST',
                'IntegrationName': 'rds',
                'IntegrationId': 'int-1',
            },
        }

        with patch(
            'awscli.customizations.amplifygen3.var.backend.'
            'compute_integration_variables',
            return_value=expected,
        ) as mocked:
            result = backend.list_integration_variables(_ENV)

        self.assertEqual(result, expected)
        mocked.assert_called_once_with(
            api,
            _APP,
            _EXPECTED_ENV_ARN,
        )

    def test_list_integration_variables_propagates_amplify_error(self):
        api = MagicMock()
        backend = _make_backend(api)
        with patch(
            'awscli.customizations.amplifygen3.var.backend.'
            'compute_integration_variables',
            side_effect=AmplifyError('Authentication failed: bad token'),
        ):
            with self.assertRaises(AmplifyError) as ctx:
                backend.list_integration_variables(_ENV)
        self.assertIn('Authentication failed', str(ctx.exception))

    def test_list_integration_variables_requires_region_and_account(self):
        # Leaf commands that build the backend without region /
        # account_id (download, get, list, unset) must not be able
        # to silently produce a malformed ARN -- a missing field
        # is a programmer error, not a user-recoverable one.
        backend = VariableBackend(MagicMock(), _APP)
        with self.assertRaises(ValueError):
            backend.list_integration_variables(_ENV)


if __name__ == '__main__':
    unittest.main()
