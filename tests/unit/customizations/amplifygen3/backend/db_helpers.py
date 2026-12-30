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
import os
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.backend import _db
from awscli.customizations.amplifygen3.backend.db import _leaf, relay
from tests.unit.customizations.amplifygen3.step_order import step

ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/environment/'
    'preview/branch/main'
)
CONN = {
    'endpoint': 'db.example.com',
    'port': '5432',
    'username': 'u',
    'database': 'd',
    'token': 'tok/en+=',
    'expires_at': '2026-09-29T22:00Z',
}


def missing_path_reason(path):
    """The OS's message for a stat of the missing *path*."""
    try:
        os.stat(path)
    except FileNotFoundError as e:
        return e.strerror
    raise AssertionError(f'{path} exists')


def make_args(**kwargs):
    args = MagicMock()
    defaults = {
        'env': None,
        'app': None,
        'config': None,
        'deployment_id': None,
        'psql': None,
        'pg_dump': None,
        'sql': None,
        'file': None,
        'schema': None,
        'level': None,
        'fail_on': None,
        'output_file': None,
        'data_only': False,
        'exclude': None,
        'table': None,
        'output_dir': None,
        'name': None,
        'all_results': False,
        # The relay flags: off. Every leaf connects through the relay
        # whatever they say (LeafCase's branch has one).
        'aws_signin': False,
        'remote': False,
        'service': None,
        'print': False,
        'branch_arn': None,
    }
    defaults.update(kwargs)
    for k, v in defaults.items():
        setattr(args, k, v)
    return args


def make_globals(output=None):
    pg = MagicMock()
    pg.region = 'us-east-1'
    pg.endpoint_url = None
    pg.output = output
    # Amplify errors follow --cli-error-format; pair it with --output here.
    pg.cli_error_format = output
    pg.query = None
    return pg


def assert_client_resolved(test, resolve, explicit, session):
    """``resolve`` (a ``resolve_psql``/``resolve_pg_dump`` mock) ran once with
    the flag's value, the command's session and its AmplifyOutput: the
    session pulls the image, the output reports the pull."""
    resolve.assert_called_once()
    test.assertEqual(resolve.call_args.args, (explicit,))
    test.assertEqual(set(resolve.call_args.kwargs), {'session', 'out'})
    test.assertIs(resolve.call_args.kwargs['session'], session)
    test.assertIsInstance(resolve.call_args.kwargs['out'], _leaf.AmplifyOutput)


def relay_backend(conn=CONN, status='READY'):
    """A ``GetBranch`` ``Backend`` whose relay connection is ``conn``'s
    endpoint, port, user and database."""
    return {
        'Status': status,
        'DatabaseConnection': {
            'Host': conn['endpoint'],
            'Port': int(conn['port']),
            'Username': conn['username'],
            'DatabaseName': conn['database'],
        },
    }


class LeafCase(unittest.TestCase):
    """A branch with a relay connection matching ``CONN``, and a sign-in
    that mints ``CONN``'s token, so a leaf's login yields exactly
    ``CONN``. ``self.mint`` is the sign-in."""

    def setUp(self):
        self.api = MagicMock()
        self.api.get_branch.return_value = {
            'BranchArn': ARN,
            'Backend': relay_backend(),
        }
        patches = [
            patch.object(_leaf, 'AmplifyApiClient', return_value=self.api),
            patch.object(
                _leaf, 'resolve_target_arn', return_value=(ARN, 'my-app')
            ),
            patch.object(
                relay,
                'ensure_signed_in',
                return_value={
                    'token': CONN['token'],
                    'expiresAt': CONN['expires_at'],
                },
            ),
            patch.object(_db, 'resolve_psql', return_value='/usr/bin/psql'),
            patch.object(
                _db, 'resolve_pg_dump', return_value='/usr/bin/pg_dump'
            ),
            patch('awscli.customizations.amplifygen3.base.TelemetryRecorder'),
            # db connect asks the relay path first.
            patch.object(relay, 'AmplifyApiClient', return_value=self.api),
            patch.object(
                relay, 'resolve_target_arn', return_value=(ARN, 'my-app')
            ),
            patch.object(relay, 'caller_arn', return_value=None),
        ]
        mocks = [p.start() for p in patches]
        self.addCleanup(patch.stopall)
        self.resolve_arn, self.mint, self.resolve_psql = mocks[1:4]
        self.resolve_pg_dump = mocks[4]

    def _record_steps(self, client_error=None, record_caller=False):
        """Make each step a leaf takes on its way to the database append its
        name to the returned list (:func:`step_order.step`), and succeed.

        ``client_error(program)``, when given, is what resolving the client
        raises, such as Docker being down. ``record_caller`` adds db
        connect's STS call as the step ``caller``.
        """
        order = []
        target = step(order, 'target', (ARN, 'my-app'))
        self.resolve_arn.side_effect = target
        relay.resolve_target_arn.side_effect = target
        if record_caller:
            relay.caller_arn.side_effect = step(order, 'caller')
        self.api.get_branch.side_effect = step(
            order,
            'relay',
            {'BranchArn': ARN, 'Backend': relay_backend()},
        )
        for resolve, program, path in (
            (self.resolve_psql, 'psql', '/usr/bin/psql'),
            (self.resolve_pg_dump, 'pg_dump', '/usr/bin/pg_dump'),
        ):
            resolve.side_effect = step(
                order,
                'client',
                path,
                error=client_error(program) if client_error else None,
            )
        self.mint.side_effect = step(
            order,
            'mint',
            {'token': CONN['token'], 'expiresAt': CONN['expires_at']},
        )
        return order

    def _run(self, cmd_cls, args, output=None):
        """Run a leaf; ``output`` is the global --output (None = human)."""
        session = self.session = MagicMock()
        session.get_config_variable.return_value = None
        cmd = cmd_cls(session)
        out, err = io.StringIO(), io.StringIO()
        with patch('sys.stdout', out), patch('sys.stderr', err):
            rc = cmd._run_main(args, make_globals(output))
        return rc, out.getvalue(), err.getvalue()
