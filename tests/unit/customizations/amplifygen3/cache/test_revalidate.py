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
"""Command-level tests for ``aws amplifygen3 cache revalidate``.

These tests drive :class:`RevalidateCommand` *directly* (constructing it
with a mocked botocore session and invoking ``_run_main``) rather than
through the full CLI driver. ``create_clidriver()`` segfaults in this
environment inside the telemetry/sqlite native path — the same crash
that affects the existing driver-based ``env`` / ``domain`` help tests —
so every scenario here exercises the real command object and the real
:class:`~awscli.customizations.amplifygen3.base.AmplifyBaseCommand._run_main`
error/interrupt envelope while patching only the command's collaborators
at their point of use in
``awscli.customizations.amplifygen3.cache.revalidate``:

* ``AmplifyApiClient``        — the data-plane client (mocked; call-counted)
* ``resolve_app_name``  — app resolution (stubbed)
* ``validate_aws_credentials`` — the STS credential check (stubbed)
* ``DeploymentResolver``    — target-deployment resolution (mocked; its
  internals are property-tested in ``cache/test_utils.py``)

``validate_cache_tags``, ``validate_expiration_period``,
``build_cache_request`` and ``render_submission_confirmation`` run for
real so the fixed fail-fast validation order and the request mapping are
genuinely exercised.

Coverage:

* Command-to-operation routing (revalidate_cache, never
  purge_cache).
* Successful submission confirms the deployment id.
* Error-output discipline (command level),
  credential abort before any data-plane call, and service error
  → RC 1.
* Example scenarios — default ``preview``, RC 0 on a mocked 202,
  submit-only/no-waiter, ``-e`` alias parsing, SIGINT → RC 130.
* ``--expiration-period`` pass-through / omission / rejection and its
  presence in the arg table.
"""

import argparse
import io
import itertools
import json
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.cache.revalidate import (
    RevalidateCommand,
)
from awscli.customizations.amplifygen3.exceptions import (
    AuthError,
    AmplifyError,
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)

_MODULE = 'awscli.customizations.amplifygen3.cache.revalidate'

# A 202-style echo response (the service returns 202 and echoes the
# request; the CLI confirms *submission*, not per-entry completion).
_ECHO_202 = {
    'AppName': 'my-app',
    'EnvironmentName': 'preview',
    'DeploymentId': 'a1b2c3d4e5',
    'CacheTags': ['tag-a'],
}


# ---------------------------------------------------------------------------
# Fixed example inputs (replacing the former Hypothesis generators)
# ---------------------------------------------------------------------------

# Valid deployment ids: exactly 10 lowercase alphanumerics.
_EXAMPLE_IDS = ['a1b2c3d4e5', 'abcdefghij', '0123456789', 'zzzzzzzzzz']

# Valid cache-tag lists: 1..5 tags, each non-empty after stripping.
_EXAMPLE_TAG_LISTS = [
    ['tag-a'],
    ['tag-a', 'tag-b'],
    ['home', 'blog', 'about'],
]

# Valid expiration periods: 0 and positive ints. 0 must be forwarded, not
# dropped as falsy.
_EXAMPLE_VALID_EXPIRATIONS = [0, 1, 42, 3600, 10**9]

# Invalid expiration periods: negatives, a non-integral float, and
# non-numeric strings. ``validate_expiration_period`` must reject each.
_EXAMPLE_INVALID_EXPIRATIONS = [-1, -100, 1.5, 'abc', 'xyz']

# The five contract errors, already translated to the AmplifyError hierarchy
# (this is what AmplifyApiClient.revalidate_cache raises after
# ``_translate_cache_error``).
_WIRE_ERRORS = [
    ValidationError('BadRequestException: invalid request'),
    AmplifyError('Authentication failed: access denied'),
    AmplifyResourceNotFoundError("deployment 'a1b2c3d4e5' not found"),
    AmplifyError('Throttled: slow down'),
    AmplifyError('Internal error; try again in a moment.'),
]


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


def _make_session():
    session = MagicMock()
    session.user_agent_extra = ''
    return session


def _make_parsed_args(
    deployment_id=None,
    app=None,
    env='preview',
    tag=None,
    expiration_period=None,
):
    """Build the ``parsed_args`` namespace the command reads.

    ``tag`` defaults to a single valid tag so the real
    ``validate_cache_tags`` (which runs first) passes on the success
    paths; pass ``tag=[]`` to exercise the tag-validation failure path.
    """
    ns = argparse.Namespace()
    ns.deployment_id = deployment_id
    ns.app = app
    ns.env = env
    ns.tag = list(tag) if tag is not None else ['tag-a']
    ns.expiration_period = expiration_period
    return ns


def _make_parsed_globals(region='us-east-1', endpoint_url=None, output=None):
    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = endpoint_url
    pg.output = output
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    pg.query = None
    pg.color = 'off'
    return pg


class _Result:
    def __init__(self, rc, stdout, stderr, client_cls, api, resolver):
        self.rc = rc
        self.stdout = stdout
        self.stderr = stderr
        self.client_cls = client_cls
        self.api = api
        self.resolver = resolver


def _run(
    parsed_args=None,
    parsed_globals=None,
    resolved_app='my-app',
    resolved_deployment_id='a1b2c3d4e5',
    resolve_side_effect=None,
    credentials_side_effect=None,
    revalidate_side_effect=None,
    revalidate_return=None,
):
    """Drive ``RevalidateCommand._run_main`` with patched collaborators.

    ``DeploymentResolver`` is mocked (its internals are property-tested in
    ``cache/test_utils.py``); its ``resolve`` returns
    ``resolved_deployment_id`` unless ``resolve_side_effect`` is given.
    """
    cmd = RevalidateCommand(_make_session())
    parsed_args = (
        parsed_args if parsed_args is not None else _make_parsed_args()
    )
    parsed_globals = parsed_globals or _make_parsed_globals()

    with (
        patch(f'{_MODULE}.AmplifyApiClient') as mock_client_cls,
        patch(f'{_MODULE}.resolve_app_name', return_value=resolved_app),
        patch(f'{_MODULE}.validate_aws_credentials') as mock_creds,
        patch(f'{_MODULE}.DeploymentResolver') as mock_resolver_cls,
    ):
        api = mock_client_cls.return_value
        resolver = mock_resolver_cls.return_value

        if credentials_side_effect is not None:
            mock_creds.side_effect = credentials_side_effect

        if resolve_side_effect is not None:
            resolver.resolve.side_effect = resolve_side_effect
        else:
            resolver.resolve.return_value = resolved_deployment_id

        if revalidate_side_effect is not None:
            api.revalidate_cache.side_effect = revalidate_side_effect
        else:
            api.revalidate_cache.return_value = (
                revalidate_return
                if revalidate_return is not None
                else dict(_ECHO_202)
            )

        stdout, stderr = io.StringIO(), io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd._run_main(parsed_args, parsed_globals)

    return _Result(
        rc,
        stdout.getvalue(),
        stderr.getvalue(),
        mock_client_cls,
        api,
        resolver,
    )


def _parse_argv(*argv):
    """Parse ``argv`` through the command's real argument table."""
    cmd = RevalidateCommand(_make_session())
    parser = argparse.ArgumentParser()
    for arg in cmd.arg_table.values():
        arg.add_to_parser(parser)
    return parser.parse_args(list(argv))


# ===========================================================================
# Command-to-operation routing
# ===========================================================================


class TestRoutingProperty(unittest.TestCase):
    # For any valid invocation, revalidate invokes exactly the
    # StartCacheRevalidation operation (via
    # AmplifyApiClient.revalidate_cache) and never ResetCache.
    def test_revalidate_calls_revalidate_cache_never_purge(self):
        for tags, deployment_id, resolved_id in itertools.product(
            _EXAMPLE_TAG_LISTS,
            [None, 'abcdefghij'],
            _EXAMPLE_IDS,
        ):
            with self.subTest(
                tags=tags,
                deployment_id=deployment_id,
                resolved_id=resolved_id,
            ):
                args = _make_parsed_args(deployment_id=deployment_id, tag=tags)
                result = _run(
                    parsed_args=args, resolved_deployment_id=resolved_id
                )

                self.assertEqual(result.rc, 0)
                result.api.revalidate_cache.assert_called_once()
                result.api.purge_cache.assert_not_called()


# ===========================================================================
# Successful submission confirms the deployment id
# ===========================================================================


class TestSuccessConfirmationProperty(unittest.TestCase):
    # For any valid invocation whose data-plane call succeeds, the
    # command writes a confirmation to stdout that contains the resolved
    # deployment id and returns exit code 0.
    def test_stdout_contains_resolved_id_and_rc_zero(self):
        for tags, resolved_id in itertools.product(
            _EXAMPLE_TAG_LISTS,
            _EXAMPLE_IDS,
        ):
            with self.subTest(tags=tags, resolved_id=resolved_id):
                args = _make_parsed_args(tag=tags)
                result = _run(
                    parsed_args=args, resolved_deployment_id=resolved_id
                )

                self.assertEqual(result.rc, 0)
                self.assertIn(resolved_id, result.stdout)
                self.assertEqual(result.stderr, '')


# ===========================================================================
# Error output, credential abort and service errors (command level)
# ===========================================================================


class TestErrorOutputDisciplineProperty(unittest.TestCase):
    # For any invocation that fails for any reason (validation,
    # resolution, credentials, or wire error), the command writes nothing
    # to stdout, writes a non-empty message to stderr, and returns a
    # non-zero exit code.
    def test_failure_writes_only_stderr_and_nonzero_rc(self):
        for kind in ('validation', 'resolution', 'credential', 'wire'):
            with self.subTest(kind=kind):
                if kind == 'validation':
                    # Empty tag list fails the real validate_cache_tags
                    # first.
                    result = _run(parsed_args=_make_parsed_args(tag=[]))
                elif kind == 'resolution':
                    result = _run(
                        resolve_side_effect=AmplifyError(
                            "No active deployment found for environment "
                            "'preview'."
                        )
                    )
                elif kind == 'credential':
                    result = _run(
                        credentials_side_effect=AuthError(
                            'AWS credentials not found.'
                        )
                    )
                else:  # wire error from the data-plane call
                    result = _run(
                        revalidate_side_effect=AmplifyError('Internal error.')
                    )

                self.assertEqual(result.stdout, '')
                self.assertNotEqual(result.stderr.strip(), '')
                self.assertNotEqual(result.rc, 0)


class TestCredentialAbortProperty(unittest.TestCase):
    # For any credential failure surfaced by validate_aws_credentials,
    # the command aborts before constructing or sending any data-plane
    # request, returns exit code 1, and emits a credential error to
    # stderr.
    def test_credential_failure_makes_no_data_plane_call(self):
        for tags in _EXAMPLE_TAG_LISTS:
            with self.subTest(tags=tags):
                result = _run(
                    parsed_args=_make_parsed_args(tag=tags),
                    credentials_side_effect=AuthError(
                        'AWS credentials not found. Configure credentials.'
                    ),
                )

                self.assertEqual(result.rc, CONFIGURATION_ERROR_RC)
                self.assertEqual(result.api.revalidate_cache.call_count, 0)
                # The client is never even constructed before credentials
                # pass.
                result.client_cls.assert_not_called()
                self.assertNotEqual(result.stderr.strip(), '')
                self.assertEqual(result.stdout, '')


class TestServiceErrorProperty(unittest.TestCase):
    # For any of the five wire errors returned by the data-plane call,
    # the command issues exactly one submit-only data-plane call, maps
    # the error to the AmplifyError hierarchy, returns that error's own
    # exit code, and only to stderr.
    def test_wire_error_maps_to_its_own_rc_single_call(self):
        for err, tags in itertools.product(
            _WIRE_ERRORS,
            _EXAMPLE_TAG_LISTS,
        ):
            with self.subTest(err=err, tags=tags):
                result = _run(
                    parsed_args=_make_parsed_args(tag=tags),
                    revalidate_side_effect=err,
                )

                self.assertEqual(result.rc, err.exit_code)
                # Exactly one submit-only data-plane call (no
                # waiter/poll/retry).
                self.assertEqual(result.api.revalidate_cache.call_count, 1)
                self.assertNotEqual(result.stderr.strip(), '')
                self.assertEqual(result.stdout, '')


# ===========================================================================
# 6.5 — example scenarios
# ===========================================================================


class TestRevalidateExampleScenarios(unittest.TestCase):
    def test_default_env_is_preview_when_omitted(self):
        # --env defaults to 'preview' in the arg table.
        ns = _parse_argv()
        self.assertEqual(ns.env, 'preview')

    def test_default_preview_flows_into_request(self):
        # When --env is omitted the request targets 'preview'.
        result = _run(parsed_args=_make_parsed_args(env='preview'))
        self.assertEqual(result.rc, 0)
        _, kwargs = result.api.revalidate_cache.call_args
        self.assertEqual(kwargs['environment'], 'preview')

    def test_success_rc_zero_on_mocked_202(self):
        # A mocked 202 echo yields RC 0.
        result = _run(revalidate_return=dict(_ECHO_202))
        self.assertEqual(result.rc, 0)
        self.assertEqual(result.stderr, '')

    def test_submit_only_single_call_no_waiter(self):
        # Exactly one submit-only data-plane call; no purge, no
        # repeated poll/mutation.
        result = _run()
        self.assertEqual(result.rc, 0)
        self.assertEqual(result.api.revalidate_cache.call_count, 1)
        result.api.purge_cache.assert_not_called()

    def test_e_alias_parses_to_env(self):
        # -e is an alias for --env.
        ns = _parse_argv('-e', 'production')
        self.assertEqual(ns.env, 'production')

    def test_long_env_flag_parses_to_env(self):
        ns = _parse_argv('--env', 'staging')
        self.assertEqual(ns.env, 'staging')

    def test_sigint_returns_rc_130_with_interrupt_message(self):
        # SIGINT → RC 130 with the revalidate interrupt message.
        #
        # The real SIGINT path can only be reached through the CLI driver,
        # which segfaults here, so we assert the base command's interrupt
        # envelope directly: a collaborator on the execution path
        # (validate_aws_credentials) raising KeyboardInterrupt drives the
        # exact same AmplifyBaseCommand._run_main handling a real ^C would.
        result = _run(credentials_side_effect=KeyboardInterrupt())
        self.assertEqual(result.rc, 130)
        self.assertIn('Revalidate interrupted.', result.stderr)
        self.assertEqual(result.stdout, '')

    def test_interrupt_message_class_attribute(self):
        self.assertEqual(
            RevalidateCommand.INTERRUPT_MESSAGE, 'Revalidate interrupted.'
        )
        self.assertEqual(RevalidateCommand.INTERRUPT_EXIT_CODE, 130)


# ===========================================================================
# 6.6 — --expiration-period behavior
# ===========================================================================


class TestExpirationPeriodArgTable(unittest.TestCase):
    def test_expiration_period_present_in_arg_table(self):
        # Revalidate documents/exposes --expiration-period.
        arg_table = RevalidateCommand(_make_session())._build_arg_table()
        self.assertIn('expiration-period', arg_table)
        self.assertEqual(
            arg_table['expiration-period'].cli_name, '--expiration-period'
        )

    def test_expiration_period_is_accepted_by_the_parser(self):
        # The raw argparse layer records the option value as-is (the
        # integer coercion is applied by validate_expiration_period);
        # assert only that the option is accepted and captured.
        ns = _parse_argv('--expiration-period', '42')
        self.assertEqual(ns.expiration_period, '42')

    def test_expiration_period_has_no_argument_model(self):
        arg = RevalidateCommand(_make_session()).arg_table['expiration-period']
        self.assertIsNone(arg.argument_model)
        self.assertEqual(arg.cli_type_name, 'integer')


class TestExpirationPeriodPassThrough(unittest.TestCase):
    def test_omitted_expiration_absent_from_request(self):
        # When omitted, expiration_period is left off the request.
        result = _run(parsed_args=_make_parsed_args(expiration_period=None))
        self.assertEqual(result.rc, 0)
        _, kwargs = result.api.revalidate_cache.call_args
        self.assertNotIn('expiration_period', kwargs)

    # For any non-negative integer supplied via --expiration-period, the
    # constructed StartCacheRevalidation request includes an
    # expiration_period equal to that value.
    def test_valid_expiration_passed_through_as_expiration_period(self):
        for period, tags in itertools.product(
            _EXAMPLE_VALID_EXPIRATIONS,
            _EXAMPLE_TAG_LISTS,
        ):
            with self.subTest(period=period, tags=tags):
                args = _make_parsed_args(tag=tags, expiration_period=period)
                result = _run(parsed_args=args)

                self.assertEqual(result.rc, 0)
                _, kwargs = result.api.revalidate_cache.call_args
                self.assertIn('expiration_period', kwargs)
                self.assertEqual(kwargs['expiration_period'], period)

    def test_zero_expiration_is_included(self):
        # 0 is a valid non-negative integer and must be forwarded, not
        # dropped as falsy.
        result = _run(parsed_args=_make_parsed_args(expiration_period=0))
        self.assertEqual(result.rc, 0)
        _, kwargs = result.api.revalidate_cache.call_args
        self.assertIn('expiration_period', kwargs)
        self.assertEqual(kwargs['expiration_period'], 0)


class TestInvalidExpirationRejected(unittest.TestCase):
    # For any invalid value (negative, non-numeric, or fractional), the
    # invocation is rejected with RC 1 and no StartCacheRevalidation
    # data-plane call is issued.
    def test_invalid_expiration_rejected_no_data_plane_call(self):
        for bad, tags in itertools.product(
            _EXAMPLE_INVALID_EXPIRATIONS,
            _EXAMPLE_TAG_LISTS,
        ):
            with self.subTest(bad=bad, tags=tags):
                args = _make_parsed_args(tag=tags, expiration_period=bad)
                result = _run(parsed_args=args)

                self.assertEqual(result.rc, PARAM_VALIDATION_ERROR_RC)
                self.assertEqual(result.api.revalidate_cache.call_count, 0)
                # Rejected before the client is constructed.
                result.client_cls.assert_not_called()
                self.assertNotEqual(result.stderr.strip(), '')
                self.assertEqual(result.stdout, '')


def _call(argv):
    """Drive the command from raw argv through ``BasicCommand.__call__``.

    Unlike ``_run``, this goes through the arg-table parsing and
    argument-unpacking step, so it catches conversions applied before
    ``_run_main`` sees the value.
    """
    session = _make_session()
    session.emit_first_non_none_response.return_value = None
    cmd = RevalidateCommand(session)
    with (
        patch(f'{_MODULE}.AmplifyApiClient') as mock_client_cls,
        patch(f'{_MODULE}.resolve_app_name', return_value='my-app'),
        patch(f'{_MODULE}.validate_aws_credentials'),
        patch(f'{_MODULE}.DeploymentResolver') as mock_resolver_cls,
    ):
        api = mock_client_cls.return_value
        api.revalidate_cache.return_value = dict(_ECHO_202)
        mock_resolver_cls.return_value.resolve.return_value = 'a1b2c3d4e5'
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd(list(argv), _make_parsed_globals())
    return _Result(
        rc,
        stdout.getvalue(),
        stderr.getvalue(),
        mock_client_cls,
        api,
        mock_resolver_cls.return_value,
    )


class TestExpirationPeriodFromCommandLine(unittest.TestCase):
    # Values typed on the command line reach validate_expiration_period
    # as strings, so non-integers get the CLI's own message and RC 252
    # instead of a raw int() error.
    def test_non_integer_value_gets_the_cli_message(self):
        for bad in ('1.5', 'abc', '1e3', ''):
            with self.subTest(bad=bad):
                result = _call(['--tag', 'posts', '--expiration-period', bad])

                self.assertEqual(result.rc, PARAM_VALIDATION_ERROR_RC)
                self.assertIn(
                    '--expiration-period must be a non-negative integer',
                    result.stderr,
                )
                self.assertIn(repr(bad), result.stderr)
                self.assertNotIn('invalid literal', result.stderr)
                result.client_cls.assert_not_called()
                self.assertEqual(result.stdout, '')

    def test_negative_value_gets_the_cli_message(self):
        result = _call(['--tag', 'posts', '--expiration-period', '-1'])

        self.assertEqual(result.rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(
            '--expiration-period must be a non-negative integer',
            result.stderr,
        )
        result.client_cls.assert_not_called()

    def test_integer_value_is_forwarded_as_int(self):
        for raw, expected in (('0', 0), ('42', 42), ('31536000', 31536000)):
            with self.subTest(raw=raw):
                result = _call(['--tag', 'posts', '--expiration-period', raw])

                self.assertEqual(result.rc, 0)
                _, kwargs = result.api.revalidate_cache.call_args
                self.assertEqual(kwargs['expiration_period'], expected)
                self.assertIsInstance(kwargs['expiration_period'], int)

    def test_omitted_value_is_left_off_the_request(self):
        result = _call(['--tag', 'posts'])

        self.assertEqual(result.rc, 0)
        _, kwargs = result.api.revalidate_cache.call_args
        self.assertNotIn('expiration_period', kwargs)


if __name__ == '__main__':
    unittest.main()


class TestRevalidateStructuredOutput(unittest.TestCase):
    """``--output`` / ``--query`` print the submitted request as one
    document instead of the submission line."""

    def test_json_document_names_what_was_submitted(self):
        result = _run(
            _make_parsed_args(tag=['products']),
            _make_parsed_globals(output='json'),
        )
        self.assertEqual(result.rc, 0)
        self.assertEqual(
            json.loads(result.stdout),
            {
                'AppName': 'my-app',
                'EnvironmentName': 'preview',
                'DeploymentId': 'a1b2c3d4e5',
                'CacheTags': ['products'],
            },
        )
        self.assertNotIn('submitted for deployment', result.stdout)

    def test_json_document_carries_the_expiration_period_when_sent(self):
        result = _run(
            _make_parsed_args(tag=['products'], expiration_period='60'),
            _make_parsed_globals(output='json'),
        )
        self.assertEqual(result.rc, 0)
        self.assertEqual(
            json.loads(result.stdout)['ExpirationPeriodSeconds'],
            60,
        )
