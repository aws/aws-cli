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
"""Unit tests for the ``aws amplifygen3 branch`` shared helpers.

Coverage:
* ``validate_branch_name`` accepts every name shape the service
  mints: ``production``, ``source-upload``, a sanitized git branch name,
  single-character names, and digits.
* It strips surrounding whitespace and returns the stripped value.
* Each rejection names its own constraint -- empty, over 128 chars,
  uppercase, leading/trailing hyphen, and disallowed characters -- and
  the boundary (exactly 128) is accepted.
* Check order is asserted directly: a value that violates two rules
  reports the more specific one (uppercase before hyphen, hyphen before
  the generic pattern), so the message never degrades to "contains only
  ..." when something sharper applies.
* The pattern matches the service's ``BranchName`` shape, verified
  against the bundled service model rather than restated.
* ``build_branch_target_args`` exposes ``--env`` (default ``preview``),
  ``--app`` and ``--config``; ``build_branch_name_arg`` exposes a
  required ``--name`` with a ``-n`` short form.
"""

import json
import os
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.branch import utils as branch_utils
from awscli.customizations.amplifygen3.branch.utils import (
    PRODUCTION_BRANCH,
    build_branch_name_arg,
    build_branch_target_args,
    pick_branch_name,
    validate_branch_name,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    PARAM_VALIDATION_ERROR_RC,
)


class TestValidateBranchNameAccepts(unittest.TestCase):
    """Names the service actually mints must pass."""

    def test_accepts_production(self):
        self.assertEqual(validate_branch_name('production'), 'production')

    def test_accepts_source_upload(self):
        self.assertEqual(
            validate_branch_name('source-upload'), 'source-upload'
        )

    def test_accepts_sanitized_git_branch_name(self):
        self.assertEqual(
            validate_branch_name('feature-login'), 'feature-login'
        )

    def test_accepts_single_character(self):
        self.assertEqual(validate_branch_name('a'), 'a')

    def test_accepts_digits_only(self):
        self.assertEqual(validate_branch_name('123'), '123')

    def test_accepts_interior_hyphens(self):
        self.assertEqual(validate_branch_name('a-1-b-2'), 'a-1-b-2')

    def test_accepts_maximum_length(self):
        name = 'a' * 128
        self.assertEqual(validate_branch_name(name), name)

    def test_strips_surrounding_whitespace(self):
        self.assertEqual(validate_branch_name('  production  '), 'production')


class TestValidateBranchNameRejects(unittest.TestCase):
    """Every rejection raises ValidationError (RC 252) and names its cause."""

    def _assert_rejects(self, value, *, expect):
        with self.assertRaises(ValidationError) as ctx:
            validate_branch_name(value)
        self.assertEqual(ctx.exception.exit_code, PARAM_VALIDATION_ERROR_RC)
        self.assertIn(expect, str(ctx.exception))
        return str(ctx.exception)

    def test_rejects_empty_string(self):
        self.assertIn('--name', self._assert_rejects('', expect='non-empty'))

    def test_rejects_none(self):
        self._assert_rejects(None, expect='non-empty')

    def test_rejects_whitespace_only(self):
        self._assert_rejects('   ', expect='non-empty')

    def test_rejects_over_maximum_length(self):
        message = self._assert_rejects('a' * 129, expect='128-character')
        # The message reports what was actually received, so a caller can
        # see how far over the limit they are without counting.
        self.assertIn('129', message)

    def test_rejects_uppercase(self):
        self._assert_rejects('Production', expect='must be lowercase')

    def test_uppercase_message_points_at_branch_list(self):
        # Branch names come from the service, so the fix is to look the
        # name up rather than to guess at the casing.
        self.assertIn(
            'branch list',
            self._assert_rejects('Feature-Login', expect='lowercase'),
        )

    def test_rejects_leading_hyphen(self):
        self._assert_rejects('-feature', expect='start or end with a hyphen')

    def test_rejects_trailing_hyphen(self):
        self._assert_rejects('feature-', expect='start or end with a hyphen')

    def test_rejects_underscore(self):
        self._assert_rejects('feature_login', expect='lowercase letters')

    def test_rejects_space(self):
        self._assert_rejects('feature login', expect='lowercase letters')

    def test_rejects_dot(self):
        self._assert_rejects('feature.login', expect='lowercase letters')

    def test_rejects_slash(self):
        # A raw git branch name is the likeliest bad input: the service
        # sanitizes the slash away, so the unsanitized form must fail.
        self._assert_rejects('feature/login', expect='lowercase letters')

    def test_flag_name_is_configurable(self):
        with self.assertRaises(ValidationError) as ctx:
            validate_branch_name('', flag_name='--branch')
        self.assertIn('--branch', str(ctx.exception))


class TestValidateBranchNameCheckOrder(unittest.TestCase):
    """A value breaking two rules reports the more specific one."""

    def test_length_beats_uppercase(self):
        with self.assertRaises(ValidationError) as ctx:
            validate_branch_name('A' * 129)
        self.assertIn('128-character', str(ctx.exception))

    def test_uppercase_beats_hyphen(self):
        with self.assertRaises(ValidationError) as ctx:
            validate_branch_name('-Feature')
        self.assertIn('lowercase', str(ctx.exception))

    def test_hyphen_beats_generic_pattern(self):
        # '-a_b' breaks both the hyphen rule and the character rule; the
        # hyphen message is the specific one.
        with self.assertRaises(ValidationError) as ctx:
            validate_branch_name('-a_b')
        self.assertIn('start or end with a hyphen', str(ctx.exception))


class TestBranchNamePatternMatchesServiceModel(unittest.TestCase):
    """The local guard must mirror the model, not drift from it."""

    def test_pattern_and_bounds_match_bundled_model(self):
        path = os.path.join(
            os.path.dirname(
                os.path.dirname(
                    os.path.dirname(
                        os.path.dirname(
                            os.path.dirname(
                                os.path.dirname(os.path.abspath(__file__))
                            )
                        )
                    )
                )
            ),
            'awscli',
            'botocore',
            'data',
            'amplifygen3',
            '2025-09-18',
            'service-2.json',
        )
        with open(path) as f:
            shape = json.load(f)['shapes']['BranchName']
        # The regenerated model drops the ^...$ anchors; the local guard
        # keeps them, since it must match the whole name.
        self.assertEqual(
            shape['pattern'].lstrip('^').rstrip('$'),
            '[a-z0-9]([a-z0-9-]*[a-z0-9])?',
        )
        self.assertEqual(shape['max'], 128)
        self.assertEqual(shape['min'], 1)


class TestArgTables(unittest.TestCase):
    """The shared arg-table fragments every leaf composes."""

    def test_target_args_expose_env_app_and_config(self):
        table = build_branch_target_args()
        self.assertEqual(list(table), ['env', 'app', 'config'])

    def test_env_defaults_to_preview(self):
        table = build_branch_target_args()
        self.assertEqual(table['env'].cli_type_name, 'string')
        self.assertEqual(table['env']._default, 'preview')

    def test_env_is_not_required(self):
        self.assertFalse(build_branch_target_args()['env'].required)

    def test_name_arg_is_documented_as_required(self):
        # Not required at the argparse layer, so an interactive run can pick
        # the branch; the help still shows [required].
        table = build_branch_name_arg('help text')
        self.assertFalse(table['name'].required)
        self.assertTrue(table['name']._DOCUMENT_AS_REQUIRED)

    def test_name_arg_carries_help_text(self):
        table = build_branch_name_arg('pick a branch')
        documentation = table['name'].documentation
        self.assertTrue(documentation.startswith('pick a branch '))
        self.assertIn('in CI (CI=true) you must pass it', documentation)

    def test_production_branch_constant(self):
        self.assertEqual(PRODUCTION_BRANCH, 'production')


class TestPickBranchName(unittest.TestCase):
    """The branch ``get``/``delete`` act on without ``--name``: picked from
    one ``ListBranches`` of the environment."""

    def _pick(self, branches, exclude=(), picked='feature-login'):
        api = MagicMock()
        api.list_branches.return_value = branches
        with patch.object(
            branch_utils,
            'pick_required_option',
            return_value=picked,
        ) as pick:
            name = pick_branch_name(
                api,
                'demo',
                'preview',
                'delete',
                exclude=exclude,
            )
        api.list_branches.assert_called_once_with('demo', 'preview')
        return name, pick

    def test_rows_name_each_branch_and_its_git_branch(self):
        name, pick = self._pick(
            [
                {'BranchName': 'source-upload'},
                {
                    'BranchName': 'feature-login',
                    'GitBranchName': 'feature/login',
                },
            ]
        )
        self.assertEqual(name, 'feature-login')
        title, rows = pick.call_args.args
        self.assertEqual(
            title,
            "Select the branch of environment 'preview' of app 'demo' to "
            'delete:',
        )
        self.assertEqual(
            rows,
            {
                'source-upload': 'source-upload',
                'feature-login (git branch feature/login)': 'feature-login',
            },
        )

    def test_excluded_branches_are_not_offered(self):
        _, pick = self._pick(
            [{'BranchName': 'production'}, {'BranchName': 'feature-login'}],
            exclude=(PRODUCTION_BRANCH,),
        )
        self.assertEqual(
            list(pick.call_args.args[1].values()),
            ['feature-login'],
        )

    def test_nothing_to_pick_is_not_found(self):
        with self.assertRaises(AmplifyResourceNotFoundError) as cm:
            self._pick(
                [{'BranchName': 'production'}],
                exclude=(PRODUCTION_BRANCH,),
            )
        self.assertEqual(
            str(cm.exception),
            "No branches other than production in environment 'preview' of "
            "app 'demo' to delete.",
        )
