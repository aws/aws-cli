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
"""Unit tests for ``DomainEditCommand`` (``aws amplifygen3 domain edit``)."""

import io
import json
import os
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.domain.edit import (
    DomainEditCommand,
    _print_edit_summary,
)
from awscli.customizations.amplifygen3.domain.utils import (
    build_routing as _real_build_routing,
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
    SERVICE_CONFLICT_RC,
    SERVICE_NOT_FOUND_RC,
)


def _redirect_association(status_code, target='https://www.acme.com'):
    """A GetDomainAssociation payload for a domain that is redirecting."""
    return {
        'DomainName': 'acme.com',
        'AppName': 'my-app',
        'DomainStatus': 'ACTIVE',
        'Routing': {
            'redirect': {
                'TargetUrl': target,
                'StatusCode': (
                    f'HTTP_{status_code}' if status_code else status_code
                ),
            },
        },
        'DnsManagementType': 'ROUTE_53',
        'DnsRecords': [],
    }


SERVING_ASSOCIATION = {
    'DomainName': 'acme.com',
    'AppName': 'my-app',
    'DomainStatus': 'ACTIVE',
    'Routing': {
        'alias': {
            'AliasArn': 'arn:aws:amplifygen3:us-east-1:1:'
            'app/my-app/environment/production/alias/x'
        }
    },
    'DnsManagementType': 'ROUTE_53',
    'DnsRecords': [],
}

UPDATE_RESPONSE = {
    'DomainName': 'www.acme.com',
    'AppName': 'my-app',
    'Routing': {
        'alias': {
            'AliasArn': 'arn:aws:amplifygen3:us-east-1:1:'
            'app/my-app/environment/production/alias/x'
        }
    },
    'DnsManagementType': 'MANUAL',
    'DomainStatus': 'UPDATING',
    'DnsRecords': [],
}


def _make_session():
    session = MagicMock()
    sts = MagicMock()
    sts.get_caller_identity.return_value = {'Account': '123456789012'}
    session.create_client.return_value = sts
    return session


def _make_args(
    domain='www.acme.com',
    env=None,
    redirect_to=None,
    no_redirect=False,
    app=None,
    config=None,
    status_code=None,
):
    args = MagicMock()
    args.domain = domain
    args.env = env
    args.redirect_to = redirect_to
    args.no_redirect = no_redirect
    args.app = app
    args.config = config
    # Must be set explicitly: a bare MagicMock attribute is truthy, which
    # would look like --status-code was passed on every test.
    args.status_code = status_code
    return args


def _make_globals(region='us-east-1', endpoint_url=None, output=None):
    pg = MagicMock()
    pg.region = region
    pg.endpoint_url = endpoint_url
    pg.output = output
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    pg.query = None
    pg.color = 'off'
    return pg


_DEFAULT = object()


def _run(
    args,
    *,
    update_result=_DEFAULT,
    update_side_effect=None,
    routing=None,
    build_routing_side_effect=None,
    resolve_return='my-app',
    resolve_side_effect=None,
    creds_side_effect=None,
    existing_domains=None,
    get_result=None,
    real_build_routing=False,
    output=None,
):
    cmd = DomainEditCommand(_make_session())
    with (
        patch(
            'awscli.customizations.amplifygen3.domain.edit.AmplifyApiClient'
        ) as api_cls,
        patch(
            'awscli.customizations.amplifygen3.domain.edit.validate_aws_credentials'
        ) as creds,
        patch(
            'awscli.customizations.amplifygen3.domain.edit._resolve_app_or_exit'
        ) as resolve,
        patch(
            'awscli.customizations.amplifygen3.domain.edit.build_routing'
        ) as build,
    ):
        api = api_cls.return_value
        api.list_domain_associations.return_value = [
            d
            if isinstance(d, dict)
            else {'DomainName': d, 'DomainStatus': 'ACTIVE'}
            for d in (existing_domains or [])
        ]
        if update_side_effect is not None:
            api.update_domain_association.side_effect = update_side_effect
        elif update_result is _DEFAULT:
            api.update_domain_association.return_value = dict(UPDATE_RESPONSE)
        else:
            api.update_domain_association.return_value = update_result

        # UpdateDomainAssociation returns only DomainStatus now, so the DNS
        # records are read back with GetDomainAssociation. An exception
        # passed as ``get_result`` becomes a side effect so the best-effort
        # handling around that read can be exercised.
        if isinstance(get_result, Exception):
            api.get_domain_association.side_effect = get_result
        else:
            api.get_domain_association.return_value = get_result or {}

        if build_routing_side_effect is not None:
            build.side_effect = build_routing_side_effect
        elif real_build_routing:
            # Delegate to the real builder so the payload under assertion is
            # the one the command would actually send. Every other test in
            # this module stubs ``build_routing`` out, which is precisely
            # why the hardcoded 301 (the C1 downgrade) was invisible here.
            build.side_effect = _real_build_routing
        else:
            build.return_value = routing or {'alias': {'AliasArn': 'arn:x'}}

        if resolve_side_effect is not None:
            resolve.side_effect = resolve_side_effect
        else:
            resolve.return_value = resolve_return

        if creds_side_effect is not None:
            creds.side_effect = creds_side_effect

        out, err = io.StringIO(), io.StringIO()
        with patch('sys.stdout', out), patch('sys.stderr', err):
            rc = cmd._run_main(args, _make_globals(output=output))
    return rc, out.getvalue(), err.getvalue(), api_cls


class TestLocalValidation(unittest.TestCase):
    def test_no_flags_rc2_when_headless(self):
        # Without a routing flag the command has nothing to update and,
        # headless (CI set), cannot prompt for what to change, so it is a
        # usage error. Outside CI the same invocation opens the
        # interactive routing menu instead (see ``TestInteractiveFlow``).
        with patch.dict(os.environ, {'CI': 'true'}, clear=False):
            rc, _, err, api_cls = _run(_make_args())
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('at least one of', err)
        api_cls.assert_not_called()

    def test_redirect_and_no_redirect_mutually_exclusive_rc2(self):
        rc, _, err, _ = _run(
            _make_args(redirect_to='www.acme.com', no_redirect=True)
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('mutually exclusive', err)

    def test_redirect_to_and_env_mutually_exclusive_rc2(self):
        rc, _, err, api_cls = _run(
            _make_args(
                domain='acme.com', redirect_to='www.acme.com', env='production'
            )
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('-e/--env are mutually exclusive', err)
        api_cls.assert_not_called()

    def test_status_code_and_no_redirect_mutually_exclusive_rc2(self):
        rc, _, err, api_cls = _run(
            _make_args(
                domain='acme.com',
                env='production',
                no_redirect=True,
                status_code='302',
            )
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--status-code and --no-redirect are mutually', err)
        api_cls.assert_not_called()

    def test_status_code_and_env_mutually_exclusive_rc2(self):
        rc, _, err, api_cls = _run(
            _make_args(domain='acme.com', env='production', status_code='302')
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--status-code and -e/--env are mutually', err)
        api_cls.assert_not_called()

    def test_no_redirect_requires_env_rc2(self):
        rc, _, err, _ = _run(_make_args(no_redirect=True))
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--no-redirect requires -e/--env', err)

    def test_invalid_domain_rc2(self):
        rc, _, err, api_cls = _run(_make_args(domain='not a domain', env='p'))
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('not a valid domain name', err)
        api_cls.assert_not_called()

    def test_invalid_redirect_target_rc2(self):
        rc, _, err, _ = _run(
            _make_args(domain='acme.com', redirect_to='bad target')
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('not a valid domain name', err)

    def test_app_unresolved_rc2(self):
        rc, _, err, _ = _run(
            _make_args(env='production'),
            resolve_side_effect=ConfigError('Could not resolve app name.'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        self.assertIn('Could not resolve', err)


class TestSuccess(unittest.TestCase):
    def test_move_env_rc0(self):
        rc, out, err, api_cls = _run(_make_args(env='production'))
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        self.assertIn('Updated www.acme.com', out)
        self.assertIn('environment: production', out)

    def test_update_called_with_routing(self):
        routing = {'alias': {'AliasArn': 'arn:abc'}}
        rc, _, _, api_cls = _run(_make_args(env='production'), routing=routing)
        api = api_cls.return_value
        api.update_domain_association.assert_called_once_with(
            'my-app', 'www.acme.com', routing=routing
        )

    def test_redirect_change_rc0(self):
        rc, out, _, _ = _run(
            _make_args(domain='acme.com', redirect_to='www.acme.com'),
            routing={
                'redirect': {
                    'TargetUrl': 'https://www.acme.com',
                    'StatusCode': 'HTTP_301',
                }
            },
            existing_domains=['www.acme.com'],
        )
        self.assertEqual(rc, 0)
        # The summary is built from the ``TargetUrl`` that was sent, not
        # the flag, so both redirect paths render the target identically --
        # and the scheme is stripped for display the way ``list`` strips
        # it.
        self.assertIn('redirect -> www.acme.com', out)
        self.assertNotIn('https://', out)

    def test_redirect_target_missing_rc1_no_update(self):
        # --redirect-to target must already be a domain in the app.
        rc, _, err, api_cls = _run(
            _make_args(domain='acme.com', redirect_to='www.acme.com'),
            existing_domains=[],  # target not present
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn("Redirect target 'www.acme.com'", err)
        api_cls.return_value.update_domain_association.assert_not_called()

    def test_redirect_target_not_active_rc1_no_update(self):
        rc, _, err, api_cls = _run(
            _make_args(domain='acme.com', redirect_to='www.acme.com'),
            existing_domains=[
                {
                    'DomainName': 'www.acme.com',
                    'DomainStatus': 'PENDING_DNS_VALIDATION',
                }
            ],
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertIn('is not active', err)
        api_cls.return_value.update_domain_association.assert_not_called()

    def test_no_redirect_rc0(self):
        rc, out, _, _ = _run(_make_args(no_redirect=True, env='production'))
        self.assertEqual(rc, 0)
        self.assertIn('redirect removed', out)
        self.assertIn('environment: production', out)

    def test_renders_dns_records(self):
        # The records come from the read-back, not the update response:
        # UpdateDomainAssociation returns only DomainStatus.
        rc, out, _, _ = _run(
            _make_args(env='production'),
            get_result={
                'DnsRecords': [
                    {
                        'Type': 'CNAME',
                        'Name': 'www.acme.com',
                        'Value': 'd.example.com',
                        'Purpose': 'DNS_VALIDATION',
                    },
                ],
            },
        )
        self.assertEqual(rc, 0)
        self.assertIn('d.example.com', out)

    def test_read_back_failure_does_not_fail_the_edit(self):
        # The update already succeeded, so a failed records read must not
        # turn a successful edit into an error.
        rc, out, err, _ = _run(
            _make_args(env='production'),
            get_result=AmplifyResourceNotFoundError('gone'),
        )
        self.assertEqual(rc, 0)
        self.assertIn('Updated www.acme.com', out)


class TestRedirectStatusCodePreserved(unittest.TestCase):
    """``edit --redirect-to`` must not rewrite an existing status code.

    ``Routing`` is a union whose ``StatusCode`` is ``@required``, so every
    redirect update re-asserts the code. Sending the 301 default
    unconditionally silently promoted a customer's temporary redirect to a
    permanent one, reported success, and showed no trace of it in any
    human-readable output. These run the real ``build_routing`` so the
    assertion covers the payload actually put on the wire.
    """

    def _routing_sent(self, api_cls):
        api = api_cls.return_value
        api.update_domain_association.assert_called_once()
        return api.update_domain_association.call_args.kwargs['routing']

    def test_existing_302_survives_a_target_only_edit(self):
        # Same target in, same target out, and the 302 must still be a
        # 302.
        rc, _, _, api_cls = _run(
            _make_args(domain='acme.com', redirect_to='www.acme.com'),
            existing_domains=['www.acme.com'],
            get_result=_redirect_association('302'),
            real_build_routing=True,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._routing_sent(api_cls),
            {
                'redirect': {
                    'TargetUrl': 'https://www.acme.com',
                    'StatusCode': 'HTTP_302',
                }
            },
        )

    def test_existing_307_survives(self):
        # Preservation, not a special case for 302: RedirectStatusCode
        # enumerates 301, 302, 307 and 308.
        rc, _, _, api_cls = _run(
            _make_args(domain='acme.com', redirect_to='www.acme.com'),
            existing_domains=['www.acme.com'],
            get_result=_redirect_association('307'),
            real_build_routing=True,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._routing_sent(api_cls)['redirect']['StatusCode'], 'HTTP_307'
        )

    def test_serving_domain_becomes_a_301_redirect(self):
        # Nothing to preserve: an alias-routed domain turning into a
        # redirect is a brand-new redirect, so the default applies.
        rc, _, _, api_cls = _run(
            _make_args(domain='acme.com', redirect_to='www.acme.com'),
            existing_domains=['www.acme.com'],
            get_result=dict(SERVING_ASSOCIATION),
            real_build_routing=True,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._routing_sent(api_cls),
            {
                'redirect': {
                    'TargetUrl': 'https://www.acme.com',
                    'StatusCode': 'HTTP_301',
                }
            },
        )

    def test_read_failure_aborts_instead_of_defaulting_to_301(self):
        # A failed read must stop the update. Degrading to the default
        # would send 301 and reintroduce the downgrade on any transient
        # error -- the opposite of the post-update read, which is
        # best-effort because the write has already landed by then.
        rc, _, err, api_cls = _run(
            _make_args(domain='acme.com', redirect_to='www.acme.com'),
            existing_domains=['www.acme.com'],
            get_result=AmplifyError('read failed'),
            real_build_routing=True,
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('read failed', err)
        api_cls.return_value.update_domain_association.assert_not_called()

    def test_env_move_does_not_read_the_status_code(self):
        # ``-e/--env`` produces alias routing, so there is no status code
        # in play and no reason to spend a call looking one up.
        rc, _, _, api_cls = _run(
            _make_args(env='production'),
            real_build_routing=False,
        )
        self.assertEqual(rc, 0)
        api = api_cls.return_value
        # Only the post-update records read-back, not a pre-flight read.
        self.assertEqual(api.get_domain_association.call_count, 1)


class TestStatusCodeFlag(unittest.TestCase):
    """``--status-code`` names the kind of redirect explicitly.

    ``RedirectRouting`` requires both ``TargetUrl`` and ``StatusCode``, so
    a caller naming only one of them has the other read back and
    re-asserted. Naming both skips the read entirely. These run the real
    ``build_routing`` so the assertions cover the payload actually sent.

    The other half of the contrast -- ``--redirect-to`` alone carrying the
    domain's current code forward -- is in
    ``TestRedirectStatusCodePreserved`` above.
    """

    def _routing_sent(self, api_cls):
        api = api_cls.return_value
        api.update_domain_association.assert_called_once()
        return api.update_domain_association.call_args.kwargs['routing']

    def test_explicit_code_is_not_overridden_by_the_current_one(self):
        # The domain's current code is on the mock but never read on this
        # path (see the sibling test below), so nothing is compared at
        # runtime. The guarantee is still real and still falsifiable: an
        # implementation that read the current code and preferred it would
        # be handed '302' here and fail this assertion.
        rc, _, _, api_cls = _run(
            _make_args(
                domain='acme.com',
                redirect_to='www.acme.com',
                status_code='308',
            ),
            existing_domains=['www.acme.com'],
            get_result=_redirect_association('302'),
            real_build_routing=True,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._routing_sent(api_cls)['redirect']['StatusCode'], 'HTTP_308'
        )

    def test_naming_both_halves_skips_the_preflight_read(self):
        # Nothing to carry forward, so the only read is the post-update
        # records read-back -- one fewer call than --redirect-to alone,
        # and no read-then-write window.
        rc, _, _, api_cls = _run(
            _make_args(
                domain='acme.com',
                redirect_to='www.acme.com',
                status_code='302',
            ),
            existing_domains=['www.acme.com'],
            get_result=_redirect_association('301'),
            real_build_routing=True,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            api_cls.return_value.get_domain_association.call_count, 1
        )

    def test_code_only_keeps_the_existing_target(self):
        rc, out, _, api_cls = _run(
            _make_args(domain='acme.com', status_code='302'),
            get_result=_redirect_association(
                '301', target='https://shop.acme.com'
            ),
            real_build_routing=True,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._routing_sent(api_cls),
            {
                'redirect': {
                    'TargetUrl': 'https://shop.acme.com',
                    'StatusCode': 'HTTP_302',
                }
            },
        )
        self.assertIn('(302)', out)

    def test_code_only_does_not_validate_the_target(self):
        # The target is already in place; re-validating it would spend a
        # ListDomainAssociations call inside the read-then-write window and
        # would refuse a pure code change on a target that left ACTIVE.
        rc, _, _, api_cls = _run(
            _make_args(domain='acme.com', status_code='307'),
            existing_domains=[],
            get_result=_redirect_association('301'),
            real_build_routing=True,
        )
        self.assertEqual(rc, 0)
        api_cls.return_value.list_domain_associations.assert_not_called()

    def test_code_only_satisfies_the_at_least_one_flag_guard(self):
        rc, _, err, _ = _run(
            _make_args(domain='acme.com', status_code='302'),
            get_result=_redirect_association('301'),
            real_build_routing=True,
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('at least one of', err)

    def test_code_only_on_a_serving_domain_conflicts(self):
        rc, _, err, api_cls = _run(
            _make_args(domain='acme.com', status_code='302'),
            get_result=dict(SERVING_ASSOCIATION),
            real_build_routing=True,
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertIn('does not redirect', err)
        self.assertIn('No settings were changed', err)
        api_cls.return_value.update_domain_association.assert_not_called()

    def test_code_only_on_a_redirect_without_a_target_conflicts(self):
        # ``TargetUrl`` is ``@required`` on ``RedirectRouting``, so the service
        # cannot legitimately report this. Refuse rather than send a
        # routing whose target this command would have to invent -- and
        # say so distinctly, because "does not redirect" would be false
        # about a domain that plainly does.
        rc, _, err, api_cls = _run(
            _make_args(domain='acme.com', status_code='302'),
            get_result={
                'DomainName': 'acme.com',
                'DomainStatus': 'ACTIVE',
                'Routing': {'redirect': {'StatusCode': 'HTTP_301'}},
                'DnsRecords': [],
            },
            real_build_routing=True,
        )
        self.assertEqual(rc, SERVICE_CONFLICT_RC)
        self.assertIn('reported no target', err)
        self.assertNotIn('does not redirect', err)
        api_cls.return_value.update_domain_association.assert_not_called()

    def test_code_only_read_failure_aborts_the_update(self):
        rc, _, err, api_cls = _run(
            _make_args(domain='acme.com', status_code='302'),
            get_result=AmplifyError('read failed'),
            real_build_routing=True,
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('read failed', err)
        api_cls.return_value.update_domain_association.assert_not_called()

    def test_code_only_summary_names_the_carried_target(self):
        # The re-asserted target is echoed so the write-back is visible --
        # invisibility, not the re-send, is what made the 301 promotion
        # harmful.
        rc, out, _, _ = _run(
            _make_args(domain='acme.com', status_code='302'),
            get_result=_redirect_association(
                '301', target='https://shop.acme.com'
            ),
            real_build_routing=True,
        )
        self.assertEqual(rc, 0)
        # Same rendering as the ``--redirect-to`` path above: the carried
        # target is echoed with its scheme stripped, so which flags were
        # passed is not visible in the output.
        self.assertIn('redirect -> shop.acme.com (302)', out)


class TestCpErrors(unittest.TestCase):
    def test_not_found_rc1(self):
        rc, _, err, _ = _run(
            _make_args(env='production'),
            update_side_effect=AmplifyResourceNotFoundError(
                "Domain 'www.acme.com' not found in app 'my-app'."
            ),
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn("not found in app 'my-app'", err)

    def test_conflict_rc1(self):
        rc, _, err, _ = _run(
            _make_args(env='production'),
            update_side_effect=AmplifyError(
                "Cannot update domain 'www.acme.com': busy"
            ),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Cannot update domain', err)

    def test_throttle_surfaced_rc1(self):
        rc, _, err, _ = _run(
            _make_args(env='production'),
            update_side_effect=AmplifyError('Throttled: slow down'),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Throttled', err)

    def test_auth_failure_rc1_no_wire_call(self):
        rc, _, _, api_cls = _run(
            _make_args(env='production'),
            creds_side_effect=AuthError('bad creds'),
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        api = api_cls.return_value
        api.update_domain_association.assert_not_called()


class TestNoLocalMutations(unittest.TestCase):
    def test_no_amplify_jsonc_write(self):
        with patch(
            'awscli.customizations.amplifygen3.config.AmplifyConfigWriter.write'
        ) as mock_write:
            _run(_make_args(env='production'))
        mock_write.assert_not_called()


class TestSummaryRenderer(unittest.TestCase):
    def test_summary_pure(self):
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_edit_summary('a.com', 'p', 'prod', None, False)
        text = out.getvalue()
        self.assertIn("Updated a.com in app 'p'", text)
        self.assertIn('environment: prod', text)


# ---------------------------------------------------------------------------
# Interactive routing menu, no flags supplied, not headless
# ---------------------------------------------------------------------------


def _run_interactive(
    args,
    select_fn,
    *,
    input_values=None,
    association=None,
    resolve_return='my-app',
    update_result=_DEFAULT,
    real_build_routing=False,
    routing=None,
    existing_domains=None,
    output=None,
):
    """Drive the interactive routing menu with ``select`` / ``get_domain_
    association`` / ``input`` patched, then let the rest of the command
    (validation, ``UpdateDomainAssociation``, the summary) run for real.

    ``select_fn(prompt, items, multi=False, **kw)`` mirrors the
    ``fake_select`` convention used by ``env`` / ``network``'s own
    interactive-flow tests -- here it is always a single-select call
    (``multi`` is not used by ``domain edit``'s menu).

    ``existing_domains`` feeds ``list_domain_associations``, which a
    ``--redirect-to`` outcome needs for ``validate_redirect_target``.

    Returns ``(rc, stdout, stderr, mock_api_cls)``.
    """
    cmd = DomainEditCommand(_make_session())
    replies = iter(input_values or [])
    with (
        patch(
            'awscli.customizations.amplifygen3.domain.edit.AmplifyApiClient'
        ) as api_cls,
        patch(
            'awscli.customizations.amplifygen3.domain.edit.validate_aws_credentials'
        ),
        patch(
            'awscli.customizations.amplifygen3.domain.edit._resolve_app_or_exit',
            return_value=resolve_return,
        ),
        patch(
            'awscli.customizations.amplifygen3.domain.edit.select',
            side_effect=select_fn,
        ),
        patch(
            'builtins.input',
            lambda *a, **k: next(replies),
        ),
        patch.dict(os.environ, {'CI': ''}, clear=False),
    ):
        api = api_cls.return_value
        api.get_domain_association.return_value = association or {}
        api.list_domain_associations.return_value = [
            d
            if isinstance(d, dict)
            else {'DomainName': d, 'DomainStatus': 'ACTIVE'}
            for d in (existing_domains or [])
        ]
        # ``real_build_routing`` calls the real ``build_routing``, whose
        # alias path resolves the environment's ENVIRONMENT alias via
        # ``list_aliases`` -- needed whenever the interactive outcome
        # is "serve an environment" (fresh or as the --no-redirect
        # fallback).
        api.list_aliases.return_value = [
            {
                'Type': 'ENVIRONMENT',
                'AliasArn': 'arn:aws:amplifygen3:us-east-1:1:'
                'app/my-app/environment/production/alias/x',
            },
        ]
        if update_result is _DEFAULT:
            api.update_domain_association.return_value = dict(UPDATE_RESPONSE)
        else:
            api.update_domain_association.return_value = update_result

        build_patch = (
            patch(
                'awscli.customizations.amplifygen3.domain.edit.build_routing',
                side_effect=_real_build_routing,
            )
            if real_build_routing
            else patch(
                'awscli.customizations.amplifygen3.domain.edit.build_routing',
                return_value=routing or {'alias': {'AliasArn': 'arn:x'}},
            )
        )
        with build_patch:
            out, err = io.StringIO(), io.StringIO()
            with patch('sys.stdout', out), patch('sys.stderr', err):
                rc = cmd._run_main(args, _make_globals(output=output))
    return rc, out.getvalue(), err.getvalue(), api_cls


class TestInteractiveFlow(unittest.TestCase):
    """No routing flag supplied, outside a headless session: the shared
    single-select menu shows the domain's current routing and lets the
    user pick and fill in one outcome, then rejoins the flag-driven
    validate -> update path (Steps 2-12)."""

    def _drive(self, select_fn, **kwargs):
        return _run_interactive(
            _make_args(domain='www.acme.com'),
            select_fn,
            **kwargs,
        )

    def test_serving_domain_offers_serve_and_redirect(self):
        captured = {}

        def fake_select(prompt, items, multi=False, **kw):
            captured['items'] = list(items)
            return {items[0]}

        self._drive(
            fake_select,
            association=SERVING_ASSOCIATION,
            input_values=['production'],
        )
        self.assertTrue(
            any(
                i.startswith('Serve an environment') for i in captured['items']
            )
        )
        self.assertTrue(
            any(
                i.startswith('Redirect to another domain')
                for i in captured['items']
            )
        )
        self.assertFalse(
            any('Stop redirecting' in i for i in captured['items'])
        )

    def test_redirecting_domain_offers_redirect_and_stop(self):
        captured = {}

        def fake_select(prompt, items, multi=False, **kw):
            captured['items'] = list(items)
            # "Stop redirecting" needs no target validation (unlike
            # "Redirect to another domain", which would hit
            # validate_redirect_target's list_domain_associations
            # lookup), so the flow can complete without any extra
            # fixture and this test can assert on both the offered
            # rows and a clean rc/err.
            return {next(i for i in items if 'Stop redirecting' in i)}

        rc, _out, err, _api_cls = self._drive(
            fake_select,
            association=_redirect_association('301'),
            input_values=['production'],
            real_build_routing=True,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        self.assertTrue(
            any(
                i.startswith('Redirect to another domain')
                for i in captured['items']
            )
        )
        self.assertTrue(
            any('Stop redirecting' in i for i in captured['items'])
        )
        self.assertFalse(
            any(
                i.startswith('Serve an environment') for i in captured['items']
            )
        )

    def test_choosing_serve_prompts_for_env_and_updates(self):
        def fake_select(prompt, items, multi=False, **kw):
            return {next(i for i in items if i.startswith('Serve'))}

        rc, out, err, api_cls = self._drive(
            fake_select,
            association=SERVING_ASSOCIATION,
            input_values=['production'],
            real_build_routing=True,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        api_cls.return_value.update_domain_association.assert_called_once()
        self.assertIn('environment: production', out)

    def test_choosing_redirect_prompts_for_target_and_code(self):
        def fake_select(prompt, items, multi=False, **kw):
            if any(i.startswith('Redirect') for i in items):
                return {next(i for i in items if i.startswith('Redirect'))}
            # Status-code sub-menu.
            return {next(i for i in items if i == '302')}

        rc, out, err, api_cls = self._drive(
            fake_select,
            association=SERVING_ASSOCIATION,
            input_values=['www.acme.com'],
            real_build_routing=True,
            existing_domains=['www.acme.com'],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        api_cls.return_value.update_domain_association.assert_called_once()
        self.assertIn('redirect -> www.acme.com', out)

    def test_choosing_stop_redirecting_prompts_for_env(self):
        def fake_select(prompt, items, multi=False, **kw):
            return {next(i for i in items if 'Stop redirecting' in i)}

        rc, out, err, api_cls = self._drive(
            fake_select,
            association=_redirect_association('301'),
            input_values=['production'],
            real_build_routing=True,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        api_cls.return_value.update_domain_association.assert_called_once()
        self.assertIn('redirect removed', out)
        self.assertIn('environment: production', out)

    def test_default_env_offered_when_serving(self):
        # Pressing enter on the prompt keeps the domain's current
        # environment rather than requiring it be retyped.
        def fake_select(prompt, items, multi=False, **kw):
            return {next(i for i in items if i.startswith('Serve'))}

        rc, _, _, api_cls = self._drive(
            fake_select,
            association=SERVING_ASSOCIATION,
            input_values=[''],  # blank reply -> keep current
            real_build_routing=True,
        )
        self.assertEqual(rc, 0)
        _, kwargs = api_cls.return_value.update_domain_association.call_args
        arn = kwargs['routing']['alias']['AliasArn']
        self.assertIn('production', arn)


if __name__ == '__main__':
    unittest.main()


class TestStructuredOutput(unittest.TestCase):
    """``--output`` / ``--query`` print one document with the routing that
    was sent instead of the summary and the DNS record block."""

    _RECORDS = [{'Name': 'www.acme.com', 'Type': 'CNAME', 'Value': 'x'}]

    def test_json_document_names_the_routing_sent(self):
        rc, out, err, _ = _run(
            _make_args(env='production'),
            get_result={'DnsRecords': self._RECORDS},
            output='json',
        )
        self.assertEqual(rc, 0)
        document = json.loads(out)
        self.assertEqual(document['DomainName'], 'www.acme.com')
        self.assertEqual(document['AppName'], 'my-app')
        self.assertEqual(document['Routing'], {'alias': {'AliasArn': 'arn:x'}})
        self.assertEqual(
            document['DomainStatus'],
            UPDATE_RESPONSE['DomainStatus'],
        )
        self.assertEqual(document['DnsRecords'], self._RECORDS)
        self.assertNotIn('Updated www.acme.com', out + err)

    def test_failed_read_back_leaves_out_dns_records(self):
        rc, out, _, _ = _run(
            _make_args(env='production'),
            get_result=AmplifyError('denied'),
            output='json',
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('DnsRecords', json.loads(out))

    def test_interactive_prompts_go_to_stderr(self):
        def pick_serve(prompt, items, multi=False, **kw):
            return {items[0]}

        rc, out, err, _ = _run_interactive(
            _make_args(),
            pick_serve,
            input_values=['production'],
            association=SERVING_ASSOCIATION,
            output='json',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)['DomainName'], 'www.acme.com')
        self.assertIn('Environment to serve this domain', err)
