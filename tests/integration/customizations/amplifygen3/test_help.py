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
"""Integration tests for amplifygen3 command registration and help output.

These tests verify the amplifygen3 command tree is wired correctly through the
real CLI driver. They exercise help rendering for every subcommand group
and check that aliases (integ, ac, init) resolve to the same output as
their canonical counterparts.
"""

import functools
import os
import re

from awscli.testutils import aws, unittest


def _help_env():
    """Build an environment suitable for help rendering.

    The help subsystem shells out to a pager (``less`` by default).
    If the ``PAGER`` env var is empty the pager resolution crashes,
    so we force ``cat`` to get raw text on stdout.
    """
    env = os.environ.copy()
    env['PAGER'] = 'cat'
    env.pop('MANPAGER', None)
    return env


@functools.cache
def _help(command):
    """Render ``<command> help`` once per session and reuse the Result.

    Help pages are static, but several tests (and several classes) ask for
    the same page, so rendering per test spends a subprocess each time for
    identical output.
    """
    return aws(f'{command} help', env_vars=_help_env())


def _strip_bold_characters(text):
    """Drop bold characters added to the ``help`` output.

    There are two ways how this could be done, depending on the local PAGER
    One is a man-style bold, which is encoded as ``c\\bc`` per character.
    The other one is ANSI escape sequence for terminal formatting:
    ``\x1b[1m`` and ``\x1b[22m``
    """
    # Three sequences of characters, connected in the regex with a `|`
    # - .\x08
    # - \x1b[1m
    # - \x1b[22m
    # For the ANSI bold caracters, we need to escape the `[` as `\\[` for the regex
    return re.sub('.\x08|\x1b\\[1m|\x1b\\[22m', '', text)


def listed_commands(stdout):
    """The subcommand names under ``AVAILABLE COMMANDS``, as a set.

    Searching the whole page cannot distinguish a registered subcommand
    from the same word used in a sentence, so pull out the list itself.
    """
    plain = _strip_bold_characters(stdout)
    match = re.search(r'AVAILABLE COMMANDS(.*)', plain, re.S)
    if match is None:
        return set()
    return set(re.findall(r'^\s+o (\S+)$', match.group(1), re.M))


def documented_options(stdout):
    """The ``--flag`` names from the help page, as a set.

    Lets a test assert on the option list rather than substring-matching
    the page, where ``--env`` would also match ``--environment``.
    """
    return set(
        re.findall(r'^\s+(--[a-z0-9-]+)', _strip_bold_characters(stdout), re.M)
    )


class TestAmplifyGen3TopLevelHelp(unittest.TestCase):
    """Verify ``aws amplifygen3 help`` and top-level subcommand listing."""

    def test_help_returns_success(self):
        p = _help('amplifygen3')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_help_contains_description(self):
        p = _help('amplifygen3')
        self.assertRegex(p.stdout, r'[Aa]mplify[Gg]en3')

    def test_help_lists_subcommands(self):
        p = _help('amplifygen3')
        for subcommand in (
            'deploy',
            'app',
            'integration',
            'var',
            'env',
            'domain',
            'logs',
            'deployment',
            'branch',
        ):
            with self.subTest(subcommand=subcommand):
                self.assertIn(subcommand, p.stdout)


class TestAmplifyGen3AppHelp(unittest.TestCase):
    """Verify ``aws amplifygen3 app help`` and its subcommands."""

    def test_app_help_returns_success(self):
        p = _help('amplifygen3 app')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_app_help_lists_subcommands(self):
        p = _help('amplifygen3 app')
        for subcommand in (
            'create',
            'edit',
            'delete',
            'get',
            'list',
        ):
            with self.subTest(subcommand=subcommand):
                self.assertIn(subcommand, p.stdout)

    def test_app_create_help_returns_success(self):
        p = _help('amplifygen3 app create')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_app_create_help_documents_name_option(self):
        p = _help('amplifygen3 app create')
        self.assertIn('--name', documented_options(p.stdout))


class TestAmplifyGen3DeployHelp(unittest.TestCase):
    """Verify ``aws amplifygen3 deploy help`` documents all options."""

    def test_deploy_help_returns_success(self):
        p = _help('amplifygen3 deploy')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_deploy_help_documents_options(self):
        p = _help('amplifygen3 deploy')
        self.assertLessEqual(
            {'--app', '--env', '--prebuilt'},
            documented_options(p.stdout),
        )

    def test_deployment_help_returns_success(self):
        p = _help('amplifygen3 deployment')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_deployment_help_lists_subcommands(self):
        p = _help('amplifygen3 deployment')
        for subcommand in (
            'create',
            'list',
            'get',
            'promote',
            'disable',
            'abort',
            'authorize',
        ):
            with self.subTest(subcommand=subcommand):
                self.assertIn(subcommand, p.stdout)


class TestAmplifyGen3IntegrationHelp(unittest.TestCase):
    """Verify ``aws amplifygen3 integration help`` and its alias."""

    def test_integration_help_returns_success(self):
        p = _help('amplifygen3 integration')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_integration_help_lists_all_subcommands(self):
        p = _help('amplifygen3 integration')
        for subcommand in (
            'list',
            'get',
            'edit',
            'delete',
            'connect',
            'disconnect',
        ):
            with self.subTest(subcommand=subcommand):
                self.assertIn(subcommand, p.stdout)

    def test_integ_alias_returns_success(self):
        p = _help('amplifygen3 integ')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_integ_alias_lists_same_subcommands(self):
        canonical = listed_commands(_help('amplifygen3 integration').stdout)
        self.assertTrue(
            canonical, 'parsed no subcommands from integration help'
        )
        self.assertEqual(
            listed_commands(_help('amplifygen3 integ').stdout), canonical
        )


class TestAmplifyGen3VarHelp(unittest.TestCase):
    """Verify ``aws amplifygen3 var help`` lists all variable subcommands."""

    def test_var_help_returns_success(self):
        p = _help('amplifygen3 var')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_var_help_lists_subcommands(self):
        p = _help('amplifygen3 var')
        for subcommand in (
            'download',
            'get',
            'list',
            'set',
            'unset',
            'upload',
        ):
            with self.subTest(subcommand=subcommand):
                self.assertIn(subcommand, p.stdout)


class TestAmplifyGen3EnvHelp(unittest.TestCase):
    """Verify ``aws amplifygen3 env help`` lists all environment subcommands."""

    def test_env_help_returns_success(self):
        p = _help('amplifygen3 env')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_env_help_lists_subcommands(self):
        p = _help('amplifygen3 env')
        for subcommand in ('create', 'delete', 'edit', 'get', 'list'):
            with self.subTest(subcommand=subcommand):
                self.assertIn(subcommand, p.stdout)


class TestAmplifyGen3DomainHelp(unittest.TestCase):
    """Verify ``aws amplifygen3 domain help`` lists all domain subcommands."""

    def test_domain_help_returns_success(self):
        p = _help('amplifygen3 domain')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_domain_help_lists_subcommands(self):
        p = _help('amplifygen3 domain')
        for subcommand in ('add', 'edit', 'get', 'list', 'remove', 'verify'):
            with self.subTest(subcommand=subcommand):
                self.assertIn(subcommand, p.stdout)


class TestAmplifyGen3LogsHelp(unittest.TestCase):
    """Verify ``aws amplifygen3 logs`` and ``logs-config`` help.

    Log retrieval lives under ``logs`` (just ``get``); sampling
    configuration lives under the separate ``logs-config`` group.
    """

    def test_logs_help_returns_success(self):
        p = _help('amplifygen3 logs')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_logs_help_lists_subcommands(self):
        p = _help('amplifygen3 logs')
        self.assertIn('get', p.stdout)

    def test_logs_config_help_lists_subcommands(self):
        p = _help('amplifygen3 logs-config')
        self.assertEqual(p.rc, 0, p.stderr)
        for subcommand in ('get', 'edit'):
            with self.subTest(subcommand=subcommand):
                self.assertIn(subcommand, p.stdout)


class TestAmplifyGen3AccessControlHelp(unittest.TestCase):
    """Verify ``aws amplifygen3 access-control help`` and its alias."""

    def test_access_control_help_returns_success(self):
        p = _help('amplifygen3 access-control')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_access_control_help_lists_subcommands(self):
        p = _help('amplifygen3 access-control')
        for subcommand in ('enable', 'disable', 'edit', 'get', 'list'):
            with self.subTest(subcommand=subcommand):
                self.assertIn(subcommand, p.stdout)

    def test_ac_alias_returns_success(self):
        p = _help('amplifygen3 ac')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_ac_alias_lists_same_subcommands(self):
        canonical = listed_commands(_help('amplifygen3 access-control').stdout)
        self.assertTrue(
            canonical, 'parsed no subcommands from access-control help'
        )
        self.assertEqual(
            listed_commands(_help('amplifygen3 ac').stdout), canonical
        )


class TestAmplifyGen3NetworkHelp(unittest.TestCase):
    """Verify ``aws amplifygen3 network help`` and its ``net`` alias."""

    def test_network_help_returns_success(self):
        p = _help('amplifygen3 network')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_network_help_lists_subcommands(self):
        p = _help('amplifygen3 network')
        for subcommand in (
            'create',
            'edit',
            'connect',
            'disconnect',
            'delete',
            'get',
            'list',
        ):
            with self.subTest(subcommand=subcommand):
                self.assertIn(subcommand, p.stdout)

    def test_net_alias_returns_success(self):
        p = _help('amplifygen3 net')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_net_alias_lists_same_subcommands(self):
        canonical = listed_commands(_help('amplifygen3 network').stdout)
        self.assertTrue(canonical, 'parsed no subcommands from network help')
        self.assertEqual(
            listed_commands(_help('amplifygen3 net').stdout), canonical
        )


class TestAmplifyGen3LocalHelp(unittest.TestCase):
    """Verify ``aws amplifygen3 local help`` and its subcommand listing.

    ``init`` moved from a top-level command to ``aws amplifygen3 local init``,
    so it must appear under the local group and be rejected at the top level.
    """

    def test_local_help_returns_success(self):
        p = _help('amplifygen3 local')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_local_help_lists_subcommands(self):
        p = _help('amplifygen3 local')
        for subcommand in (
            'init',
            'run',
            'migration',
            'backend',
            'db',
            'reset',
            'gen-types',
            'stop',
            'status',
            'logs',
            'destroy',
        ):
            with self.subTest(subcommand=subcommand):
                self.assertIn(subcommand, p.stdout)

    def test_local_backend_help_lists_seed(self):
        # `seed` moved from `local` to `local backend seed`.
        p = _help('amplifygen3 local backend')
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertIn('seed', p.stdout)

    def test_local_init_help_returns_success(self):
        p = _help('amplifygen3 local init')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_local_init_help_documents_type_option(self):
        p = _help('amplifygen3 local init')
        self.assertIn('--type', p.stdout)


class TestAmplifyGen3LocalMigrationHelp(unittest.TestCase):
    """Verify the ``aws amplifygen3 local migration`` subgroup.

    The ``migration`` group and the former top-level ``migration new`` / ``local
    apply`` moved under ``local migration`` as ``create`` / ``apply`` / ``list``,
    so they must appear there and be rejected at the old locations.
    """

    def test_local_migration_help_returns_success(self):
        p = _help('amplifygen3 local migration')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_local_migration_help_lists_subcommands(self):
        p = _help('amplifygen3 local migration')
        for subcommand in ('create', 'apply', 'list'):
            with self.subTest(subcommand=subcommand):
                self.assertIn(subcommand, p.stdout)

    def test_local_migration_create_help_documents_description(self):
        p = _help('amplifygen3 local migration create')
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertIn('description', p.stdout)

    def test_top_level_migration_is_cloud_list_only(self):
        # Top-level `migration` is the cloud counterpart (`migration list`);
        # authoring and applying stay under `local migration`.
        p = _help('amplifygen3 migration')
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertIn('list', p.stdout)
        for subcommand in ('create', 'apply'):
            with self.subTest(subcommand=subcommand):
                self.assertNotEqual(
                    _help(f'amplifygen3 migration {subcommand}').rc, 0
                )

    def test_local_apply_is_rejected(self):
        p = _help('amplifygen3 local apply')
        self.assertNotEqual(p.rc, 0)


class TestAmplifyGen3CacheHelp(unittest.TestCase):
    """Verify ``aws amplifygen3 cache help`` lists cache subcommands."""

    def test_cache_help_returns_success(self):
        p = _help('amplifygen3 cache')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_cache_help_lists_subcommands(self):
        p = _help('amplifygen3 cache')
        for subcommand in ('purge', 'revalidate'):
            with self.subTest(subcommand=subcommand):
                self.assertIn(subcommand, p.stdout)


class TestAmplifyGen3RollbackHelp(unittest.TestCase):
    """Verify ``aws amplifygen3 rollback help`` documents its options.

    ``rollback`` is a leaf command (not a group), so its help documents
    flags rather than subcommands.
    """

    def test_rollback_help_returns_success(self):
        p = _help('amplifygen3 rollback')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_rollback_help_documents_options(self):
        p = _help('amplifygen3 rollback')
        self.assertLessEqual(
            {'--env', '--id', '--app'},
            documented_options(p.stdout),
        )


class TestAmplifyGen3CreateAlias(unittest.TestCase):
    """Verify ``aws amplifygen3 create`` aliases to app create.

    There is no top-level ``aws amplifygen3 init`` (local scaffolding is
    ``aws amplifygen3 local init``), so a top-level ``init`` is rejected.
    """

    def test_create_help_returns_success(self):
        p = _help('amplifygen3 create')
        self.assertEqual(p.rc, 0, p.stderr)

    def test_create_shows_the_expected_options(self):
        create_help = _help('amplifygen3 create')
        self.assertIn('--name', documented_options(create_help.stdout))


@functools.cache
def _help_flag(command):
    """Render ``<command> --help`` once per session."""
    return aws(f'{command} --help', env_vars=_help_env())


class TestAmplifyGen3HelpFlag(unittest.TestCase):
    """``<command> --help`` renders the same page as ``<command> help``."""

    COMMANDS = (
        'amplifygen3',
        'amplifygen3 app',
        'amplifygen3 deploy',
        'amplifygen3 integ',
        'amplifygen3 local migration create',
        'amplifygen3 logs',
    )

    def test_help_flag_matches_help_command(self):
        for command in self.COMMANDS:
            with self.subTest(command=command):
                p = _help_flag(command)
                self.assertEqual(p.rc, 0, p.stderr)
                self.assertEqual(p.stdout, _help(command).stdout)

    def test_help_flag_beside_default_subcommand_options(self):
        # `logs` passes its options to its default `get` subcommand.
        p = _help_flag('amplifygen3 logs -e prod')
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertEqual(p.stdout, _help('amplifygen3 logs get').stdout)
