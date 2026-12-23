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
"""Tests for helpers in :mod:`awscli.customizations.amplifygen3.domain.utils`."""

import argparse
import unittest
from collections import OrderedDict
from types import SimpleNamespace
from unittest import mock

from botocore.exceptions import ClientError, EndpointConnectionError

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.domain.utils import (
    DNS_TYPE_CHOICES,
    REDIRECT_STATUS_CODE_CHOICES,
    _DEFAULT_REDIRECT_STATUS_CODE,
    _DNS_TYPE_TO_ENUM,
    _FAILED_STATUSES,
    _build_domain_arg,
    _build_app_config_args,
    _build_status_code_arg,
    _resolve_app_or_exit,
    build_routing,
    current_redirect,
    current_redirect_status_code,
    find_redirect_dependents,
    format_status_code_suffix,
    parse_duration,
    parse_env_from_alias_arn,
    status_code_from_wire,
    status_code_to_wire,
    poll_for_dns_records,
    redirect_target_host,
    render_dns_records,
    resolve_dns_type,
    resolve_env_alias_arn,
    status_to_word,
    strip_protocol,
    with_scheme,
    validate_domain_name,
    validate_redirect_target,
)
from awscli.customizations.amplifygen3.exceptions import (
    ConfigError,
    AmplifyError,
    AmplifyResourceConflictError,
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_CONFLICT_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)


def _client_error(code='AccessDenied', message='nope'):
    return ClientError(
        {'Error': {'Code': code, 'Message': message}},
        'ListHostedZones',
    )


class TestConstants(unittest.TestCase):
    def test_dns_type_choices(self):
        self.assertEqual(
            DNS_TYPE_CHOICES, ('route53', 'manual', 'ns-delegation')
        )

    def test_dns_type_to_enum_map(self):
        self.assertEqual(
            _DNS_TYPE_TO_ENUM,
            {
                'route53': 'ROUTE_53',
                'manual': 'MANUAL',
                'ns-delegation': 'NS_DELEGATION',
            },
        )

    def test_redirect_status_code_choices(self):
        # The --status-code vocabulary: bare HTTP codes. The wire enum
        # spells them HTTP_301 etc. (see TestStatusCodeWireTranslation).
        self.assertEqual(
            REDIRECT_STATUS_CODE_CHOICES, ('301', '302', '307', '308')
        )

    def test_default_status_code_is_an_accepted_choice(self):
        # Guards the two constants against drifting apart: a default the
        # flag would reject is worse than no default.
        self.assertIn(
            _DEFAULT_REDIRECT_STATUS_CODE, REDIRECT_STATUS_CODE_CHOICES
        )

    def test_failed_statuses(self):
        self.assertEqual(
            _FAILED_STATUSES,
            frozenset({'CREATE_FAILED', 'UPDATE_FAILED', 'DELETE_FAILED'}),
        )


class TestValidateDomainName(unittest.TestCase):
    def test_valid_apex(self):
        self.assertEqual(validate_domain_name('acme.com'), 'acme.com')

    def test_valid_subdomain(self):
        self.assertEqual(validate_domain_name('www.acme.com'), 'www.acme.com')

    def test_valid_deep_subdomain(self):
        self.assertEqual(
            validate_domain_name('a.b.example.co.uk'),
            'a.b.example.co.uk',
        )

    def test_uppercase_is_lowercased(self):
        self.assertEqual(validate_domain_name('WWW.Acme.COM'), 'www.acme.com')

    def test_whitespace_is_stripped(self):
        self.assertEqual(validate_domain_name('  acme.com  '), 'acme.com')

    def test_wildcard_rejected_with_service_message(self):
        with self.assertRaises(ValidationError) as ctx:
            validate_domain_name('*.acme.com')
        self.assertEqual(
            str(ctx.exception),
            'Wildcard domains are not supported. Provide a specific '
            "domain name instead of '*.acme.com'.",
        )
        self.assertEqual(ctx.exception.exit_code, PARAM_VALIDATION_ERROR_RC)

    def test_wildcard_uppercase_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            validate_domain_name('  *.Acme.Com ')
        self.assertIn("instead of '*.acme.com'", str(ctx.exception))

    def test_embedded_asterisk_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            validate_domain_name('www.*.acme.com')
        self.assertEqual(
            str(ctx.exception),
            "'www.*.acme.com' is not a valid domain name.",
        )

    def test_empty_raises(self):
        with self.assertRaises(AmplifyError) as ctx:
            validate_domain_name('   ')
        self.assertEqual(str(ctx.exception), "'' is not a valid domain name.")

    def test_too_long_raises_length_message(self):
        long_domain = ('a' * 61) + '.com'  # 65 chars
        with self.assertRaises(AmplifyError) as ctx:
            validate_domain_name(long_domain)
        self.assertIn('64-character', str(ctx.exception))

    def test_max_length_is_accepted(self):
        domain = ('a' * 60) + '.com'  # 64 chars
        self.assertEqual(validate_domain_name(domain), domain)

    def test_bad_pattern_raises(self):
        with self.assertRaises(AmplifyError) as ctx:
            validate_domain_name('not_a_domain')
        self.assertEqual(
            str(ctx.exception),
            "'not_a_domain' is not a valid domain name.",
        )

    def test_underscore_label_rejected(self):
        with self.assertRaises(AmplifyError):
            validate_domain_name('_verify.acme.com')

    def test_trailing_dot_rejected(self):
        with self.assertRaises(AmplifyError):
            validate_domain_name('acme.com.')


class TestStatusToWord(unittest.TestCase):
    def test_active(self):
        self.assertEqual(status_to_word('ACTIVE'), 'active')

    def test_each_failed_status_is_error(self):
        for status in ('CREATE_FAILED', 'UPDATE_FAILED', 'DELETE_FAILED'):
            self.assertEqual(status_to_word(status), 'error')

    def test_transitional_statuses_are_verifying(self):
        for status in (
            'CREATING',
            'PENDING_CERTIFICATE_VALIDATION',
            'PENDING_OWNERSHIP_VALIDATION',
            'PENDING_DNS_VALIDATION',
            'PENDING_NS_DELEGATION',
            'PROVISIONING',
            'UPDATING',
        ):
            self.assertEqual(status_to_word(status), 'verifying')

    def test_deleting_is_its_own_word(self):
        self.assertEqual(status_to_word('DELETING'), 'deleting')

    def test_unknown_status_is_verifying(self):
        self.assertEqual(status_to_word('SOMETHING_NEW'), 'verifying')


class TestResolveEnvAliasArn(unittest.TestCase):
    def test_found(self):
        api = mock.MagicMock()
        api.list_aliases.return_value = [
            {'Type': 'CUSTOM', 'AliasArn': 'arn:other'},
            {'Type': 'ENVIRONMENT', 'AliasArn': 'arn:leader'},
        ]
        self.assertEqual(
            resolve_env_alias_arn(api, 'proj', 'production'),
            'arn:leader',
        )
        api.list_aliases.assert_called_once_with('proj', 'production')

    def test_not_found_raises(self):
        api = mock.MagicMock()
        api.list_aliases.return_value = [
            {'Type': 'CUSTOM', 'AliasArn': 'arn:other'},
        ]
        with self.assertRaises(AmplifyError):
            resolve_env_alias_arn(api, 'proj', 'production')

    def test_empty_list_raises(self):
        api = mock.MagicMock()
        api.list_aliases.return_value = []
        with self.assertRaises(AmplifyError):
            resolve_env_alias_arn(api, 'proj', 'preview')

    def test_environment_alias_without_arn_raises(self):
        api = mock.MagicMock()
        api.list_aliases.return_value = [
            {'Type': 'ENVIRONMENT', 'AliasArn': ''},
            {'Type': 'ENVIRONMENT'},
        ]
        with self.assertRaises(AmplifyError):
            resolve_env_alias_arn(api, 'proj', 'production')


class TestParseEnvFromAliasArn(unittest.TestCase):
    def test_standard_arn(self):
        arn = (
            'arn:aws:amplifygen3:us-east-1:123456789012:'
            'app/my-app/environment/production/alias/leader'
        )
        self.assertEqual(parse_env_from_alias_arn(arn), 'production')

    def test_govcloud_partition_arn(self):
        arn = (
            'arn:aws-us-gov:amplifygen3:us-gov-west-1:123456789012:'
            'app/my-app/environment/staging/alias/leader'
        )
        self.assertEqual(parse_env_from_alias_arn(arn), 'staging')

    def test_china_partition_arn(self):
        arn = (
            'arn:aws-cn:amplifygen3:cn-north-1:123456789012:'
            'app/my-app/environment/preview/alias/leader'
        )
        self.assertEqual(parse_env_from_alias_arn(arn), 'preview')

    def test_iso_partition_arn(self):
        arn = (
            'arn:aws-iso:amplifygen3:us-iso-east-1:123456789012:'
            'app/my-app/environment/production/alias/leader'
        )
        self.assertEqual(parse_env_from_alias_arn(arn), 'production')

    def test_non_matching_returns_none(self):
        self.assertIsNone(parse_env_from_alias_arn('arn:aws:s3:::bucket'))

    def test_empty_returns_none(self):
        self.assertIsNone(parse_env_from_alias_arn(''))
        self.assertIsNone(parse_env_from_alias_arn(None))


class TestBuildRouting(unittest.TestCase):
    def _api_with_leader(self, arn='arn:leader'):
        api = mock.MagicMock()
        api.list_aliases.return_value = [
            {'Type': 'ENVIRONMENT', 'AliasArn': arn},
        ]
        return api

    def test_alias_routing(self):
        api = self._api_with_leader()
        routing = build_routing(
            api,
            'proj',
            'production',
            None,
        )
        self.assertEqual(routing, {'alias': {'AliasArn': 'arn:leader'}})
        api.list_aliases.assert_called_once_with('proj', 'production')

    def test_redirect_without_scheme_prepends_https(self):
        api = mock.MagicMock()
        routing = build_routing(
            api,
            'proj',
            None,
            'www.acme.com',
        )
        self.assertEqual(
            routing,
            {
                'redirect': {
                    'TargetUrl': 'https://www.acme.com',
                    'StatusCode': 'HTTP_301',
                }
            },
        )
        api.list_aliases.assert_not_called()

    def test_redirect_explicit_status_code(self):
        api = mock.MagicMock()
        routing = build_routing(
            api,
            'proj',
            None,
            'www.acme.com',
            status_code='308',
        )
        self.assertEqual(
            routing,
            {
                'redirect': {
                    'TargetUrl': 'https://www.acme.com',
                    'StatusCode': 'HTTP_308',
                }
            },
        )

    def test_redirect_with_scheme_left_untouched(self):
        api = mock.MagicMock()
        routing = build_routing(
            api,
            'proj',
            None,
            'https://www.acme.com',
        )
        self.assertEqual(
            routing['redirect']['TargetUrl'], 'https://www.acme.com'
        )

    def test_redirect_with_http_scheme_left_untouched(self):
        api = mock.MagicMock()
        routing = build_routing(
            api,
            'proj',
            None,
            'http://www.acme.com',
        )
        self.assertEqual(
            routing['redirect']['TargetUrl'], 'http://www.acme.com'
        )


class TestStatusCodeRendering(unittest.TestCase):
    """The single spelling of a redirect's status code in human output."""

    def test_suffix_with_a_code(self):
        self.assertEqual(format_status_code_suffix('302'), ' (302)')

    def test_suffix_without_a_code(self):
        # An association may carry no ``StatusCode``; 'Redirect ()' would
        # be worse than saying nothing, so the suffix collapses away.
        self.assertEqual(format_status_code_suffix(None), '')
        self.assertEqual(format_status_code_suffix(''), '')

    def test_suffix_with_a_wire_code(self):
        self.assertEqual(format_status_code_suffix('HTTP_302'), ' (302)')


class TestStatusCodeWireTranslation(unittest.TestCase):
    """``--status-code 301`` <-> wire ``RedirectStatusCode`` ``HTTP_301``."""

    def test_to_wire(self):
        self.assertEqual(status_code_to_wire('307'), 'HTTP_307')

    def test_to_wire_is_idempotent_and_keeps_none(self):
        self.assertEqual(status_code_to_wire('HTTP_307'), 'HTTP_307')
        self.assertIsNone(status_code_to_wire(None))

    def test_from_wire(self):
        self.assertEqual(status_code_from_wire('HTTP_308'), '308')

    def test_from_wire_passes_cli_form_and_none_through(self):
        self.assertEqual(status_code_from_wire('302'), '302')
        self.assertIsNone(status_code_from_wire(None))


class TestCurrentRedirect(unittest.TestCase):
    def _api(self, routing):
        api = mock.MagicMock()
        api.get_domain_association.return_value = {'Routing': routing}
        return api

    def test_returns_the_redirect_member(self):
        api = self._api(
            {
                'redirect': {
                    'TargetUrl': 'https://shop.acme.com',
                    'StatusCode': 'HTTP_302',
                }
            }
        )
        self.assertEqual(
            current_redirect(api, 'proj', 'acme.com'),
            {'TargetUrl': 'https://shop.acme.com', 'StatusCode': 'HTTP_302'},
        )

    def test_serving_domain_returns_empty(self):
        # ``Routing`` is a union: a serving domain has no ``redirect``
        # member at all, so indexing it blindly would raise.
        api = self._api({'alias': {'AliasArn': 'arn:x'}})
        self.assertEqual(current_redirect(api, 'proj', 'acme.com'), {})

    def test_absent_routing_returns_empty(self):
        api = mock.MagicMock()
        api.get_domain_association.return_value = {}
        self.assertEqual(current_redirect(api, 'proj', 'acme.com'), {})

    def test_read_failure_propagates(self):
        # Degrading to ``{}`` would send the default and re-create the
        # silent 301 promotion this lookup exists to prevent.
        api = mock.MagicMock()
        api.get_domain_association.side_effect = AmplifyError('boom')
        with self.assertRaises(AmplifyError):
            current_redirect(api, 'proj', 'acme.com')

    def test_status_code_helper_reads_through_current_redirect(self):
        api = self._api(
            {
                'redirect': {
                    'TargetUrl': 'https://shop.acme.com',
                    'StatusCode': 'HTTP_307',
                }
            }
        )
        # Returned in CLI form, so it can be carried forward like a
        # --status-code value.
        self.assertEqual(
            current_redirect_status_code(api, 'proj', 'acme.com'), '307'
        )

    def test_status_code_helper_returns_none_when_serving(self):
        api = self._api({'alias': {'AliasArn': 'arn:x'}})
        self.assertIsNone(
            current_redirect_status_code(api, 'proj', 'acme.com')
        )


class TestStripProtocol(unittest.TestCase):
    """Moved here from ``list.py`` so ``edit`` can share it."""

    def test_strips_https(self):
        self.assertEqual(
            strip_protocol('https://www.acme.com'), 'www.acme.com'
        )

    def test_strips_http(self):
        self.assertEqual(strip_protocol('http://www.acme.com'), 'www.acme.com')

    def test_leaves_a_bare_host_alone(self):
        self.assertEqual(strip_protocol('www.acme.com'), 'www.acme.com')

    def test_leaves_an_unknown_scheme_alone(self):
        # Only the two schemes the service can carry are stripped; anything else
        # is passed through rather than guessed at.
        self.assertEqual(
            strip_protocol('ftp://www.acme.com'), 'ftp://www.acme.com'
        )


class TestWithScheme(unittest.TestCase):
    def test_a_bare_host_gets_https(self):
        self.assertEqual(
            with_scheme('d-1--app.amplify.app'), 'https://d-1--app.amplify.app'
        )

    def test_a_url_is_kept(self):
        self.assertEqual(
            with_scheme('http://127.0.0.1:3000/'), 'http://127.0.0.1:3000/'
        )

    def test_only_a_leading_scheme_counts(self):
        self.assertEqual(
            with_scheme('host/path?next=https://x'),
            'https://host/path?next=https://x',
        )


class TestValidateRedirectTarget(unittest.TestCase):
    def _api(self, domains):
        api = mock.MagicMock()
        api.list_domain_associations.return_value = list(domains)
        return api

    def test_present_and_active_does_not_raise(self):
        api = self._api(
            [
                {'DomainName': 'acme.com', 'DomainStatus': 'ACTIVE'},
                {'DomainName': 'www.acme.com', 'DomainStatus': 'ACTIVE'},
            ]
        )
        validate_redirect_target(api, 'proj', 'acme.com')
        api.list_domain_associations.assert_called_once_with('proj')

    def test_present_active_case_insensitive(self):
        api = self._api([{'DomainName': 'ACME.com', 'DomainStatus': 'ACTIVE'}])
        validate_redirect_target(api, 'proj', 'acme.com')

    def test_present_but_not_active_raises(self):
        api = self._api(
            [
                {
                    'DomainName': 'acme.com',
                    'DomainStatus': 'PENDING_DNS_VALIDATION',
                },
            ]
        )
        with self.assertRaises(AmplifyError) as ctx:
            validate_redirect_target(api, 'proj', 'acme.com')
        msg = str(ctx.exception)
        self.assertIn("Redirect target 'acme.com' is not active", msg)
        self.assertIn('verifying', msg)

    def test_absent_target_raises(self):
        api = self._api(
            [{'DomainName': 'www.acme.com', 'DomainStatus': 'ACTIVE'}]
        )
        with self.assertRaises(AmplifyError) as ctx:
            validate_redirect_target(api, 'proj', 'acme.com')
        msg = str(ctx.exception)
        self.assertIn("Redirect target 'acme.com'", msg)
        self.assertIn("not a domain in app 'proj'", msg)

    def test_empty_app_raises(self):
        api = self._api([])
        with self.assertRaises(AmplifyError):
            validate_redirect_target(api, 'proj', 'acme.com')


class TestFindRedirectDependents(unittest.TestCase):
    """The inverse of :class:`TestValidateRedirectTarget`: given a domain,
    find every other domain in the app whose redirect targets it."""

    def _api(self, domains):
        api = mock.MagicMock()
        api.list_domain_associations.return_value = list(domains)
        return api

    def _redirect(self, name, target_url):
        return {
            'DomainName': name,
            'Routing': {
                'redirect': {
                    'TargetUrl': target_url,
                    'StatusCode': 'HTTP_301',
                },
            },
        }

    def _serving(self, name):
        return {
            'DomainName': name,
            'Routing': {'alias': {'AliasArn': 'arn:x'}},
        }

    def test_no_dependents_returns_empty(self):
        api = self._api(
            [
                self._serving('acme.com'),
                self._redirect('old.acme.com', 'https://elsewhere.com'),
            ]
        )
        self.assertEqual(find_redirect_dependents(api, 'proj', 'acme.com'), [])
        api.list_domain_associations.assert_called_once_with('proj')

    def test_single_dependent_found(self):
        dependent = self._redirect('old.acme.com', 'https://acme.com')
        api = self._api([self._serving('acme.com'), dependent])
        self.assertEqual(
            find_redirect_dependents(api, 'proj', 'acme.com'), [dependent]
        )

    def test_multiple_dependents_found_in_listing_order(self):
        first = self._redirect('a.acme.com', 'https://acme.com')
        second = self._redirect('b.acme.com', 'https://acme.com')
        api = self._api([self._serving('acme.com'), first, second])
        self.assertEqual(
            find_redirect_dependents(api, 'proj', 'acme.com'),
            [first, second],
        )

    def test_matching_is_case_insensitive(self):
        dependent = self._redirect('old.acme.com', 'HTTPS://ACME.COM')
        api = self._api([dependent])
        self.assertEqual(
            find_redirect_dependents(api, 'proj', 'ACME.com'), [dependent]
        )

    def test_scheme_is_stripped_before_comparing(self):
        dependent = self._redirect('old.acme.com', 'http://acme.com')
        api = self._api([dependent])
        self.assertEqual(
            find_redirect_dependents(api, 'proj', 'acme.com'), [dependent]
        )

    def test_target_itself_never_returned_as_its_own_dependent(self):
        # Defensive: even a self-referential redirect must not be
        # returned, since removing a domain cannot leave itself dangling.
        api = self._api([self._redirect('acme.com', 'https://acme.com')])
        self.assertEqual(find_redirect_dependents(api, 'proj', 'acme.com'), [])

    def test_serving_domains_are_never_dependents(self):
        api = self._api([self._serving('acme.com'), self._serving('b.com')])
        self.assertEqual(find_redirect_dependents(api, 'proj', 'acme.com'), [])

    def test_redirect_to_a_different_target_is_not_a_dependent(self):
        api = self._api(
            [
                self._redirect('old.acme.com', 'https://elsewhere.com'),
            ]
        )
        self.assertEqual(find_redirect_dependents(api, 'proj', 'acme.com'), [])

    def test_listing_failure_propagates(self):
        api = mock.MagicMock()
        api.list_domain_associations.side_effect = AmplifyError('throttled')
        with self.assertRaises(AmplifyError):
            find_redirect_dependents(api, 'proj', 'acme.com')

    def test_trailing_slash_target_still_matches(self):
        # A console-created redirect can carry a trailing slash; the
        # safety guarantee this function exists for is defeated if that
        # shape is silently skipped.
        dependent = self._redirect('old.acme.com', 'https://acme.com/')
        api = self._api([dependent])
        self.assertEqual(
            find_redirect_dependents(api, 'proj', 'acme.com'), [dependent]
        )

    def test_path_on_target_still_matches(self):
        dependent = self._redirect('old.acme.com', 'https://acme.com/landing')
        api = self._api([dependent])
        self.assertEqual(
            find_redirect_dependents(api, 'proj', 'acme.com'), [dependent]
        )

    def test_query_and_fragment_on_target_still_match(self):
        dependent = self._redirect(
            'old.acme.com', 'https://acme.com/landing?ref=old#top'
        )
        api = self._api([dependent])
        self.assertEqual(
            find_redirect_dependents(api, 'proj', 'acme.com'), [dependent]
        )

    def test_different_host_sharing_a_path_is_not_a_dependent(self):
        # A path-only or scheme-only coincidence must not cause a false
        # match: only the host is compared.
        dependent = self._redirect(
            'old.acme.com', 'https://elsewhere.com/acme.com'
        )
        api = self._api([dependent])
        self.assertEqual(find_redirect_dependents(api, 'proj', 'acme.com'), [])


class TestRedirectTargetHost(unittest.TestCase):
    """:func:`redirect_target_host` isolates the bare host from a
    ``TargetUrl`` that may carry a scheme, trailing slash, path, query,
    or fragment -- any of which a console-created redirect can have even
    though :func:`build_routing` never sends more than the bare host."""

    def test_bare_https_host(self):
        self.assertEqual(
            redirect_target_host('https://www.acme.com'), 'www.acme.com'
        )

    def test_trailing_slash_is_ignored(self):
        self.assertEqual(
            redirect_target_host('https://www.acme.com/'), 'www.acme.com'
        )

    def test_path_is_ignored(self):
        self.assertEqual(
            redirect_target_host('https://www.acme.com/landing'),
            'www.acme.com',
        )

    def test_query_and_fragment_are_ignored(self):
        self.assertEqual(
            redirect_target_host('https://www.acme.com/landing?a=1#section'),
            'www.acme.com',
        )

    def test_case_is_lowered(self):
        self.assertEqual(
            redirect_target_host('HTTPS://WWW.ACME.COM/'), 'www.acme.com'
        )

    def test_http_scheme_also_supported(self):
        self.assertEqual(
            redirect_target_host('http://www.acme.com'), 'www.acme.com'
        )

    def test_schemeless_value_still_parses_as_a_host(self):
        self.assertEqual(
            redirect_target_host('www.acme.com/path'), 'www.acme.com'
        )

    def test_empty_or_none_returns_empty_string(self):
        self.assertEqual(redirect_target_host(''), '')
        self.assertEqual(redirect_target_host(None), '')


class TestResolveDnsType(unittest.TestCase):
    def _session_with_zones(self, zones, truncated_pages=None):
        session = mock.MagicMock()
        route53 = mock.MagicMock()
        if truncated_pages is not None:
            route53.list_hosted_zones.side_effect = truncated_pages
        else:
            route53.list_hosted_zones.return_value = {
                'HostedZones': zones,
                'IsTruncated': False,
            }
        session.create_client.return_value = route53
        return session, route53

    def test_explicit_choices_map(self):
        session = mock.MagicMock()
        self.assertEqual(
            resolve_dns_type('route53', 'acme.com', session, 'us-east-1'),
            'ROUTE_53',
        )
        self.assertEqual(
            resolve_dns_type('manual', 'acme.com', session, 'us-east-1'),
            'MANUAL',
        )
        self.assertEqual(
            resolve_dns_type(
                'ns-delegation', 'acme.com', session, 'us-east-1'
            ),
            'NS_DELEGATION',
        )
        # No Route 53 call when the choice is explicit.
        session.create_client.assert_not_called()

    def test_walkup_finds_longest_matching_zone(self):
        session, route53 = self._session_with_zones(
            [
                {'Name': 'acme.com.', 'Config': {'PrivateZone': False}},
                {'Name': 'b.acme.com.', 'Config': {'PrivateZone': False}},
                {'Name': 'unrelated.net.', 'Config': {'PrivateZone': False}},
            ]
        )
        result = resolve_dns_type(None, 'a.b.acme.com', session, 'us-east-1')
        self.assertEqual(result, 'ROUTE_53')
        session.create_client.assert_called_once_with(
            'route53', region_name='us-east-1'
        )

    def test_walkup_no_matching_zone_defaults_manual(self):
        session, _ = self._session_with_zones(
            [
                {'Name': 'other.com.', 'Config': {'PrivateZone': False}},
            ]
        )
        self.assertEqual(
            resolve_dns_type(None, 'acme.com', session, 'us-east-1'),
            'MANUAL',
        )

    def test_walkup_ignores_private_zones(self):
        session, _ = self._session_with_zones(
            [
                {'Name': 'acme.com.', 'Config': {'PrivateZone': True}},
            ]
        )
        self.assertEqual(
            resolve_dns_type(None, 'www.acme.com', session, 'us-east-1'),
            'MANUAL',
        )

    def test_walkup_exact_apex_match(self):
        session, _ = self._session_with_zones(
            [
                {'Name': 'acme.com.', 'Config': {'PrivateZone': False}},
            ]
        )
        self.assertEqual(
            resolve_dns_type(None, 'acme.com', session, 'us-east-1'),
            'ROUTE_53',
        )

    def test_partial_suffix_does_not_match(self):
        # 'notacme.com' must not match a hosted zone for 'acme.com'.
        session, _ = self._session_with_zones(
            [
                {'Name': 'acme.com.', 'Config': {'PrivateZone': False}},
            ]
        )
        self.assertEqual(
            resolve_dns_type(None, 'notacme.com', session, 'us-east-1'),
            'MANUAL',
        )

    def test_route53_client_error_falls_back_to_manual(self):
        session = mock.MagicMock()
        route53 = mock.MagicMock()
        route53.list_hosted_zones.side_effect = _client_error()
        session.create_client.return_value = route53
        self.assertEqual(
            resolve_dns_type(None, 'acme.com', session, 'us-east-1'),
            'MANUAL',
        )

    def test_route53_botocore_error_falls_back_to_manual(self):
        session = mock.MagicMock()
        route53 = mock.MagicMock()
        route53.list_hosted_zones.side_effect = EndpointConnectionError(
            endpoint_url='https://route53'
        )
        session.create_client.return_value = route53
        self.assertEqual(
            resolve_dns_type(None, 'acme.com', session, 'us-east-1'),
            'MANUAL',
        )

    def test_walkup_paginates(self):
        pages = [
            {
                'HostedZones': [
                    {
                        'Name': 'other.com.',
                        'Config': {'PrivateZone': False},
                    }
                ],
                'IsTruncated': True,
                'NextMarker': 'page2',
            },
            {
                'HostedZones': [
                    {
                        'Name': 'acme.com.',
                        'Config': {'PrivateZone': False},
                    }
                ],
                'IsTruncated': False,
            },
        ]
        session, route53 = self._session_with_zones(
            None, truncated_pages=pages
        )
        self.assertEqual(
            resolve_dns_type(None, 'www.acme.com', session, 'us-east-1'),
            'ROUTE_53',
        )
        self.assertEqual(route53.list_hosted_zones.call_count, 2)


class TestRenderDnsRecords(unittest.TestCase):
    def test_empty_returns_empty_string(self):
        self.assertEqual(render_dns_records({}), '')
        self.assertEqual(render_dns_records({'DnsRecords': []}), '')
        self.assertEqual(render_dns_records(None), '')

    def test_manual_table_alignment(self):
        response = {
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
            ]
        }
        out = render_dns_records(response)
        lines = out.split('\n')
        # Header present, columns aligned to widest value.
        self.assertTrue(lines[0].startswith('TYPE'))
        self.assertIn('NAME', lines[0])
        self.assertIn('VALUE', lines[0])
        # Every row has the same length up to the value column start.
        name_col = lines[0].index('NAME')
        for line in lines[1:]:
            # The NAME column content begins at the same offset.
            self.assertEqual(line[name_col - 2 : name_col], '  ')
        self.assertIn('_verify.www.acme.com', out)
        self.assertIn('d-abc.my-app.example.com', out)

    def test_no_detection_no_prefix(self):
        response = {
            'DnsRecords': [
                {
                    'Type': 'TXT',
                    'Name': '_verify.acme.com',
                    'Value': 'v=1',
                    'Purpose': 'OWNERSHIP_VERIFICATION',
                },
            ]
        }
        out = render_dns_records(response)
        self.assertNotIn('\u2713', out)
        self.assertNotIn('\u2717', out)

    def test_nameserver_delegation_list(self):
        response = {
            'DnsRecords': [
                {
                    'Type': 'NS',
                    'Name': 'acme.com',
                    'Value': 'ns-1.awsdns-01.com',
                    'Purpose': 'NAMESERVER_DELEGATION',
                },
                {
                    'Type': 'NS',
                    'Name': 'acme.com',
                    'Value': 'ns-2.awsdns-01.net',
                    'Purpose': 'NAMESERVER_DELEGATION',
                },
            ]
        }
        out = render_dns_records(response)
        self.assertIn('registrar', out.lower())
        self.assertIn('ns-1.awsdns-01.com', out)
        self.assertIn('ns-2.awsdns-01.net', out)
        # Nameserver records are not rendered in a TYPE/NAME/VALUE table.
        self.assertNotIn('VALUE', out)

    def test_mixed_records_render_both_sections(self):
        response = {
            'DnsRecords': [
                {
                    'Type': 'TXT',
                    'Name': '_verify.acme.com',
                    'Value': 'v=1',
                    'Purpose': 'OWNERSHIP_VERIFICATION',
                },
                {
                    'Type': 'NS',
                    'Name': 'acme.com',
                    'Value': 'ns-1.awsdns-01.com',
                    'Purpose': 'NAMESERVER_DELEGATION',
                },
            ]
        }
        out = render_dns_records(response)
        self.assertIn('VALUE', out)  # table section
        self.assertIn('registrar', out.lower())  # ns section
        self.assertIn('ns-1.awsdns-01.com', out)

    def test_nameserver_header_is_status_aware(self):
        ns = {
            'DnsRecords': [
                {
                    'Type': 'NS',
                    'Name': 'acme.com',
                    'Value': 'ns-1.awsdns-01.com',
                    'Purpose': 'NAMESERVER_DELEGATION',
                },
            ]
        }
        # Still delegating -> instruct the customer to configure.
        pending = dict(ns, DomainStatus='PENDING_NS_DELEGATION')
        out = render_dns_records(pending)
        self.assertIn('Configure the following nameservers', out)
        self.assertNotIn('Verify NS records', out)

        # Active -> delegation done, header becomes a verification hint.
        active = dict(ns, DomainStatus='ACTIVE')
        out = render_dns_records(active)
        self.assertIn(
            'Verify NS records in your domain registrar match these records.',
            out,
        )
        self.assertNotIn('Configure the following nameservers', out)


class TestParseDuration(unittest.TestCase):
    def test_seconds(self):
        self.assertEqual(parse_duration('30s'), 30)

    def test_minutes(self):
        self.assertEqual(parse_duration('5m'), 300)

    def test_hours(self):
        self.assertEqual(parse_duration('1h'), 3600)

    def test_zero(self):
        self.assertEqual(parse_duration('0s'), 0)

    def test_bad_value_raises(self):
        with self.assertRaises(AmplifyError) as ctx:
            parse_duration('5x')
        self.assertIn("got '5x'", str(ctx.exception))

    def test_missing_unit_raises(self):
        with self.assertRaises(AmplifyError):
            parse_duration('30')

    def test_empty_raises(self):
        with self.assertRaises(AmplifyError):
            parse_duration('')


class TestResolveAppOrExit(unittest.TestCase):
    @mock.patch(
        'awscli.customizations.amplifygen3.domain.utils.resolve_app_name'
    )
    def test_returns_resolved_name(self, mock_resolve):
        mock_resolve.return_value = 'my-app'
        args = SimpleNamespace(app=None, config=None)
        self.assertEqual(_resolve_app_or_exit(args), 'my-app')
        mock_resolve.assert_called_once_with(None, 'amplify.jsonc')

    @mock.patch(
        'awscli.customizations.amplifygen3.domain.utils.resolve_app_name'
    )
    def test_uses_explicit_app_and_config(self, mock_resolve):
        mock_resolve.return_value = 'override'
        args = SimpleNamespace(app='override', config='other.jsonc')
        self.assertEqual(_resolve_app_or_exit(args), 'override')
        mock_resolve.assert_called_once_with('override', 'other.jsonc')

    @mock.patch(
        'awscli.customizations.amplifygen3.domain.utils.resolve_app_name'
    )
    def test_empty_resolution_raises_fallback(self, mock_resolve):
        mock_resolve.return_value = ''
        args = SimpleNamespace(app=None, config=None)
        with self.assertRaises(AmplifyError) as ctx:
            _resolve_app_or_exit(args)
        self.assertIn('Could not resolve app name', str(ctx.exception))

    @mock.patch(
        'awscli.customizations.amplifygen3.domain.utils.resolve_app_name'
    )
    def test_malformed_config_raises_fallback(self, mock_resolve):
        mock_resolve.side_effect = AmplifyError('bad jsonc')
        args = SimpleNamespace(app=None, config=None)
        with self.assertRaises(AmplifyError) as ctx:
            _resolve_app_or_exit(args)
        self.assertIn('Could not resolve app name', str(ctx.exception))


class TestArgTableFragments(unittest.TestCase):
    def test_build_domain_arg_is_positional(self):
        arg_table = _build_domain_arg('Domain to add.')
        self.assertIsInstance(arg_table, OrderedDict)
        self.assertIn('domain', arg_table)
        arg = arg_table['domain']
        self.assertIsInstance(arg, CustomArgument)
        self.assertTrue(arg.positional_arg)
        # The positional must build into an argparse parser cleanly --
        # argparse rejects a ``required=`` kwarg on a positional, so the
        # fragment must not set one. It is required by construction: parsing
        # with no value errors, and the value lands on ``domain``.
        parser = argparse.ArgumentParser()
        arg.add_to_parser(parser)
        with self.assertRaises(SystemExit):
            parser.parse_args([])
        namespace = parser.parse_args(['www.acme.com'])
        self.assertEqual(namespace.domain, 'www.acme.com')

    def test_build_status_code_arg(self):
        arg_table = _build_status_code_arg('Requires --redirect-to.')
        self.assertIsInstance(arg_table, OrderedDict)
        self.assertEqual(list(arg_table), ['status-code'])
        arg = arg_table['status-code']
        self.assertIsInstance(arg, CustomArgument)
        self.assertFalse(arg.required)
        # The accepted values and the help sentence come from one tuple, so
        # they cannot drift apart.
        self.assertEqual(arg.choices, list(REDIRECT_STATUS_CODE_CHOICES))
        for code in REDIRECT_STATUS_CODE_CHOICES:
            self.assertIn(code, arg.documentation)
        self.assertIn('Requires --redirect-to.', arg.documentation)

    def test_build_status_code_arg_rejects_other_codes(self):
        # argparse enforces membership before ``_execute`` runs, so no
        # client-side check is needed -- and 303 is deliberately not in the
        # service's enum.
        parser = argparse.ArgumentParser()
        _build_status_code_arg('h')['status-code'].add_to_parser(parser)
        namespace = parser.parse_args(['--status-code', '302'])
        self.assertEqual(namespace.status_code, '302')
        with self.assertRaises(SystemExit):
            parser.parse_args(['--status-code', '303'])

    def test_build_app_config_args(self):
        arg_table = _build_app_config_args()
        self.assertIsInstance(arg_table, OrderedDict)
        self.assertEqual(list(arg_table), ['app', 'config'])
        for key in ('app', 'config'):
            self.assertIsInstance(arg_table[key], _ShortAliasArgument)
            self.assertFalse(arg_table[key].required)


class TestPollForDnsRecords(unittest.TestCase):
    """``poll_for_dns_records`` -- the post-create records read for ``add``.

    ``time.sleep`` is patched out and ``time.monotonic`` is driven off a
    fake clock so the poll cadence is asserted without real waiting.
    """

    def setUp(self):
        self.api = mock.MagicMock()
        self.clock = [0.0]
        self.sleeps = []

        def fake_sleep(seconds):
            self.sleeps.append(seconds)
            self.clock[0] += seconds

        patcher = mock.patch.multiple(
            'awscli.customizations.amplifygen3.domain.utils.time',
            sleep=mock.MagicMock(side_effect=fake_sleep),
            monotonic=mock.MagicMock(side_effect=lambda: self.clock[0]),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_returns_records_on_first_read(self):
        records = [
            {
                'Type': 'NS',
                'Value': 'ns-1.awsdns-01.com',
                'Purpose': 'NAMESERVER_DELEGATION',
            }
        ]
        self.api.get_domain_association.return_value = {'DnsRecords': records}
        self.assertEqual(
            poll_for_dns_records(self.api, 'my-app', 'acme.com'), records
        )
        self.assertEqual(self.api.get_domain_association.call_count, 1)
        self.api.get_domain_association.assert_called_with(
            'my-app', 'acme.com'
        )

    def test_sleeps_before_the_first_read(self):
        # The caller only polls when create returned no records, so an
        # immediate re-read would almost always be empty.
        self.api.get_domain_association.return_value = {'DnsRecords': []}
        poll_for_dns_records(self.api, 'my-app', 'acme.com', 1.0)
        self.assertEqual(self.sleeps[0], 1.0)

    def test_polls_until_records_appear(self):
        records = [{'Type': 'NS', 'Value': 'ns-1.awsdns-01.com'}]
        self.api.get_domain_association.side_effect = [
            {'DnsRecords': []},
            {},
            {'DnsRecords': records},
        ]
        self.assertEqual(
            poll_for_dns_records(self.api, 'my-app', 'acme.com'), records
        )
        self.assertEqual(self.api.get_domain_association.call_count, 3)

    def test_backs_off_up_to_the_cap(self):
        self.api.get_domain_association.return_value = {'DnsRecords': []}
        poll_for_dns_records(self.api, 'my-app', 'acme.com', 30.0)
        self.assertEqual(self.sleeps[:4], [1.0, 1.5, 2.25, 3.0])
        self.assertTrue(all(s <= 3.0 for s in self.sleeps))

    def test_returns_empty_when_budget_elapses(self):
        self.api.get_domain_association.return_value = {'DnsRecords': []}
        self.assertEqual(
            poll_for_dns_records(self.api, 'my-app', 'acme.com', 5.0), []
        )
        # bounded: the loop stops once the deadline passes
        self.assertLessEqual(self.clock[0] - 5.0, 3.0)

    def test_service_errors_are_retried_not_raised(self):
        # ``add`` already succeeded -- a failed read must never fail it.
        records = [{'Type': 'NS', 'Value': 'ns-1.awsdns-01.com'}]
        self.api.get_domain_association.side_effect = [
            AmplifyError('Throttled: x'),
            {'DnsRecords': records},
        ]
        self.assertEqual(
            poll_for_dns_records(self.api, 'my-app', 'acme.com'), records
        )

    def test_persistent_service_error_returns_empty(self):
        self.api.get_domain_association.side_effect = AmplifyError('boom')
        self.assertEqual(
            poll_for_dns_records(self.api, 'my-app', 'acme.com', 5.0), []
        )

    def test_zero_timeout_makes_no_call(self):
        self.assertEqual(
            poll_for_dns_records(self.api, 'my-app', 'acme.com', 0), []
        )
        self.api.get_domain_association.assert_not_called()


class TestDomainErrorClassification(unittest.TestCase):
    """Pin the exit code each domain helper reports.

    The class alone is not sufficient: all of these derive from
    ``AmplifyError``, so the code is asserted directly.
    """

    def test_domain_name_rejections_are_param_validation(self):
        for value in ('', 'not a domain', 'x' * 254 + '.com'):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError) as ctx:
                    validate_domain_name(value)
                self.assertEqual(
                    ctx.exception.exit_code,
                    PARAM_VALIDATION_ERROR_RC,
                )

    def test_bad_duration_is_param_validation(self):
        with self.assertRaises(ValidationError) as ctx:
            parse_duration('later')
        self.assertEqual(ctx.exception.exit_code, PARAM_VALIDATION_ERROR_RC)

    def test_missing_environment_alias_is_not_found(self):
        api = mock.Mock()
        api.list_aliases.return_value = [{'Type': 'DEPLOYMENT'}]
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            resolve_env_alias_arn(api, 'my-app', 'preview')
        self.assertEqual(ctx.exception.exit_code, SERVICE_NOT_FOUND_RC)

    def test_absent_redirect_target_is_not_found(self):
        api = mock.Mock()
        api.list_domain_associations.return_value = []
        with self.assertRaises(AmplifyResourceNotFoundError) as ctx:
            validate_redirect_target(api, 'my-app', 'a.example.com')
        self.assertEqual(ctx.exception.exit_code, SERVICE_NOT_FOUND_RC)

    def test_inactive_redirect_target_is_conflict(self):
        api = mock.Mock()
        api.list_domain_associations.return_value = [
            {'DomainName': 'a.example.com', 'DomainStatus': 'CREATING'},
        ]
        with self.assertRaises(AmplifyResourceConflictError) as ctx:
            validate_redirect_target(api, 'my-app', 'a.example.com')
        self.assertEqual(ctx.exception.exit_code, SERVICE_CONFLICT_RC)

    @mock.patch(
        'awscli.customizations.amplifygen3.domain.utils.resolve_app_name'
    )
    def test_malformed_config_is_configuration_error(self, mock_resolve):
        mock_resolve.side_effect = AmplifyError('amplify.jsonc is malformed')
        with self.assertRaises(ConfigError) as ctx:
            _resolve_app_or_exit(
                SimpleNamespace(app=None, config=None),
            )
        self.assertEqual(ctx.exception.exit_code, CONFIGURATION_ERROR_RC)

    @mock.patch(
        'awscli.customizations.amplifygen3.domain.utils.resolve_app_name'
    )
    def test_unresolved_app_is_configuration_error(self, mock_resolve):
        mock_resolve.return_value = ''
        with self.assertRaises(ConfigError) as ctx:
            _resolve_app_or_exit(
                SimpleNamespace(app=None, config=None),
            )
        self.assertEqual(ctx.exception.exit_code, CONFIGURATION_ERROR_RC)


if __name__ == '__main__':
    unittest.main()
