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
"""Command-level test suite for ``aws amplifygen3 cache purge`` (tasks 5.2-5.6).

These tests drive :class:`PurgeCommand` *directly* rather than through the
full CLI driver. ``create_clidriver()`` segfaults in this environment inside
the telemetry/sqlite native layer (the same crash affects the existing
env/domain driver-based help tests), so every test here constructs
``PurgeCommand(session)`` with a mocked session and invokes
``cmd._run_main(parsed_args, parsed_globals)`` — the ``AmplifyBaseCommand``
method that wraps ``_execute`` with the RC / ``AmplifyError`` → stderr /
``KeyboardInterrupt`` → RC 130 handling. This is the same harness the
existing ``deploy`` / ``logs`` command unit tests use.

Collaborators are patched at their point of use inside
``awscli.customizations.amplifygen3.cache.purge``:

* ``AmplifyApiClient``          — replaced with a mock; ``purge_cache`` /
  ``revalidate_cache`` are the observable data-plane surface.
* ``resolve_app_name``    — returns a fixed resolved app.
* ``validate_aws_credentials``— no-op by default; raises to model a
  credential failure.
* ``DeploymentResolver``      — its ``.resolve`` returns the chosen target
  deployment id (or raises to model a resolution failure).

``validate_cache_tags``, ``build_cache_request`` and
``render_submission_confirmation`` are left real (pure logic) so the tests
exercise the genuine validation-order and confirmation behavior.

Where a behavior can only be reached through argument *parsing* (the ``-e``
alias, the default ``preview`` environment, and the unknown-option rejection
of ``--expiration-period``), the test builds an ``argparse`` parser from the
command's own ``arg_table`` and parses directly — the closest reliable level
that does not touch the segfaulting driver path.
"""

import argparse
import io
import itertools
import json
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.cache.purge import PurgeCommand
from awscli.customizations.amplifygen3.exceptions import (
    AuthError,
    AmplifyError,
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
)

_PATCH_ROOT = 'awscli.customizations.amplifygen3.cache.purge'


# ---------------------------------------------------------------------------
# Fixed example inputs (replacing the former Hypothesis strategies)
# ---------------------------------------------------------------------------

# Resolved 10-char [a-z0-9] deployment ids (the shape DeploymentResolver
# would return). Resolution itself is mocked, so these just feed the
# confirmation message / request builder.
_EXAMPLE_DEPLOYMENT_IDS = [
    'dep0abc123',
    'abcdefghij',
    '0123456789',
    'zzzzzzzzzz',
]

# Valid cache-tag lists: 1..8 non-empty, non-whitespace tags spanning mixed
# case, digits, and the ``-``/``_`` punctuation. ``validate_cache_tags`` is
# real, so each of these must pass it.
_EXAMPLE_TAG_LISTS = [
    ['home'],
    ['home', 'blog'],
    ['tag-1', 'tag_2', 'Tag3'],
    ['a' * 30],
    ['t1', 't2', 't3', 't4', 't5', 't6', 't7', 't8'],
]

# Tag inputs that violate the CacheTagList / CacheTag contract. Covers: zero
# tags (None and []), an empty-string tag, a whitespace-only tag, more than
# 128 tags, and a tag longer than 256 chars. ``validate_cache_tags`` must
# reject every one of these.
_EXAMPLE_INVALID_TAG_LISTS = [
    None,
    [],
    ['ok', ''],
    ['ok', '   '],
    ['t'] * 129,
    ['a' * 257],
]


# ---------------------------------------------------------------------------
# Test harness
# ---------------------------------------------------------------------------


def _make_parsed_args(
    tag=None,
    deployment_id=None,
    env='preview',
    app=None,
    config='amplify.jsonc',
):
    """Build a ``parsed_args`` namespace with the attributes ``_execute``
    reads: ``tag``, ``deployment_id``, ``env``, ``app``.

    A real ``argparse.Namespace`` is used (not a bare ``MagicMock``) so
    missing attributes fail loudly rather than returning truthy child
    mocks.
    """
    return argparse.Namespace(
        tag=tag,
        deployment_id=deployment_id,
        env=env,
        app=app,
        config=config,
    )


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


class _Result:
    def __init__(self, rc, stdout, stderr, api, resolver_cls, resolve):
        self.rc = rc
        self.stdout = stdout
        self.stderr = stderr
        self.api = api
        self.resolver_cls = resolver_cls
        self.resolve = resolve


def _run(
    parsed_args,
    parsed_globals=None,
    *,
    resolved_app='my-app',
    resolved_deployment_id='dep0abc123',
    resolve_side_effect=None,
    purge_return=None,
    purge_side_effect=None,
    creds_side_effect=None,
):
    """Run ``PurgeCommand._run_main`` with all collaborators mocked.

    Returns a :class:`_Result` capturing the exit code, captured stdout /
    stderr, and the key mocks (the api instance, the ``DeploymentResolver``
    class, and its ``resolve`` mock) for assertions.
    """
    cmd = PurgeCommand(MagicMock())
    parsed_globals = parsed_globals or _make_parsed_globals()

    # A 202-style accepted response echoing the request (per the contract).
    if purge_return is None:
        purge_return = {
            'AppName': resolved_app,
            'EnvironmentName': parsed_args.env,
            'DeploymentId': resolved_deployment_id,
            'CacheTags': list(parsed_args.tag or []),
        }

    with (
        patch(f'{_PATCH_ROOT}.AmplifyApiClient') as mock_api_cls,
        patch(
            f'{_PATCH_ROOT}.resolve_app_name',
            return_value=resolved_app,
        ),
        patch(
            f'{_PATCH_ROOT}.validate_aws_credentials',
            side_effect=creds_side_effect,
        ),
        patch(f'{_PATCH_ROOT}.DeploymentResolver') as mock_resolver_cls,
    ):
        api = mock_api_cls.return_value
        if purge_side_effect is not None:
            api.purge_cache.side_effect = purge_side_effect
        else:
            api.purge_cache.return_value = purge_return

        resolve = mock_resolver_cls.return_value.resolve
        if resolve_side_effect is not None:
            resolve.side_effect = resolve_side_effect
        else:
            resolve.return_value = resolved_deployment_id

        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            rc = cmd._run_main(parsed_args, parsed_globals)

    return _Result(
        rc,
        stdout.getvalue(),
        stderr.getvalue(),
        api,
        mock_resolver_cls,
        resolve,
    )


def _parse_purge_argv(*argv):
    """Parse ``argv`` through a parser built from ``PurgeCommand``'s own
    arg table — the reliable, driver-free way to exercise argument
    parsing (defaults, the ``-e`` alias, unknown-option rejection)."""
    cmd = PurgeCommand(MagicMock())
    parser = argparse.ArgumentParser(prog='purge')
    for arg in cmd.arg_table.values():
        arg.add_to_parser(parser)
    return parser.parse_args(list(argv))


def _assert_error_discipline(test, result):
    """Shared error-output assertion: nothing on stdout, a non-empty
    message on stderr, and a non-zero exit code."""
    test.assertNotEqual(result.rc, 0)
    test.assertEqual(result.stdout, '')
    test.assertTrue(result.stderr.strip())


# ===========================================================================
# Command-to-operation routing
# ===========================================================================


class TestPropertyRouting(unittest.TestCase):
    # purge invokes exactly the ResetCache operation (via
    # AmplifyApiClient.purge_cache) and never StartCacheRevalidation.

    def test_purge_calls_purge_cache_and_never_revalidate(self):
        for tags, dep_id in itertools.product(
            _EXAMPLE_TAG_LISTS,
            _EXAMPLE_DEPLOYMENT_IDS,
        ):
            with self.subTest(tags=tags, dep_id=dep_id):
                result = _run(
                    _make_parsed_args(tag=tags),
                    resolved_deployment_id=dep_id,
                )
                self.assertEqual(result.rc, 0)
                result.api.purge_cache.assert_called_once()
                result.api.revalidate_cache.assert_not_called()


# ===========================================================================
# Successful-submission confirmation
# ===========================================================================


class TestPropertySuccessConfirmation(unittest.TestCase):
    # A successful submission writes a confirmation to stdout naming the
    # resolved deployment id and returns exit code 0.

    def test_success_stdout_names_id_and_rc_zero(self):
        for tags, dep_id in itertools.product(
            _EXAMPLE_TAG_LISTS,
            _EXAMPLE_DEPLOYMENT_IDS,
        ):
            with self.subTest(tags=tags, dep_id=dep_id):
                result = _run(
                    _make_parsed_args(tag=tags),
                    resolved_deployment_id=dep_id,
                )
                self.assertEqual(result.rc, 0)
                self.assertIn(dep_id, result.stdout)
                self.assertEqual(result.stderr, '')


# ===========================================================================
# Error output, credential abort and service errors (command level)
# ===========================================================================


class TestPropertyErrorDiscipline(unittest.TestCase):
    # Any failing invocation writes nothing to stdout, writes a non-empty
    # message to stderr, and returns a non-zero exit code — across
    # validation, resolution, credential, and wire-error paths.

    def test_validation_failure_discipline(self):
        for bad_tags in _EXAMPLE_INVALID_TAG_LISTS:
            with self.subTest(bad_tags=bad_tags):
                result = _run(_make_parsed_args(tag=bad_tags))
                _assert_error_discipline(self, result)
                # A rejected invocation never reaches the data plane.
                result.api.purge_cache.assert_not_called()

    def test_resolution_not_found_discipline(self):
        for tags, dep_id in itertools.product(
            _EXAMPLE_TAG_LISTS,
            _EXAMPLE_DEPLOYMENT_IDS,
        ):
            with self.subTest(tags=tags, dep_id=dep_id):
                result = _run(
                    _make_parsed_args(tag=tags, deployment_id=dep_id),
                    resolve_side_effect=AmplifyResourceNotFoundError(
                        f"Deployment '{dep_id}' was not found."
                    ),
                )
                _assert_error_discipline(self, result)
                self.assertIn(dep_id, result.stderr)
                result.api.purge_cache.assert_not_called()

    def test_credential_failure_discipline(self):
        for tags in _EXAMPLE_TAG_LISTS:
            with self.subTest(tags=tags):
                result = _run(
                    _make_parsed_args(tag=tags),
                    creds_side_effect=AuthError('AWS credentials not found.'),
                )
                _assert_error_discipline(self, result)

    def test_wire_error_discipline(self):
        for tags in _EXAMPLE_TAG_LISTS:
            with self.subTest(tags=tags):
                result = _run(
                    _make_parsed_args(tag=tags),
                    purge_side_effect=AmplifyError(
                        'Internal error; try again.'
                    ),
                )
                _assert_error_discipline(self, result)


class TestPropertyCredentialAbort(unittest.TestCase):
    # A credential failure aborts before any data-plane call is made and
    # returns a non-zero exit code.

    def test_credential_failure_makes_no_data_plane_call(self):
        for tags in _EXAMPLE_TAG_LISTS:
            with self.subTest(tags=tags):
                result = _run(
                    _make_parsed_args(tag=tags),
                    creds_side_effect=AuthError(
                        'AWS credentials are invalid.'
                    ),
                )
                self.assertEqual(result.rc, CONFIGURATION_ERROR_RC)
                result.api.purge_cache.assert_not_called()
                result.api.revalidate_cache.assert_not_called()
                self.assertEqual(result.stdout, '')


class TestPropertyServiceErrorExitCode(unittest.TestCase):
    # An AmplifyError raised by purge_cache surfaces as exit code 1 with
    # the message on stderr only.

    def test_amplify_error_from_purge_cache_is_rc_1(self):
        for tags in _EXAMPLE_TAG_LISTS:
            with self.subTest(tags=tags):
                result = _run(
                    _make_parsed_args(tag=tags),
                    purge_side_effect=AmplifyError('Throttled.'),
                )
                self.assertEqual(result.rc, GENERAL_ERROR_RC)
                self.assertIn('Throttled.', result.stderr)
                self.assertEqual(result.stdout, '')
                # Exactly one submit-only data-plane call was attempted (no
                # waiter).
                self.assertEqual(result.api.purge_cache.call_count, 1)


# ===========================================================================
# Example scenarios
# ===========================================================================


class TestDefaultPreviewEnvironment(unittest.TestCase):
    """Default ``preview`` environment when ``--env`` is omitted."""

    def test_argparse_defaults_env_to_preview(self):
        ns = _parse_purge_argv('--tag', 'home')
        self.assertEqual(ns.env, 'preview')

    def test_execute_uses_preview_when_env_default(self):
        # The env the command threads into DeploymentResolver is the
        # argparse default 'preview'.
        result = _run(_make_parsed_args(tag=['home'], env='preview'))
        self.assertEqual(result.rc, 0)
        # DeploymentResolver(api, app, environment) — 3rd positional
        # arg is the environment.
        _, args, kwargs = result.resolver_cls.mock_calls[0]
        self.assertEqual(args[2], 'preview')


class TestSuccessExitCodeOn202(unittest.TestCase):
    """Success RC 0 on a mocked 202 response."""

    def test_rc_zero_on_accepted_response(self):
        result = _run(
            _make_parsed_args(tag=['home']),
            purge_return={
                'AppName': 'my-app',
                'EnvironmentName': 'preview',
                'DeploymentId': 'dep0abc123',
                'CacheTags': ['home'],
            },
        )
        self.assertEqual(result.rc, 0)
        self.assertEqual(result.stderr, '')


class TestSubmitOnlyNoWaiter(unittest.TestCase):
    """Submit-only structure: exactly one purge_cache call, no polling."""

    def test_purge_cache_called_exactly_once(self):
        result = _run(_make_parsed_args(tag=['home', 'blog']))
        self.assertEqual(result.rc, 0)
        self.assertEqual(result.api.purge_cache.call_count, 1)

    def test_no_waiter_or_poll_methods_invoked(self):
        result = _run(_make_parsed_args(tag=['home']))
        # The only data-plane method the command touches is purge_cache;
        # no waiter/get_deployment polling loop follows submission. (The
        # resolver is mocked, so any get_deployment lookups happen inside
        # it, not on this api mock after submission.)
        method_names = [c[0] for c in result.api.mock_calls if c[0]]
        self.assertEqual(
            [m for m in method_names if m == 'purge_cache'],
            ['purge_cache'],
        )
        self.assertNotIn('get_waiter', method_names)


class TestEnvShortAlias(unittest.TestCase):
    """``-e`` alias parses to the ``env`` dest."""

    def test_short_e_parses_to_env(self):
        ns = _parse_purge_argv('--tag', 'home', '-e', 'production')
        self.assertEqual(ns.env, 'production')

    def test_long_env_parses_to_env(self):
        ns = _parse_purge_argv('--tag', 'home', '--env', 'staging')
        self.assertEqual(ns.env, 'staging')


class TestSigintReturns130(unittest.TestCase):
    """SIGINT mid-execution → RC 130 and interrupt message to stderr.

    Modeled by raising ``KeyboardInterrupt`` from a collaborator during
    ``_execute``; ``AmplifyBaseCommand._run_main`` converts it to
    ``INTERRUPT_EXIT_CODE`` (130) and writes ``INTERRUPT_MESSAGE``.
    """

    def test_keyboard_interrupt_returns_130_and_message(self):
        result = _run(
            _make_parsed_args(tag=['home']),
            creds_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(result.rc, 130)
        self.assertIn('Purge interrupted.', result.stderr)
        self.assertEqual(result.stdout, '')

    def test_interrupt_during_resolution_returns_130(self):
        result = _run(
            _make_parsed_args(tag=['home']),
            resolve_side_effect=KeyboardInterrupt(),
        )
        self.assertEqual(result.rc, 130)
        self.assertEqual(result.rc, PurgeCommand.INTERRUPT_EXIT_CODE)


# ===========================================================================
# Purge does not expose --expiration-period
# ===========================================================================


class TestNoExpirationPeriodOnPurge(unittest.TestCase):
    def test_arg_table_has_no_expiration_period(self):
        cmd = PurgeCommand(MagicMock())
        self.assertNotIn('expiration-period', cmd.arg_table)
        self.assertNotIn(
            'expiration-period',
            cmd._build_arg_table(),
        )

    def test_supplying_expiration_period_is_unknown_option(self):
        # argparse exits with SystemExit(2) on an unrecognized option.
        with self.assertRaises(SystemExit) as ctx:
            _parse_purge_argv(
                '--tag',
                'home',
                '--expiration-period',
                '5',
            )
        self.assertNotEqual(ctx.exception.code, 0)


if __name__ == '__main__':
    unittest.main()


class TestPurgeStructuredOutput(unittest.TestCase):
    """``--output`` / ``--query`` print the submitted request as one
    document instead of the submission line."""

    def test_json_document_names_what_was_submitted(self):
        result = _run(
            _make_parsed_args(tag=['products', 'home']),
            _make_parsed_globals(output='json'),
        )
        self.assertEqual(result.rc, 0)
        self.assertEqual(
            json.loads(result.stdout),
            {
                'AppName': 'my-app',
                'EnvironmentName': 'preview',
                'DeploymentId': 'dep0abc123',
                'CacheTags': ['products', 'home'],
            },
        )
        self.assertNotIn('submitted for deployment', result.stdout)
        self.assertEqual(result.stderr, '')

    def test_query_selects_from_the_document(self):
        import jmespath

        globals_ = _make_parsed_globals(output='json')
        globals_.query = jmespath.compile('DeploymentId')
        result = _run(_make_parsed_args(tag=['products']), globals_)
        self.assertEqual(result.rc, 0)
        self.assertEqual(json.loads(result.stdout), 'dep0abc123')
