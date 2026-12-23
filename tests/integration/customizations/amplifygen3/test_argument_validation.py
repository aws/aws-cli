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
"""Integration tests for AmplifyGen3 argument validation.

These tests exercise the real argparser pipeline end-to-end through the
``aws`` CLI driver: bad input must be rejected with a non-zero exit code
*before* the command reaches the service. Unit tests bypass the parser by
constructing ``parsed_args`` directly, so these are the only tests that
prove the wiring between what a user types and what a command receives.

Every case here fails locally -- during argument parsing or a client-side
validation check -- so none of them require credentials or network access.
Telemetry is disabled so the subprocess makes no outbound calls.

Each case asserts the exact exit code, not merely a non-zero one.
``PARAM_VALIDATION_ERROR_RC`` (252) is the documented code for "invalid
command line or parameter value" (see ``exit_codes.py`` and ``aws help
return-codes``), and scripts branch on it, so a command that starts
returning a generic failure instead is a regression these tests must
catch.
"""

import os

from awscli.customizations.amplifygen3.exit_codes import (
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.testutils import aws, unittest


def _build_env(**overrides):
    """Return a copy of os.environ with overrides applied.

    The aws() helper replaces the entire environment when env_vars is
    provided, so we must include PATH and other essentials. Telemetry is
    disabled by default to keep these tests fully offline.
    """
    env = os.environ.copy()
    env['AWS_AMPLIFY_TELEMETRY'] = '0'
    env.update(overrides)
    return env


class TestArgparseValidation(unittest.TestCase):
    """Malformed input rejected by the argparser (before any service call)."""

    def test_deploy_env_without_value_is_rejected(self):
        # --env takes a value; supplying the flag with nothing must error.
        p = aws('amplifygen3 deploy --env', env_vars=_build_env())
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertTrue(p.stderr)

    def test_var_set_without_required_key_is_rejected(self):
        # ``key`` is a required positional; ``set`` with no args must error.
        p = aws('amplifygen3 var set', env_vars=_build_env())
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertTrue(p.stderr)


class TestClientSideValidation(unittest.TestCase):
    """Input rejected by a command's own validation, before the service.

    Each case asserts the validator's own message, not just a non-zero exit.
    The trap: ``--end`` prefix-matches the global ``--endpoint-url``, which
    also fails with 252 without reaching the range check.
    """

    def test_logs_get_rejects_invalid_since(self):
        # An unparseable --since value is caught by parse_since, which runs
        # before app name resolution / credential checks / any API client.
        p = aws('amplifygen3 logs get --since invalid', env_vars=_build_env())
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn('Could not parse --since value', p.stderr)

    def test_logs_get_rejects_since_and_start_together(self):
        # --since and --start-time are mutually exclusive; the command's
        # own check rejects the pair before making any network call.
        p = aws(
            'amplifygen3 logs get --since 1h --start-time 2024-01-01T00:00:00',
            env_vars=_build_env(),
        )
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn('mutually exclusive', p.stderr)

    def test_logs_get_rejects_start_after_end(self):
        # validate_range runs before app name resolution: a start later
        # than end is rejected locally, before any network call.
        p = aws(
            'amplifygen3 logs get --start-time "1 hour ago" '
            '--end-time "2 hours ago"',
            env_vars=_build_env(),
        )
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn('--start-time must be before --end-time', p.stderr)

    def test_cache_purge_requires_a_tag(self):
        # validate_cache_tags is the first step of purge's _execute, so an
        # invocation with no --tag is rejected before app name resolution,
        # credentials, or any API call.
        p = aws('amplifygen3 cache purge', env_vars=_build_env())
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn('--tag', p.stderr)


class TestDestructiveActionGate(unittest.TestCase):
    """A headless ``delete`` must refuse to run without ``--yes``.

    ``confirm_deletion`` is the shared gate for every delete command. With no
    ``y/N`` to answer in CI, omitting ``--yes`` raises ``ValidationError``
    (252) naming the flag rather than assuming consent.

    ``integration delete`` is the one testable offline: its ``_execute`` calls
    the gate first, before the API client or app name resolution, so no wire
    call can have happened by the time it fails.
    """

    def test_headless_delete_without_yes_is_refused(self):
        p = aws(
            'amplifygen3 integration delete --name some-integration',
            env_vars=_build_env(CI='true'),
        )
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn('--yes', p.stderr)


class TestCacheTagValidation(unittest.TestCase):
    """``--tag`` bounds, rejected locally.

    ``validate_cache_tags`` is the first statement in both cache commands'
    ``_execute``, so every bound is checkable offline. Its order:
    count-too-low, count-too-high, per-tag emptiness, per-tag length.
    """

    def test_too_many_tags_is_rejected(self):
        # The bound is 128; 129 must be refused and the message must name the
        # limit so the user knows what to cut to.
        tags = ' '.join(f'--tag t{i}' for i in range(129))
        p = aws(f'amplifygen3 cache purge {tags}', env_vars=_build_env())
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn('128', p.stderr)

    def test_whitespace_only_tag_is_rejected(self):
        # The emptiness check sits between the count bounds and the length
        # bound; a whitespace-only value is as useless as a missing one.
        p = aws(
            'amplifygen3 cache purge --tag " "',
            env_vars=_build_env(),
        )
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn('must be non-empty', p.stderr)

    def test_overlong_tag_is_rejected(self):
        # Per-value limit is 256 characters.
        p = aws(
            f'amplifygen3 cache purge --tag {"t" * 257}',
            env_vars=_build_env(),
        )
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn('256', p.stderr)

    def test_purge_rejects_the_revalidate_only_option(self):
        # --expiration-period exists only on `revalidate`: ResetCache has no
        # ExpirationPeriodSeconds field, so purge must not silently accept and
        # discard it. Absent from purge's arg table, it fails argument parsing.
        # ``--tag posts`` is valid, so name the option: otherwise a
        # tag-validation regression would satisfy this instead.
        p = aws(
            'amplifygen3 cache purge --tag posts --expiration-period 60',
            env_vars=_build_env(),
        )
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn('--expiration-period', p.stderr)


class TestRepeatableEnvValidation(unittest.TestCase):
    """Malformed repeated ``-e``/``--env`` values, rejected locally.

    ``resolve_target_envs`` is the first statement in ``var set``'s
    ``_execute``, ahead of the secret prompt and the backend. Whether an
    environment *exists* is the backend's call; its shape is not.
    """

    def test_duplicate_env_is_rejected(self):
        p = aws(
            'amplifygen3 var set KEY value --env preview --env preview',
            env_vars=_build_env(),
        )
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn('duplicate', p.stderr)

    def test_env_containing_a_slash_is_rejected(self):
        # The validator's wording, not just a '/': argparse's failure for
        # this flag reads ``argument --env/-e: ...``, slash included, and
        # also exits 252.
        p = aws(
            'amplifygen3 var set KEY value --env preview/nested',
            env_vars=_build_env(),
        )
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn("must not contain '/'", p.stderr)

    def test_duplicate_is_detected_across_comma_and_repeat_forms(self):
        # `-e a,b` and `-e a -e b` are the same thing, so a name repeated
        # across the two forms is still a duplicate.
        p = aws(
            'amplifygen3 var set KEY value --env preview,other --env preview',
            env_vars=_build_env(),
        )
        self.assertEqual(p.rc, PARAM_VALIDATION_ERROR_RC, p.stderr)
        self.assertIn('duplicate', p.stderr)
