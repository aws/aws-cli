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
import contextlib
import os
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, call, patch

from awscli.customizations.amplifygen3.api import (
    git_authorization_redirect_url,
    git_connect_url,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AuthError,
    GitConnectionError,
    GitLabConnectionError,
    ValidationError,
)
from awscli.customizations.amplifygen3.git import (
    is_gitlab_url,
    normalize_git_owner,
    normalize_git_url,
    resolve_asset_source,
    resolve_git_remote,
    working_tree_state,
)


class TestNormalizeGitUrl(unittest.TestCase):
    def test_github_scp_ssh(self):
        self.assertEqual(
            normalize_git_url('git@github.com:org/repo.git'),
            'https://github.com/org/repo.git',
        )

    def test_gitlab_scp_ssh(self):
        self.assertEqual(
            normalize_git_url('git@gitlab.com:org/repo.git'),
            'https://gitlab.com/org/repo.git',
        )

    def test_bitbucket_scp_ssh(self):
        self.assertEqual(
            normalize_git_url('git@bitbucket.org:org/repo.git'),
            'https://bitbucket.org/org/repo.git',
        )

    def test_github_ssh_protocol(self):
        self.assertEqual(
            normalize_git_url('ssh://git@github.com/org/repo.git'),
            'https://github.com/org/repo.git',
        )

    def test_gitlab_ssh_protocol(self):
        self.assertEqual(
            normalize_git_url('ssh://git@gitlab.com/org/repo.git'),
            'https://gitlab.com/org/repo.git',
        )

    def test_https_github_passthrough(self):
        url = 'https://github.com/org/repo.git'
        self.assertEqual(normalize_git_url(url), url)

    def test_https_gitlab_passthrough(self):
        url = 'https://gitlab.com/org/repo.git'
        self.assertEqual(normalize_git_url(url), url)

    def test_https_bitbucket_passthrough(self):
        url = 'https://bitbucket.org/org/repo.git'
        self.assertEqual(normalize_git_url(url), url)

    def test_ssh_protocol_without_git_user(self):
        self.assertEqual(
            normalize_git_url('ssh://github.com/org/repo.git'),
            'https://github.com/org/repo.git',
        )

    def test_ssh_protocol_with_custom_port_strips_port(self):
        self.assertEqual(
            normalize_git_url('ssh://git@myhost:2222/org/repo.git'),
            'https://myhost/org/repo.git',
        )

    def test_gitlab_ssh_over_port_443_host_becomes_gitlab_com(self):
        # altssh.gitlab.com serves SSH only. Its repositories are on
        # gitlab.com.
        for url in (
            'ssh://git@altssh.gitlab.com:443/org/repo.git',
            'git@AltSSH.GitLab.com:org/repo.git',
        ):
            with self.subTest(url=url):
                self.assertEqual(
                    normalize_git_url(url),
                    'https://gitlab.com/org/repo.git',
                )


class TestResolveGitRemote(unittest.TestCase):
    def _mock_git(
        self, remote_output=None, remote_rc=0, url_output=None, url_rc=0
    ):
        def fake_run_git(*args):
            if args[0] == 'remote' and len(args) == 1:
                return (remote_output, remote_rc)
            if args[0] == 'remote' and len(args) == 3 and args[1] == 'get-url':
                return (url_output, url_rc)
            return (None, 1)

        return patch(
            'awscli.customizations.amplifygen3.git._run_git',
            side_effect=fake_run_git,
        )

    def test_single_remote_auto_selected(self):
        with self._mock_git(
            remote_output='origin',
            url_output='https://github.com/org/repo.git',
        ) as mock_git:
            result = resolve_git_remote()
        mock_git.assert_any_call('remote', 'get-url', 'origin')
        self.assertEqual(result, 'https://github.com/org/repo.git')

    def test_multiple_remotes_interactive_selection(self):
        with self._mock_git(
            remote_output='origin\nupstream',
            url_output='https://github.com/org/repo.git',
        ) as mock_git:
            with patch(
                'awscli.customizations.amplifygen3.git._arrow_key_menu',
                return_value=0,
            ):
                result = resolve_git_remote()
        mock_git.assert_any_call('remote', 'get-url', 'origin')
        self.assertEqual(result, 'https://github.com/org/repo.git')

    def test_multiple_remotes_second_selection(self):
        with self._mock_git(
            remote_output='origin\nupstream',
            url_output='https://github.com/org/upstream.git',
        ) as mock_git:
            with patch(
                'awscli.customizations.amplifygen3.git._arrow_key_menu',
                return_value=1,
            ):
                result = resolve_git_remote()
        mock_git.assert_any_call('remote', 'get-url', 'upstream')
        self.assertEqual(result, 'https://github.com/org/upstream.git')

    def test_multiple_remotes_ci_mode_raises(self):
        with self._mock_git(remote_output='origin\nupstream'):
            with self.assertRaises(AmplifyError) as ctx:
                resolve_git_remote(ci_mode=True)
        self.assertIn('Multiple git remotes', str(ctx.exception))

    def test_no_remotes_raises(self):
        with self._mock_git(remote_output=''):
            with self.assertRaises(AmplifyError) as ctx:
                resolve_git_remote()
        self.assertIn('No git remotes', str(ctx.exception))

    def test_not_a_git_repo_raises(self):
        with self._mock_git(remote_output=None, remote_rc=128):
            with self.assertRaises(AmplifyError) as ctx:
                resolve_git_remote()
        self.assertIn('Not a git repository', str(ctx.exception))

    def test_git_not_installed_raises(self):
        with patch(
            'subprocess.run', side_effect=FileNotFoundError('git not found')
        ):
            with self.assertRaises(AmplifyError) as ctx:
                resolve_git_remote()
        self.assertIn('Unable to run git', str(ctx.exception))

    def test_git_permission_error_raises(self):
        with patch(
            'subprocess.run', side_effect=PermissionError('permission denied')
        ):
            with self.assertRaises(AmplifyError) as ctx:
                resolve_git_remote()
        self.assertIn('Unable to run git', str(ctx.exception))

    def test_git_timeout_raises(self):
        with patch(
            'subprocess.run', side_effect=subprocess.TimeoutExpired('git', 30)
        ):
            with self.assertRaises(AmplifyError) as ctx:
                resolve_git_remote()
        self.assertIn('timed out', str(ctx.exception))

    def test_ssh_url_returned_as_is_for_caller_to_normalize(self):
        with self._mock_git(
            remote_output='origin',
            url_output='git@github.com:org/repo.git',
        ) as mock_git:
            result = resolve_git_remote()
        mock_git.assert_any_call('remote', 'get-url', 'origin')
        self.assertEqual(result, 'git@github.com:org/repo.git')

    def test_get_url_failure_raises(self):
        with self._mock_git(
            remote_output='origin',
            url_output=None,
            url_rc=1,
        ):
            with self.assertRaises(AmplifyError) as ctx:
                resolve_git_remote()
        self.assertIn('Could not retrieve URL', str(ctx.exception))


class TestResolveAssetSource(unittest.TestCase):
    def test_none_returns_local(self):
        self.assertEqual(resolve_asset_source(None), {'type': 'local'})

    def test_string_url_returns_git_with_normalized_url(self):
        result = resolve_asset_source('git@github.com:org/repo.git')
        self.assertEqual(
            result,
            {
                'type': 'git',
                'git_url': 'https://github.com/org/repo.git',
            },
        )

    def test_https_string_url_passes_through(self):
        url = 'https://github.com/org/repo.git'
        result = resolve_asset_source(url)
        self.assertEqual(result, {'type': 'git', 'git_url': url})

    def test_dot_calls_resolve_git_remote(self):
        with patch(
            'awscli.customizations.amplifygen3.git.resolve_git_remote',
            return_value='https://github.com/org/repo.git',
        ) as mock_remote:
            result = resolve_asset_source('.')
        mock_remote.assert_called_once_with(ci_mode=False)
        self.assertEqual(
            result,
            {
                'type': 'git',
                'git_url': 'https://github.com/org/repo.git',
            },
        )

    def test_dot_with_ci_mode_passes_ci_mode(self):
        with patch(
            'awscli.customizations.amplifygen3.git.resolve_git_remote',
            side_effect=AmplifyError('Multiple git remotes found.'),
        ) as mock_remote:
            with self.assertRaises(AmplifyError):
                resolve_asset_source('.', ci_mode=True)
        mock_remote.assert_called_once_with(ci_mode=True)

    def test_dot_normalizes_ssh_url_from_remote(self):
        with patch(
            'awscli.customizations.amplifygen3.git.resolve_git_remote',
            return_value='git@github.com:org/repo.git',
        ):
            result = resolve_asset_source('.')
        self.assertEqual(result['git_url'], 'https://github.com/org/repo.git')

    def test_github_url_in_the_service_form_is_unchanged(self):
        for url in (
            'https://github.com/acme/app',
            'https://github.com/acme/app.git',
            'https://github.com/Acme/My-App',
        ):
            with self.subTest(url=url):
                self.assertEqual(resolve_asset_source(url)['git_url'], url)

    def test_other_github_urls_are_rewritten_to_the_service_form(self):
        # The service accepts only https://github.com/<owner>/<repo>, and
        # rejects these as "not a supported format".
        for url in (
            'https://github.com/acme/app/tree/main',
            'https://github.com/acme/app/tree/feature/login',
            'https://github.com/acme/app.git/tree/main',
            'https://github.com/acme/app/',
            'https://github.com/acme/app?tab=readme-ov-file',
            'https://github.com/acme/app#readme',
            'http://github.com/acme/app',
            'https://www.github.com/acme/app.git',
            'HTTPS://GitHub.com/acme/app',
            'https://x-access-token:secret@github.com/acme/app.git',
            'https://github.com:443/acme/app',
            'git@GitHub.com:acme/app.git',
        ):
            with self.subTest(url=url):
                self.assertEqual(
                    resolve_asset_source(url)['git_url'],
                    'https://github.com/acme/app',
                )

    def test_dot_rewrites_a_github_remote_to_the_service_form(self):
        with patch(
            'awscli.customizations.amplifygen3.git.resolve_git_remote',
            return_value='http://www.github.com/acme/app.git',
        ):
            result = resolve_asset_source('.')
        self.assertEqual(result['git_url'], 'https://github.com/acme/app')

    def test_github_url_without_a_repository_is_rejected(self):
        for url in (
            'https://github.com/acme',
            'https://github.com/acme/',
            'https://github.com/',
            'https://github.com',
        ):
            with self.subTest(url=url):
                with self.assertRaises(ValidationError) as ctx:
                    resolve_asset_source(url)
                self.assertEqual(
                    str(ctx.exception),
                    f"The repository URL '{url}' doesn't name a GitHub "
                    'repository. Pass --git '
                    'https://github.com/<owner>/<repo>.',
                )

    def test_gitlab_url_in_the_service_form_is_unchanged(self):
        for url in (
            'https://gitlab.com/grp/app',
            'https://gitlab.com/grp/app.git',
            'https://gitlab.com/Grp/Sub/Deeper/My-App',
        ):
            with self.subTest(url=url):
                self.assertEqual(resolve_asset_source(url)['git_url'], url)

    def test_other_gitlab_urls_are_rewritten_to_the_service_form(self):
        # The service accepts only https://gitlab.com/<namespace>/<repo>.
        # It rejects most of these as "not a supported format", and reads
        # the page path, query or fragment of the rest as the repository.
        for url in (
            'https://gitlab.com/grp/sub/app/-/tree/main',
            'https://gitlab.com/grp/sub/app/-/tree/feature/login',
            'https://gitlab.com/grp/sub/app/-/blob/main/README.md',
            'https://gitlab.com/grp/sub/app/-/merge_requests/1',
            'https://gitlab.com/grp/sub/app.git/-/tree/main',
            'https://gitlab.com/grp/sub/app/',
            'https://gitlab.com/grp/sub/app.git/',
            'https://gitlab.com/grp//sub/app',
            'https://gitlab.com/grp/sub/app?ref_type=heads',
            'https://gitlab.com/grp/sub/app#readme',
            'http://gitlab.com/grp/sub/app',
            'https://www.gitlab.com/grp/sub/app.git',
            'HTTPS://GitLab.com/grp/sub/app',
            'https://gitlab-ci-token:secret@gitlab.com/grp/sub/app.git',
            'https://oauth2:secret@gitlab.com/grp/sub/app.git',
            'git@GitLab.com:grp/sub/app.git',
        ):
            with self.subTest(url=url):
                self.assertEqual(
                    resolve_asset_source(url)['git_url'],
                    'https://gitlab.com/grp/sub/app',
                )

    def test_dropped_page_path_is_reported(self):
        # A page path can name a branch that the production branch
        # won't follow, so dropping it is not silent.
        for url, page_path, repository_url in (
            (
                'https://github.com/acme/app/tree/main',
                '/tree/main',
                'https://github.com/acme/app',
            ),
            (
                'https://github.com/acme/app.git/tree/feature/login',
                '/tree/feature/login',
                'https://github.com/acme/app',
            ),
            (
                'https://gitlab.com/grp/sub/app/-/tree/main',
                '/-/tree/main',
                'https://gitlab.com/grp/sub/app',
            ),
            (
                'https://gitlab.com/grp/sub/app/-/merge_requests/1',
                '/-/merge_requests/1',
                'https://gitlab.com/grp/sub/app',
            ),
        ):
            with self.subTest(url=url):
                stderr = io.StringIO()
                with patch('sys.stderr', stderr):
                    result = resolve_asset_source(url)
                self.assertEqual(result['git_url'], repository_url)
                self.assertEqual(
                    stderr.getvalue(),
                    f"Warning: ignoring '{page_path}' in the --git URL and "
                    f'using the repository {repository_url}. To choose the '
                    'production branch, use --git-branch.\n',
                )

    def test_no_warning_without_a_page_path(self):
        for url in (
            'https://github.com/acme/app',
            'https://github.com/acme/app/',
            'https://github.com/acme/app?tab=readme-ov-file',
            'https://x-access-token:secret@github.com/acme/app.git',
            'https://gitlab.com/grp/sub/app.git/',
            'https://gitlab.com/grp/sub/app#readme',
            'https://bitbucket.org/acme/app/src/main',
        ):
            with self.subTest(url=url):
                stderr = io.StringIO()
                with patch('sys.stderr', stderr):
                    resolve_asset_source(url)
                self.assertEqual(stderr.getvalue(), '')

    def test_gitlab_ssh_over_port_443_remote_is_sent_on_gitlab_com(self):
        self.assertEqual(
            resolve_asset_source(
                'ssh://git@altssh.gitlab.com:443/grp/sub/app.git'
            )['git_url'],
            'https://gitlab.com/grp/sub/app.git',
        )

    def test_dot_rewrites_a_gitlab_ci_remote_without_its_token(self):
        # GitLab CI checks a repository out with the job token in the
        # remote URL.
        with patch(
            'awscli.customizations.amplifygen3.git.resolve_git_remote',
            return_value=(
                'https://gitlab-ci-token:secret@gitlab.com/grp/sub/app.git'
            ),
        ):
            result = resolve_asset_source('.', ci_mode=True)
        self.assertEqual(result['git_url'], 'https://gitlab.com/grp/sub/app')

    def test_gitlab_url_without_a_repository_is_rejected(self):
        for url in (
            'https://gitlab.com/grp',
            'https://gitlab.com/grp/',
            'https://gitlab.com/grp/-/tree/main',
            'https://gitlab.com/',
            'https://gitlab.com',
        ):
            with self.subTest(url=url):
                with self.assertRaises(ValidationError) as ctx:
                    resolve_asset_source(url)
                self.assertEqual(
                    str(ctx.exception),
                    f"The repository URL '{url}' doesn't name a GitLab "
                    'repository. Pass --git '
                    'https://gitlab.com/<namespace>/<repo>.',
                )

    def test_other_gitlab_com_hosts_are_rejected(self):
        # The service accepts gitlab.com only.
        for url in (
            'https://docs.gitlab.com/user/project/',
            'https://registry.gitlab.com/grp/app',
        ):
            with self.subTest(url=url):
                with self.assertRaises(ValidationError) as ctx:
                    resolve_asset_source(url)
                self.assertEqual(
                    str(ctx.exception),
                    f"The repository URL '{url}' isn't on gitlab.com, the "
                    'only GitLab host Amplify connects to. Pass --git '
                    'https://gitlab.com/<namespace>/<repo>.',
                )

    def test_rejection_message_leaves_out_the_token(self):
        for url in (
            'https://gitlab-ci-token:secret@gitlab.com/grp',
            'https://user:secret@github.com/acme',
            'https://user:secret@docs.gitlab.com/x',
        ):
            with self.subTest(url=url):
                with self.assertRaises(ValidationError) as ctx:
                    resolve_asset_source(url)
                self.assertNotIn('secret', str(ctx.exception))
                self.assertNotIn('user', str(ctx.exception))

    def test_urls_on_other_hosts_are_not_rewritten(self):
        for url in (
            'https://bitbucket.org/acme/app/src/main',
            'https://notgithub.com/acme/app/tree/main',
            'https://notgitlab.com/grp/app/-/tree/main',
            'https://gitlab.example.com/grp/app/-/tree/main',
            'https://github.com.example.com/acme/app/tree/main',
            '',
        ):
            with self.subTest(url=url):
                self.assertEqual(resolve_asset_source(url)['git_url'], url)


class TestIsGitlabUrl(unittest.TestCase):
    def test_https_gitlab_com(self):
        self.assertTrue(is_gitlab_url('https://gitlab.com/org/repo.git'))

    def test_https_gitlab_com_subgroup(self):
        self.assertTrue(is_gitlab_url('https://gitlab.com/group/sub/repo.git'))

    def test_https_gitlab_com_no_path(self):
        self.assertTrue(is_gitlab_url('https://gitlab.com/'))

    def test_github_is_not_gitlab(self):
        self.assertFalse(is_gitlab_url('https://github.com/org/repo.git'))

    def test_bitbucket_is_not_gitlab(self):
        self.assertFalse(is_gitlab_url('https://bitbucket.org/org/repo.git'))

    def test_lookalike_domain_is_not_gitlab(self):
        self.assertFalse(is_gitlab_url('https://notgitlab.com/org/repo.git'))


# The region the mock API calls, and the console links for it.
_REGION = 'us-east-2'
_GIT_CONNECT_URL = git_connect_url('github', _REGION)
_GITLAB_CONNECT_URL = git_connect_url('gitlab', _REGION)
_GIT_AUTHORIZATION_REDIRECT_URL = git_authorization_redirect_url(_REGION)

_AUTH_URL = (
    'https://gitlab.com/oauth/authorize?client_id=app&response_type=code'
    '&state=%7B%22rand%22%3A%22n%22%7D'
)


def _make_api_mock(accounts):
    api = MagicMock(region_name=_REGION)
    api.list_git_accounts.return_value = accounts
    api.start_git_authorization.return_value = _AUTH_URL
    return api


class TestResolveGitlabOwner(unittest.TestCase):
    """Tests for resolve_gitlab_owner.

    The interactive path uses _arrow_key_menu (arrow-key selector), which is
    patched in all tests that exercise multi-account flows. The menu always
    includes connected accounts plus a trailing "Connect a new GitLab account..."
    option at index len(accounts).
    """

    def _call(self, accounts, ci_mode=False, menu_selection=0, url=None):
        from awscli.customizations.amplifygen3.git import resolve_gitlab_owner

        api = _make_api_mock(accounts)
        git_url = url or 'https://gitlab.com/my-group/my-repo.git'
        with patch(
            'awscli.customizations.amplifygen3.git._arrow_key_menu',
            return_value=menu_selection,
        ):
            with patch(
                'awscli.customizations.amplifygen3.git._open_gitlab_connect'
            ):
                return resolve_gitlab_owner(api, git_url, ci_mode=ci_mode)

    # --- 0 accounts: open browser and raise ---

    def test_no_accounts_raises_gitlab_connection_error(self):
        from awscli.customizations.amplifygen3.git import resolve_gitlab_owner

        api = _make_api_mock([])
        with patch(
            'awscli.customizations.amplifygen3.git._open_gitlab_connect',
            return_value=(True, _AUTH_URL),
        ) as mock_open:
            with self.assertRaises(GitLabConnectionError) as ctx:
                resolve_gitlab_owner(api, 'https://gitlab.com/g/r.git')
        mock_open.assert_called_once()
        self.assertIn('No GitLab account', str(ctx.exception))
        # The printed link is the one that was opened.
        self.assertIn(_AUTH_URL, str(ctx.exception))

    # --- 1 account: auto-select, no menu ---

    def test_single_account_returned_automatically(self):
        # URL owner matches the connected account — auto-select.
        result = self._call(
            [{'Username': 'account-one'}],
            url='https://gitlab.com/account-one/repo.git',
        )
        self.assertEqual(result, 'account-one')

    def test_single_account_no_menu_when_url_matches(self):
        from awscli.customizations.amplifygen3.git import resolve_gitlab_owner

        api = _make_api_mock([{'Username': 'account-one'}])
        with patch(
            'awscli.customizations.amplifygen3.git._arrow_key_menu',
            side_effect=AssertionError('should not show menu'),
        ):
            result = resolve_gitlab_owner(
                api, 'https://gitlab.com/account-one/repo.git'
            )
        self.assertEqual(result, 'account-one')

    def test_single_account_shows_menu_when_url_owner_differs(self):
        """URL owner is a different account — menu shown even with 1 connected account."""
        from awscli.customizations.amplifygen3.git import resolve_gitlab_owner

        api = _make_api_mock([{'Username': 'test-user'}])
        with patch(
            'awscli.customizations.amplifygen3.git._arrow_key_menu',
            return_value=0,
        ):
            with patch(
                'awscli.customizations.amplifygen3.git._open_gitlab_connect'
            ):
                result = resolve_gitlab_owner(
                    api, 'https://gitlab.com/other-account/nodejs-project.git'
                )
        self.assertEqual(result, 'test-user')

    def test_single_account_connect_new_when_url_owner_differs(self):
        """URL owner differs — user can choose 'Connect a new account' from menu."""
        from awscli.customizations.amplifygen3.git import resolve_gitlab_owner

        api = _make_api_mock([{'Username': 'test-user'}])
        connect_idx = (
            1  # index of "Connect a new GitLab account..." with 1 account
        )
        with patch(
            'awscli.customizations.amplifygen3.git._arrow_key_menu',
            return_value=connect_idx,
        ):
            with patch(
                'awscli.customizations.amplifygen3.git._open_gitlab_connect',
                return_value=(True, _AUTH_URL),
            ) as mock_open:
                with self.assertRaises(GitLabConnectionError):
                    resolve_gitlab_owner(
                        api,
                        'https://gitlab.com/other-account/nodejs-project.git',
                    )
        mock_open.assert_called_once()

    def test_list_git_accounts_called_with_gitlab_provider(self):
        from awscli.customizations.amplifygen3.git import resolve_gitlab_owner

        api = _make_api_mock([{'Username': 'account-one'}])
        resolve_gitlab_owner(api, 'https://gitlab.com/account-one/b.git')
        api.list_git_accounts.assert_called_once_with(provider='gitlab')

    # --- multiple accounts: arrow-key menu ---

    def test_multiple_accounts_first_selection(self):
        accounts = [{'Username': 'account-one'}, {'Username': 'account-two'}]
        result = self._call(accounts, menu_selection=0)
        self.assertEqual(result, 'account-one')

    def test_multiple_accounts_second_selection(self):
        accounts = [{'Username': 'account-one'}, {'Username': 'account-two'}]
        result = self._call(accounts, menu_selection=1)
        self.assertEqual(result, 'account-two')

    def test_menu_includes_connect_new_account_option(self):
        """The menu items passed to _arrow_key_menu include the connect option."""
        from awscli.customizations.amplifygen3.git import resolve_gitlab_owner

        accounts = [{'Username': 'account-one'}, {'Username': 'account-two'}]
        api = _make_api_mock(accounts)
        captured_items = []

        def capture_menu(prompt, items):
            captured_items.extend(items)
            return 0  # select first account

        with patch(
            'awscli.customizations.amplifygen3.git._arrow_key_menu',
            side_effect=capture_menu,
        ):
            resolve_gitlab_owner(api, 'https://gitlab.com/g/r.git')

        self.assertIn('account-one', captured_items)
        self.assertIn('account-two', captured_items)
        connect_option = [i for i in captured_items if 'Connect' in i]
        self.assertTrue(
            len(connect_option) == 1, 'Expected exactly one connect option'
        )

    def test_select_connect_new_account_opens_browser_and_raises(self):
        """Selecting the 'Connect a new account' option opens browser and raises."""
        from awscli.customizations.amplifygen3.git import resolve_gitlab_owner

        accounts = [{'Username': 'account-one'}, {'Username': 'account-two'}]
        api = _make_api_mock(accounts)
        connect_idx = len(accounts)  # last item in menu

        with patch(
            'awscli.customizations.amplifygen3.git._arrow_key_menu',
            return_value=connect_idx,
        ):
            with patch(
                'awscli.customizations.amplifygen3.git._open_gitlab_connect',
                return_value=(True, _AUTH_URL),
            ) as mock_open:
                with self.assertRaises(GitLabConnectionError) as ctx:
                    resolve_gitlab_owner(api, 'https://gitlab.com/g/r.git')

        mock_open.assert_called_once()
        self.assertIn('connect', str(ctx.exception).lower())

    def test_prompt_passed_to_menu(self):
        from awscli.customizations.amplifygen3.git import resolve_gitlab_owner

        accounts = [{'Username': 'account-one'}, {'Username': 'account-two'}]
        api = _make_api_mock(accounts)
        captured = {}

        def capture_menu(prompt, items):
            captured['prompt'] = prompt
            return 0

        with patch(
            'awscli.customizations.amplifygen3.git._arrow_key_menu',
            side_effect=capture_menu,
        ):
            resolve_gitlab_owner(api, 'https://gitlab.com/g/r.git')
        self.assertIn('Select the GitLab account', captured['prompt'])

    # --- multiple accounts, CI mode ---

    def test_multiple_accounts_ci_mode_raises(self):
        accounts = [{'Username': 'account-one'}, {'Username': 'account-two'}]
        with self.assertRaises(AmplifyError) as ctx:
            self._call(accounts, ci_mode=True)
        self.assertIn('Multiple GitLab accounts', str(ctx.exception))
        # Both escape hatches must be named: the non-interactive one
        # (--git-owner) is the only one a pipeline can actually take.
        self.assertIn('--git-owner', str(ctx.exception))
        self.assertIn('unset CI', str(ctx.exception))


class TestNormalizeGitOwner(unittest.TestCase):
    """--git-owner value handling."""

    def test_none_passes_through(self):
        # The flag was not supplied at all -- not an error.
        self.assertIsNone(normalize_git_owner(None))

    def test_value_returned_unchanged(self):
        self.assertEqual(normalize_git_owner('account-one'), 'account-one')

    def test_surrounding_whitespace_stripped(self):
        # The value is forwarded verbatim as GitSource.Owner, where a stray
        # space fails the token lookup with no useful diagnostic.
        self.assertEqual(normalize_git_owner('  account-one\n'), 'account-one')

    def test_empty_string_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            normalize_git_owner('')
        self.assertIn('--git-owner', str(ctx.exception))

    def test_whitespace_only_rejected(self):
        # Must not be treated as "not supplied": falling back to the
        # prompt is exactly what the flag exists to prevent.
        with self.assertRaises(ValidationError):
            normalize_git_owner('   ')


class TestResolveGitlabOwnerExplicitOwner(unittest.TestCase):
    """resolve_gitlab_owner with an explicit owner (--git-owner).

    The flag exists to make the command non-interactive, so it never
    shows the account menu. The owner is checked against the connected
    accounts, so an unconnected one fails before CreateApp.
    """

    def test_explicit_owner_returned(self):
        from awscli.customizations.amplifygen3.git import resolve_gitlab_owner

        api = _make_api_mock(
            [{'Username': 'account-one'}, {'Username': 'account-two'}]
        )
        result = resolve_gitlab_owner(
            api, 'https://gitlab.com/my-group/repo.git', owner='account-two'
        )
        self.assertEqual(result, 'account-two')

    def test_explicit_owner_is_checked_against_connected_accounts(self):
        from awscli.customizations.amplifygen3.git import resolve_gitlab_owner

        api = _make_api_mock([{'Username': 'account-two'}])
        resolve_gitlab_owner(
            api, 'https://gitlab.com/my-group/repo.git', owner='account-two'
        )
        api.list_git_accounts.assert_called_once_with(provider='gitlab')

    def test_explicit_owner_matches_case_insensitively(self):
        # The connected spelling is returned: the service stored
        # the token under that name.
        from awscli.customizations.amplifygen3.git import resolve_gitlab_owner

        api = _make_api_mock([{'Username': 'account-two'}])
        result = resolve_gitlab_owner(
            api, 'https://gitlab.com/my-group/repo.git', owner='Account-Two'
        )
        self.assertEqual(result, 'account-two')

    def test_explicit_owner_never_prompts(self):
        from awscli.customizations.amplifygen3.git import resolve_gitlab_owner

        accounts = [{'Username': 'account-one'}, {'Username': 'account-two'}]
        api = _make_api_mock(accounts)
        with patch(
            'awscli.customizations.amplifygen3.git._arrow_key_menu',
            side_effect=AssertionError('should not show menu'),
        ):
            result = resolve_gitlab_owner(
                api,
                'https://gitlab.com/my-group/repo.git',
                owner='account-two',
            )
        self.assertEqual(result, 'account-two')

    def _unconnected(self, ci_mode, accounts=None, browser_result=True):
        from awscli.customizations.amplifygen3 import git

        api = _make_api_mock(
            [{'Username': 'account-one'}] if accounts is None else accounts
        )
        with (
            patch.object(
                git,
                '_arrow_key_menu',
                side_effect=AssertionError('should not show menu'),
            ),
            patch.object(
                git.webbrowser,
                'open',
                return_value=browser_result,
            ) as mock_open,
        ):
            with self.assertRaises(GitLabConnectionError) as ctx:
                git.resolve_gitlab_owner(
                    api,
                    'https://gitlab.com/my-group/repo.git',
                    ci_mode=ci_mode,
                    owner='not-connected',
                )
        return str(ctx.exception), mock_open, api

    def test_unconnected_owner_raises_naming_the_owner_and_connected_accounts(
        self,
    ):
        message, _, _ = self._unconnected(ci_mode=False)
        self.assertIn(
            "GitLab account 'not-connected' is not connected to Amplify.",
            message,
        )
        self.assertIn('Connected GitLab accounts: account-one.', message)

    def test_unconnected_owner_with_no_accounts_omits_the_list(self):
        # The list only helps spot a typo, so an empty one is left out.
        message, _, _ = self._unconnected(ci_mode=False, accounts=[])
        self.assertNotIn('Connected GitLab accounts', message)

    def test_unconnected_owner_opens_the_authorization_page(self):
        message, mock_open, api = self._unconnected(ci_mode=False)
        api.start_git_authorization.assert_called_once()
        mock_open.assert_called_once_with(_AUTH_URL)
        self.assertIn(_AUTH_URL, message)
        self.assertIn('on the page that just opened', message)

    def test_unconnected_owner_hint_names_the_account_to_sign_in_as(self):
        message, _, _ = self._unconnected(ci_mode=False)
        self.assertIn(
            "  1. Sign in to gitlab.com as 'not-connected'.", message
        )
        self.assertIn('expires in 10 minutes', message)

    def test_unconnected_owner_in_ci_opens_nothing(self):
        message, mock_open, api = self._unconnected(ci_mode=True)
        mock_open.assert_not_called()
        api.start_git_authorization.assert_not_called()
        self.assertIn(_GITLAB_CONNECT_URL, message)
        self.assertIn("Sign in to gitlab.com as 'not-connected'.", message)
        # The console page does not expire.
        self.assertNotIn('expires', message)

    def test_owner_passes_through_when_accounts_cannot_be_listed(self):
        """A pipeline without ListGitConnections permission still works.

        CreateApp stays the authority in that case.
        """
        from botocore.exceptions import EndpointConnectionError

        from awscli.customizations.amplifygen3.git import resolve_gitlab_owner

        for error in (
            AuthError('denied'),
            EndpointConnectionError(endpoint_url='https://x'),
        ):
            with self.subTest(error=type(error).__name__):
                api = _make_api_mock([])
                api.list_git_accounts.side_effect = error
                result = resolve_gitlab_owner(
                    api,
                    'https://gitlab.com/my-group/repo.git',
                    ci_mode=True,
                    owner='not-checked',
                )
                self.assertEqual(result, 'not-checked')

    def test_explicit_owner_wins_in_ci_with_multiple_accounts(self):
        """The case the flag was added for: CI + several accounts."""
        from awscli.customizations.amplifygen3.git import resolve_gitlab_owner

        accounts = [{'Username': 'account-one'}, {'Username': 'account-two'}]
        api = _make_api_mock(accounts)
        result = resolve_gitlab_owner(
            api,
            'https://gitlab.com/my-group/repo.git',
            ci_mode=True,
            owner='account-two',
        )
        self.assertEqual(result, 'account-two')

    def test_owner_none_falls_back_to_resolution(self):
        from awscli.customizations.amplifygen3.git import resolve_gitlab_owner

        api = _make_api_mock([{'Username': 'account-one'}])
        result = resolve_gitlab_owner(
            api, 'https://gitlab.com/account-one/repo.git', owner=None
        )
        self.assertEqual(result, 'account-one')
        api.list_git_accounts.assert_called_once_with(provider='gitlab')

    def test_empty_owner_rejected_before_listing(self):
        from awscli.customizations.amplifygen3.git import resolve_gitlab_owner

        api = _make_api_mock([{'Username': 'account-one'}])
        with self.assertRaises(ValidationError):
            resolve_gitlab_owner(api, 'https://gitlab.com/g/r.git', owner='  ')
        api.list_git_accounts.assert_not_called()


class TestGitLabConnectMessage(unittest.TestCase):
    """Which GitLab link is opened and printed, and that the message says
    a page opened only when one did.

    The console's create page starts GitLab authorization only when no
    account is connected, so the CLI opens the gitlab.com authorization
    page from StartAuthorizationFlow instead. Under CI nothing is opened:
    nobody is at a browser, and on a developer machine an agent-driven
    run would pop a window mid-task.
    """

    _CASES = {
        'no accounts': [],
        'connect new': [{'Username': 'connected'}],
    }

    def _resolve(self, accounts, ci_mode=False, browser=None, auth_error=None):
        from awscli.customizations.amplifygen3 import git

        api = _make_api_mock(accounts)
        if auth_error is not None:
            api.start_git_authorization.side_effect = auth_error
        # The menu, when shown, picks "Connect a new GitLab account...".
        with (
            patch.object(
                git,
                '_arrow_key_menu',
                side_effect=lambda p, items: len(items) - 1,
            ),
            patch.object(
                git.webbrowser,
                'open',
                **(browser or {'return_value': True}),
            ) as mock_open,
        ):
            with self.assertRaises(GitLabConnectionError) as ctx:
                git.resolve_gitlab_owner(
                    api,
                    'https://gitlab.com/other/repo.git',
                    ci_mode=ci_mode,
                )
        return str(ctx.exception), mock_open, api

    def test_opens_and_prints_the_authorization_url(self):
        for case, accounts in self._CASES.items():
            with self.subTest(case=case):
                message, mock_open, api = self._resolve(accounts)
                api.start_git_authorization.assert_called_once_with(
                    'gitlab',
                    _GIT_AUTHORIZATION_REDIRECT_URL,
                )
                mock_open.assert_called_once_with(_AUTH_URL)
                self.assertIn(_AUTH_URL, message)
                self.assertIn('on the page that just opened', message)
                self.assertIn('expires in 10 minutes', message)

    def test_failed_launch_does_not_claim_a_page_opened(self):
        # webbrowser.open can return False without raising, or raise;
        # either way the error stays a GitLabConnectionError.
        for case, accounts in self._CASES.items():
            for browser in (
                {'return_value': False},
                {'side_effect': Exception('no display')},
            ):
                with self.subTest(case=case, browser=browser):
                    message, _, _ = self._resolve(accounts, browser=browser)
                    self.assertNotIn('just opened', message)
                    self.assertIn('Open this link', message)

    def test_connect_new_says_to_sign_in_as_the_other_account(self):
        # GitLab authorizes whoever is signed in, so without this the
        # user reconnects the account that is already connected.
        message, _, _ = self._resolve(self._CASES['connect new'])
        # Signing in comes first: it decides which account GitLab adds.
        self.assertIn(
            '  1. Sign in to gitlab.com as the account you want to connect.',
            message,
        )
        self.assertIn(
            'GitLab connects whichever account is signed in.', message
        )

    def test_falls_back_to_console_page_when_authorization_fails(self):
        from botocore.exceptions import EndpointConnectionError

        for error in (
            AmplifyError('denied'),
            EndpointConnectionError(endpoint_url='https://x'),
        ):
            with self.subTest(error=type(error).__name__):
                message, mock_open, _ = self._resolve(
                    self._CASES['connect new'],
                    auth_error=error,
                )
                mock_open.assert_called_once_with(_GITLAB_CONNECT_URL)
                self.assertIn(_GITLAB_CONNECT_URL, message)
                # The console page does not expire.
                self.assertNotIn('expires', message)

    def test_ci_mode_opens_nothing_and_prints_the_console_page(self):
        message, mock_open, api = self._resolve([], ci_mode=True)
        mock_open.assert_not_called()
        api.start_git_authorization.assert_not_called()
        self.assertIn(_GITLAB_CONNECT_URL, message)
        self.assertIn("can't be done here (CI is set)", message)
        self.assertIn('From a desktop session', message)
        self.assertNotIn('just opened', message)

    def test_never_prints_the_github_link(self):
        # These messages print the GitLab console URL the browser opens,
        # never the provider=github one.
        for ci_mode in (False, True):
            with self.subTest(ci_mode=ci_mode):
                message, _, _ = self._resolve(
                    [],
                    ci_mode=ci_mode,
                    auth_error=AmplifyError('denied'),
                )
                self.assertNotIn(_GIT_CONNECT_URL, message)
                self.assertIn('provider=gitlab', message)


class TestIsGithubUrl(unittest.TestCase):
    def test_github_urls(self):
        from awscli.customizations.amplifygen3.git import is_github_url

        for url in (
            'https://github.com/org/repo.git',
            'https://www.github.com/org/repo',
            'HTTPS://GitHub.com/org/repo',
        ):
            with self.subTest(url=url):
                self.assertTrue(is_github_url(url))

    def test_non_github_urls(self):
        from awscli.customizations.amplifygen3.git import is_github_url

        for url in (
            'https://gitlab.com/org/repo.git',
            'https://notgithub.com/org/repo.git',
            'https://github.example.com/org/repo.git',
        ):
            with self.subTest(url=url):
                self.assertFalse(is_github_url(url))


class TestGithubRepository(unittest.TestCase):
    def _parse(self, url):
        from awscli.customizations.amplifygen3.git import _github_repository

        return _github_repository(url)

    def test_owner_and_name(self):
        self.assertEqual(
            self._parse('https://github.com/acme/app.git'), ('acme', 'app')
        )

    def test_without_dot_git(self):
        self.assertEqual(
            self._parse('https://github.com/acme/app'), ('acme', 'app')
        )

    def test_web_url_keeps_owner_and_name(self):
        self.assertEqual(
            self._parse('https://github.com/acme/app/tree/main'),
            ('acme', 'app'),
        )

    def test_owner_only_is_not_a_repository(self):
        self.assertIsNone(self._parse('https://github.com/acme'))
        self.assertIsNone(self._parse('https://github.com/'))


class TestCheckGithubAccess(unittest.TestCase):
    """Only a repository the AWS Amplify GitHub App installation covers is
    accepted, before app create provisions IAM roles or app edit calls
    UpdateApp. That is the list the console offers.
    """

    _URL = 'https://github.com/acme/app.git'

    _ENTRY = {'RepositoryPath': 'acme/app', 'DefaultBranch': 'develop'}

    def _api(self, failure=None):
        """*failure*: None (listed), a failure code, or an exception."""
        api = MagicMock(region_name=_REGION)
        if isinstance(failure, BaseException):
            api.find_git_repository.side_effect = failure
        elif isinstance(failure, str):
            api.find_git_repository.side_effect = GitConnectionError(
                'raw',
                code=failure,
            )
        else:
            api.find_git_repository.return_value = dict(self._ENTRY)
        return api

    @staticmethod
    def _not_covered():
        from awscli.customizations.amplifygen3.api import (
            GIT_REPOSITORY_ACCESS_DENIED,
        )

        return GIT_REPOSITORY_ACCESS_DENIED

    @staticmethod
    def _not_connected():
        from awscli.customizations.amplifygen3.api import (
            GIT_ACCOUNT_NOT_CONNECTED,
        )

        return GIT_ACCOUNT_NOT_CONNECTED

    def _check(self, api, url=None, ci_mode=False, browser=None):
        error, _ = self._check_with_browser(
            api,
            url=url,
            ci_mode=ci_mode,
            browser=browser,
        )
        return error

    def _check_with_browser(self, api, url=None, ci_mode=False, browser=None):
        from awscli.customizations.amplifygen3 import git

        browser = browser or {'return_value': True}
        with patch.object(git.webbrowser, 'open', **browser) as mock_open:
            try:
                git.check_github_access(api, url or self._URL, ci_mode=ci_mode)
                error = None
            except GitConnectionError as e:
                error = e
        return error, mock_open

    # --- opening the console's GitHub page ---

    def test_rejection_opens_the_github_page(self):
        for failure in (self._not_covered(), self._not_connected()):
            with self.subTest(failure=failure):
                error, mock_open = self._check_with_browser(self._api(failure))
                mock_open.assert_called_once_with(_GIT_CONNECT_URL)
                self.assertIn(
                    'Use the page that just opened, or open this link:',
                    str(error),
                )
                self.assertIn(_GIT_CONNECT_URL, str(error))

    def test_failed_launch_does_not_claim_a_page_opened(self):
        for browser in (
            {'return_value': False},
            {'side_effect': Exception('no display')},
        ):
            with self.subTest(browser=browser):
                error, _ = self._check_with_browser(
                    self._api(self._not_connected()),
                    browser=browser,
                )
                self.assertNotIn('just opened', str(error))
                self.assertIn('Open this link:', str(error))

    def test_ci_mode_opens_no_browser(self):
        error, mock_open = self._check_with_browser(
            self._api(self._not_covered()),
            ci_mode=True,
        )
        mock_open.assert_not_called()
        self.assertNotIn('just opened', str(error))

    def test_covered_or_unchecked_opens_no_browser(self):
        from botocore.exceptions import EndpointConnectionError

        for failure in (
            None,
            EndpointConnectionError(endpoint_url='https://x'),
        ):
            with self.subTest(failure=failure):
                error, mock_open = self._check_with_browser(self._api(failure))
                self.assertIsNone(error)
                mock_open.assert_not_called()

    def test_the_quiet_launcher_is_used(self):
        # Keeps the Node.js DEP0169 warning out of the output, as for GitLab.
        from awscli.customizations.amplifygen3 import git

        with patch.object(git, '_open_in_browser', return_value=True) as quiet:
            with self.assertRaises(GitConnectionError):
                git.check_github_access(
                    self._api(self._not_connected()),
                    self._URL,
                )
        quiet.assert_called_once_with(_GIT_CONNECT_URL)

    def test_covered_repository_passes_and_returns_its_entry(self):
        # app edit reads the default branch from the entry.
        from awscli.customizations.amplifygen3 import git

        entry = git.check_github_access(
            self._api(None), self._URL, ci_mode=True
        )
        self.assertEqual(entry, self._ENTRY)

    def test_checks_the_url_owner_and_path(self):
        # The installation belongs to the owner in the URL (the CLI sends
        # no Owner for GitHub), and the repository is matched by path.
        api = self._api(None)
        self._check(api, url='https://github.com/Acme/my-app.git')
        api.find_git_repository.assert_called_once_with(
            'github',
            'Acme',
            'Acme/my-app',
        )

    def test_owner_not_connected(self):
        error = self._check(self._api(self._not_connected()))
        message = str(error)
        self.assertTrue(
            message.startswith(
                "GitHub account 'acme' is not connected to Amplify."
            )
        )
        self.assertIn("Install the AWS Amplify GitHub App on 'acme'", message)
        self.assertIn('provider=github', message)
        self.assertIn('Run this command again.', message)
        self.assertEqual(error.code, self._not_connected())

    def test_repository_left_out_of_the_installation(self):
        # Also covers a public repository, which CreateApp and UpdateApp
        # would accept because they only check that it can be read.
        error = self._check(self._api(self._not_covered()))
        self.assertEqual(error.code, self._not_covered())
        message = str(error)
        self.assertTrue(
            message.startswith(
                "Amplify can't access the GitHub repository 'acme/app'."
            )
        )
        self.assertIn('Check that the repository URL is correct.', message)
        # An app installed with access to selected repositories only is
        # the common cause, so it comes before the install.
        self.assertIn(
            "If the AWS Amplify GitHub App is installed on 'acme', give it "
            "access to this repository in the app's settings on GitHub.",
            message,
        )
        self.assertIn("If it isn't, install it on 'acme'", message)
        self.assertNotIn('not connected', message)

    def test_other_git_failure_codes_let_the_service_decide(self):
        # Only the two known answers stop the command.
        self.assertIsNone(self._check(self._api('SOMETHING_ELSE')))

    def test_list_too_long_to_search_lets_the_service_decide(self):
        from awscli.customizations.amplifygen3 import git

        api = MagicMock(region_name=_REGION)
        api.find_git_repository.return_value = None
        self.assertIsNone(
            git.check_github_access(api, self._URL, ci_mode=True)
        )

    def test_error_class_keeps_the_configuration_exit_code(self):
        from awscli.customizations.amplifygen3.exit_codes import (
            CONFIGURATION_ERROR_RC,
        )

        error = self._check(self._api(self._not_covered()))
        self.assertEqual(error.exit_code, CONFIGURATION_ERROR_RC)

    def test_ci_mode_says_to_connect_from_a_desktop_session(self):
        error = self._check(self._api(self._not_connected()), ci_mode=True)
        self.assertIn("can't be done here (CI is set)", str(error))

    def test_check_that_cannot_run_lets_the_service_decide(self):
        from botocore.exceptions import EndpointConnectionError

        for failure in (
            AuthError('no ListRepositories permission'),
            EndpointConnectionError(endpoint_url='https://x'),
        ):
            with self.subTest(failure=type(failure).__name__):
                self.assertIsNone(self._check(self._api(failure)))

    def test_url_without_repository_skips_the_check(self):
        api = self._api(self._not_covered())
        self.assertIsNone(self._check(api, url='https://github.com/acme'))
        api.find_git_repository.assert_not_called()

    def test_ssh_url_is_checked_as_owner_and_path(self):
        api = self._api(self._not_connected())
        error = self._check(api, url='git@github.com:acme/app.git')
        api.find_git_repository.assert_called_once_with(
            'github',
            'acme',
            'acme/app',
        )
        self.assertIn("on 'acme',", str(error))


class TestGitlabRepository(unittest.TestCase):
    def _parse(self, url):
        from awscli.customizations.amplifygen3.git import _gitlab_repository

        return _gitlab_repository(url)

    def test_personal_repository(self):
        self.assertEqual(
            self._parse('https://gitlab.com/alice/app.git'),
            ('app', 'alice/app'),
        )

    def test_subgroup_repository_keeps_the_full_path(self):
        # CreateApp splits off the last segment as the repository and keeps
        # every segment before it as the namespace.
        self.assertEqual(
            self._parse('https://gitlab.com/grp/sub/app'),
            ('app', 'grp/sub/app'),
        )

    def test_namespace_only_is_not_a_repository(self):
        self.assertIsNone(self._parse('https://gitlab.com/grp'))
        self.assertIsNone(self._parse('https://gitlab.com/'))
        self.assertIsNone(self._parse('https://gitlab.com/grp/.git'))


class TestCheckGitlabAccess(unittest.TestCase):
    """GitLab access is checked before app create provisions IAM roles."""

    _URL = 'https://gitlab.com/grp/sub/app.git'
    _AUTHORIZE_URL = 'https://gitlab.com/oauth/authorize?state=abc'

    def _api(self, access=True):
        api = MagicMock(region_name=_REGION)
        if isinstance(access, BaseException):
            api.can_access_git_repository.side_effect = access
        else:
            api.can_access_git_repository.return_value = access
        api.start_git_authorization.return_value = self._AUTHORIZE_URL
        return api

    def _check(
        self, api, url=None, owner='alice', ci_mode=False, browser=None
    ):
        from awscli.customizations.amplifygen3 import git

        browser = browser or {'return_value': True}
        with patch.object(git.webbrowser, 'open', **browser) as mock_open:
            try:
                git.check_gitlab_access(
                    api,
                    url or self._URL,
                    owner,
                    ci_mode=ci_mode,
                )
                error = None
            except GitLabConnectionError as e:
                error = e
        return error, mock_open

    def test_access_passes_without_opening_a_browser(self):
        api = self._api(access=True)
        error, mock_open = self._check(api)
        self.assertIsNone(error)
        mock_open.assert_not_called()
        api.start_git_authorization.assert_not_called()

    def test_checks_the_owner_and_full_path_like_create_app(self):
        api = self._api(access=True)
        self._check(api, owner='alice')
        api.can_access_git_repository.assert_called_once_with(
            'gitlab',
            'alice',
            'app',
            'grp/sub/app',
        )

    def test_ssh_url_is_checked_as_the_https_path(self):
        api = self._api(access=True)
        self._check(api, url='git@gitlab.com:grp/app.git')
        api.can_access_git_repository.assert_called_once_with(
            'gitlab',
            'alice',
            'app',
            'grp/app',
        )

    def test_no_access_names_the_account_and_repository(self):
        error, mock_open = self._check(self._api(access=False))
        message = str(error)
        self.assertTrue(
            message.startswith(
                "GitLab account 'alice' can't access the repository "
                "'grp/sub/app'. Check that the repository URL is correct."
            )
        )
        self.assertIn('If it is, connect a GitLab account that can:', message)
        self.assertIn(
            '1. Sign in to gitlab.com as an account that can access the '
            'repository.',
            message,
        )
        self.assertIn(self._AUTHORIZE_URL, message)
        self.assertIn('Run this command again.', message)
        mock_open.assert_called_once_with(self._AUTHORIZE_URL)

    def test_ci_mode_opens_nothing_and_starts_no_authorization(self):
        api = self._api(access=False)
        error, mock_open = self._check(api, ci_mode=True)
        mock_open.assert_not_called()
        api.start_git_authorization.assert_not_called()
        self.assertIn("can't be done here (CI is set)", str(error))
        self.assertIn(_GITLAB_CONNECT_URL, str(error))
        # The CI intro replaces the one that names the account, so the
        # sign-in step must name it itself.
        self.assertIn(
            'Sign in to gitlab.com as an account that can access the '
            'repository.',
            str(error),
        )

    def test_error_class_keeps_the_configuration_exit_code(self):
        from awscli.customizations.amplifygen3.exit_codes import (
            CONFIGURATION_ERROR_RC,
        )

        error, _ = self._check(self._api(access=False), ci_mode=True)
        self.assertEqual(error.exit_code, CONFIGURATION_ERROR_RC)

    def test_check_that_cannot_run_lets_create_app_decide(self):
        from botocore.exceptions import EndpointConnectionError

        for failure in (
            AuthError('no ListGitBranches permission'),
            EndpointConnectionError(endpoint_url='https://x'),
        ):
            with self.subTest(failure=type(failure).__name__):
                error, mock_open = self._check(self._api(access=failure))
                self.assertIsNone(error)
                mock_open.assert_not_called()

    def test_url_without_repository_skips_the_check(self):
        api = self._api(access=False)
        error, _ = self._check(api, url='https://gitlab.com/grp')
        self.assertIsNone(error)
        api.can_access_git_repository.assert_not_called()

    def _check_from_flag(self, ci_mode):
        from awscli.customizations.amplifygen3 import git

        with patch.object(git.webbrowser, 'open', return_value=True):
            with self.assertRaises(GitLabConnectionError) as ctx:
                git.check_gitlab_access(
                    self._api(access=False),
                    self._URL,
                    'alice',
                    ci_mode=ci_mode,
                    owner_from_flag=True,
                )
        return str(ctx.exception)

    def test_owner_from_flag_says_to_pass_the_new_account(self):
        # Running again with the same --git-owner would fail the same
        # way, so the steps say to point the flag at the new account.
        for ci_mode in (False, True):
            with self.subTest(ci_mode=ci_mode):
                message = self._check_from_flag(ci_mode)
                self.assertIn(
                    '3. Set --git-owner to the account you connected.\n'
                    '  4. Run this command again.',
                    message,
                )
                self.assertIn(
                    'Sign in to gitlab.com as an account that can access '
                    'the repository.',
                    message,
                )

    def test_owner_not_from_flag_has_no_flag_step(self):
        error, _ = self._check(self._api(access=False))
        self.assertNotIn('--git-owner', str(error))


class TestGitAccessError(unittest.TestCase):
    """Guidance for a git failure CreateApp or UpdateApp reported."""

    _AUTHORIZE_URL = 'https://gitlab.com/oauth/authorize?state=abc'

    def _error(self, code):
        return GitConnectionError('raw', code=code, request_id='req-1')

    def _run(self, url, code, owner=None, ci_mode=True, owner_from_flag=False):
        from awscli.customizations.amplifygen3 import git

        api = MagicMock(region_name=_REGION)
        api.start_git_authorization.return_value = self._AUTHORIZE_URL
        with patch.object(
            git, '_open_in_browser', return_value=True
        ) as browser:
            result = git.git_access_error(
                api,
                url,
                self._error(code),
                owner=owner,
                ci_mode=ci_mode,
                owner_from_flag=owner_from_flag,
            )
        return result, browser

    # --- GitHub ---

    def test_github_access_denied_covers_an_app_scoped_to_other_repos(self):
        from awscli.customizations.amplifygen3.api import (
            GIT_REPOSITORY_ACCESS_DENIED,
        )

        error, _ = self._run(
            'https://github.com/acme/app.git',
            GIT_REPOSITORY_ACCESS_DENIED,
        )
        message = str(error)
        self.assertIsInstance(error, GitConnectionError)
        self.assertTrue(
            message.startswith(
                "Amplify can't access the GitHub repository 'acme/app'. Check "
                'that the repository URL is correct.'
            )
        )
        self.assertIn(
            "If the AWS Amplify GitHub App is installed on 'acme', give it "
            'access to this repository',
            message,
        )
        self.assertIn(_GIT_CONNECT_URL, message)
        self.assertNotIn('not connected', message)

    def test_github_not_connected_names_the_owner(self):
        from awscli.customizations.amplifygen3.api import (
            GIT_ACCOUNT_NOT_CONNECTED,
        )

        error, _ = self._run(
            'git@github.com:acme/app.git',
            GIT_ACCOUNT_NOT_CONNECTED,
        )
        message = str(error)
        self.assertTrue(
            message.startswith(
                "GitHub account 'acme' is not connected to Amplify."
            )
        )
        self.assertIn(
            "1. Install the AWS Amplify GitHub App on 'acme', the account "
            'or organization that owns the repository.',
            message,
        )

    def test_github_page_opens_outside_ci_only(self):
        from awscli.customizations.amplifygen3.api import (
            GIT_REPOSITORY_ACCESS_DENIED,
        )

        error, browser = self._run(
            'https://github.com/acme/app',
            GIT_REPOSITORY_ACCESS_DENIED,
            ci_mode=False,
        )
        browser.assert_called_once_with(_GIT_CONNECT_URL)
        self.assertIn('Use the page that just opened', str(error))
        _, browser = self._run(
            'https://github.com/acme/app',
            GIT_REPOSITORY_ACCESS_DENIED,
        )
        browser.assert_not_called()

    # --- GitLab ---

    def test_gitlab_access_denied_matches_the_create_pre_check(self):
        from awscli.customizations.amplifygen3.api import (
            GIT_REPOSITORY_ACCESS_DENIED,
        )

        error, browser = self._run(
            'https://gitlab.com/grp/sub/app.git',
            GIT_REPOSITORY_ACCESS_DENIED,
            owner='alice',
            ci_mode=False,
        )
        message = str(error)
        self.assertIsInstance(error, GitLabConnectionError)
        self.assertTrue(
            message.startswith(
                "GitLab account 'alice' can't access the repository "
                "'grp/sub/app'. Check that the repository URL is correct."
            )
        )
        self.assertIn('If it is, connect a GitLab account that can:', message)
        self.assertIn(self._AUTHORIZE_URL, message)
        self.assertNotIn('--git-owner', message)
        browser.assert_called_once_with(self._AUTHORIZE_URL)

    def test_gitlab_access_denied_with_flag_says_to_pass_the_new_account(self):
        from awscli.customizations.amplifygen3.api import (
            GIT_REPOSITORY_ACCESS_DENIED,
        )

        error, _ = self._run(
            'https://gitlab.com/grp/app',
            GIT_REPOSITORY_ACCESS_DENIED,
            owner='alice',
            owner_from_flag=True,
        )
        self.assertIn(
            '3. Set --git-owner to the account you connected.\n'
            '  4. Run this command again.',
            str(error),
        )

    def test_gitlab_not_connected_says_to_connect_that_account(self):
        from awscli.customizations.amplifygen3.api import (
            GIT_ACCOUNT_NOT_CONNECTED,
        )

        error, _ = self._run(
            'https://gitlab.com/grp/app',
            GIT_ACCOUNT_NOT_CONNECTED,
            owner='alice',
        )
        message = str(error)
        self.assertTrue(
            message.startswith(
                "GitLab account 'alice' is not connected to Amplify."
            )
        )
        self.assertIn("1. Sign in to gitlab.com as 'alice'.", message)
        self.assertIn(_GITLAB_CONNECT_URL, message)

    # --- shared behavior ---

    def test_missing_code_is_treated_as_access_denied(self):
        error, _ = self._run('https://github.com/acme/app', None)
        self.assertIn("Amplify can't access the GitHub repository", str(error))

    def test_code_request_id_and_exit_code_are_kept(self):
        from awscli.customizations.amplifygen3.api import (
            GIT_ACCOUNT_NOT_CONNECTED,
        )
        from awscli.customizations.amplifygen3.exit_codes import (
            CONFIGURATION_ERROR_RC,
        )

        for url in ('https://github.com/acme/app', 'https://gitlab.com/g/app'):
            with self.subTest(url=url):
                error, _ = self._run(url, GIT_ACCOUNT_NOT_CONNECTED, owner='g')
                self.assertEqual(error.code, GIT_ACCOUNT_NOT_CONNECTED)
                self.assertEqual(error.request_id, 'req-1')
                self.assertEqual(error.exit_code, CONFIGURATION_ERROR_RC)

    def test_other_hosts_and_no_url_return_the_error_unchanged(self):
        original = self._error(None)
        from awscli.customizations.amplifygen3 import git

        for url in ('https://bitbucket.org/acme/app', None, ''):
            with self.subTest(url=url):
                self.assertIs(
                    git.git_access_error(MagicMock(), url, original),
                    original,
                )


class TestNormalizeGitBranch(unittest.TestCase):
    def _normalize(self, value):
        from awscli.customizations.amplifygen3.git import normalize_git_branch

        return normalize_git_branch(value)

    def test_absent_flag_is_none(self):
        self.assertIsNone(self._normalize(None))

    def test_strips_whitespace(self):
        self.assertEqual(self._normalize('  release/1.0 '), 'release/1.0')

    def test_empty_or_blank_is_rejected(self):
        for value in ('', '   '):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError) as ctx:
                    self._normalize(value)
                self.assertIn('--git-branch', str(ctx.exception))


class TestProductionBranchFromPatterns(unittest.TestCase):
    """The app's production branch is read off the production
    environment's BranchMatchPatterns, since GetApp carries none."""

    def _from(self, patterns):
        from awscli.customizations.amplifygen3.git import (
            production_branch_from_patterns,
        )

        return production_branch_from_patterns(patterns)

    def test_single_literal_branch_is_returned(self):
        for branch in ('main', 'release/1.2', 'feature_x-y.z'):
            with self.subTest(branch=branch):
                self.assertEqual(self._from([branch]), branch)

    def test_patterns_that_name_no_single_branch_return_none(self):
        for patterns in (
            None,
            [],
            ['release/*'],
            ['!main'],
            ['*', '!main'],
            ['main', 'develop'],
            [''],
        ):
            with self.subTest(patterns=patterns):
                self.assertIsNone(self._from(patterns))


class TestCheckProductionBranch(unittest.TestCase):
    """The branch check app create and app edit share."""

    def _check(self, branch, **kwargs):
        from awscli.customizations.amplifygen3.git import (
            check_production_branch,
        )

        return check_production_branch(branch, **kwargs)

    def test_ordinary_branch_names_pass(self):
        for branch in ('main', 'release/1.2', 'feature_x-y.z', 'v2'):
            with self.subTest(branch=branch):
                self.assertIsNone(self._check(branch))

    def test_names_production_refuses_are_rejected(self):
        # Wildcards and negations are patterns, not a branch; the other
        # characters are outside the service's pattern set.
        for branch in ('release/*', '!main', 'feat+x', 'a b', 'ü'):
            with self.subTest(branch=branch):
                with self.assertRaises(ValidationError) as ctx:
                    self._check(branch)
                message = str(ctx.exception)
                self.assertIn(
                    f"The production environment can't track the branch "
                    f"'{branch}'.",
                    message,
                )
                self.assertIn(
                    'Pass --git-branch with a different branch.',
                    message,
                )

    def test_default_branch_is_named_as_such(self):
        with self.assertRaises(ValidationError) as ctx:
            self._check('feat+x', from_default=True)
        self.assertIn(
            "can't track the branch 'feat+x' (the repository's default "
            "branch).",
            str(ctx.exception),
        )


class TestDefaultProductionBranch(unittest.TestCase):
    """The branch app create and app edit use without --git-branch."""

    def _pick(self, url, api=None, **kwargs):
        from awscli.customizations.amplifygen3.git import (
            default_production_branch,
        )

        api = api or MagicMock()
        return default_production_branch(api, url, **kwargs), api

    def test_github_uses_the_entry_from_the_installation_check(self):
        result, api = self._pick(
            'https://github.com/acme/app',
            github_entry={
                'RepositoryPath': 'acme/app',
                'DefaultBranch': 'develop',
            },
        )
        self.assertEqual(result, ('develop', True))
        api.find_git_repository.assert_not_called()

    def test_github_without_an_entry_falls_back_to_main(self):
        # The installation check couldn't run; a second lookup would fail
        # the same way, so none is made.
        result, api = self._pick('https://github.com/acme/app')
        self.assertEqual(result, ('main', False))
        api.find_git_repository.assert_not_called()

    def test_gitlab_reads_the_owner_repository_list(self):
        api = MagicMock(region_name=_REGION)
        api.find_git_repository.return_value = {
            'RepositoryPath': 'grp/sub/app',
            'DefaultBranch': 'master',
        }
        result, _ = self._pick(
            'https://gitlab.com/grp/sub/app.git',
            api=api,
            owner='account-one',
        )
        self.assertEqual(result, ('master', True))
        api.find_git_repository.assert_called_once_with(
            'gitlab',
            'account-one',
            'grp/sub/app',
        )

    def test_gitlab_lookup_failure_falls_back_to_main(self):
        api = MagicMock(region_name=_REGION)
        api.find_git_repository.side_effect = GitConnectionError('not listed')
        result, _ = self._pick(
            'https://gitlab.com/grp/app',
            api=api,
            owner='account-one',
        )
        self.assertEqual(result, ('main', False))

    def test_entry_without_a_default_branch_falls_back_to_main(self):
        for entry in (
            {'RepositoryPath': 'acme/app'},
            {'DefaultBranch': ''},
            'not-a-dict',
        ):
            with self.subTest(entry=entry):
                result, _ = self._pick(
                    'https://github.com/acme/app',
                    github_entry=entry,
                )
                self.assertEqual(result, ('main', False))


class TestOpenInBrowser(unittest.TestCase):
    """Node.js warnings from the browser launcher stay out of the output.

    In VS Code-based remote terminals (including Kiro), ``BROWSER`` runs
    the editor's bundled Node.js, which printed a DEP0169 ``url.parse()``
    DeprecationWarning above the CLI's own message.
    """

    def _open_capturing_env(self, environ):
        from awscli.customizations.amplifygen3 import git

        seen = {}

        def fake_open(url):
            seen['value'] = os.environ.get('NODE_NO_WARNINGS')
            return True

        with patch.dict(os.environ, environ, clear=False):
            if 'NODE_NO_WARNINGS' not in environ:
                os.environ.pop('NODE_NO_WARNINGS', None)
            with patch.object(git.webbrowser, 'open', side_effect=fake_open):
                result = git._open_in_browser('https://gitlab.com/x')
            after = os.environ.get('NODE_NO_WARNINGS')
        return result, seen['value'], after

    def test_warnings_are_off_while_the_launcher_runs(self):
        result, during, _ = self._open_capturing_env({})
        self.assertTrue(result)
        self.assertEqual(during, '1')

    def test_unset_variable_is_removed_again(self):
        _, _, after = self._open_capturing_env({})
        self.assertIsNone(after)

    def test_existing_value_is_restored(self):
        _, during, after = self._open_capturing_env({'NODE_NO_WARNINGS': '0'})
        self.assertEqual(during, '1')
        self.assertEqual(after, '0')

    def test_launcher_error_returns_false_and_restores_value(self):
        # Best-effort: a launcher failure must not replace the caller's
        # actionable error, and the environment is still restored.
        from awscli.customizations.amplifygen3 import git

        with patch.dict(os.environ, {'NODE_NO_WARNINGS': '0'}, clear=False):
            with patch.object(
                git.webbrowser,
                'open',
                side_effect=OSError('no display'),
            ):
                self.assertFalse(git._open_in_browser('https://gitlab.com/x'))
            self.assertEqual(os.environ.get('NODE_NO_WARNINGS'), '0')

    def test_connect_flow_uses_the_quiet_launcher(self):
        from awscli.customizations.amplifygen3 import git

        api = _make_api_mock([])
        with patch.object(git, '_open_in_browser', return_value=True) as quiet:
            opened, url = git._open_gitlab_connect(api)
        quiet.assert_called_once_with(_AUTH_URL)
        self.assertTrue(opened)


@contextlib.contextmanager
def _in(directory):
    previous = os.getcwd()
    os.chdir(directory)
    try:
        yield
    finally:
        os.chdir(previous)


def _git(*args):
    subprocess.run(
        ['git', *args],
        check=True,
        capture_output=True,
        env={
            **os.environ,
            'GIT_AUTHOR_NAME': 't',
            'GIT_AUTHOR_EMAIL': 't@example.com',
            'GIT_COMMITTER_NAME': 't',
            'GIT_COMMITTER_EMAIL': 't@example.com',
        },
    )


class TestWorkingTreeState(unittest.TestCase):
    """``working_tree_state`` reads a real git repository, so these use one."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Resolved: macOS temp directories are symlinks.
        self.root = os.path.realpath(tmp.name)
        ceiling = patch.dict(
            os.environ, {'GIT_CEILING_DIRECTORIES': os.path.dirname(self.root)}
        )
        ceiling.start()
        self.addCleanup(ceiling.stop)
        self.repo = os.path.join(self.root, 'repo')
        os.mkdir(self.repo)
        with _in(self.repo):
            _git('init', '-q', '-b', 'main')
            self._write('a.txt', 'a')
            self._write('b.txt', 'b')
            _git('add', '.')
            _git('commit', '-q', '-m', 'init')

    def _write(self, name, text):
        path = os.path.join(self.repo, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            f.write(text)

    def test_a_clean_tree_on_a_branch(self):
        with _in(self.repo):
            self.assertEqual(working_tree_state(), ('main', 0))

    def test_another_branch_is_named(self):
        with _in(self.repo):
            _git('checkout', '-q', '-b', 'feature/x')
            self.assertEqual(working_tree_state(), ('feature/x', 0))

    def test_modified_deleted_and_untracked_files_each_count(self):
        self._write('a.txt', 'changed')
        os.remove(os.path.join(self.repo, 'b.txt'))
        self._write('new.txt', 'n')
        with _in(self.repo):
            self.assertEqual(working_tree_state(), ('main', 3))

    def test_a_staged_change_counts(self):
        self._write('a.txt', 'changed')
        with _in(self.repo):
            _git('add', 'a.txt')
            self.assertEqual(working_tree_state(), ('main', 1))

    def test_ignored_files_do_not_count(self):
        self._write('.gitignore', 'ignored.log\n')
        with _in(self.repo):
            _git('add', '.gitignore')
            _git('commit', '-q', '-m', 'ignore')
            self._write('ignored.log', 'x')
            self.assertEqual(working_tree_state(), ('main', 0))

    def test_a_detached_head_has_no_branch(self):
        with _in(self.repo):
            _git('checkout', '-q', '--detach')
            self.assertEqual(working_tree_state(), (None, 0))

    def test_a_subdirectory_reports_the_whole_repository(self):
        self._write('pkg/web/z.txt', 'z')
        with _in(os.path.join(self.repo, 'pkg', 'web')):
            self.assertEqual(working_tree_state(), ('main', 1))

    def test_a_directory_that_is_not_a_repository_is_unknown(self):
        plain = os.path.join(self.root, 'plain')
        os.mkdir(plain)
        with _in(plain):
            self.assertIsNone(working_tree_state())

    def test_git_that_will_not_run_is_unknown(self):
        with patch(
            'awscli.customizations.amplifygen3.git.subprocess.run',
            side_effect=FileNotFoundError('git'),
        ):
            self.assertIsNone(working_tree_state())

    def test_git_that_times_out_is_unknown(self):
        with patch(
            'awscli.customizations.amplifygen3.git.subprocess.run',
            side_effect=subprocess.TimeoutExpired('git', 30),
        ):
            self.assertIsNone(working_tree_state())

    def test_a_status_that_fails_is_unknown(self):
        def run(args, **kwargs):
            code = 1 if args[1] == 'status' else 0
            out = 'true\n' if args[1] == 'rev-parse' else 'main\n'
            return subprocess.CompletedProcess(args, code, out, '')

        with patch(
            'awscli.customizations.amplifygen3.git.subprocess.run',
            side_effect=run,
        ):
            self.assertIsNone(working_tree_state())


if __name__ == '__main__':
    unittest.main()
