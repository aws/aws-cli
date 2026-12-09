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
"""Unit tests for ``DomainAddCommand`` (``aws amplifygen3 domain add``)."""

import io
import json
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.domain.add import (
    DomainAddCommand,
    _print_add_summary,
    _print_dns_records,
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


def _create_response(status='CREATING', records=None):
    return {
        'DomainName': 'www.acme.com',
        'AppName': 'my-app',
        'DomainStatus': status,
        'DnsRecords': records or [],
    }


_MANUAL_RECORDS = [
    {
        'Type': 'TXT',
        'Name': '_verify.www.acme.com',
        'Value': 'verify=abc',
        'Purpose': 'OWNERSHIP_VERIFICATION',
    },
    {
        'Type': 'CNAME',
        'Name': 'www.acme.com',
        'Value': 'd-abc.my-app.example.com',
        'Purpose': 'DNS_VALIDATION',
    },
]

_NS_RECORDS = [
    {
        'Type': 'NS',
        'Name': 'acme.com',
        'Value': 'ns-1.awsdns-01.com',
        'Purpose': 'NAMESERVER_DELEGATION',
    },
]


def _make_session():
    session = MagicMock()
    sts = MagicMock()
    sts.get_caller_identity.return_value = {'Account': '123456789012'}
    session.create_client.return_value = sts
    return session


def _make_args(
    domain='www.acme.com',
    env=None,
    dns_type=None,
    redirect_to=None,
    app=None,
    config=None,
    status_code=None,
    tags=None,
):
    args = MagicMock()
    args.domain = domain
    args.env = env
    args.dns_type = dns_type
    args.redirect_to = redirect_to
    args.app = app
    args.config = config
    # Must be set explicitly: a bare MagicMock attribute is truthy, which
    # would look like --status-code was passed on every test.
    args.status_code = status_code
    # The map the CLI parsed from --tags, or None when it is absent.
    args.tags = tags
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
    args=None,
    *,
    create_result=_DEFAULT,
    create_side_effect=None,
    routing=None,
    dns_type_return='MANUAL',
    dns_type_side_effect=None,
    resolve_return='my-app',
    resolve_side_effect=None,
    creds_side_effect=None,
    output=None,
    existing_domains=None,
    poll_records=None,
    real_build_routing=False,
):
    cmd = DomainAddCommand(_make_session())
    args = args or _make_args()
    with (
        patch(
            'awscli.customizations.amplifygen3.domain.add.AmplifyApiClient'
        ) as api_cls,
        patch(
            'awscli.customizations.amplifygen3.domain.add.validate_aws_credentials'
        ) as creds,
        patch(
            'awscli.customizations.amplifygen3.domain.add._resolve_app_or_exit'
        ) as resolve,
        patch(
            'awscli.customizations.amplifygen3.domain.add.resolve_dns_type'
        ) as dns,
        patch(
            'awscli.customizations.amplifygen3.domain.add.poll_for_dns_records'
        ) as poll,
        patch(
            'awscli.customizations.amplifygen3.domain.add.build_routing'
        ) as build,
    ):
        api = api_cls.return_value
        api.list_domain_associations.return_value = [
            d
            if isinstance(d, dict)
            else {'DomainName': d, 'DomainStatus': 'ACTIVE'}
            for d in (existing_domains or [])
        ]
        if create_side_effect is not None:
            api.create_domain_association.side_effect = create_side_effect
        elif create_result is _DEFAULT:
            api.create_domain_association.return_value = _create_response()
        else:
            api.create_domain_association.return_value = create_result

        if dns_type_side_effect is not None:
            dns.side_effect = dns_type_side_effect
        else:
            dns.return_value = dns_type_return

        poll.return_value = poll_records or []

        if real_build_routing:
            # Delegate to the real builder so the payload under assertion
            # is the one the command would actually send. Every other test
            # in this module stubs ``build_routing`` out, which is the same
            # blind spot that hid the hardcoded 301 in ``edit``.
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
    return rc, out.getvalue(), err.getvalue(), api_cls, dns, poll


class TestSuccess(unittest.TestCase):
    def test_route53_autodetected(self):
        rc, out, err, _, _, _ = _run(
            _make_args(env='production'),
            dns_type_return='ROUTE_53',
            create_result=_create_response(),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        self.assertIn('Detected Route 53 hosted zone', out)
        self.assertIn('Creating DNS records in your hosted zone', out)
        # The service writes the records after this command returns, and can still
        # refuse them (existing record), so add must not claim they exist.
        self.assertNotIn('Created DNS records', out)
        self.assertIn('Environment:  production', out)
        # route53 does not print a copy-paste records table
        self.assertNotIn('verify=', out)

    def test_manual_renders_records(self):
        rc, out, _, _, _, _ = _run(
            _make_args(dns_type='manual'),
            dns_type_return='MANUAL',
            create_result=_create_response(records=_MANUAL_RECORDS),
        )
        self.assertEqual(rc, 0)
        self.assertIn("Added www.acme.com to app 'my-app'", out)
        self.assertIn('verify=abc', out)

    def test_ns_delegation_renders_nameservers(self):
        rc, out, _, _, _, _ = _run(
            _make_args(domain='acme.com', dns_type='ns-delegation'),
            dns_type_return='NS_DELEGATION',
            create_result=_create_response(records=_NS_RECORDS),
        )
        self.assertEqual(rc, 0)
        self.assertIn('ns-1.awsdns-01.com', out)

    def test_redirect_summary(self):
        rc, out, _, _, _, _ = _run(
            _make_args(domain='acme.com', redirect_to='www.acme.com'),
            routing={
                'redirect': {
                    'TargetUrl': 'https://www.acme.com',
                    'StatusCode': 'HTTP_301',
                }
            },
            dns_type_return='MANUAL',
            existing_domains=['www.acme.com'],
        )
        self.assertEqual(rc, 0)
        self.assertIn('Redirect:     www.acme.com', out)
        self.assertNotIn('Environment:', out)

    def test_redirect_target_missing_rc1_no_create(self):
        # --redirect-to target must already be a domain in the app.
        rc, _, err, api_cls, _, _ = _run(
            _make_args(domain='acme.com', redirect_to='www.acme.com'),
            existing_domains=[],  # target not present
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn("Redirect target 'www.acme.com'", err)
        api_cls.return_value.create_domain_association.assert_not_called()

    def test_redirect_target_not_active_rc1_no_create(self):
        # Target exists in the app but is not ACTIVE -> rejected.
        rc, _, err, api_cls, _, _ = _run(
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
        api_cls.return_value.create_domain_association.assert_not_called()

    def test_redirect_with_env_rc2(self):
        # --redirect-to and an explicit -e/--env are mutually exclusive
        # (consistent with `amplifygen3 domain edit`): RC 2, no wire call.
        rc, _, err, api_cls, _, _ = _run(
            _make_args(
                domain='acme.com', redirect_to='www.acme.com', env='production'
            )
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('mutually exclusive', err)
        api_cls.return_value.create_domain_association.assert_not_called()

    def test_default_env_preview(self):
        rc, out, _, api_cls, _, _ = _run(_make_args())  # no -e
        self.assertEqual(rc, 0)
        self.assertIn('Environment:  preview', out)

    def test_create_called_with_routing_and_dns_type(self):
        routing = {'alias': {'AliasArn': 'arn:abc'}}
        rc, _, _, api_cls, _, _ = _run(
            _make_args(env='production'),
            routing=routing,
            dns_type_return='MANUAL',
        )
        api_cls.return_value.create_domain_association.assert_called_once_with(
            'my-app', 'www.acme.com', routing, 'MANUAL', tags=None
        )

    def test_follow_up_commands_printed(self):
        rc, out, _, _, _, _ = _run(_make_args(env='production'))
        self.assertIn('aws amplifygen3 domain get www.acme.com', out)
        self.assertIn(
            'aws amplifygen3 domain verify www.acme.com --watch', out
        )


class TestDnsRecordPolling(unittest.TestCase):
    def test_ns_delegation_polls_and_renders_nameservers(self):
        # The service generates the NS records a few seconds after create, so
        # ``add`` polls for them instead of sending the customer to ``get``.
        rc, out, err, api_cls, _, poll = _run(
            _make_args(domain='acme.com', dns_type='ns-delegation'),
            dns_type_return='NS_DELEGATION',
            create_result=_create_response(),  # no records yet
            poll_records=_NS_RECORDS,
        )
        self.assertEqual(rc, 0)
        self.assertIn('ns-1.awsdns-01.com', out)
        self.assertIn('Waiting for DNS records', err)
        poll.assert_called_once_with(
            api_cls.return_value, 'my-app', 'acme.com'
        )
        # records are on screen, so ``get`` is only a status check
        self.assertIn('Check status:', out)
        self.assertNotIn('Get your DNS records', out)

    def test_manual_polls_and_renders_records(self):
        rc, out, _, _, _, poll = _run(
            _make_args(dns_type='manual'),
            dns_type_return='MANUAL',
            create_result=_create_response(),
            poll_records=_MANUAL_RECORDS,
        )
        self.assertEqual(rc, 0)
        self.assertIn('verify=abc', out)
        self.assertEqual(poll.call_count, 1)

    def test_confirmation_printed_before_records(self):
        # The mutation is acknowledged before the (potentially seconds-long)
        # poll, so the terminal is never silent.
        _, out, _, _, _, _ = _run(
            _make_args(domain='acme.com', dns_type='ns-delegation'),
            dns_type_return='NS_DELEGATION',
            create_result=_create_response(),
            poll_records=_NS_RECORDS,
        )
        self.assertLess(
            out.index('Added acme.com'), out.index('ns-1.awsdns-01.com')
        )

    def test_no_poll_when_create_already_returned_records(self):
        rc, out, _, _, _, poll = _run(
            _make_args(dns_type='manual'),
            dns_type_return='MANUAL',
            create_result=_create_response(records=_MANUAL_RECORDS),
        )
        self.assertEqual(rc, 0)
        self.assertIn('verify=abc', out)
        poll.assert_not_called()

    def test_no_poll_for_route53(self):
        # The service creates the records itself for route53.
        rc, _, err, _, _, poll = _run(
            _make_args(env='production'),
            dns_type_return='ROUTE_53',
            create_result=_create_response(),
        )
        self.assertEqual(rc, 0)
        poll.assert_not_called()
        self.assertNotIn('Waiting for DNS records', err)

    def test_records_never_arrive_falls_back_to_get_pointer(self):
        rc, out, err, _, _, poll = _run(
            _make_args(domain='acme.com', dns_type='ns-delegation'),
            dns_type_return='NS_DELEGATION',
            create_result=_create_response(),
            poll_records=[],  # poll budget elapsed
        )
        self.assertEqual(rc, 0)
        self.assertEqual(poll.call_count, 1)
        self.assertIn('Waiting for DNS records', err)
        self.assertIn(
            'Get your DNS records:\n    aws amplifygen3 domain get acme.com',
            out,
        )

    def test_json_output_includes_polled_records(self):
        resp = _create_response(status='CREATING')
        resp['DnsManagementType'] = 'NS_DELEGATION'
        rc, out, _, _, _, poll = _run(
            _make_args(domain='acme.com', dns_type='ns-delegation'),
            dns_type_return='NS_DELEGATION',
            create_result=resp,
            poll_records=_NS_RECORDS,
            output='json',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(poll.call_count, 1)
        payload = json.loads(out)
        self.assertEqual(payload['DnsRecords'], _NS_RECORDS)


class TestDnsTypeResolution(unittest.TestCase):
    def test_autodetect_invoked_when_dns_type_omitted(self):
        rc, _, _, _, dns, _ = _run(_make_args(env='production', dns_type=None))
        self.assertEqual(rc, 0)
        # resolve_dns_type is always called; it maps an explicit choice or
        # runs the Route 53 walk-up when None.
        self.assertEqual(dns.call_count, 1)
        # first positional arg is the (None) --dns-type choice
        self.assertIsNone(dns.call_args[0][0])

    def test_explicit_dns_type_passed_through(self):
        rc, _, _, _, dns, _ = _run(
            _make_args(env='production', dns_type='manual'),
            dns_type_return='MANUAL',
        )
        self.assertEqual(rc, 0)
        self.assertEqual(dns.call_args[0][0], 'manual')


class TestLocalValidation(unittest.TestCase):
    def test_invalid_domain_rc2(self):
        rc, _, err, api_cls, _, _ = _run(_make_args(domain='bad domain'))
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('not a valid domain name', err)
        api_cls.assert_not_called()

    def test_invalid_redirect_target_rc2(self):
        rc, _, err, _, _, _ = _run(
            _make_args(domain='acme.com', redirect_to='bad target')
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('not a valid domain name', err)

    def test_wildcard_rejected_rc2_before_any_call(self):
        # The service does not support wildcard domains.
        rc, _, err, api_cls, _, _ = _run(
            _make_args(domain='*.acme.com', env='production'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('Wildcard domains are not supported', err)
        api_cls.assert_not_called()

    def test_help_does_not_offer_wildcards(self):
        arg_table = DomainAddCommand(_make_session())._build_arg_table()
        self.assertNotIn('*', arg_table['domain'].documentation)
        self.assertNotIn('wildcard', arg_table['domain'].documentation)

    def test_app_unresolved_rc2(self):
        rc, _, err, _, _, _ = _run(
            resolve_side_effect=ConfigError('Could not resolve app name.')
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)


class TestRedirectStatusCode(unittest.TestCase):
    """``--status-code`` chooses the kind of redirect at create time.

    ``add`` has no existing redirect to read a code from, so the flag is
    the only way to create anything other than a 301. These run the real
    ``build_routing`` so the assertion covers the payload actually sent.
    """

    def _routing_sent(self, api_cls):
        api = api_cls.return_value
        api.create_domain_association.assert_called_once()
        # ``create_domain_association`` takes routing positionally.
        return api.create_domain_association.call_args.args[2]

    def test_explicit_code_reaches_create(self):
        rc, _, _, api_cls, _, _ = _run(
            _make_args(
                domain='acme.com',
                redirect_to='www.acme.com',
                status_code='302',
            ),
            existing_domains=['www.acme.com'],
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

    def test_defaults_to_301_when_omitted(self):
        rc, _, _, api_cls, _, _ = _run(
            _make_args(domain='acme.com', redirect_to='www.acme.com'),
            existing_domains=['www.acme.com'],
            real_build_routing=True,
        )
        self.assertEqual(rc, 0)
        # The flag's default is the bare code; the wire carries the enum.
        self.assertEqual(
            self._routing_sent(api_cls)['redirect']['StatusCode'], 'HTTP_301'
        )

    def test_status_code_without_redirect_to_rc2(self):
        rc, _, err, api_cls, _, _ = _run(
            _make_args(domain='acme.com', status_code='302'),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--status-code requires --redirect-to', err)
        api_cls.assert_not_called()

    def test_env_conflict_still_reported_first(self):
        # Pins rule order: the --redirect-to/-e clash is the more
        # fundamental one, so it wins over the --status-code guard.
        rc, _, err, _, _, _ = _run(
            _make_args(
                domain='acme.com',
                redirect_to='www.acme.com',
                env='production',
                status_code='302',
            ),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('-e/--env are mutually exclusive', err)

    def test_summary_names_the_status_code(self):
        rc, out, _, _, _, _ = _run(
            _make_args(
                domain='acme.com',
                redirect_to='www.acme.com',
                status_code='307',
            ),
            existing_domains=['www.acme.com'],
            real_build_routing=True,
        )
        self.assertEqual(rc, 0)
        self.assertIn('Redirect:     www.acme.com (307)', out)


class TestCpErrors(unittest.TestCase):
    def test_already_exists_rc1(self):
        rc, _, err, _, _, _ = _run(
            create_side_effect=AmplifyError(
                "Domain 'www.acme.com' already exists in app 'my-app'."
            )
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('already exists', err)

    def test_app_not_found_rc1(self):
        rc, _, err, _, _, _ = _run(
            create_side_effect=AmplifyResourceNotFoundError(
                "App 'my-app' not found."
            )
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn("App 'my-app' not found.", err)

    def test_invalid_request_rc1(self):
        # e.g. the service rejecting an unsupported redirect.
        rc, _, err, _, _, _ = _run(
            create_side_effect=AmplifyError('Invalid request: not supported')
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Invalid request: not supported', err)

    def test_throttle_surfaced(self):
        rc, _, err, _, _, _ = _run(
            create_side_effect=AmplifyError('Throttled: x')
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Throttled', err)

    def test_auth_failure_no_wire_call(self):
        rc, _, _, api_cls, _, _ = _run(creds_side_effect=AuthError('nope'))
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        api_cls.return_value.create_domain_association.assert_not_called()


class TestNoLocalMutations(unittest.TestCase):
    def test_no_amplify_jsonc_write(self):
        with patch(
            'awscli.customizations.amplifygen3.config.AmplifyConfigWriter.write'
        ) as mock_write:
            _run(_make_args(env='production'))
        mock_write.assert_not_called()


class TestJsonOutput(unittest.TestCase):
    def test_json_strips_response_metadata_and_skips_summary(self):
        resp = _create_response(status='CREATING', records=_MANUAL_RECORDS)
        resp['DnsManagementType'] = 'MANUAL'
        resp['ResponseMetadata'] = {'RequestId': 'r-1'}
        rc, out, _, _, _, _ = _run(
            _make_args(dns_type='manual'),
            create_result=resp,
            dns_type_return='MANUAL',
            output='json',
        )
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertNotIn('ResponseMetadata', payload)
        self.assertEqual(payload['DomainName'], 'www.acme.com')
        self.assertEqual(payload['DnsManagementType'], 'MANUAL')
        # the human success summary is not emitted in json mode
        self.assertNotIn('Added', out)
        self.assertNotIn('Check status', out)


class TestSummaryRenderer(unittest.TestCase):
    def test_route53_summary_no_table(self):
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_add_summary(
                'www.acme.com',
                'my-app',
                'production',
                None,
                'ROUTE_53',
                _create_response(records=_MANUAL_RECORDS),
            )
        text = out.getvalue()
        self.assertIn('Creating DNS records in your hosted zone', text)
        self.assertNotIn('Created DNS records', text)
        self.assertNotIn('verify=', text)

    def test_manual_records_table(self):
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_dns_records(
                'www.acme.com',
                'MANUAL',
                _create_response(records=_MANUAL_RECORDS),
            )
        self.assertIn('verify=abc', out.getvalue())

    def test_pointer_is_action_oriented_without_records(self):
        # The poll did not return records -> send the customer to ``get``
        # to retrieve them.
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_dns_records('www.acme.com', 'MANUAL', _create_response())
        text = out.getvalue()
        self.assertIn(
            'Get your DNS records:\n    aws amplifygen3 domain get www.acme.com',
            text,
        )
        self.assertNotIn('Check status:', text)

    def test_pointer_is_status_check_with_records(self):
        # The records are already on screen -> ``get`` is just a status
        # check, not the way to obtain them.
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_dns_records(
                'www.acme.com',
                'MANUAL',
                _create_response(records=_MANUAL_RECORDS),
            )
        text = out.getvalue()
        self.assertIn(
            'Check status:\n    aws amplifygen3 domain get www.acme.com', text
        )
        self.assertNotIn('Get your DNS records', text)

    def test_ns_delegation_pointer_is_status_check_with_records(self):
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_dns_records(
                'acme.com',
                'NS_DELEGATION',
                _create_response(records=_NS_RECORDS),
            )
        text = out.getvalue()
        self.assertIn('ns-1.awsdns-01.com', text)
        self.assertIn(
            'Check status:\n    aws amplifygen3 domain get acme.com', text
        )

    def test_non_manual_pointer_unchanged(self):
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_dns_records(
                'www.acme.com',
                'ROUTE_53',
                _create_response(records=_MANUAL_RECORDS),
            )
        text = out.getvalue()
        self.assertIn(
            'Check status:\n    aws amplifygen3 domain get www.acme.com', text
        )
        self.assertNotIn('Get your DNS records', text)
        # route53 records are created by the service -- never echoed here.
        self.assertNotIn('verify=', text)


class TestTagFlag(unittest.TestCase):
    """``--tags`` reaches ``CreateDomainAssociation`` as ``Tags``."""

    def test_tags_reach_create_domain_association(self):
        rc, _, _, api_cls, _, _ = _run(_make_args(tags={'team': 'web'}))
        self.assertEqual(rc, 0)
        create = api_cls.return_value.create_domain_association
        self.assertEqual(create.call_args.kwargs['tags'], {'team': 'web'})

    def test_bad_tag_fails_before_any_call(self):
        rc, _, err, api_cls, dns, _ = _run(
            _make_args(tags={'aws:team': 'web'})
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('reserved for AWS', err)
        dns.assert_not_called()
        api_cls.return_value.create_domain_association.assert_not_called()


if __name__ == '__main__':
    unittest.main()
