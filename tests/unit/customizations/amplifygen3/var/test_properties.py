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
"""Property-based test suite for the ``aws amplifygen3 var`` family.

This module holds the in-memory :class:`_FakeVariableBackend` stub
for property tests that exercise the backend seam, and tests that
drive the leaf commands against it.

The stub mirrors the public surface of
:class:`~awscli.customizations.amplifygen3.var.backend.VariableBackend`
so leaf-command tests can substitute it for the real adapter
without touching the wire client. Storage layout:

* ``_user_variables`` -- ``dict`` keyed by ``(env, key)`` holding
  the in-memory ``Variable`` shape ``{Key, Value, Type, Comment}``
  produced by ``amplifygen3 var set`` / ``amplifygen3 var upload``.
* ``_integration_variables`` -- ``dict`` keyed by ``env`` mapping
  to the integration-variable map shape returned by
  :meth:`VariableBackend.list_integration_variables` (i.e.
  ``dict[Key -> {'Key', 'IntegrationName', 'IntegrationId'}]``).

Failure-mode parity with the real backend:

* :meth:`unset_variable` raises :class:`AmplifyError` when the key is
  absent in the target env. The real backend reaches this state
  via the API client's translation of the wire's 404 response into
  ``AmplifyError``; the stub raises the equivalent
  :class:`AmplifyError` directly so tests can drive it without
  any wire mocking.
"""

import unittest

from awscli.customizations.amplifygen3.exceptions import AmplifyError


class _FakeVariableBackend:
    """In-memory stand-in for
    :class:`~awscli.customizations.amplifygen3.var.backend.VariableBackend`.

    Public method signatures match the real backend one-for-one
    so tests can swap it in via dependency injection. Storage is a
    plain ``dict`` so property tests can snapshot the full
    pre-state with ``copy.deepcopy`` and assert post-state byte
    equality (as the unset-miss test does).
    """

    def __init__(self, integration_variables=None):
        # ``(env, key) -> Variable`` for user-authored variables.
        self._user_variables = {}
        # ``env -> {Key -> integration variable}`` for the
        # integration-contributed map. Seeded at construction so
        # property tests can fix the integration set up front
        # without exposing a setter on the wire shape.
        self._integration_variables = dict(integration_variables or {})

    # -- Read paths ---------------------------------------------------

    def list_variables(self, environment):
        """Return the user-authored variables for ``environment``.

        Order is insertion order across all ``set_variable`` /
        ``bulk_upload_variables`` calls scoped to the env, matching
        the real backend's contract (the wire's
        ``ListEnvironmentVariables`` preserves insertion order
        per the Smithy model's ``EnvVarOutputList`` shape).
        """
        return [
            variable
            for (env, _key), variable in self._user_variables.items()
            if env == environment
        ]

    def get_variable(self, environment, key):
        """Return the variable for ``key`` or ``None`` when absent."""
        return self._user_variables.get((environment, key))

    def list_integration_variables(self, environment):
        """Return the integration variable map for ``environment``.

        Pass-through to the seeded fixture. Returns an empty dict
        when no integrations were configured for the env, matching
        the real backend's contract for an env with no connected
        integrations.
        """
        return dict(self._integration_variables.get(environment, {}))

    # -- Write paths --------------------------------------------------

    def set_variable(
        self,
        environment,
        key,
        value,
        *,
        sensitive=False,
        comment=None,
    ):
        """Insert or replace a single variable.

        Mirrors :meth:`VariableBackend.set_variable` -- the real
        backend composes this over a list-merge-PUT round-trip,
        but the externally observable contract is "the env now
        contains exactly this entry for ``key``", which is what
        the stub provides directly.
        """
        self._user_variables[(environment, key)] = {
            'Key': key,
            'Value': value,
            'Type': 'SENSITIVE' if sensitive else 'PLAINTEXT',
            'Comment': comment,
        }

    def unset_variable(self, environment, key):
        """Remove a single variable; raise on miss.

        The real backend raises :class:`AmplifyError` on the
        wire-level 404 translation (``No changes made.``).
        The stub matches that contract so tests can drive it
        without any wire mocking.
        """
        if (environment, key) not in self._user_variables:
            raise AmplifyError(
                f"Variable '{key}' not found in environment "
                f"'{environment}'. No changes made."
            )
        del self._user_variables[(environment, key)]

    def bulk_upload_variables(self, environment, variables):
        """Upsert the env's variable collection with ``variables``.

        Merge/upsert semantics matching the wire's
        ``PutEnvironmentVariables`` (and therefore
        :meth:`VariableBackend.bulk_upload_variables`): submitted
        Keys are added or replaced; Keys present in the env but
        absent from ``variables`` are LEFT UNCHANGED. Full-
        collection replacement is composed by callers via a
        preceding :meth:`delete_missing_variables` call.
        """
        for variable in variables:
            self._user_variables[(environment, variable['Key'])] = {
                'Key': variable['Key'],
                'Value': variable['Value'],
                'Type': variable.get('Type', 'PLAINTEXT'),
                'Comment': variable.get('Comment'),
            }

    def delete_missing_variables(self, environment, keep_keys):
        """Remove every variable in ``environment`` whose Key is
        not in ``keep_keys``.

        Mirrors :meth:`VariableBackend.delete_missing_variables`:
        used by `amplifygen3 var upload` to obtain full-collection
        replacement on top of the wire's merge/upsert PUT.
        Returns the list of removed Keys (empty when nothing was
        deleted).
        """
        keep = set(keep_keys)
        removed = []
        for env_key in list(self._user_variables):
            env, key = env_key
            if env == environment and key not in keep:
                removed.append(key)
                del self._user_variables[env_key]
        return removed


# ---------------------------------------------------------------------
# Stub self-tests
# ---------------------------------------------------------------------


class TestFakeVariableBackendLifecycle(unittest.TestCase):
    """Minimal sanity check that the stub honors the set/get/unset
    lifecycle.
    """

    def test_set_get_unset_round_trip(self):
        backend = _FakeVariableBackend()

        backend.set_variable('preview', 'API_KEY', 'secret-value')
        self.assertEqual(
            backend.get_variable('preview', 'API_KEY'),
            {
                'Key': 'API_KEY',
                'Value': 'secret-value',
                'Type': 'PLAINTEXT',
                'Comment': None,
            },
        )

        backend.unset_variable('preview', 'API_KEY')
        self.assertIsNone(backend.get_variable('preview', 'API_KEY'))

    def test_unset_missing_key_raises_amplify_error(self):
        # Unset on an absent key
        # must raise AmplifyError without modifying any state.
        backend = _FakeVariableBackend()
        backend.set_variable('preview', 'KEEP', 'value')
        pre_state = dict(backend._user_variables)

        with self.assertRaises(AmplifyError):
            backend.unset_variable('preview', 'MISSING')

        self.assertEqual(backend._user_variables, pre_state)


if __name__ == '__main__':
    unittest.main()
