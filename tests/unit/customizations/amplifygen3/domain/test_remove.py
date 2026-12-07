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
"""Unit tests for ``DomainRemoveCommand`` (``aws amplifygen3 domain remove``).

Coverage:
* Happy path with no dependents — single delete, DNS-mode reminders.
* Confirmation gate (``--yes``/``-y``, interactive y/N, headless CI
  rejection) — mirrors ``env/test_delete.py``'s ``TestConfirmation``.
* Dependent-redirect discovery and cascade: the prompt names dependents,
  dependents are deleted before the target, in listing order.
* Partial-failure mid-cascade: a dependent delete failure stops the run
  before the target is touched and reports which dependents were already
  removed.
* Pre-existing validation / service-error / no-local-mutation coverage from
  before the cascade was added.
"""

import io
import json
import os
import unittest
from unittest.mock import MagicMock, patch

import jmespath

from awscli.customizations.amplifygen3.domain.remove import (
    DomainRemoveCommand,
    _print_remove_summary,
)
from awscli.customizations.amplifygen3.exceptions import (
    AuthError,
    ConfigError,
    AmplifyError,
    AmplifyResourceNotFoundError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)


def _get_response(dns_type='MANUAL'):
    return {
        'DomainName': 'www.acme.com',
        'AppName': 'my-app',
        'DnsManagementType': dns_type,
        'DomainStatus': 'ACTIVE',
        'Routing': {'alias': {'AliasArn': 'arn:x'}},
        'DnsRecords': [],
    }


DELETE_RESPONSE = {
    'DomainAssociationArn': 'arn:aws:amplifygen3:us-east-1:1:domain/www.acme.com',
    'DomainStatus': 'DELETING',
}


def _domain_summary(name, redirect_target=None):
    """Return a ``ListDomainAssociations``-shaped summary.

    ``redirect_target`` (bare hostname, no scheme) makes ``name``'s
    Routing a redirect at that target; omitted, ``name`` serves an
    environment instead, which is never a dependent of anything.
    """
    if redirect_target:
        routing = {
            'redirect': {
                'TargetUrl': f'https://{redirect_target}',
                'StatusCode': 'HTTP_301',
            }
        }
    else:
        routing = {'alias': {'AliasArn': 'arn:x'}}
    return {'DomainName': name, 'Routing': routing}


def _make_session():
    session = MagicMock()
    sts = MagicMock()
    sts.get_caller_identity.return_value = {'Account': '1'}
    session.create_client.return_value = sts
    return session


def _make_args(domain='www.acme.com', app=None, config=None, yes=True):
    args = MagicMock()
    args.domain = domain
    args.app = app
    args.config = config
    # Defaults to True (--yes) so every pre-existing test drives the
    # confirmed-delete path without needing to know about the
    # confirmation gate; see TestConfirmation for the gate itself.
    args.yes = yes
    return args


def _make_globals():
    pg = MagicMock()
    pg.region = 'us-east-1'
    pg.endpoint_url = None
    pg.output = None
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    pg.query = None
    pg.color = 'off'
    return pg


_DEFAULT = object()


def _run(
    args=None,
    *,
    get_result=_DEFAULT,
    get_side_effect=None,
    get_result_by_domain=None,
    list_result=_DEFAULT,
    list_side_effect=None,
    delete_result=_DEFAULT,
    delete_side_effect=None,
    resolve_return='my-app',
    resolve_side_effect=None,
    creds_side_effect=None,
    parsed_globals=None,
):
    cmd = DomainRemoveCommand(_make_session())
    args = args or _make_args()
    with (
        patch(
            'awscli.customizations.amplifygen3.domain.remove.AmplifyApiClient'
        ) as api_cls,
        patch(
            'awscli.customizations.amplifygen3.domain.remove.validate_aws_credentials'
        ) as creds,
        patch(
            'awscli.customizations.amplifygen3.domain.remove._resolve_app_or_exit'
        ) as resolve,
    ):
        api = api_cls.return_value
        if get_result_by_domain is not None:
            # Distinct GetDomainAssociation responses per domain name --
            # needed once dependents are also read for their own DNS
            # mode, since the target and each dependent can differ.
            def _get_by_domain(_app, domain_name):
                return get_result_by_domain.get(domain_name, {})

            api.get_domain_association.side_effect = _get_by_domain
        elif get_side_effect is not None:
            api.get_domain_association.side_effect = get_side_effect
        elif get_result is _DEFAULT:
            api.get_domain_association.return_value = _get_response()
        else:
            api.get_domain_association.return_value = get_result

        if list_side_effect is not None:
            api.list_domain_associations.side_effect = list_side_effect
        elif list_result is _DEFAULT:
            # No dependents by default: just the target itself, serving.
            api.list_domain_associations.return_value = [
                _domain_summary('www.acme.com')
            ]
        else:
            api.list_domain_associations.return_value = list_result

        if delete_side_effect is not None:
            api.delete_domain_association.side_effect = delete_side_effect
        elif delete_result is _DEFAULT:
            api.delete_domain_association.return_value = dict(DELETE_RESPONSE)
        else:
            api.delete_domain_association.return_value = delete_result

        if resolve_side_effect is not None:
            resolve.side_effect = resolve_side_effect
        else:
            resolve.return_value = resolve_return
        if creds_side_effect is not None:
            creds.side_effect = creds_side_effect

        out, err = io.StringIO(), io.StringIO()
        with patch('sys.stdout', out), patch('sys.stderr', err):
            rc = cmd._run_main(args, parsed_globals or _make_globals())
    return rc, out.getvalue(), err.getvalue(), api_cls


class TestSuccess(unittest.TestCase):
    def test_manual_reminder(self):
        rc, out, err, _ = _run()
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        self.assertIn('Removing www.acme.com', out)
        self.assertIn('Deleting', out)
        self.assertIn('at your provider', out)

    def test_ns_delegation_reminder(self):
        rc, out, _, _ = _run(get_result=_get_response('NS_DELEGATION'))
        self.assertEqual(rc, 0)
        self.assertIn('nameserver (NS) records', out)
        self.assertIn('registrar', out)

    def test_route53_no_reminder(self):
        rc, out, _, _ = _run(get_result=_get_response('ROUTE_53'))
        self.assertEqual(rc, 0)
        self.assertNotIn('Reminder', out)

    def test_delete_called(self):
        rc, _, _, api_cls = _run()
        api_cls.return_value.delete_domain_association.assert_called_once_with(
            'my-app', 'www.acme.com'
        )

    def test_no_dependents_no_cascade_note(self):
        rc, out, _, _ = _run()
        self.assertEqual(rc, 0)
        self.assertNotIn('dependent redirect', out)


class TestValidation(unittest.TestCase):
    def test_invalid_domain_rc2(self):
        rc, _, err, api_cls = _run(_make_args(domain='bad domain'))
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('not a valid domain name', err)
        api_cls.assert_not_called()

    def test_app_unresolved_rc2(self):
        rc, _, _, _ = _run(
            resolve_side_effect=ConfigError('Could not resolve app name.')
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)


class TestCpErrors(unittest.TestCase):
    def test_not_found_on_preflight_rc1_no_delete(self):
        rc, _, err, api_cls = _run(
            get_side_effect=AmplifyResourceNotFoundError(
                "Domain 'www.acme.com' not found in app 'my-app'."
            )
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('not found in app', err)
        api_cls.return_value.delete_domain_association.assert_not_called()

    def test_conflict_rc1(self):
        rc, _, err, _ = _run(
            delete_side_effect=AmplifyError(
                "Cannot remove domain 'www.acme.com': in use"
            )
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Cannot remove domain', err)

    def test_throttle_surfaced(self):
        rc, _, err, _ = _run(delete_side_effect=AmplifyError('Throttled: x'))
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Throttled', err)

    def test_auth_failure_no_wire_call(self):
        rc, _, _, api_cls = _run(creds_side_effect=AuthError('nope'))
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        api_cls.return_value.get_domain_association.assert_not_called()

    def test_list_dependents_failure_stops_before_confirm(self):
        # find_redirect_dependents propagates a listing failure rather
        # than degrading to "no dependents"; no delete of anything
        # should follow.
        rc, _, err, api_cls = _run(
            list_side_effect=AmplifyError('Throttled: x')
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Throttled', err)
        api_cls.return_value.delete_domain_association.assert_not_called()


class TestNoLocalMutations(unittest.TestCase):
    def test_no_amplify_jsonc_write(self):
        with patch(
            'awscli.customizations.amplifygen3.config.AmplifyConfigWriter.write'
        ) as mock_write:
            _run()
        mock_write.assert_not_called()


class TestSummaryRenderer(unittest.TestCase):
    def test_manual(self):
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_remove_summary('a.com', 'p', 'DELETING', 'MANUAL')
        self.assertIn('at your provider', out.getvalue())

    def test_route53_no_reminder(self):
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_remove_summary('a.com', 'p', 'DELETING', 'ROUTE_53')
        self.assertNotIn('Reminder', out.getvalue())

    def test_dependent_names_reported(self):
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_remove_summary(
                'a.com',
                'p',
                'DELETING',
                'ROUTE_53',
                dependent_names=['b.com', 'c.com'],
            )
        text = out.getvalue()
        self.assertIn('Deleted dependent redirects first', text)
        self.assertIn("'b.com'", text)
        self.assertIn("'c.com'", text)

    def test_dependent_manual_dns_gets_its_own_reminder(self):
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_remove_summary(
                'a.com',
                'p',
                'DELETING',
                'ROUTE_53',
                dependent_names=['b.com'],
                dependent_dns_types={'b.com': 'MANUAL'},
            )
        text = out.getvalue()
        self.assertIn("for 'b.com'", text)
        self.assertIn('at your provider', text)

    def test_dependent_ns_delegation_gets_its_own_reminder(self):
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_remove_summary(
                'a.com',
                'p',
                'DELETING',
                'ROUTE_53',
                dependent_names=['b.com'],
                dependent_dns_types={'b.com': 'NS_DELEGATION'},
            )
        text = out.getvalue()
        self.assertIn("for 'b.com'", text)
        self.assertIn('nameserver (NS) records', text)

    def test_dependent_route53_gets_no_reminder(self):
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_remove_summary(
                'a.com',
                'p',
                'DELETING',
                'ROUTE_53',
                dependent_names=['b.com'],
                dependent_dns_types={'b.com': 'ROUTE_53'},
            )
        self.assertNotIn('Reminder', out.getvalue())

    def test_mixed_dns_modes_each_dependent_gets_its_own_line(self):
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_remove_summary(
                'a.com',
                'p',
                'DELETING',
                'MANUAL',
                dependent_names=['manual.com', 'ns.com', 'r53.com'],
                dependent_dns_types={
                    'manual.com': 'MANUAL',
                    'ns.com': 'NS_DELEGATION',
                    'r53.com': 'ROUTE_53',
                },
            )
        text = out.getvalue()
        self.assertIn("for 'manual.com'", text)
        self.assertIn("for 'ns.com'", text)
        self.assertNotIn("for 'r53.com'", text)
        # Every domain-labeled dependent reminder plus the target's own,
        # unlabeled reminder.
        self.assertEqual(text.count('Reminder:'), 3)


# ---------------------------------------------------------------------------
# Confirmation (--yes/-y, y/N prompt)
# ---------------------------------------------------------------------------


class TestConfirmation(unittest.TestCase):
    """Shared ``confirm_deletion()`` gate: ``--yes``/``-y`` skips the
    prompt; without it, an interactive session is asked a plain ``y/N``
    question naming the domain and app, and a headless (CI) session is
    rejected before any delete call."""

    def test_yes_flag_skips_prompt_and_deletes(self):
        with (
            patch.dict(os.environ, {'CI': ''}, clear=False),
            patch('builtins.input') as mock_input,
        ):
            rc, _, _, api_cls = _run(_make_args(yes=True))
        mock_input.assert_not_called()
        self.assertEqual(rc, 0)
        api_cls.return_value.delete_domain_association.assert_called_once_with(
            'my-app', 'www.acme.com'
        )

    def test_interactive_yes_reply_deletes(self):
        with (
            patch.dict(os.environ, {'CI': ''}, clear=False),
            patch('builtins.input', return_value='y'),
        ):
            rc, _, _, api_cls = _run(_make_args(yes=False))
        self.assertEqual(rc, 0)
        api_cls.return_value.delete_domain_association.assert_called_once_with(
            'my-app', 'www.acme.com'
        )

    def test_interactive_declined_reply_skips_wire_call(self):
        with (
            patch.dict(os.environ, {'CI': ''}, clear=False),
            patch('builtins.input', return_value='n'),
        ):
            rc, out, _, api_cls = _run(_make_args(yes=False))
        self.assertEqual(rc, 0)
        self.assertIn('was not deleted', out)
        api_cls.return_value.delete_domain_association.assert_not_called()

    def test_prompt_names_the_domain_and_app(self):
        with (
            patch.dict(os.environ, {'CI': ''}, clear=False),
            patch('builtins.input', return_value='n'),
        ):
            _rc, _out, err, _api = _run(_make_args(yes=False))
        self.assertIn('www.acme.com', err)
        self.assertIn('my-app', err)
        self.assertIn('[y/N]', err)

    def test_headless_without_yes_returns_rc_252(self):
        with (
            patch.dict(os.environ, {'CI': 'true'}, clear=False),
            patch('builtins.input') as mock_input,
        ):
            rc, out, err, api_cls = _run(_make_args(yes=False))
        mock_input.assert_not_called()
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--yes', err)
        self.assertEqual(out, '')
        api_cls.return_value.delete_domain_association.assert_not_called()

    def test_headless_with_yes_deletes_without_prompting(self):
        with (
            patch.dict(os.environ, {'CI': 'true'}, clear=False),
            patch('builtins.input') as mock_input,
        ):
            rc, _, _, api_cls = _run(_make_args(yes=True))
        mock_input.assert_not_called()
        self.assertEqual(rc, 0)
        api_cls.return_value.delete_domain_association.assert_called_once()

    def test_confirmation_runs_after_dependent_discovery(self):
        # The prompt needs to know the dependents before it can name
        # them, so list_domain_associations must have already run by
        # the time input() is read.
        seen_call_order = []

        def _fake_list(_app):
            seen_call_order.append('list')
            return [_domain_summary('www.acme.com')]

        def _fake_input():
            seen_call_order.append('input')
            return 'y'

        with (
            patch.dict(os.environ, {'CI': ''}, clear=False),
            patch('builtins.input', side_effect=_fake_input),
        ):
            _run(_make_args(yes=False), list_side_effect=_fake_list)
        self.assertEqual(seen_call_order, ['list', 'input'])


# ---------------------------------------------------------------------------
# Dependent-redirect discovery and cascade
# ---------------------------------------------------------------------------


class TestDependentCascade(unittest.TestCase):
    """A domain other domains redirect to is not deleted alone: every
    dependent redirect is deleted first, and the confirmation prompt
    discloses the fan-out before it happens."""

    def _dependents_setup(self):
        return [
            _domain_summary('www.acme.com'),  # the target itself, serving
            _domain_summary('old.acme.com', redirect_target='www.acme.com'),
            _domain_summary('legacy.acme.com', redirect_target='www.acme.com'),
            _domain_summary('other.acme.com', redirect_target='elsewhere.com'),
        ]

    def test_dependents_deleted_before_target(self):
        rc, out, _, api_cls = _run(list_result=self._dependents_setup())
        self.assertEqual(rc, 0)
        calls = [
            c.args
            for c in api_cls.return_value.delete_domain_association.call_args_list
        ]
        self.assertEqual(
            calls,
            [
                ('my-app', 'old.acme.com'),
                ('my-app', 'legacy.acme.com'),
                ('my-app', 'www.acme.com'),
            ],
        )
        self.assertIn('old.acme.com', out)
        self.assertIn('legacy.acme.com', out)

    def test_unrelated_redirect_not_touched(self):
        rc, _, _, api_cls = _run(list_result=self._dependents_setup())
        self.assertEqual(rc, 0)
        deleted = {
            c.args[1]
            for c in api_cls.return_value.delete_domain_association.call_args_list
        }
        self.assertNotIn('other.acme.com', deleted)

    def test_confirmation_prompt_names_dependents(self):
        with (
            patch.dict(os.environ, {'CI': ''}, clear=False),
            patch('builtins.input', return_value='n'),
        ):
            rc, _, err, api_cls = _run(
                _make_args(yes=False), list_result=self._dependents_setup()
            )
        self.assertEqual(rc, 0)
        self.assertIn('old.acme.com', err)
        self.assertIn('legacy.acme.com', err)
        api_cls.return_value.delete_domain_association.assert_not_called()

    def test_declining_cascade_deletes_nothing(self):
        with (
            patch.dict(os.environ, {'CI': ''}, clear=False),
            patch('builtins.input', return_value='n'),
        ):
            rc, out, _, api_cls = _run(
                _make_args(yes=False), list_result=self._dependents_setup()
            )
        self.assertEqual(rc, 0)
        self.assertIn('was not deleted', out)
        api_cls.return_value.delete_domain_association.assert_not_called()

    def test_target_url_matched_case_insensitively_and_scheme_stripped(self):
        dependents = [
            _domain_summary('www.acme.com'),
            {
                'DomainName': 'upper.acme.com',
                'Routing': {
                    'redirect': {
                        'TargetUrl': 'HTTPS://WWW.ACME.COM',
                        'StatusCode': 'HTTP_301',
                    }
                },
            },
        ]
        rc, _, _, api_cls = _run(list_result=dependents)
        self.assertEqual(rc, 0)
        deleted = [
            c.args[1]
            for c in api_cls.return_value.delete_domain_association.call_args_list
        ]
        self.assertIn('upper.acme.com', deleted)

    def test_trailing_slash_target_url_still_matched(self):
        # A console-created redirect can carry a trailing slash or path
        # on TargetUrl; the cascade must still catch it as a dependent.
        dependents = [
            _domain_summary('www.acme.com'),
            {
                'DomainName': 'console.acme.com',
                'Routing': {
                    'redirect': {
                        'TargetUrl': 'https://www.acme.com/',
                        'StatusCode': 'HTTP_301',
                    }
                },
            },
        ]
        rc, _, _, api_cls = _run(list_result=dependents)
        self.assertEqual(rc, 0)
        deleted = [
            c.args[1]
            for c in api_cls.return_value.delete_domain_association.call_args_list
        ]
        self.assertIn('console.acme.com', deleted)

    def test_headless_with_yes_deletes_dependents_without_prompting(self):
        with (
            patch.dict(os.environ, {'CI': 'true'}, clear=False),
            patch('builtins.input') as mock_input,
        ):
            rc, _, _, api_cls = _run(
                _make_args(yes=True), list_result=self._dependents_setup()
            )
        mock_input.assert_not_called()
        self.assertEqual(rc, 0)
        deleted = {
            c.args[1]
            for c in api_cls.return_value.delete_domain_association.call_args_list
        }
        self.assertEqual(
            deleted, {'old.acme.com', 'legacy.acme.com', 'www.acme.com'}
        )

    def test_manual_dependent_gets_its_own_dns_reminder(self):
        # A cascade-deleted MANUAL dependent gets its own reminder to
        # clean up its DNS records, as the target's own MANUAL /
        # NS_DELEGATION mode does.
        rc, out, _, _ = _run(
            list_result=self._dependents_setup(),
            get_result_by_domain={
                'www.acme.com': _get_response('ROUTE_53'),
                'old.acme.com': _get_response('MANUAL'),
                'legacy.acme.com': _get_response('ROUTE_53'),
            },
        )
        self.assertEqual(rc, 0)
        self.assertIn("for 'old.acme.com'", out)
        self.assertIn('at your provider', out)
        # The route53 target and route53 dependent get no reminder of
        # their own.
        self.assertNotIn("for 'legacy.acme.com'", out)

    def test_ns_delegation_dependent_gets_its_own_dns_reminder(self):
        rc, out, _, _ = _run(
            list_result=self._dependents_setup(),
            get_result_by_domain={
                'www.acme.com': _get_response('ROUTE_53'),
                'old.acme.com': _get_response('NS_DELEGATION'),
                'legacy.acme.com': _get_response('ROUTE_53'),
            },
        )
        self.assertEqual(rc, 0)
        self.assertIn("for 'old.acme.com'", out)
        self.assertIn('nameserver (NS) records', out)

    def test_dependents_in_different_dns_modes_each_get_the_right_reminder(
        self,
    ):
        rc, out, _, _ = _run(
            list_result=self._dependents_setup(),
            get_result_by_domain={
                'www.acme.com': _get_response('ROUTE_53'),
                'old.acme.com': _get_response('MANUAL'),
                'legacy.acme.com': _get_response('NS_DELEGATION'),
            },
        )
        self.assertEqual(rc, 0)
        self.assertIn("for 'old.acme.com'", out)
        self.assertIn('at your provider', out)
        self.assertIn("for 'legacy.acme.com'", out)
        self.assertIn('nameserver (NS) records', out)

    def test_dependent_dns_lookup_failure_is_best_effort(self):
        # A failed GetDomainAssociation for a dependent (e.g. a 404
        # racing a concurrent delete) must not block the cascade -- it
        # just means no reminder for that one dependent.
        def _get_side_effect(_app, domain_name):
            if domain_name == 'old.acme.com':
                raise AmplifyError('Throttled: x')
            return _get_response('ROUTE_53')

        rc, out, _, api_cls = _run(
            list_result=self._dependents_setup(),
            get_side_effect=_get_side_effect,
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('Reminder', out)
        deleted = {
            c.args[1]
            for c in api_cls.return_value.delete_domain_association.call_args_list
        }
        self.assertEqual(
            deleted, {'old.acme.com', 'legacy.acme.com', 'www.acme.com'}
        )


class TestPartialCascadeFailure(unittest.TestCase):
    """A dependent delete failure mid-cascade stops the run before the
    target is touched, and reports which dependents were already
    removed. A *target* delete failure, after every dependent already
    succeeded, is reworded the same way rather than reaching the user as
    an unqualified failure with no mention of the completed cascade."""

    def _dependents_setup(self):
        return [
            _domain_summary('www.acme.com'),
            _domain_summary('old.acme.com', redirect_target='www.acme.com'),
            _domain_summary('legacy.acme.com', redirect_target='www.acme.com'),
        ]

    def test_target_failure_after_dependents_succeed_names_them(self):
        # The exact gap this covers: all dependents already deleted,
        # then the target delete itself fails. The error must say so
        # rather than reading as an unqualified, unexplained failure.
        def _delete_side_effect(_app, name):
            if name == 'www.acme.com':
                raise AmplifyError('Throttled: x')
            return dict(DELETE_RESPONSE)

        rc, _, err, api_cls = _run(
            list_result=self._dependents_setup(),
            delete_side_effect=_delete_side_effect,
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('www.acme.com', err)
        self.assertIn('already removed', err)
        self.assertIn('old.acme.com', err)
        self.assertIn('legacy.acme.com', err)
        self.assertIn('Throttled', err)
        deleted = [
            c.args[1]
            for c in api_cls.return_value.delete_domain_association.call_args_list
        ]
        # Both dependents succeeded before the target's own delete was
        # attempted and failed.
        self.assertEqual(
            deleted, ['old.acme.com', 'legacy.acme.com', 'www.acme.com']
        )

    def test_target_failure_with_no_dependents_is_unqualified(self):
        # No cascade happened, so the error is not rewritten -- it
        # reaches the user exactly as the service reported it, matching
        # the pre-cascade behavior for a domain nothing redirects to.
        rc, _, err, _ = _run(
            delete_side_effect=AmplifyError(
                "Cannot remove domain 'www.acme.com': in use"
            )
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Cannot remove domain', err)
        self.assertNotIn('already removed', err)

    def test_second_dependent_failure_stops_before_target(self):
        def _delete_side_effect(_app, name):
            if name == 'legacy.acme.com':
                raise AmplifyError('Throttled: x')
            return dict(DELETE_RESPONSE)

        rc, _, err, api_cls = _run(
            list_result=self._dependents_setup(),
            delete_side_effect=_delete_side_effect,
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('legacy.acme.com', err)
        self.assertIn('www.acme.com', err)
        deleted = [
            c.args[1]
            for c in api_cls.return_value.delete_domain_association.call_args_list
        ]
        # old.acme.com succeeded before legacy.acme.com failed; the
        # target was never attempted.
        self.assertEqual(deleted, ['old.acme.com', 'legacy.acme.com'])

    def test_first_dependent_failure_reports_none_already_removed(self):
        def _delete_side_effect(_app, name):
            if name == 'old.acme.com':
                raise AmplifyError('Conflict: in use')
            return dict(DELETE_RESPONSE)

        rc, _, err, api_cls = _run(
            list_result=self._dependents_setup(),
            delete_side_effect=_delete_side_effect,
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('old.acme.com', err)
        api_cls.return_value.delete_domain_association.assert_called_once_with(
            'my-app', 'old.acme.com'
        )


class TestStructuredOutput(unittest.TestCase):
    """``--output`` / ``--query`` print one document in place of the
    summary: each domain's DNS mode instead of the reminder sentences."""

    def _globals(self, query=None):
        pg = _make_globals()
        pg.output = 'json'
        pg.query = query
        return pg

    def test_document_without_dependents(self):
        rc, out, err, _ = _run(parsed_globals=self._globals())
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(out),
            {
                'DomainName': 'www.acme.com',
                'AppName': 'my-app',
                'deleted': True,
                'DomainStatus': 'DELETING',
                'DnsManagementType': 'MANUAL',
                'DeletedRedirects': [],
            },
        )
        self.assertNotIn('Reminder', out)
        self.assertEqual(err, '')

    def test_document_lists_deleted_redirects_with_their_dns_mode(self):
        rc, out, _, _ = _run(
            parsed_globals=self._globals(),
            list_result=[
                _domain_summary('www.acme.com'),
                _domain_summary(
                    'old.acme.com', redirect_target='www.acme.com'
                ),
                _domain_summary(
                    'legacy.acme.com',
                    redirect_target='www.acme.com',
                ),
            ],
            get_result_by_domain={
                'www.acme.com': _get_response('ROUTE_53'),
                'old.acme.com': _get_response('MANUAL'),
                'legacy.acme.com': {},
            },
        )
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload['DnsManagementType'], 'ROUTE_53')
        # A dependent whose DNS mode could not be read has no key for it.
        self.assertEqual(
            payload['DeletedRedirects'],
            [
                {'DomainName': 'old.acme.com', 'DnsManagementType': 'MANUAL'},
                {'DomainName': 'legacy.acme.com'},
            ],
        )

    def test_query_is_applied_to_the_document(self):
        rc, out, _, _ = _run(
            parsed_globals=self._globals(
                query=jmespath.compile('DomainStatus'),
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), 'DELETING')

    def test_declined_prompt_prints_a_not_deleted_document(self):
        with (
            patch.dict(os.environ, {'CI': ''}, clear=False),
            patch('builtins.input', return_value='n'),
        ):
            rc, out, _, api_cls = _run(
                _make_args(yes=False),
                parsed_globals=self._globals(),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(out),
            {
                'DomainName': 'www.acme.com',
                'AppName': 'my-app',
                'deleted': False,
                'message': "Domain 'www.acme.com' was not deleted.",
            },
        )
        api_cls.return_value.delete_domain_association.assert_not_called()

    def test_a_failed_delete_prints_no_document(self):
        rc, out, err, _ = _run(
            parsed_globals=self._globals(),
            delete_side_effect=AmplifyError('Domain is busy'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(out, '')
        self.assertIn('Domain is busy', err)


if __name__ == '__main__':
    unittest.main()
