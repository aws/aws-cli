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
"""Help-text tests for the ``aws amplifygen3 network`` command group.

Covers the documentation guarantees shared across the group:

* **Immutability** -- ``get`` and ``edit`` help present
  the connector name and VPC as immutable and direct the user to delete +
  recreate the connector to change either. ``create`` and the group page
  carry the same sentence so the constraint is visible before a connector
  exists.
* **Non-retroactivity** -- the mutating commands
  (``create``, ``edit``, ``connect``, ``disconnect``) state that the
  change applies on the next deploy of an affected environment and that
  deployments already running are unaffected.
* **Per-stage wording** -- ``connect`` and
  ``disconnect`` document attachment as at most one connector **per
  deployment stage**, name the ``--stage`` tokens in the same vocabulary
  the flag accepts, and state the both-stages default.

Two layers of assertions:

1. ``DESCRIPTION`` content -- the wording is present on the command class.
2. Rendering -- each command's help page is generated through
   :class:`~awscli.customizations.commands.BasicHelp` /
   :class:`~awscli.customizations.commands.BasicDocHandler` and the
   rendered ReST is checked for the same wording, which also proves the
   description renders without a formatting error.
"""

import contextlib
import io
import unittest
from unittest.mock import MagicMock

from docutils.core import publish_string
from docutils.writers import manpage

from awscli.customizations.commands import BasicDocHandler
from awscli.customizations.amplifygen3.network import connect as connect_module
from awscli.customizations.amplifygen3.network import (
    disconnect as disconnect_module,
)
from awscli.customizations.amplifygen3.network.command import NetworkCommand
from awscli.customizations.amplifygen3.network.connect import (
    NetworkConnectCommand,
)
from awscli.customizations.amplifygen3.network.create import (
    NetworkCreateCommand,
)
from awscli.customizations.amplifygen3.network.delete import (
    NetworkDeleteCommand,
)
from awscli.customizations.amplifygen3.network.disconnect import (
    NetworkDisconnectCommand,
)
from awscli.customizations.amplifygen3.network.edit import NetworkEditCommand
from awscli.customizations.amplifygen3.network.get import NetworkGetCommand
from awscli.customizations.amplifygen3.network.list import NetworkListCommand
from awscli.customizations.amplifygen3.network.utils import STAGE_TOKENS, Stage
from awscli.testutils import BaseAWSHelpOutputTest


# ---------------------------------------------------------------------------
# Required wording
# ---------------------------------------------------------------------------

# The single immutability sentence shared by the commands that
# must state it. Asserting the exact phrase keeps the wording consistent
# across pages instead of drifting per command.
_IMMUTABILITY_SENTENCE = (
    'The connector name and VPC are immutable -- delete the connector and '
    'recreate it to change either'
)

# Commands whose help must present name + VPC as immutable and point at
# delete + recreate: ``get`` and ``edit``, plus ``create`` and the group
# page so the constraint is known before the connector exists.
_IMMUTABILITY_COMMANDS = {
    'network': NetworkCommand,
    'create': NetworkCreateCommand,
    'edit': NetworkEditCommand,
    'get': NetworkGetCommand,
}

# The two clauses every mutating command must carry -- when the
# change applies, and what happens to deployments already running. Kept as
# fragments rather than one sentence because the surrounding phrasing
# differs between the connector commands (create/edit) and the environment
# attachment commands (connect/disconnect).
_NEXT_DEPLOY_FRAGMENTS = (
    'next deploy',
    'deployments already running are unaffected',
)

# The four commands that change network configuration. ``get``
# and ``list`` are reads, and ``delete`` is refused while attached, so
# none of them assert next-deploy semantics.
_NEXT_DEPLOY_COMMANDS = {
    'create': NetworkCreateCommand,
    'edit': NetworkEditCommand,
    'connect': NetworkConnectCommand,
    'disconnect': NetworkDisconnectCommand,
}

# Per-stage attachment: the two env-scoped leaves must present
# attachment as one connector per **stage**, not per environment. Asserted
# as one shared phrase so connect and disconnect cannot drift apart.
_PER_STAGE_SENTENCE = 'at most one connector per deployment stage'

# The both-stages default as each command words it. Stated
# in the DESCRIPTION so a reader learns the default before reading the
# flag's own help.
_BOTH_STAGES_DEFAULT = {
    'connect': 'Omit --stage to attach both the build and the runtime stage',
    'disconnect': 'Omit --stage to clear both the build and the runtime stage',
}

_STAGE_COMMANDS = {
    'connect': NetworkConnectCommand,
    'disconnect': NetworkDisconnectCommand,
}

# user-facing text speaks the ``--stage`` vocabulary only. The
# wire spellings below are what the request/response fields and
# ``ConnectionTypes`` use; none of them may surface in help text, because a
# token a user reads should be one they can pass straight back to
# ``--stage``. Derived from the ``Stage`` enum so a wire-name change cannot
# leave this list behind.
_WIRE_SPELLINGS = tuple(stage.connection_type for stage in Stage) + (
    'BuildNetworkConnectorArn',
    'ComputeNetworkConnectorArn',
    'build_network_connector_name',
    'compute_network_connector_name',
)

# Every page whose help must render (group + seven leaves).
_ALL_COMMANDS = {
    'network': NetworkCommand,
    'create': NetworkCreateCommand,
    'edit': NetworkEditCommand,
    'connect': NetworkConnectCommand,
    'disconnect': NetworkDisconnectCommand,
    'delete': NetworkDeleteCommand,
    'get': NetworkGetCommand,
    'list': NetworkListCommand,
}


def _render_description(command_class):
    """Render ``command_class``'s help description to ReST text.

    Builds the command's real ``BasicHelp`` object and drives
    ``BasicDocHandler.doc_description`` -- the same handler the CLI uses
    for ``aws amplifygen3 network <cmd> help`` -- then returns the decoded
    document. A description that cannot be rendered (bad ``FROM_FILE``
    reference, non-string value) raises here rather than returning text.
    """
    command = command_class(MagicMock())
    help_command = command.create_help_command()
    handler = BasicDocHandler(help_command)
    handler.doc_description(help_command=help_command)
    return help_command.doc.getvalue().decode('utf-8')


def _normalize(text):
    """Return ``text`` with ReST inline markup and line wrapping removed.

    Module docstrings are hard-wrapped and carry double-backtick literal /
    double-asterisk strong markup, so a sentence-level assertion against
    the raw string would really be an assertion about where the author
    happened to break the line. Collapsing both lets the tests below state
    the *claim* the docstring has to make.
    """
    plain = (text or '').replace('``', '').replace('**', '')
    return ' '.join(plain.split())


# ---------------------------------------------------------------------------
# DESCRIPTION content
# ---------------------------------------------------------------------------


class TestNetworkHelpImmutabilityWording(unittest.TestCase):
    """Name + VPC immutability and the delete/recreate path."""

    def test_description_states_immutability(self):
        for name, command_class in _IMMUTABILITY_COMMANDS.items():
            with self.subTest(command=name):
                self.assertIn(
                    _IMMUTABILITY_SENTENCE,
                    command_class.DESCRIPTION,
                )

    def test_edit_does_not_advertise_a_vpc_flag(self):
        """``edit`` cannot change the VPC, so neither its help
        nor its argument table may offer ``--vpc``."""
        self.assertNotIn('--vpc', NetworkEditCommand.DESCRIPTION)
        arg_table = NetworkEditCommand(MagicMock())._build_arg_table()
        self.assertNotIn('vpc', arg_table)

    def test_edit_points_at_the_fields_it_can_change(self):
        """The immutability note is only actionable next to what ``edit``
        *can* change."""
        description = NetworkEditCommand.DESCRIPTION
        self.assertIn('--subnet', description)
        self.assertIn('--security-group', description)


class TestNetworkHelpNextDeployWording(unittest.TestCase):
    """Changes apply on the next deploy, not retroactively."""

    def test_description_states_next_deploy_semantics(self):
        for name, command_class in _NEXT_DEPLOY_COMMANDS.items():
            for fragment in _NEXT_DEPLOY_FRAGMENTS:
                with self.subTest(command=name, fragment=fragment):
                    self.assertIn(fragment, command_class.DESCRIPTION)

    def test_group_description_states_next_deploy_semantics(self):
        """The group page carries the same cross-cutting note so it is
        discoverable from ``aws amplifygen3 network help``."""
        for fragment in _NEXT_DEPLOY_FRAGMENTS:
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, NetworkCommand.DESCRIPTION)


# ---------------------------------------------------------------------------
# Per-stage wording on connect / disconnect
# ---------------------------------------------------------------------------


class TestPerStageDescriptions(unittest.TestCase):
    """``DESCRIPTION`` presents attachment as per stage, not per env."""

    def test_descriptions_state_one_connector_per_stage(self):
        for name, command_class in _STAGE_COMMANDS.items():
            with self.subTest(command=name):
                self.assertIn(
                    _PER_STAGE_SENTENCE,
                    command_class.DESCRIPTION,
                )

    def test_descriptions_state_the_both_stages_default(self):
        for name, command_class in _STAGE_COMMANDS.items():
            with self.subTest(command=name):
                self.assertIn(
                    _BOTH_STAGES_DEFAULT[name],
                    command_class.DESCRIPTION,
                )

    def test_descriptions_name_both_stage_tokens(self):
        for name, command_class in _STAGE_COMMANDS.items():
            for token in STAGE_TOKENS:
                with self.subTest(command=name, token=token):
                    self.assertIn(token, command_class.DESCRIPTION)

    def test_connect_description_scopes_replacement_to_requested_stages(self):
        """Attaching replaces the requested stages only."""
        description = NetworkConnectCommand.DESCRIPTION
        self.assertIn(
            'attaching replaces the connector already attached to each '
            'requested stage',
            description,
        )
        self.assertIn(
            'leaves the stages it did not request unchanged',
            description,
        )
        self.assertNotIn(
            'An environment has at most one connector:', description
        )
        self.assertNotIn(
            'replaces any connector already attached to this environment',
            description,
        )

    def test_disconnect_description_targets_env_plus_stages(self):
        """``--env`` *plus the requested stages* identify
        what to remove."""
        description = NetworkDisconnectCommand.DESCRIPTION
        self.assertIn(
            '--env plus the requested stages identify what to remove',
            description,
        )
        self.assertNotIn('so --env identifies what to remove', description)

    def test_descriptions_use_only_the_stage_vocabulary(self):
        """No wire spelling reaches the help pages."""
        for name, command_class in _STAGE_COMMANDS.items():
            for spelling in _WIRE_SPELLINGS:
                with self.subTest(command=name, spelling=spelling):
                    self.assertNotIn(spelling, command_class.DESCRIPTION)


class TestPerStageStageArgumentHelp(unittest.TestCase):
    """The ``--stage`` help text added in Tasks 14.3 / 14.7, reviewed for
    consistency between the two commands."""

    def setUp(self):
        self.help_text = {
            name: command_class(MagicMock())
            ._build_arg_table()['stage']
            .documentation
            for name, command_class in _STAGE_COMMANDS.items()
        }

    def test_both_commands_expose_a_stage_argument(self):
        for name, command_class in _STAGE_COMMANDS.items():
            with self.subTest(command=name):
                arg_table = command_class(MagicMock())._build_arg_table()
                self.assertIn('stage', arg_table)

    def test_stage_help_names_the_accepted_tokens(self):
        for name, help_text in self.help_text.items():
            for token in STAGE_TOKENS:
                with self.subTest(command=name, token=token):
                    self.assertIn(token, help_text)

    def test_stage_help_states_repeatability_and_the_default(self):
        for name, help_text in self.help_text.items():
            with self.subTest(command=name):
                self.assertIn('Repeatable', help_text)
                self.assertIn('Omit --stage', help_text)
                self.assertIn(
                    'order the stages are supplied in does not matter',
                    help_text,
                )

    def test_stage_help_says_an_unrequested_stage_is_left_alone(self):
        """Read from the user's side: the flag's help has to say
        that not naming a stage leaves it as it is, since the alternative
        reading (naming one stage detaches the other) is the destructive
        one."""
        for name, help_text in self.help_text.items():
            with self.subTest(command=name):
                self.assertIn(
                    'a stage that is not requested keeps whatever it '
                    'is attached to now',
                    ' '.join(help_text.split()).lower(),
                )

    def test_connect_stage_help_says_name_covers_every_stage(self):
        """One ``--name`` applies to all requested stages -- there is no
        per-stage connector in a single invocation."""
        self.assertIn(
            'The connector named by --name is attached to every requested '
            'stage',
            self.help_text['connect'],
        )

    def test_connect_env_help_scopes_replacement_to_requested_stages(self):
        arg_table = NetworkConnectCommand(MagicMock())._build_arg_table()
        env_help = arg_table['env'].documentation
        self.assertIn(
            'replaces any connector already attached to each requested stage',
            env_help,
        )
        self.assertNotIn(
            'replaces any connector already attached to this environment',
            env_help,
        )

    def test_disconnect_stage_help_targets_env_plus_stages(self):
        self.assertIn(
            '--env plus the requested stages identify what to remove',
            self.help_text['disconnect'],
        )

    def test_stage_help_uses_only_the_stage_vocabulary(self):
        for name, help_text in self.help_text.items():
            for spelling in _WIRE_SPELLINGS:
                with self.subTest(command=name, spelling=spelling):
                    self.assertNotIn(spelling, help_text)


class TestPerStageModuleDocstrings(unittest.TestCase):
    """The module docstrings describe how ``--stage`` works.

    These are developer-facing rather than rendered, but they are the
    rationale a future change is read against, so a wrong claim there
    is as costly as one in the help page.
    """

    def test_connect_docstring_presents_both_fields_as_the_default(self):
        doc = _normalize(connect_module.__doc__)
        # "single attachment" / "sets both" survive only as the *default*.
        self.assertIn('The CLI defaults to a single attachment', doc)
        self.assertIn('with no --stage, connect sets both', doc)
        self.assertIn(
            '--stage narrows that default to the named stage(s)', doc
        )

    def test_connect_docstring_explains_omission_not_empty_string(self):
        """The reason an unrequested stage's field is
        omitted rather than sent as an empty string is the one piece of
        rationale that prevents a data-destroying "simplification"."""
        doc = _normalize(connect_module.__doc__)
        self.assertIn('is omitted from the request body', doc)
        self.assertIn(
            'would silently detach a stage the caller never named', doc
        )

    def test_connect_docstring_lists_stage_in_its_options_block(self):
        doc = _normalize(connect_module.__doc__)
        self.assertIn(
            '* --stage -- deployment stage to attach, build or runtime '
            '(optional, repeatable; defaults to both stages).',
            doc,
        )
        self.assertIn(
            '* -n / --name -- connector to attach (required); applies to '
            'every requested stage.',
            doc,
        )

    def test_disconnect_docstring_rationale_is_about_name_not_stages(self):
        """``--stage`` *is* the single-stage target, so the "deliberately
        no" rationale can only be about ``--name``."""
        doc = _normalize(disconnect_module.__doc__)
        self.assertIn('There is deliberately no --name flag', doc)
        self.assertIn('--stage is what selects the stages', doc)
        self.assertIn(
            '--env plus the requested stages identify what to remove',
            doc,
        )

    def test_disconnect_docstring_lists_stage_in_its_options_block(self):
        doc = _normalize(disconnect_module.__doc__)
        self.assertIn(
            '* --stage -- deployment stage to detach, build or runtime '
            '(optional, repeatable; defaults to both stages).',
            doc,
        )


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


class TestNetworkHelpRenders(unittest.TestCase):
    """Every help page renders, and carries its required wording."""

    def test_every_description_renders(self):
        for name, command_class in _ALL_COMMANDS.items():
            with self.subTest(command=name):
                rendered = _render_description(command_class)
                self.assertIn('Description', rendered)
                # A non-trivial body, not just the section heading.
                self.assertIn('network connector', rendered)

    def test_rendered_help_states_immutability(self):
        for name, command_class in _IMMUTABILITY_COMMANDS.items():
            with self.subTest(command=name):
                self.assertIn(
                    _IMMUTABILITY_SENTENCE,
                    _render_description(command_class),
                )

    def test_rendered_help_states_next_deploy_semantics(self):
        for name, command_class in _NEXT_DEPLOY_COMMANDS.items():
            rendered = _render_description(command_class)
            for fragment in _NEXT_DEPLOY_FRAGMENTS:
                with self.subTest(command=name, fragment=fragment):
                    self.assertIn(fragment, rendered)

    def test_rendered_help_states_per_stage_attachment(self):
        for name, command_class in _STAGE_COMMANDS.items():
            rendered = _render_description(command_class)
            for fragment in (
                _PER_STAGE_SENTENCE,
                _BOTH_STAGES_DEFAULT[name],
            ):
                with self.subTest(command=name, fragment=fragment):
                    self.assertIn(fragment, rendered)


# ---------------------------------------------------------------------------
# Full help pages via the CLI driver
# ---------------------------------------------------------------------------


class TestNetworkHelpPagesRenderCleanly(BaseAWSHelpOutputTest):
    """``aws amplifygen3 network [<leaf>] help`` renders without ReST errors.

    ``BaseAWSHelpOutputTest`` captures the generated ReST but does not
    convert it, so a malformed fragment (an unescaped regex reads as a
    docutils reference target, for example) stays invisible to a plain
    ``assert_contains``. This converts each captured page the same way the
    real man-page renderer does and fails on any docutils system message,
    so it also checks that the immutability and next-deploy wording
    renders.

    All pages are checked in a single test method: each ``setUp`` builds a
    fresh CLI driver, and too many driver creations in one pytest session
    trigger a telemetry-related segfault (same constraint documented in
    ``test_command.py``).
    """

    # Group page plus every leaf, as argv tails after ``amplifygen3 network``.
    _PAGES = [
        [],
        ['create'],
        ['edit'],
        ['connect'],
        ['disconnect'],
        ['delete'],
        ['get'],
        ['list'],
    ]

    def _convert_to_manpage(self, contents):
        """Convert captured ReST to man output, returning docutils' stderr.

        Mirrors ``PosixHelpRenderer._convert_doc_content`` minus the
        groff/mandoc step (neither is guaranteed on a test host).
        """
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            publish_string(
                contents,
                writer=manpage.Writer(),
                settings_overrides={'line_length_limit': 50_000},
            )
        return stderr.getvalue().strip()

    def test_every_help_page_renders_without_docutils_errors(self):
        for page in self._PAGES:
            command = ' '.join(['amplifygen3', 'network'] + page)
            with self.subTest(command=command):
                self.renderer.rendered_contents = ''
                self.driver.main(['amplifygen3', 'network'] + page + ['help'])
                rendered = self.renderer.rendered_contents
                self.assertTrue(
                    rendered,
                    f'"{command} help" rendered nothing',
                )
                messages = self._convert_to_manpage(rendered)
                self.assertEqual(
                    messages,
                    '',
                    f'"{command} help" produced docutils messages:\n'
                    f'{messages}',
                )

    def test_help_pages_state_the_required_semantics(self):
        """The wording survives the full help pipeline, not just
        ``doc_description`` in isolation."""
        for name in _IMMUTABILITY_COMMANDS:
            page = [] if name == 'network' else [name]
            with self.subTest(command=name, wording='immutability'):
                self.renderer.rendered_contents = ''
                self.driver.main(['amplifygen3', 'network'] + page + ['help'])
                self.assert_contains(_IMMUTABILITY_SENTENCE)

        for name in _NEXT_DEPLOY_COMMANDS:
            self.renderer.rendered_contents = ''
            self.driver.main(['amplifygen3', 'network', name, 'help'])
            for fragment in _NEXT_DEPLOY_FRAGMENTS:
                with self.subTest(command=name, wording=fragment):
                    self.assert_contains(fragment)

        # Per-stage attachment and the both-stages default, plus
        # the --stage option itself appearing on the page at all.
        for name in _STAGE_COMMANDS:
            self.renderer.rendered_contents = ''
            self.driver.main(['amplifygen3', 'network', name, 'help'])
            for fragment in (
                _PER_STAGE_SENTENCE,
                _BOTH_STAGES_DEFAULT[name],
                '--stage',
            ):
                with self.subTest(command=name, wording=fragment):
                    self.assert_contains(fragment)


if __name__ == '__main__':
    unittest.main()
