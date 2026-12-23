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
"""Tests for :mod:`awscli.customizations.amplifygen3.var.collisions`.

Covers: empty
integration set, single colliding key, multi-key collision preserving
``requested_keys`` order, no overlap, and the exact error-message
formats for ``set`` (single-key) and ``upload`` (multi-key).
"""

import unittest
from collections import OrderedDict

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceConflictError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    SERVICE_CONFLICT_RC,
)
from awscli.customizations.amplifygen3.var.collisions import (
    detect_integration_collisions,
    raise_collision_error,
)


def _integration_entry(name, integration_id):
    return {'IntegrationName': name, 'IntegrationId': integration_id}


class TestDetectIntegrationCollisions(unittest.TestCase):
    def test_empty_integration_set_returns_empty(self):
        result = detect_integration_collisions({}, ['API_KEY', 'DB_URL'])
        self.assertEqual(result, OrderedDict())

    def test_empty_requested_keys_returns_empty(self):
        integration_variables = {
            'API_KEY': _integration_entry('github', 'int-1'),
        }
        result = detect_integration_collisions(integration_variables, [])
        self.assertEqual(result, OrderedDict())

    def test_no_overlap_returns_empty(self):
        integration_variables = {
            'API_KEY': _integration_entry('github', 'int-1'),
        }
        result = detect_integration_collisions(
            integration_variables, ['DB_URL', 'NODE_ENV']
        )
        self.assertEqual(result, OrderedDict())

    def test_single_colliding_key_returns_only_that_key(self):
        integration_variables = {
            'API_KEY': _integration_entry('github', 'int-1'),
            'TOKEN': _integration_entry('slack', 'int-2'),
        }
        result = detect_integration_collisions(
            integration_variables, ['API_KEY']
        )
        self.assertEqual(
            result,
            OrderedDict(
                [
                    (
                        'API_KEY',
                        {
                            'IntegrationName': 'github',
                            'IntegrationId': 'int-1',
                        },
                    ),
                ]
            ),
        )

    def test_multi_key_collision_preserves_requested_keys_order(self):
        integration_variables = {
            'API_KEY': _integration_entry('github', 'int-1'),
            'DB_URL': _integration_entry('rds', 'int-2'),
            'TOKEN': _integration_entry('slack', 'int-3'),
        }
        # requested_keys ordering deliberately differs from dict insertion
        # order so the assertion proves the iteration order tracks the
        # input list, not the integration_variables dict.
        requested_keys = ['TOKEN', 'API_KEY', 'NODE_ENV', 'DB_URL']
        result = detect_integration_collisions(
            integration_variables, requested_keys
        )
        self.assertEqual(list(result.keys()), ['TOKEN', 'API_KEY', 'DB_URL'])
        self.assertEqual(
            result['TOKEN'],
            {'IntegrationName': 'slack', 'IntegrationId': 'int-3'},
        )
        self.assertEqual(
            result['API_KEY'],
            {'IntegrationName': 'github', 'IntegrationId': 'int-1'},
        )
        self.assertEqual(
            result['DB_URL'],
            {'IntegrationName': 'rds', 'IntegrationId': 'int-2'},
        )

    def test_returns_ordered_dict_instance(self):
        integration_variables = {
            'API_KEY': _integration_entry('github', 'int-1'),
        }
        result = detect_integration_collisions(
            integration_variables, ['API_KEY']
        )
        self.assertIsInstance(result, OrderedDict)


class TestRaiseCollisionError(unittest.TestCase):
    def test_empty_collisions_does_not_raise(self):
        # Defensive: callers always check before invoking, but the
        # helper should not throw on an empty input -- absence of
        # collisions is not itself an error.
        raise_collision_error(OrderedDict(), 'set')
        raise_collision_error(OrderedDict(), 'upload')

    def test_set_message_format(self):
        collisions = OrderedDict(
            [
                (
                    'API_KEY',
                    {
                        'IntegrationName': 'github',
                        'IntegrationId': 'int-1',
                    },
                ),
            ]
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            raise_collision_error(collisions, 'set')
        self.assertEqual(
            str(ctx.exception),
            "Key 'API_KEY' is contributed by integration 'github' "
            "and cannot be overridden. Update the value through the "
            "integration owner.",
        )
        self.assertEqual(ctx.exception.exit_code, SERVICE_CONFLICT_RC)

    def test_upload_message_format_single_collision(self):
        collisions = OrderedDict(
            [
                (
                    'API_KEY',
                    {
                        'IntegrationName': 'github',
                        'IntegrationId': 'int-1',
                    },
                ),
            ]
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            raise_collision_error(collisions, 'upload')
        expected = (
            'Cannot upload: the following keys are contributed by '
            'integrations.\n'
            "  API_KEY: contributed by integration 'github'\n"
            'These keys are owned by the integration and cannot be '
            'overridden.'
        )
        self.assertEqual(str(ctx.exception), expected)
        self.assertEqual(ctx.exception.exit_code, SERVICE_CONFLICT_RC)

    def test_upload_message_format_multi_collision_one_line_each(self):
        collisions = OrderedDict(
            [
                (
                    'API_KEY',
                    {
                        'IntegrationName': 'github',
                        'IntegrationId': 'int-1',
                    },
                ),
                (
                    'DB_URL',
                    {
                        'IntegrationName': 'rds',
                        'IntegrationId': 'int-2',
                    },
                ),
                (
                    'TOKEN',
                    {
                        'IntegrationName': 'slack',
                        'IntegrationId': 'int-3',
                    },
                ),
            ]
        )
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            raise_collision_error(collisions, 'upload')
        message = str(ctx.exception)
        lines = message.split('\n')
        self.assertEqual(
            lines[0],
            'Cannot upload: the following keys are contributed by '
            'integrations.',
        )
        self.assertEqual(
            lines[1], "  API_KEY: contributed by integration 'github'"
        )
        self.assertEqual(
            lines[2], "  DB_URL: contributed by integration 'rds'"
        )
        self.assertEqual(
            lines[3], "  TOKEN: contributed by integration 'slack'"
        )
        self.assertEqual(
            lines[4],
            'These keys are owned by the integration and cannot be '
            'overridden.',
        )
        # Exactly one line per collision (3) plus header and trailing
        # hint -- 5 total.
        self.assertEqual(len(lines), 5)


if __name__ == '__main__':
    unittest.main()
