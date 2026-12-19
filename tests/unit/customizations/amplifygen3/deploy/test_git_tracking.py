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
"""The warning for a production deploy that does not come from the tracked branch."""

import io
import unittest
from unittest.mock import MagicMock, patch

from botocore.exceptions import BotoCoreError

from awscli.customizations.amplifygen3.deploy.git_tracking import (
    git_tracking_warning,
    warn_if_git_tracked,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
)

_PATCH = 'awscli.customizations.amplifygen3.deploy.git_tracking'
_GIT_APP = {
    'AppName': 'my-app',
    'SourceConfig': {
        'GitHubSource': {'RepositoryUrl': 'https://github.com/acme/app'}
    },
}


def _environment(patterns=('main',), type_='PRODUCTION'):
    git_source = {'BranchMatchPatterns': list(patterns)} if patterns else {}
    return {
        'EnvironmentName': 'production',
        'Type': type_,
        'SourceConfig': {'GitSource': git_source} if git_source else None,
    }


class TestGitTrackingWarning(unittest.TestCase):
    def _warn(self, working_tree, patterns=('main',)):
        return git_tracking_warning(
            'production', _environment(patterns), working_tree
        )

    def test_a_clean_tree_on_the_tracked_branch_is_not_warned_about(self):
        self.assertIsNone(self._warn(('main', 0)))

    def test_uncommitted_changes_are_counted(self):
        self.assertEqual(
            self._warn(('main', 3)),
            "Warning: environment 'production' tracks branch 'main' via git; "
            'this deploy uses your local working-tree files '
            '(3 uncommitted changes).\n',
        )

    def test_one_change_is_singular(self):
        self.assertIn('(1 uncommitted change).', self._warn(('main', 1)))

    def test_another_branch_is_named_with_the_tracked_one(self):
        self.assertEqual(
            self._warn(('feature/x', 0)),
            "Warning: environment 'production' tracks branch 'main' via git; "
            'this deploy uses your local working-tree files '
            "(on branch 'feature/x', not 'main').\n",
        )

    def test_both_are_said_in_one_warning(self):
        text = self._warn(('feature/x', 2))
        self.assertEqual(text.count('Warning:'), 1)
        self.assertIn(
            "(on branch 'feature/x', not 'main'; 2 uncommitted changes).",
            text,
        )

    def test_a_detached_head_is_not_the_tracked_branch(self):
        self.assertIn(
            "(not on branch 'main' (detached HEAD)).", self._warn((None, 0))
        )

    def test_patterns_that_name_no_one_branch_warn_on_changes_only(self):
        # The local branch cannot be compared with a wildcard, so it is not.
        patterns = ('release/*', '!release/old')
        self.assertIsNone(self._warn(('anything', 0), patterns))
        text = self._warn(('anything', 4), patterns)
        self.assertIn("tracks branches 'release/*', '!release/old' via", text)
        self.assertIn('(4 uncommitted changes).', text)
        self.assertNotIn('on branch', text)

    def test_an_environment_that_tracks_no_branch_is_left_alone(self):
        for patterns in ((), None):
            with self.subTest(patterns):
                self.assertIsNone(self._warn(('feature', 9), patterns))

    def test_an_environment_with_no_source_config_is_left_alone(self):
        self.assertIsNone(
            git_tracking_warning(
                'production', {'Type': 'PRODUCTION'}, ('x', 9)
            )
        )
        self.assertIsNone(git_tracking_warning('production', None, ('x', 9)))

    def test_an_unknown_working_tree_says_nothing(self):
        self.assertIsNone(self._warn(None))

    def test_the_warning_is_one_line(self):
        text = self._warn(('feature/x', 2))
        self.assertTrue(text.endswith('.\n'))
        self.assertEqual(text.count('\n'), 1)


class TestWarnIfGitTracked(unittest.TestCase):
    def _run(
        self,
        app=_GIT_APP,
        environment=None,
        env_error=None,
        working_tree=('feature', 2),
        tree_error=None,
    ):
        api = MagicMock()
        if env_error is not None:
            api.get_environment.side_effect = env_error
        else:
            api.get_environment.return_value = (
                _environment() if environment is None else environment
            )
        stderr = io.StringIO()
        with (
            patch(
                f'{_PATCH}.working_tree_state',
                return_value=working_tree,
                side_effect=tree_error,
            ) as tree,
            patch('sys.stderr', stderr),
        ):
            warn_if_git_tracked(api, 'my-app', app, 'production')
        return api, tree, stderr.getvalue()

    def test_a_dirty_production_tree_is_warned_about_on_stderr(self):
        api, _, err = self._run()
        api.get_environment.assert_called_once_with('my-app', 'production')
        self.assertIn("environment 'production' tracks branch 'main'", err)
        self.assertIn("on branch 'feature', not 'main'; 2 uncommitted", err)

    def test_a_clean_tree_on_the_tracked_branch_prints_nothing(self):
        _, _, err = self._run(working_tree=('main', 0))
        self.assertEqual(err, '')

    def test_an_app_with_no_repository_reads_nothing(self):
        api, tree, err = self._run(app={'AppName': 'my-app'})
        api.get_environment.assert_not_called()
        tree.assert_not_called()
        self.assertEqual(err, '')

    def test_a_preview_environment_is_not_warned_about_and_git_is_not_run(
        self,
    ):
        for type_ in ('PREVIEW', 'CUSTOM', None):
            with self.subTest(type_):
                _, tree, err = self._run(environment=_environment(type_=type_))
                tree.assert_not_called()
                self.assertEqual(err, '')

    def test_an_unreadable_environment_says_nothing_and_does_not_raise(self):
        for error in (
            AmplifyResourceNotFoundError('gone'),
            AmplifyError('access denied'),
            BotoCoreError(),
        ):
            with self.subTest(type(error).__name__):
                _, tree, err = self._run(env_error=error)
                tree.assert_not_called()
                self.assertEqual(err, '')

    def test_git_that_cannot_be_read_says_nothing(self):
        _, _, err = self._run(working_tree=None)
        self.assertEqual(err, '')

    def test_any_other_error_says_nothing_and_does_not_raise(self):
        # The warning is advice: nothing that goes wrong in it may stop a
        # deploy.
        undecodable = UnicodeDecodeError('utf-8', b'caf\xe9', 3, 4, 'invalid')
        for label, kwargs in (
            ('environment', {'env_error': RuntimeError('bug')}),
            ('git', {'tree_error': RuntimeError('bug')}),
            ('undecodable git output', {'tree_error': undecodable}),
        ):
            with self.subTest(label):
                _, _, err = self._run(**kwargs)
                self.assertEqual(err, '')

    def test_git_output_that_is_not_text_says_nothing_and_does_not_raise(self):
        # `text=True` raises this for a file name that is not valid UTF-8,
        # from inside the real working_tree_state.
        api = MagicMock()
        api.get_environment.return_value = _environment()
        stderr = io.StringIO()
        error = UnicodeDecodeError('utf-8', b'caf\xe9', 3, 4, 'invalid')
        with (
            patch(
                'awscli.customizations.amplifygen3.git.subprocess.run',
                side_effect=error,
            ),
            patch('sys.stderr', stderr),
        ):
            warn_if_git_tracked(api, 'my-app', _GIT_APP, 'production')
        self.assertEqual(stderr.getvalue(), '')


if __name__ == '__main__':
    unittest.main()
