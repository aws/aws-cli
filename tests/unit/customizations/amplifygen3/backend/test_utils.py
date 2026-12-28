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
import re
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from awscli.bcdoc.restdoc import ReSTDocument
from awscli.customizations.amplifygen3.backend.db.connect import (
    BackendDbConnectCommand,
)
from awscli.customizations.amplifygen3.backend.db.dump import (
    BackendDbDumpCommand,
)
from awscli.customizations.amplifygen3.backend.db.inspect import (
    BackendDbInspectCommand,
)
from awscli.customizations.amplifygen3.backend.db.lint import (
    BackendDbLintCommand,
)
from awscli.customizations.amplifygen3.backend.db.query import (
    BackendDbQueryCommand,
)
from awscli.customizations.amplifygen3.backend.db.report import (
    BackendDbReportCommand,
)
from awscli.customizations.amplifygen3.backend.db.token import (
    BackendDbTokenCommand,
)
from awscli.customizations.amplifygen3.backend.gen_types import (
    BackendGenTypesCommand,
)
from awscli.customizations.amplifygen3.backend.info import BackendInfoCommand
from awscli.customizations.amplifygen3.backend.publishable_key import (
    PublishableKeyGetCommand,
    PublishableKeyListCommand,
    PublishableKeyRevokeCommand,
)
from awscli.customizations.amplifygen3.backend.seed import BackendSeedCommand
from awscli.customizations.amplifygen3.backend.user import (
    UserCreateCommand,
    UserDeleteCommand,
    UserEditCommand,
    UserGetCommand,
    UserListCommand,
)
from awscli.customizations.amplifygen3.backend.utils import (
    branch_arn_from,
    build_branch_arg_table,
    build_target_arg_table,
    named_branch_arn,
    resolve_branch_arn,
    resolve_target_arn,
    single_branch_arn,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
    ValidationError,
)


_PLACEHOLDER = re.compile(r'<[a-z][a-z0-9 _-]*>')

_EXAMPLE_ARN = (
    'arn:aws:amplifygen3:<region>:<account>:app/<app>/environment/<env>/'
    'branch/<name>'
)


def _rendered(text):
    """``text`` as the help renderer emits it.

    ``help_text`` does not reach the terminal verbatim: the doc pipeline
    feeds it to bcdoc's ``DocStringParser``, which is an ``HTMLParser``.
    """
    doc = ReSTDocument()
    doc.include_doc_string(text)
    value = doc.getvalue()
    return value.decode('utf-8') if isinstance(value, bytes) else value


class TestBranchTargetingHelpSurvivesTheRenderer(unittest.TestCase):
    """The branch-targeting help these tables build is shared by every
    publishable-key, backend user and database leaf, so one unescaped
    placeholder here is wrong in ~17 help pages.

    Written bare, ``<region>`` and friends are each read as a start tag by
    the HTMLParser and dropped, which rendered the example as
    ``arn:aws:amplifygen3:::app//environment//branch/``.
    """

    TABLES = (
        ('build_branch_arg_table', build_branch_arg_table),
        ('build_target_arg_table', build_target_arg_table),
    )

    def test_the_example_arn_keeps_its_placeholders(self):
        for name, build in self.TABLES:
            with self.subTest(table=name):
                help_text = build('env help')['branch-arn'].documentation
                self.assertIn(_EXAMPLE_ARN, _rendered(help_text))

    def test_no_help_text_here_leaves_a_placeholder_unescaped(self):
        # The rule, not just this one example: a bare <...> anywhere in
        # these help strings is silently eaten, so write &lt;...&gt;.
        for name, build in self.TABLES:
            for arg_name, arg in build('env help').items():
                text = arg.documentation or ''
                with self.subTest(table=name, arg=arg_name):
                    found = _PLACEHOLDER.findall(text)
                    self.assertEqual(
                        found,
                        [],
                        f'--{arg_name} writes {found} bare; the help '
                        'renderer parses help text as HTML and drops it. '
                        'Write &lt;...&gt; instead.',
                    )

    def test_the_renderer_really_does_drop_a_bare_placeholder(self):
        # Pins the mechanism the other two tests rely on, so a future
        # reader can see why the escaping is there rather than deleting it.
        self.assertEqual(
            _rendered('app/<app>/environment/<env>'), 'app//environment/'
        )
        self.assertEqual(
            _rendered('app/&lt;app&gt;/environment/&lt;env&gt;'),
            'app/<app>/environment/<env>',
        )


class TestBranchArnFrom(unittest.TestCase):
    """The pick of the one branch, which takes the branches already listed so
    a caller that listed them does not list them again."""

    ARN = 'arn:aws:amplifygen3:us-east-1:123456789012:app/myapp/environment/preview/branch/'

    def _branches(self, *names):
        return [{'BranchArn': self.ARN + name} for name in names]

    def test_the_one_branch(self):
        self.assertEqual(
            branch_arn_from(self._branches('b1'), 'myapp', 'preview'),
            self.ARN + 'b1',
        )

    def test_no_branch_says_the_app_may_have_no_backend(self):
        with self.assertRaises(AmplifyResourceNotFoundError) as raised:
            branch_arn_from([], 'myapp', 'preview')
        message = str(raised.exception)
        self.assertIn(
            "No branch found for environment 'preview' of app 'myapp'", message
        )
        self.assertIn('no backend', message)

    def test_several_branches_are_named_with_their_git_branches(self):
        branches = self._branches('b1', 'b2')
        branches[1]['GitBranchName'] = 'feature'
        with self.assertRaises(ValidationError) as raised:
            branch_arn_from(branches, 'myapp', 'preview')
        lines = str(raised.exception).splitlines()
        self.assertEqual(
            lines[0],
            "The environment 'preview' of app 'myapp' has 2 branches. "
            'Pass --branch-arn with one of:',
        )
        self.assertEqual(lines[1], f'  {self.ARN}b1')
        self.assertEqual(lines[2], f'  {self.ARN}b2 (git branch feature)')

    def test_single_branch_arn_lists_once_and_picks_the_same_way(self):
        api = MagicMock()
        api.list_branches.return_value = self._branches('b1')
        self.assertEqual(
            single_branch_arn(api, 'myapp', 'preview'),
            self.ARN + 'b1',
        )
        api.list_branches.assert_called_once_with('myapp', 'preview')
        api.list_branches.return_value = self._branches('b1', 'b2')
        with self.assertRaises(ValidationError):
            single_branch_arn(api, 'myapp', 'preview')


if __name__ == '__main__':
    unittest.main()


_BRANCH_ARN_BASE = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/myapp/environment/'
    'preview/branch/'
)


def _named_api(
    names=('source-upload', 'feature-a'), git=None, deployments=None
):
    """An API client whose environment has branches ``names``.

    ``git`` maps a branch name to the git branch it was made for;
    ``deployments`` maps a deployment id to the branch it ran against.
    """
    git = git or {}
    api = MagicMock()

    def get_branch(app, environment, name):
        if name not in names:
            raise AmplifyResourceNotFoundError(
                'The specified branch does not exist.'
            )
        return {'BranchName': name, 'BranchArn': _BRANCH_ARN_BASE + name}

    def get_deployment(app, environment, deployment_id):
        return {
            'AppName': app,
            'EnvironmentName': environment,
            'DeploymentId': deployment_id,
            'Branch': {
                'BranchArn': _BRANCH_ARN_BASE + deployments[deployment_id]
            },
        }

    api.get_branch.side_effect = get_branch
    api.get_deployment.side_effect = get_deployment
    api.list_branches.return_value = [
        {
            'BranchName': name,
            'BranchArn': _BRANCH_ARN_BASE + name,
            **({'GitBranchName': git[name]} if name in git else {}),
        }
        for name in names
    ]
    return api


def _named_args(**overrides):
    base = dict(
        app='myapp',
        env='preview',
        branch_arn=None,
        branch_name=None,
        deployment_id=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _headless():
    """A headless (``CI``) session, so a refusal is raised, not a menu."""
    return patch(
        'awscli.customizations.amplifygen3.backend.utils.is_headless',
        return_value=True,
    )


class TestNamedBranchArn(unittest.TestCase):
    """``--branch-name``: the branch of that name in the environment."""

    def test_the_name_resolves_with_one_get_branch(self):
        api = _named_api()
        arn = named_branch_arn(api, 'myapp', 'preview', 'feature-a')
        self.assertEqual(arn, _BRANCH_ARN_BASE + 'feature-a')
        api.get_branch.assert_called_once_with('myapp', 'preview', 'feature-a')
        api.list_branches.assert_not_called()

    def test_surrounding_whitespace_is_ignored(self):
        api = _named_api()
        self.assertEqual(
            named_branch_arn(api, 'myapp', 'preview', ' source-upload '),
            _BRANCH_ARN_BASE + 'source-upload',
        )

    def test_a_name_the_environment_lacks_names_the_ones_it_has(self):
        api = _named_api(git={'feature-a': 'feature/a'})
        with self.assertRaises(AmplifyResourceNotFoundError) as raised:
            named_branch_arn(api, 'myapp', 'preview', 'production')
        message = str(raised.exception)
        self.assertIn(
            "The environment 'preview' of app 'myapp' has no branch named "
            "'production'.",
            message,
        )
        self.assertIn(
            'Its branches: source-upload, feature-a (git branch feature/a).',
            message,
        )
        self.assertIn('--env', raised.exception.hint)
        self.assertIn(
            "branch list --app myapp --env preview", raised.exception.hint
        )

    def test_an_environment_with_no_branches_says_why(self):
        api = _named_api(names=())
        with self.assertRaises(AmplifyResourceNotFoundError) as raised:
            named_branch_arn(api, 'myapp', 'preview', 'source-upload')
        message = str(raised.exception)
        self.assertIn('has no branches', message)
        self.assertIn('no backend', message)

    def test_a_missing_app_or_environment_keeps_its_own_error(self):
        api = _named_api()
        api.list_branches.side_effect = AmplifyResourceNotFoundError(
            "App with name 'myapp' not found"
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as raised:
            named_branch_arn(api, 'myapp', 'preview', 'nope')
        self.assertEqual(
            str(raised.exception), "App with name 'myapp' not found"
        )

    def test_a_branch_that_appears_between_the_two_calls_is_not_hidden(self):
        # GetBranch missed it, ListBranches has it: the service's own
        # not-found stands, instead of an error that says it is not there.
        api = _named_api()
        api.get_branch.side_effect = AmplifyResourceNotFoundError(
            'The specified branch does not exist.'
        )
        with self.assertRaises(AmplifyResourceNotFoundError) as raised:
            named_branch_arn(api, 'myapp', 'preview', 'feature-a')
        self.assertEqual(
            str(raised.exception), 'The specified branch does not exist.'
        )

    def test_other_errors_are_not_turned_into_not_found(self):
        api = _named_api()
        api.get_branch.side_effect = ValidationError('denied')
        with self.assertRaises(ValidationError):
            named_branch_arn(api, 'myapp', 'preview', 'feature-a')
        api.list_branches.assert_not_called()


class TestBranchNameBeside(unittest.TestCase):
    """What ``--branch-name`` does beside the other targeting flags."""

    def test_branch_name_alone_resolves_in_both_resolvers(self):
        for resolve in (resolve_branch_arn, resolve_target_arn):
            with self.subTest(resolve.__name__):
                arn, app = resolve(
                    _named_api(),
                    _named_args(branch_name='feature-a'),
                    'preview',
                )
                self.assertEqual(arn, _BRANCH_ARN_BASE + 'feature-a')
                self.assertEqual(app, 'myapp')

    def test_branch_arn_still_wins_and_looks_nothing_up(self):
        for resolve in (resolve_branch_arn, resolve_target_arn):
            with self.subTest(resolve.__name__):
                api = _named_api()
                arn, app = resolve(
                    api,
                    _named_args(branch_arn=_BRANCH_ARN_BASE + 'feature-a'),
                    'preview',
                )
                self.assertEqual(
                    (arn, app), (_BRANCH_ARN_BASE + 'feature-a', None)
                )
                api.get_branch.assert_not_called()
                api.list_branches.assert_not_called()

    def test_a_name_that_matches_the_arn_is_accepted(self):
        for resolve in (resolve_branch_arn, resolve_target_arn):
            with self.subTest(resolve.__name__):
                api = _named_api()
                arn, app = resolve(
                    api,
                    _named_args(
                        branch_arn=_BRANCH_ARN_BASE + 'feature-a',
                        branch_name='feature-a',
                    ),
                    'preview',
                )
                self.assertEqual(arn, _BRANCH_ARN_BASE + 'feature-a')
                api.get_branch.assert_not_called()

    def test_a_name_that_differs_from_the_arn_stops_the_command(self):
        for resolve in (resolve_branch_arn, resolve_target_arn):
            with self.subTest(resolve.__name__):
                with self.assertRaises(ValidationError) as raised:
                    resolve(
                        _named_api(),
                        _named_args(
                            branch_arn=_BRANCH_ARN_BASE + 'source-upload',
                            branch_name='feature-a',
                        ),
                        'preview',
                    )
                message = str(raised.exception)
                self.assertIn("--branch-name 'feature-a'", message)
                self.assertIn("the ARN is for branch 'source-upload'", message)

    def test_an_arn_that_does_not_parse_is_left_to_the_command(self):
        arn, _ = resolve_branch_arn(
            _named_api(),
            _named_args(branch_arn='source-upload', branch_name='feature-a'),
            'preview',
        )
        self.assertEqual(arn, 'source-upload')

    def test_a_blank_name_is_an_error_not_an_omitted_flag(self):
        for blank in ('', '   '):
            for resolve in (resolve_branch_arn, resolve_target_arn):
                with self.subTest((blank, resolve.__name__)):
                    api = _named_api(names=('source-upload',))
                    with self.assertRaises(ValidationError) as raised:
                        resolve(api, _named_args(branch_name=blank), 'preview')
                    self.assertIn('must not be empty', str(raised.exception))
                    api.list_branches.assert_not_called()

    def test_a_blank_name_beside_an_arn_is_also_refused(self):
        with self.assertRaises(ValidationError):
            resolve_branch_arn(
                _named_api(),
                _named_args(
                    branch_arn=_BRANCH_ARN_BASE + 'source-upload',
                    branch_name='',
                ),
                'preview',
            )

    def test_the_name_wins_over_the_single_branch_default(self):
        api = _named_api(names=('source-upload', 'feature-a'))
        arn, _ = resolve_branch_arn(
            api, _named_args(branch_name='feature-a'), 'preview'
        )
        self.assertEqual(arn, _BRANCH_ARN_BASE + 'feature-a')


class TestBranchNameWithADeployment(unittest.TestCase):
    """``--deployment-id`` beside ``--branch-name``: they must agree."""

    DEPLOYMENTS = {'abcd123456': 'feature-a', 'efgh789012': 'source-upload'}

    def _resolve(self, deployment_id, branch_name='feature-a'):
        return resolve_target_arn(
            _named_api(deployments=self.DEPLOYMENTS),
            _named_args(branch_name=branch_name, deployment_id=deployment_id),
            'preview',
        )

    def test_a_deployment_that_ran_on_the_named_branch_is_accepted(self):
        arn, app = self._resolve('abcd123456')
        self.assertEqual((arn, app), (_BRANCH_ARN_BASE + 'feature-a', 'myapp'))

    def test_a_deployment_that_ran_elsewhere_stops_the_command(self):
        with self.assertRaises(ValidationError) as raised:
            self._resolve('efgh789012')
        message = str(raised.exception)
        self.assertIn("Deployment 'efgh789012' ran against branch", message)
        self.assertIn("'source-upload', not 'feature-a'", message)

    def test_a_name_the_environment_lacks_is_refused_before_the_deployment(
        self,
    ):
        api = _named_api(deployments=self.DEPLOYMENTS)
        with self.assertRaises(AmplifyResourceNotFoundError):
            resolve_target_arn(
                api,
                _named_args(branch_name='nope', deployment_id='abcd123456'),
                'preview',
            )
        api.get_deployment.assert_not_called()

    def test_a_deployment_alone_is_unchanged(self):
        arn, _ = resolve_target_arn(
            _named_api(deployments=self.DEPLOYMENTS),
            _named_args(deployment_id='efgh789012'),
            'preview',
        )
        self.assertEqual(arn, _BRANCH_ARN_BASE + 'source-upload')

    def test_an_arn_still_ignores_the_deployment(self):
        api = _named_api(deployments=self.DEPLOYMENTS)
        arn, _ = resolve_target_arn(
            api,
            _named_args(
                branch_arn=_BRANCH_ARN_BASE + 'feature-a',
                branch_name='feature-a',
                deployment_id='efgh789012',
            ),
            'preview',
        )
        self.assertEqual(arn, _BRANCH_ARN_BASE + 'feature-a')
        api.get_deployment.assert_not_called()


class TestSeveralBranchesOfferTheName(unittest.TestCase):
    """The refusal when nothing names one of several branches."""

    ARN = _BRANCH_ARN_BASE

    def _branches(self):
        return [
            {
                'BranchName': 'source-upload',
                'BranchArn': self.ARN + 'source-upload',
            },
            {
                'BranchName': 'feature-a',
                'BranchArn': self.ARN + 'feature-a',
                'GitBranchName': 'feature/a',
            },
        ]

    def test_a_command_with_the_flag_offers_names_then_arns(self):
        with self.assertRaises(ValidationError) as raised:
            branch_arn_from(self._branches(), 'myapp', 'preview', by_name=True)
        self.assertEqual(
            str(raised.exception).splitlines(),
            [
                "The environment 'preview' of app 'myapp' has 2 branches. "
                'Pass --branch-name with one of:',
                '  source-upload',
                '  feature-a (git branch feature/a)',
                'or --branch-arn with one of:',
                f'  {self.ARN}source-upload',
                f'  {self.ARN}feature-a (git branch feature/a)',
            ],
        )

    def test_a_caller_without_the_flag_keeps_the_arn_only_text(self):
        with self.assertRaises(ValidationError) as raised:
            branch_arn_from(self._branches(), 'myapp', 'preview')
        self.assertNotIn('--branch-name', str(raised.exception))

    def test_the_resolvers_offer_the_name(self):
        for resolve in (resolve_branch_arn, resolve_target_arn):
            with self.subTest(resolve.__name__):
                api = _named_api()
                with _headless():
                    with self.assertRaises(ValidationError) as raised:
                        resolve(api, _named_args(), 'preview')
                self.assertIn('Pass --branch-name', str(raised.exception))


class TestBranchNameHelp(unittest.TestCase):
    def test_both_tables_take_the_flag_with_help_the_renderer_keeps(self):
        for build in (build_branch_arg_table, build_target_arg_table):
            with self.subTest(build.__name__):
                argument = build('Environment.')['branch-name']
                text = _rendered(argument.documentation)
                self.assertIn('branch list', text)
                self.assertIn('--branch-arn', text)
                self.assertFalse(argument.required)

    def test_only_the_database_table_mentions_a_deployment(self):
        self.assertNotIn(
            '--deployment-id',
            build_branch_arg_table('E.')['branch-name'].documentation,
        )
        self.assertIn(
            '--deployment-id',
            build_target_arg_table('E.')['branch-name'].documentation,
        )


class TestEveryBranchTargetingCommandTakesTheName(unittest.TestCase):
    """The two shared tables put ``--branch-name`` beside ``--branch-arn``
    on every command built from them."""

    COMMANDS = (
        UserCreateCommand,
        UserDeleteCommand,
        UserEditCommand,
        UserGetCommand,
        UserListCommand,
        PublishableKeyGetCommand,
        PublishableKeyListCommand,
        PublishableKeyRevokeCommand,
        BackendInfoCommand,
        BackendSeedCommand,
        BackendGenTypesCommand,
        BackendDbConnectCommand,
        BackendDbDumpCommand,
        BackendDbInspectCommand,
        BackendDbLintCommand,
        BackendDbQueryCommand,
        BackendDbReportCommand,
        BackendDbTokenCommand,
    )

    def test_each_takes_the_name_wherever_it_takes_the_arn(self):
        for command in self.COMMANDS:
            with self.subTest(command.__name__):
                table = command(MagicMock()).arg_table
                self.assertIn('branch-arn', table)
                self.assertIn('branch-name', table)
                self.assertFalse(table['branch-name'].required)

    def test_only_the_commands_that_take_a_deployment_say_so(self):
        for command in self.COMMANDS:
            with self.subTest(command.__name__):
                table = command(MagicMock()).arg_table
                says = '--deployment-id' in table['branch-name'].documentation
                self.assertEqual(says, 'deployment-id' in table)
