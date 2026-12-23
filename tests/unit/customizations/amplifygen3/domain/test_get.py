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
"""Unit tests for ``DomainGetCommand`` (``aws amplifygen3 domain get``)."""

import io
import json
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.domain.get import (
    DomainGetCommand,
    _print_domain_detail,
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

_ALIAS_ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:'
    'app/my-app/environment/production/alias/leader'
)

SERVING_RESPONSE = {
    'DomainName': 'www.acme.com',
    'AppName': 'my-app',
    'Routing': {'alias': {'AliasArn': _ALIAS_ARN}},
    'DnsManagementType': 'MANUAL',
    'DomainStatus': 'PENDING_CERTIFICATE_VALIDATION',
    'OwnershipVerificationStatus': 'PENDING_VERIFICATION',
    'CertificateStatus': 'PENDING_VERIFICATION',
    'DnsRecords': [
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
    ],
    'ResponseMetadata': {'RequestId': 'r-1'},
}

REDIRECT_RESPONSE = {
    'DomainName': 'acme.com',
    'AppName': 'my-app',
    'Routing': {
        'redirect': {
            'TargetUrl': 'https://www.acme.com',
            'StatusCode': 'HTTP_301',
        }
    },
    'DnsManagementType': 'ROUTE_53',
    'DomainStatus': 'ACTIVE',
    'OwnershipVerificationStatus': 'VERIFIED',
    'CertificateStatus': 'ISSUED',
    'DnsRecords': [],
}

FAILED_RESPONSE = {
    'DomainName': 'www.acme.com',
    'AppName': 'my-app',
    'Routing': {'alias': {'AliasArn': _ALIAS_ARN}},
    'DnsManagementType': 'MANUAL',
    'DomainStatus': 'CREATE_FAILED',
    'StatusMessage': 'CAA record blocked issuance',
    'DnsRecords': [],
}


def _make_session():
    session = MagicMock()
    sts = MagicMock()
    sts.get_caller_identity.return_value = {'Account': '1'}
    session.create_client.return_value = sts
    return session


def _make_args(
    domain='www.acme.com', app=None, config=None, include_tags=False
):
    args = MagicMock()
    args.domain = domain
    args.app = app
    args.config = config
    args.include_tags = include_tags
    return args


def _make_globals(output=None, error_format=None):
    pg = MagicMock()
    pg.region = 'us-east-1'
    pg.endpoint_url = None
    pg.output = output
    pg.cli_error_format = error_format
    # Real parsed_globals always carry these; a bare
    # MagicMock would make `query` a truthy Mock.
    pg.query = None
    pg.color = 'off'
    return pg


_DEFAULT = object()


def _run(
    args=None,
    globals_=None,
    *,
    get_result=_DEFAULT,
    get_side_effect=None,
    resolve_return='my-app',
    resolve_side_effect=None,
    creds_side_effect=None,
):
    cmd = DomainGetCommand(_make_session())
    args = args or _make_args()
    globals_ = globals_ or _make_globals()
    with (
        patch(
            'awscli.customizations.amplifygen3.domain.get.AmplifyApiClient'
        ) as api_cls,
        patch(
            'awscli.customizations.amplifygen3.domain.get.validate_aws_credentials'
        ) as creds,
        patch(
            'awscli.customizations.amplifygen3.domain.get._resolve_app_or_exit'
        ) as resolve,
    ):
        api = api_cls.return_value
        if get_side_effect is not None:
            api.get_domain_association.side_effect = get_side_effect
        elif get_result is _DEFAULT:
            api.get_domain_association.return_value = dict(SERVING_RESPONSE)
        else:
            api.get_domain_association.return_value = get_result

        if resolve_side_effect is not None:
            resolve.side_effect = resolve_side_effect
        else:
            resolve.return_value = resolve_return
        if creds_side_effect is not None:
            creds.side_effect = creds_side_effect

        out, err = io.StringIO(), io.StringIO()
        with patch('sys.stdout', out), patch('sys.stderr', err):
            rc = cmd._run_main(args, globals_)
    return rc, out.getvalue(), err.getvalue(), api_cls


class TestSuccess(unittest.TestCase):
    def test_serving_rc0(self):
        rc, out, err, _ = _run()
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        self.assertIn('www.acme.com', out)
        self.assertIn('production', out)  # env parsed from alias arn
        self.assertIn('Serving', out)
        self.assertIn('manual', out)  # dns type rendered as word
        self.assertIn('Verifying', out)  # status bucket

    def test_dns_records_rendered(self):
        rc, out, _, _ = _run()
        self.assertIn('verify=abc', out)
        self.assertIn('DNS records:', out)

    def test_redirect_type_and_target(self):
        rc, out, _, _ = _run(get_result=dict(REDIRECT_RESPONSE))
        self.assertEqual(rc, 0)
        self.assertIn('Redirect (301) \u2192 https://www.acme.com', out)

    def test_redirect_status_code_is_shown(self):
        # The status code is part of what a redirect does, and rendering it
        # is what makes a change to it visible: without it, a 302 rewritten
        # to a 301 would produce identical human output.
        response = dict(
            REDIRECT_RESPONSE,
            Routing={
                'redirect': {
                    'TargetUrl': 'https://www.acme.com',
                    'StatusCode': 'HTTP_302',
                }
            },
        )
        rc, out, _, _ = _run(get_result=response)
        self.assertEqual(rc, 0)
        self.assertIn('Redirect (302) \u2192 https://www.acme.com', out)
        self.assertNotIn('301', out)

    def test_redirect_without_status_code_omits_it(self):
        # Defensive: ``StatusCode`` is ``@required`` on RedirectRouting, so
        # this should not happen -- but rendering a bare 'Redirect' beats
        # rendering 'Redirect (None)'.
        response = dict(
            REDIRECT_RESPONSE,
            Routing={'redirect': {'TargetUrl': 'https://www.acme.com'}},
        )
        rc, out, _, _ = _run(get_result=response)
        self.assertEqual(rc, 0)
        self.assertIn('Redirect \u2192 https://www.acme.com', out)
        self.assertNotIn('(None)', out)

    def test_failed_status_shows_message(self):
        rc, out, _, _ = _run(get_result=dict(FAILED_RESPONSE))
        self.assertIn('Error', out)
        self.assertIn('CAA record blocked issuance', out)
        # the label must be separated from the message by whitespace
        self.assertRegex(out, r'Status detail:\s+CAA record blocked issuance')

    def test_api_called_with_app_and_domain(self):
        rc, _, _, api_cls = _run()
        api_cls.return_value.get_domain_association.assert_called_once_with(
            'my-app', 'www.acme.com'
        )


class TestJsonOutput(unittest.TestCase):
    def test_json_strips_response_metadata(self):
        rc, out, _, _ = _run(globals_=_make_globals(output='json'))
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertNotIn('ResponseMetadata', payload)
        self.assertEqual(payload['DomainName'], 'www.acme.com')

    def test_json_does_not_render_human_layout(self):
        rc, out, _, _ = _run(globals_=_make_globals(output='json'))
        self.assertNotIn('DNS records:', out)


class TestValidation(unittest.TestCase):
    def test_invalid_domain_rc2(self):
        rc, _, err, api_cls = _run(_make_args(domain='bad domain'))
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('not a valid domain name', err)
        api_cls.assert_not_called()

    def test_app_unresolved_rc2(self):
        rc, _, err, _ = _run(
            resolve_side_effect=ConfigError('Could not resolve app name.')
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)


class TestCpErrors(unittest.TestCase):
    def test_not_found_rc1(self):
        rc, _, err, _ = _run(
            get_side_effect=AmplifyResourceNotFoundError(
                "Domain 'www.acme.com' not found in app 'my-app'."
            )
        )
        self.assertEqual(rc, SERVICE_NOT_FOUND_RC)
        self.assertIn('not found in app', err)

    def test_invalid_request_rc1(self):
        rc, _, err, _ = _run(
            get_side_effect=AmplifyError('Invalid request: bad')
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Invalid request: bad', err)

    def test_throttle_surfaced(self):
        rc, _, err, _ = _run(get_side_effect=AmplifyError('Throttled: x'))
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Throttled', err)

    def test_auth_failure_no_wire_call(self):
        rc, _, _, api_cls = _run(creds_side_effect=AuthError('nope'))
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        api_cls.return_value.get_domain_association.assert_not_called()


class TestNoLocalMutations(unittest.TestCase):
    def test_no_amplify_jsonc_write(self):
        with patch(
            'awscli.customizations.amplifygen3.config.AmplifyConfigWriter.write'
        ) as mock_write:
            _run()
        mock_write.assert_not_called()


class TestDetailRenderer(unittest.TestCase):
    def test_redirect_environment_is_dash(self):
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_domain_detail(dict(REDIRECT_RESPONSE), 'my-app')
        text = out.getvalue()
        self.assertIn('Environment:', text)
        # serving-only field shows '-' for a redirect (tie the dash to the
        # Environment label so the assertion can't pass on incidental '-')
        self.assertRegex(text, r'Environment:\s+-')

    def test_ns_delegation_omits_absent_ownership(self):
        # The service omits OwnershipVerificationStatus for ns-delegation
        # domains; the renderer must skip the line rather than show '-'.
        resp = {
            'DomainName': 'acme.com',
            'AppName': 'my-app',
            'Routing': {'alias': {'AliasArn': _ALIAS_ARN}},
            'DnsManagementType': 'NS_DELEGATION',
            'DomainStatus': 'ACTIVE',
            'CertificateStatus': 'ISSUED',
            'DnsRecords': [],
        }
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_domain_detail(resp, 'my-app')
        text = out.getvalue()
        self.assertNotIn('Ownership:', text)
        # certificate is present -> still shown
        self.assertRegex(text, r'Certificate:\s+Issued')

    def test_deleting_status_renders_deleting(self):
        resp = {
            'DomainName': 'acme.com',
            'AppName': 'my-app',
            'Routing': {'alias': {'AliasArn': _ALIAS_ARN}},
            'DnsManagementType': 'MANUAL',
            'DomainStatus': 'DELETING',
            'DnsRecords': [],
        }
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_domain_detail(resp, 'my-app')
        self.assertRegex(out.getvalue(), r'Status:\s+Deleting')

    def test_certificate_enum_is_humanized(self):
        # The live service returns PENDING_VALIDATION (not in the bundled model
        # enum); it must render as a phrase, never the raw enum.
        resp = {
            'DomainName': 'acme.com',
            'AppName': 'my-app',
            'Routing': {'alias': {'AliasArn': _ALIAS_ARN}},
            'DnsManagementType': 'ROUTE_53',
            'DomainStatus': 'PENDING_DNS_VALIDATION',
            'OwnershipVerificationStatus': 'PENDING_VERIFICATION',
            'CertificateStatus': 'PENDING_VALIDATION',
            'DnsRecords': [],
        }
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_domain_detail(resp, 'my-app')
        text = out.getvalue()
        self.assertNotIn('PENDING_VALIDATION', text)
        self.assertRegex(text, r'Certificate:\s+Pending validation')
        self.assertRegex(text, r'Ownership:\s+Pending verification')


class TestDetailSectionLayout(unittest.TestCase):
    """Both halves of the output are headed and indented under a header.

    Without this the detail rows started flush at column 0 with nothing
    marking where they ended and the DNS table began.
    """

    _WITH_RECORDS = {
        'DomainName': 'www.acme.com',
        'AppName': 'my-app',
        'Routing': {'alias': {'AliasArn': _ALIAS_ARN}},
        'DnsManagementType': 'MANUAL',
        'DomainStatus': 'ACTIVE',
        'DnsRecords': [
            {
                'Type': 'CNAME',
                'Name': 'www.acme.com',
                'Value': 'd1.cloudfront.net',
                'Purpose': 'ROUTING',
            },
        ],
    }

    @staticmethod
    def _render(response):
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_domain_detail(response, 'my-app')
        return out.getvalue()

    def test_detail_block_is_headed(self):
        lines = self._render(self._WITH_RECORDS).split('\n')
        self.assertEqual(lines[0], 'Domain association:')

    def test_every_detail_row_is_indented_under_its_header(self):
        lines = self._render(self._WITH_RECORDS).split('\n')
        header = lines.index('Domain association:')
        blank = lines.index('', header)
        rows = lines[header + 1 : blank]
        self.assertTrue(rows)
        for row in rows:
            self.assertTrue(
                row.startswith('  ') and row.strip(),
                f'detail row not indented: {row!r}',
            )

    def test_dns_table_is_indented_under_its_header(self):
        lines = self._render(self._WITH_RECORDS).split('\n')
        header = lines.index('DNS records:')
        body = [ln for ln in lines[header + 1 :] if ln.strip()]
        self.assertTrue(body)
        for row in body:
            self.assertTrue(
                row.startswith('  '),
                f'DNS row not indented: {row!r}',
            )
        # The table header row is part of the indented block.
        self.assertIn('  TYPE', lines[header + 1])

    def test_dns_header_stays_flush_so_the_sections_are_peers(self):
        lines = self._render(self._WITH_RECORDS).split('\n')
        self.assertIn('DNS records:', lines)
        self.assertIn('Domain association:', lines)

    def test_blank_lines_are_not_padded_with_trailing_whitespace(self):
        ns_response = dict(
            self._WITH_RECORDS,
            DnsRecords=[
                {
                    'Type': 'NS',
                    'Name': 'acme.com',
                    'Value': 'ns-1.awsdns.com',
                    'Purpose': 'NAMESERVER_DELEGATION',
                },
            ],
            DomainStatus='PENDING_DNS_VALIDATION',
        )
        for line in self._render(ns_response).split('\n'):
            self.assertEqual(line, line.rstrip(), f'trailing ws: {line!r}')

    def test_nameserver_list_keeps_its_own_relative_indent(self):
        ns_response = dict(
            self._WITH_RECORDS,
            DnsRecords=[
                {
                    'Type': 'NS',
                    'Name': 'acme.com',
                    'Value': 'ns-1.awsdns.com',
                    'Purpose': 'NAMESERVER_DELEGATION',
                },
            ],
            DomainStatus='PENDING_DNS_VALIDATION',
        )
        text = self._render(ns_response)
        # Registrar instruction at the section indent, nameserver one
        # level deeper, as the shared renderer nests it.
        self.assertIn('\n  Configure the following nameservers', text)
        self.assertIn('\n    ns-1.awsdns.com', text)

    def test_header_written_even_when_there_are_no_dns_records(self):
        no_records = dict(self._WITH_RECORDS, DnsRecords=[])
        text = self._render(no_records)
        self.assertTrue(text.startswith('Domain association:\n'))
        self.assertNotIn('DNS records:', text)


class TestPropagatedErrorRendering(unittest.TestCase):
    """The command does not handle its own validation failures.

    Local failures propagate to ``AmplifyBaseCommand._run_main``, which is
    what gives them the full error envelope and makes
    ``--cli-error-format`` apply. Catching them and writing ``str(e)``
    here would drop both.
    """

    def _boom(self):
        return AmplifyError(
            'Could not resolve app name.',
            hint="Pass --app or run from a directory with amplify.jsonc.",
            retryable=True,
            code='APP_UNRESOLVED',
        )

    def test_envelope_reaches_stderr(self):
        rc, out, err, api_cls = _run(
            globals_=_make_globals(error_format='enhanced'),
            resolve_side_effect=self._boom(),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Could not resolve app name.', err)
        self.assertIn(
            "Hint: Pass --app or run from a directory with amplify.jsonc.",
            err,
        )
        self.assertIn('may be transient', err)
        self.assertEqual(out, '')
        api_cls.return_value.get_domain_association.assert_not_called()

    def test_cli_error_format_json_is_honoured(self):
        rc, _, err, _ = _run(
            globals_=_make_globals(error_format='json'),
            resolve_side_effect=self._boom(),
        )
        self.assertEqual(rc, GENERAL_ERROR_RC)
        payload = json.loads(err)
        self.assertEqual(payload['Code'], 'APP_UNRESOLVED')
        self.assertEqual(payload['Message'], 'Could not resolve app name.')
        self.assertEqual(
            payload['Hint'],
            'Pass --app or run from a directory with amplify.jsonc.',
        )
        self.assertTrue(payload['Retryable'])


class TestIncludeTags(unittest.TestCase):
    """``--include-tags`` adds the domain's tags; without it they are not
    read."""

    _MODULE = 'awscli.customizations.amplifygen3.domain.get'
    _ARN = 'arn:aws:amplifygen3:us-east-1:1:app/my-app/domain/www.acme.com'

    def _run(self, include_tags, output=None, tags=None):
        response = dict(SERVING_RESPONSE, DomainAssociationArn=self._ARN)
        with patch(
            f'{self._MODULE}.read_tags', return_value=tags or {}
        ) as read_tags:
            rc, out, _, api_cls = _run(
                _make_args(include_tags=include_tags),
                _make_globals(output=output),
                get_result=response,
            )
        return rc, out, read_tags, api_cls.return_value

    def test_no_tags_read_without_the_flag(self):
        rc, out, read_tags, _ = self._run(include_tags=False)
        self.assertEqual(rc, 0)
        read_tags.assert_not_called()
        self.assertNotIn('Tags:', out)

    def test_tags_are_read_for_the_domain_arn(self):
        _, _, read_tags, api = self._run(include_tags=True)
        read_tags.assert_called_once_with(
            api, self._ARN, "domain 'www.acme.com' of app 'my-app'"
        )

    def test_json_has_the_tags_beside_the_arn(self):
        rc, out, _, _ = self._run(True, output='json', tags={'team': 'web'})
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)['Tags'], {'team': 'web'})

    def test_text_ends_with_the_tags(self):
        rc, out, _, _ = self._run(True, tags={'team': 'web'})
        self.assertEqual(rc, 0)
        self.assertTrue(out.endswith('\n\nTags:\n  team:  web\n'), out)


if __name__ == '__main__':
    unittest.main()
