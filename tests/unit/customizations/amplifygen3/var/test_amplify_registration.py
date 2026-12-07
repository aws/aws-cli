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
"""Help-discovery tests for ``aws amplifygen3 var`` registration.

Resolves ``aws amplifygen3 var help`` through the real ``awscli`` CLI
driver to verify that
:class:`~awscli.customizations.amplifygen3.var.command.VarCommand` is
correctly wired into
:class:`~awscli.customizations.amplifygen3.amplify_command.AmplifyCommand`'s
``SUBCOMMANDS`` table -- complementing the structural assertions in
``test_command.py`` with an end-to-end help rendering.

The leaf classes are imported only to assert their ``NAME`` strings
appear in the rendered help output, which protects against renames
in either direction.
"""

from awscli.customizations.amplifygen3.var.command import (
    VarCommand,
    VarDownloadCommand,
    VarGetCommand,
    VarListCommand,
    VarSetCommand,
    VarUnsetCommand,
    VarUploadCommand,
)
from awscli.testutils import BaseAWSHelpOutputTest


_LEAF_NAMES = (
    VarDownloadCommand.NAME,
    VarGetCommand.NAME,
    VarListCommand.NAME,
    VarSetCommand.NAME,
    VarUnsetCommand.NAME,
    VarUploadCommand.NAME,
)


class TestAmplifyVarHelpDiscovery(BaseAWSHelpOutputTest):
    """``aws amplifygen3 var help`` lists every var leaf."""

    def test_amplify_help_lists_var_subcommand(self):
        self.driver.main(['amplifygen3', 'help'])
        self.assert_contains(VarCommand.NAME)

    def test_amplify_var_help_lists_every_leaf(self):
        self.driver.main(['amplifygen3', 'var', 'help'])
        for leaf_name in _LEAF_NAMES:
            self.assert_contains(leaf_name)

    def test_amplify_var_help_renders_group_description(self):
        self.driver.main(['amplifygen3', 'var', 'help'])
        self.assert_contains('environment variables')
