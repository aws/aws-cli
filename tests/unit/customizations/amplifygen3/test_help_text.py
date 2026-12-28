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
"""The help of the local and backend commands says what the commands do.

Group pages give every subcommand a summary, optional positionals show as
optional in the synopsis, a required positional is marked [required], the
cloud ``db`` help names the configured container runtime, and help text
keeps the backslash of a psql meta-command.
"""

import unittest
from unittest.mock import MagicMock, patch

from docutils.core import publish_doctree

from awscli.customizations.amplifygen3.app.utils import APP_ARG_HELP_TEXT
from awscli.customizations.amplifygen3.backend.db.command import (
    BackendDbCommand,
)
from awscli.customizations.amplifygen3.backend.db.connect import (
    BackendDbConnectCommand,
)
from awscli.customizations.amplifygen3.backend.db.inspect import (
    BackendDbInspectCommand,
)
from awscli.customizations.amplifygen3.backend.db.query import (
    BackendDbQueryCommand,
)
from awscli.customizations.amplifygen3.backend.seed import (
    BackendSeedCommand,
)
from awscli.customizations.amplifygen3.backend.user import UserListCommand
from awscli.customizations.amplifygen3.backend_core import db_commands_core
from awscli.customizations.amplifygen3.base import AmplifyGroupCommand
from awscli.customizations.amplifygen3.branch.command import BranchCommand
from awscli.customizations.amplifygen3.local.command import LocalCommand
from awscli.customizations.amplifygen3.local.db.command import LocalDbCommand
from awscli.customizations.amplifygen3.local.db.inspect import (
    LocalDbInspectCommand,
)
from awscli.customizations.amplifygen3.local.migration.command import (
    LocalMigrationCommand,
)
from awscli.customizations.amplifygen3.var.download import VarDownloadCommand
from awscli.customizations.amplifygen3.var.set import VarSetCommand
from awscli.customizations.amplifygen3.var.upload import VarUploadCommand
from awscli.testutils import BaseAWSHelpOutputTest


def _plain(rst):
    """The text a reader sees once the help's reStructuredText is parsed."""
    return publish_doctree(
        rst, settings_overrides={'report_level': 5}
    ).astext()


class TestGroupSummaries(unittest.TestCase):
    def test_every_subcommand_has_a_summary(self):
        for group in (
            LocalCommand,
            LocalDbCommand,
            LocalMigrationCommand,
            BranchCommand,
        ):
            with self.subTest(group=group.__name__):
                cmd = group(MagicMock())
                self.assertIsInstance(cmd, AmplifyGroupCommand)
                names = {entry['name'] for entry in cmd.SUBCOMMANDS}
                self.assertEqual(set(cmd.subcommand_summaries), names)

    def test_local_description_names_every_subcommand(self):
        cmd = LocalCommand(MagicMock())
        for entry in cmd.SUBCOMMANDS:
            self.assertIn(
                f'``aws amplifygen3 local {entry["name"]}``',
                cmd.DESCRIPTION,
            )

    def test_a_bare_local_group_is_still_a_usage_error(self):
        for group in (LocalCommand, LocalDbCommand, LocalMigrationCommand):
            with self.subTest(group=group.__name__):
                cmd = group(MagicMock())
                args = MagicMock(subcommand=None)
                with patch.object(cmd, '_raise_usage_error') as usage:
                    cmd._run_main(args, MagicMock())
                usage.assert_called_once_with()


class TestPositionals(unittest.TestCase):
    def test_optional_positionals_are_bracketed_in_the_synopsis(self):
        cases = [
            (BackendDbQueryCommand, 'sql', '[<sql>]'),
            (BackendDbInspectCommand, 'name', '[<name>]'),
            (VarSetCommand, 'value', '[<value>]'),
            (VarDownloadCommand, 'file', '[<file>]'),
            (VarUploadCommand, 'file', '[<file>]'),
        ]
        for command, name, synopsis in cases:
            with self.subTest(command=command.__name__):
                arg = command(MagicMock())._build_arg_table()[name]
                self.assertEqual(arg.nargs, '?')
                self.assertEqual(arg.synopsis, synopsis)

    def test_local_query_shares_the_bracketed_sql(self):
        (sql,) = (a for a in db_commands_core.QUERY_ARGS if a['name'] == 'sql')
        self.assertEqual(sql['synopsis'], '[<sql>]')

    def test_local_inspect_marks_its_name_required(self):
        table = LocalDbInspectCommand(MagicMock())._build_arg_table()
        self.assertTrue(table['name']._DOCUMENT_AS_REQUIRED)


class TestBackendOptionText(unittest.TestCase):
    def test_app_uses_the_shared_text(self):
        table = UserListCommand(MagicMock())._build_arg_table()
        self.assertEqual(table['app'].documentation, APP_ARG_HELP_TEXT)

    def test_env_gives_its_default_and_shorthand(self):
        for command in (
            UserListCommand,
            BackendSeedCommand,
            BackendDbQueryCommand,
        ):
            with self.subTest(command=command.__name__):
                doc = command(MagicMock())._build_arg_table()['env']
                self.assertTrue(
                    doc.documentation.endswith(
                        'Defaults to preview. Shorthand: -e.'
                    )
                )

    def test_db_branch_arn_says_where_to_find_one(self):
        table = BackendDbQueryCommand(MagicMock())._build_arg_table()
        self.assertIn('branch get', table['branch-arn'].documentation)

    def test_seed_file_is_relative_to_the_current_directory(self):
        table = BackendSeedCommand(MagicMock())._build_arg_table()
        self.assertIn(
            'relative to the current directory',
            ' '.join(table['file'].documentation.split()),
        )


class TestCloudDbHelpNamesTheRuntime(unittest.TestCase):
    def test_the_configured_runtime_is_named(self):
        with patch.dict(
            'os.environ', {'AWS_AMPLIFY_CONTAINER_RUNTIME': 'finch'}
        ):
            for command in (
                BackendDbCommand,
                BackendDbQueryCommand,
                BackendSeedCommand,
            ):
                with self.subTest(command=command.__name__):
                    text = command(MagicMock()).DESCRIPTION
                    self.assertIn('need', text)
                    self.assertIn('Finch running', text)
                    self.assertNotIn('{runtime}', text)
                    self.assertNotIn('Docker or Finch', text)


class TestPsqlMetaCommandsKeepTheirBackslash(unittest.TestCase):
    def test_rendered_help_shows_the_backslash(self):
        query = _plain(BackendDbQueryCommand(MagicMock()).DESCRIPTION)
        self.assertIn('\\copy, \\i, \\o or \\g', query)
        self.assertIn('(or \\copy table_name from stdin)', query)
        connect = _plain(BackendDbConnectCommand(MagicMock()).DESCRIPTION)
        self.assertIn('(\\i, \\o, \\copy with a file)', connect)


class TestNoOpFlagsAreLeftOutOfHelp(BaseAWSHelpOutputTest):
    # One method: each setUp builds a CLI driver (see TestRenderedHelpPages).
    def test_the_no_op_flags_are_on_no_page(self):
        for page in (
            ['db', 'connect'],
            ['db', 'token'],
            ['backend', 'seed'],
            ['backend', 'gen-types'],
            ['local', 'run'],
        ):
            self.renderer.rendered_contents = ''
            self.driver.main(['amplifygen3', *page, 'help'])
            rendered = self.renderer.rendered_contents
            for flag in ('--aws-signin', '--verify-image-signature'):
                self.assertFalse(
                    flag in rendered, f'{" ".join(page)} help names {flag}'
                )
            if page == ['local', 'run']:
                self.assertIn('--no-verify-image-signature', rendered)


class TestDbConnectSaysHowItSignsIn(unittest.TestCase):
    def test_the_description_names_the_grant_and_how_to_sign_in_again(self):
        text = _plain(BackendDbConnectCommand(MagicMock()).DESCRIPTION)
        self.assertIn(
            'The relay checks amplifygen3:Connect on the branch.', text
        )
        # connect finds the branch before it mints the token, so a lapsed
        # sign-in fails on that lookup; nothing offers a sign-in first.
        self.assertIn(
            'A missing or expired AWS sign-in fails when connect looks up the '
            'branch: run aws login (aws sso login for a profile that signs in '
            'through IAM Identity Center), then retry.',
            text,
        )
        self.assertNotIn('offers to sign in', text)


class TestLocalGroupHelpPage(BaseAWSHelpOutputTest):
    def test_lists_each_subcommand_with_its_summary(self):
        self.driver.main(['amplifygen3', 'local', 'help'])
        self.assert_contains('run - Start the app and its local backend.')
        self.assert_contains('reset - Drop all local data and replay')


class TestHtmlReferenceLinksNestedGroups(BaseAWSHelpOutputTest):
    """The HTML reference links a nested group at its index page.

    ``doc/source/htmlgen`` writes a group to ``<name>/index.rst`` and a
    single command to ``<name>.rst``. A group's toctree entry has to name
    ``<name>/index`` or Sphinx finds no document and drops the group from
    the page.
    """

    def _render_html(self, *path):
        cmd = self.driver.create_help_command().command_table['amplifygen3']
        for name in path:
            cmd = cmd.subcommand_table[name]
        help_command = cmd.create_help_command()
        help_command.doc.target = 'html'
        help_command.renderer = self.renderer
        help_command(None, None)

    def test_top_level_groups_link_to_their_index(self):
        self._render_html()
        for group in ('app', 'deployment', 'env', 'integration', 'local'):
            with self.subTest(group=group):
                self.assert_contains(f'\n  {group}/index\n')
                self.assert_not_contains(f'\n  {group}\n')

    def test_single_commands_link_to_their_page(self):
        self._render_html()
        for command in ('create', 'deploy', 'rollback'):
            with self.subTest(command=command):
                self.assert_contains(f'\n  {command}\n')
                self.assert_not_contains(f'\n  {command}/index\n')

    def test_a_group_inside_a_group_links_to_its_index(self):
        self._render_html('local')
        self.assert_contains('\n  backend/index\n')
        self.assert_contains('\n  run\n')

    def test_terminal_help_still_shows_summaries(self):
        self.driver.main(['amplifygen3', 'help'])
        self.assert_contains(
            'app - Manage the cloud app itself (get, list, edit, delete).'
        )
        self.assert_not_contains('app/index')


class TestAliasesGetNoReferencePages(BaseAWSHelpOutputTest):
    """An alias dispatches like its command but gets no pages of its own.

    ``doc/source/htmlgen`` writes pages for every entry of a group's help
    table, so an alias left in it duplicates every page of its group.
    """

    _ALIASES = {
        'ac': 'access-control',
        'integ': 'integration',
        'net': 'network',
    }

    def _amplify(self):
        return self.driver.create_help_command().command_table['amplifygen3']

    def test_aliases_are_not_in_the_help_table(self):
        table = self._amplify().create_help_command().command_table
        for alias, command in self._ALIASES.items():
            with self.subTest(alias=alias):
                self.assertNotIn(alias, table)
                self.assertIn(command, table)

    def test_html_reference_lists_each_command_once(self):
        help_command = self._amplify().create_help_command()
        help_command.doc.target = 'html'
        help_command.renderer = self.renderer
        help_command(None, None)
        for alias, command in self._ALIASES.items():
            with self.subTest(alias=alias):
                self.assert_not_contains(f'\n  {alias}/index\n')
                self.assert_contains_with_count(f'\n  {command}/index\n', 1)

    def test_aliases_still_dispatch(self):
        table = self._amplify().subcommand_table
        for alias, command in self._ALIASES.items():
            with self.subTest(alias=alias):
                self.assertIs(type(table[alias]), type(table[command]))

    def test_alias_help_shows_the_command_it_stands_for(self):
        self.driver.main(['amplifygen3', 'ac', 'help'])
        self.assert_contains('access-control')


if __name__ == '__main__':
    unittest.main()
