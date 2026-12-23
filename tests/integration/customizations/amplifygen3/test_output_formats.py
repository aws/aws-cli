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
"""End-to-end tests for ``--output`` across the AmplifyGen3 commands.

Every other suite reads with ``--output json`` or the default, so the rest of
what ``output.write_structured`` supports was unexercised. ``--output table``
and ``--output yaml`` are requests for a particular rendering of the payload,
and recognizing only ``json`` would leave them silently falling through to the
human view while the user's chosen format was ignored.

Two contracts in ``output.wants_structured_output`` are worth pinning
separately, because they are easy to break in opposite directions:

1. Passing **any** ``--output`` format selects the machine-readable path, not
   just ``json``.
2. The ``output`` **config variable** does *not* by itself select it. The AWS
   CLI defaults ``output`` to ``json`` when nothing is configured, so gating on
   the resolved value rather than on the flag's presence would send every
   command down the structured path and make the human view unreachable.

Marked ``end_to_end`` and gated by the package conftest
(``AMPLIFYGEN3_INTEG_TESTS=1``); requires credentials. ``app list`` is used
because it needs no fixture beyond an account.
"""

import json

import pytest

from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    service_env,
)

#: Formats the shared formatter registry can render.
STRUCTURED_FORMATS = ('json', 'yaml', 'text', 'table')


@pytest.mark.end_to_end
@pytest.mark.usefixtures('use_shared_app')
class TestOutputFormats(unittest.TestCase):
    """``app list`` rendered in each supported format."""

    def setUp(self):
        self.app = self.shared_app_name
        self.svc_env = service_env()

    def test_every_structured_format_renders(self):
        for fmt in STRUCTURED_FORMATS:
            with self.subTest(output=fmt):
                p = aws(
                    f'amplifygen3 app list --output {fmt}',
                    env_vars=self.svc_env,
                )
                self.assertEqual(p.rc, 0, p.stderr)
                self.assertTrue(p.stdout.strip(), f'{fmt} produced no output')
                # The shared app exists, so whatever the rendering, its name
                # has to appear in it -- proving the payload was rendered and
                # not silently dropped.
                self.assertIn(self.app, p.stdout)

    def test_json_output_is_parseable(self):
        p = aws('amplifygen3 app list --output json', env_vars=self.svc_env)
        self.assertEqual(p.rc, 0, p.stderr)
        payload = json.loads(p.stdout)
        # Parsing alone would accept `{}` or an empty list.
        self.assertIn(self.app, json.dumps(payload))

    def test_yaml_output_is_not_json(self):
        # Guards the formats being wired to the same renderer: yaml must be
        # yaml, not json that happens to parse as both.
        p = aws('amplifygen3 app list --output yaml', env_vars=self.svc_env)
        self.assertEqual(p.rc, 0, p.stderr)
        # Check it rendered first: `json.loads('')` raises ValueError too, so
        # the negative check alone passes on empty output.
        self.assertIn(self.app, p.stdout)
        with self.assertRaises(ValueError):
            json.loads(p.stdout)

    def test_output_off_is_silent(self):
        # `--output off` is a request for silence, and it still has to route
        # through the structured path to be honored at all.
        p = aws('amplifygen3 app list --output off', env_vars=self.svc_env)
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), '')

    def test_config_variable_alone_does_not_select_structured_output(self):
        """``AWS_DEFAULT_OUTPUT`` must not switch on the machine-readable path.

        ``wants_structured_output`` keys on the presence of the ``--output``
        flag precisely so this holds. If it gated on the resolved format
        instead, the CLI's own ``json`` default would make the human view
        unreachable for every command.
        """
        configured = aws(
            'amplifygen3 app list',
            env_vars=service_env(AWS_DEFAULT_OUTPUT='json'),
        )
        self.assertEqual(configured.rc, 0, configured.stderr)
        # Check it rendered first: the negative check alone passes on empty
        # output, which is not what this proves.
        self.assertIn(self.app, configured.stdout)
        # A human view, so not a parseable payload.
        with self.assertRaises(ValueError):
            json.loads(configured.stdout)

    def test_query_alone_selects_structured_output(self):
        """``--query`` takes the machine-readable path with no ``--output``.

        A JMESPath expression only means anything against the structured
        payload, so ``wants_structured_output`` returns True for it as well as
        for the flag. With no ``--output`` the format falls through to the
        ``json`` default.
        """
        p = aws(
            "amplifygen3 app list --query 'apps[*].AppName'",
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        names = json.loads(p.stdout)
        self.assertIn(self.app, names)

    def test_query_renders_in_the_configured_format(self):
        """With ``--query`` active, the ``output`` config variable is honored.

        The other half of the asymmetry: the config variable cannot *select*
        the structured path, but once ``--query`` has, ``resolve_output_format``
        consults it for the rendering.
        """
        as_json = aws(
            "amplifygen3 app list --query 'apps[*].AppName'",
            env_vars=service_env(AWS_DEFAULT_OUTPUT='json'),
        )
        self.assertEqual(as_json.rc, 0, as_json.stderr)
        self.assertIn(self.app, json.loads(as_json.stdout))

        as_yaml = aws(
            "amplifygen3 app list --query 'apps[*].AppName'",
            env_vars=service_env(AWS_DEFAULT_OUTPUT='yaml'),
        )
        self.assertEqual(as_yaml.rc, 0, as_yaml.stderr)
        self.assertIn(self.app, as_yaml.stdout)
        with self.assertRaises(ValueError):
            json.loads(as_yaml.stdout)
