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
"""The cross-member auth config rules the service refuses a deployment for.

The three ``testdata/*_vectors.json`` files these tests read
(``email_verification_vectors.json``, ``trusted_origin_refusal_vectors.json``
and ``cookie_domain_refusal_vectors.json``) hold the cases each rule must
decide as the service does.
"""

import json
import unittest
from pathlib import Path

from awscli.customizations.amplifygen3.local._auth_config import (
    auth_config_problems,
    default_auth_config,
    parse_auth_config_text,
)
from awscli.customizations.amplifygen3.local._auth_config_rules import (
    EMAIL_VERIFICATION_NO_LINK_SENT,
    EMAIL_VERIFICATION_SEND_ON_SIGN_IN_UNUSED,
    PUBLIC_SUFFIX,
    SHARED_ZONE,
    cookie_domain_refusal,
    email_verification_rule,
    service_refusals,
    shown,
    trusted_origin_refusal,
)

TESTDATA = Path(__file__).parents[1] / 'testdata'


def _vectors(name):
    cases = json.loads((TESTDATA / name).read_text(encoding='utf-8'))
    assert cases, f'{name} must not be empty'
    return cases


def _provider(provider_id, **endpoints):
    return {
        'providerId': provider_id,
        'clientId': 'c',
        'clientSecret': '${env:SECRET}',
        **endpoints,
    }


def _generic_oauth(*providers):
    return {'plugins': {'genericOAuth': {'providers': list(providers)}}}


DISCOVERY = {
    'discoveryUrl': 'https://idp.example.com/.well-known/openid-configuration'
}
ENDPOINTS = {
    'authorizationUrl': 'https://idp.example.com/authorize',
    'tokenUrl': 'https://idp.example.com/token',
}


class TestEmailVerificationVectors(unittest.TestCase):
    def test_every_case_gets_the_service_answer(self):
        for case in _vectors('email_verification_vectors.json'):
            with self.subTest(case=case['name']):
                config = case['config']
                password = config.get('emailAndPassword', {})
                verification = config.get('emailVerification', {})
                got = email_verification_rule(
                    password.get('enabled') is True,
                    password.get('requireEmailVerification'),
                    verification.get('sendOnSignUp'),
                    verification.get('sendOnSignIn'),
                )
                self.assertEqual(got, case['error'])
                # The same answer from the whole config, as a deploy checks it.
                self.assertEqual(
                    service_refusals(config),
                    [case['error']] if case['error'] else [],
                )


class TestTrustedOriginVectors(unittest.TestCase):
    """Every case gets the service's answer, except a wildcard directly over a
    Public Suffix List entry: the CLI holds no copy of the list, so it keeps
    those entries and the service refuses them."""

    def test_every_case_gets_the_service_answer(self):
        left_to_the_service = 0
        for case in _vectors('trusted_origin_refusal_vectors.json'):
            with self.subTest(case=case['name']):
                got = trusted_origin_refusal(case['entry'], case.get('zone'))
                got = got[0] if got else None
                if case['refusal'] == PUBLIC_SUFFIX:
                    self.assertIsNone(got)
                    left_to_the_service += 1
                else:
                    self.assertEqual(got, case['refusal'])
        self.assertGreater(left_to_the_service, 0)

    def test_without_a_zone_the_cli_never_refuses_what_the_service_keeps(self):
        for case in _vectors('trusted_origin_refusal_vectors.json'):
            with self.subTest(case=case['name']):
                if trusted_origin_refusal(case['entry']) is not None:
                    self.assertIsNotNone(case['refusal'])


class TestCookieDomainVectors(unittest.TestCase):
    """The CLI knows neither the backend's host nor the branch's associated
    domains, so it judges each domain without them. It must never refuse a
    domain the service keeps, and must refuse every shared-zone one."""

    def test_the_cli_never_refuses_what_the_service_keeps(self):
        for case in _vectors('cookie_domain_refusal_vectors.json'):
            with self.subTest(case=case['name']):
                got = cookie_domain_refusal(case['domain'])
                if case['refusal'] is None:
                    self.assertIsNone(got)
                elif (
                    got is not None and case['refusal'] != 'above-branch-host'
                ):
                    # A parent of the backend's host is named as that first; the
                    # CLI cannot tell, and refuses it for what it is.
                    self.assertIn(got, (case['refusal'], SHARED_ZONE))

    def test_every_shared_zone_and_single_label_is_refused_locally(self):
        for case in _vectors('cookie_domain_refusal_vectors.json'):
            with self.subTest(case=case['name']):
                if case['refusal'] == SHARED_ZONE:
                    self.assertEqual(
                        cookie_domain_refusal(case['domain']), SHARED_ZONE
                    )
                if '.' not in case['domain'].lstrip('.'):
                    self.assertEqual(
                        cookie_domain_refusal(case['domain']), PUBLIC_SUFFIX
                    )

    def test_a_listed_shared_suffix_is_refused_as_a_public_suffix(self):
        for domain in ('amplifyapp.com', '.CloudFront.net'):
            with self.subTest(domain=domain):
                self.assertEqual(cookie_domain_refusal(domain), PUBLIC_SUFFIX)

    def test_a_parent_of_a_shared_suffix_is_refused(self):
        self.assertEqual(cookie_domain_refusal('app'), PUBLIC_SUFFIX)

    def test_a_domain_only_the_hosts_can_decide_is_left_to_the_service(self):
        for domain in ('customer.example', 'd123.cloudfront.net', 'co.uk'):
            with self.subTest(domain=domain):
                self.assertIsNone(cookie_domain_refusal(domain))


class TestRefusalsInTheServicesWords(unittest.TestCase):
    def test_a_duplicate_provider_id(self):
        config = _generic_oauth(
            _provider('acme', **DISCOVERY), _provider('acme', **ENDPOINTS)
        )
        self.assertEqual(
            service_refusals(config),
            [
                'plugins.genericOAuth.providers[1].providerId "acme" is also '
                "providers[0]'s; each provider needs its own providerId"
            ],
        )

    def test_a_provider_with_no_endpoints(self):
        for endpoints in (
            {},
            {'authorizationUrl': ENDPOINTS['authorizationUrl']},
            {'tokenUrl': ENDPOINTS['tokenUrl']},
            {'discoveryUrl': None, 'tokenUrl': ENDPOINTS['tokenUrl']},
        ):
            with self.subTest(endpoints=endpoints):
                config = _generic_oauth(
                    _provider('ok', **DISCOVERY),
                    _provider('acme', **endpoints),
                )
                self.assertEqual(
                    service_refusals(config),
                    [
                        'plugins.genericOAuth.providers[1] ("acme") sets neither '
                        'discoveryUrl nor both authorizationUrl and tokenUrl, so '
                        'no one can sign in with it; set discoveryUrl, or '
                        'authorizationUrl and tokenUrl'
                    ],
                )

    def test_each_bad_provider_is_named(self):
        config = _generic_oauth(
            _provider('a'),
            _provider('b', **DISCOVERY),
            _provider('b', **DISCOVERY),
        )
        problems = service_refusals(config)
        self.assertEqual(len(problems), 2, problems)
        self.assertTrue(
            problems[0].startswith('plugins.genericOAuth.providers[0] ')
        )
        self.assertTrue(
            problems[1].startswith('plugins.genericOAuth.providers[2].')
        )

    def test_providers_that_can_sign_in(self):
        config = _generic_oauth(
            _provider('a', **DISCOVERY),
            _provider('b', **ENDPOINTS),
            _provider('c', **DISCOVERY, **ENDPOINTS),
        )
        self.assertEqual(service_refusals(config), [])

    def test_a_password_length_range_no_password_meets(self):
        config = {
            'emailAndPassword': {
                'minPasswordLength': 20,
                'maxPasswordLength': 8,
            }
        }
        self.assertEqual(
            service_refusals(config),
            ['minPasswordLength (20) must not exceed maxPasswordLength (8)'],
        )

    def test_a_password_length_range_that_can_be_met(self):
        for lengths in (
            {'minPasswordLength': 8, 'maxPasswordLength': 8},
            {'minPasswordLength': 8, 'maxPasswordLength': 64},
            {'minPasswordLength': 64},
            {'maxPasswordLength': 8},
        ):
            with self.subTest(lengths=lengths):
                self.assertEqual(
                    service_refusals({'emailAndPassword': lengths}), []
                )

    def test_email_verification(self):
        self.assertEqual(
            service_refusals(
                {
                    'emailAndPassword': {
                        'enabled': True,
                        'requireEmailVerification': True,
                    },
                    'emailVerification': {
                        'sendOnSignUp': False,
                        'sendOnSignIn': False,
                    },
                }
            ),
            [EMAIL_VERIFICATION_NO_LINK_SENT],
        )
        self.assertEqual(
            service_refusals({'emailVerification': {'sendOnSignIn': True}}),
            [EMAIL_VERIFICATION_SEND_ON_SIGN_IN_UNUSED],
        )

    def test_a_wildcard_trusted_origin(self):
        config = {
            'trustedOrigins': [
                'https://app.example.com',
                'https://*.amplify.app',
            ],
            'plugins': {
                'passkey': {
                    'enabled': True,
                    'origins': ['http://*.0.0.1:3000'],
                }
            },
        }
        self.assertEqual(
            service_refusals(config),
            [
                'trustedOrigins[1] "https://*.amplify.app" is refused: a wildcard '
                'directly over amplify.app matches hosts other customers own; name '
                'your app, as in https://*--<app-id>.amplify.app',
                'plugins.passkey.origins[0] "http://*.0.0.1:3000" is refused: a '
                'wildcard in an IP address matches the addresses of other '
                'machines; list each origin exactly',
            ],
        )

    def test_the_other_refused_origin_reasons(self):
        self.assertEqual(
            service_refusals({'trustedOrigins': ['https://*.com']}),
            [
                'trustedOrigins[0] "https://*.com" is refused: a wildcard needs '
                'at least two literal labels after it, as in '
                'https://*.app.example.com, so that it stays under one domain'
            ],
        )
        self.assertEqual(
            service_refusals({'trustedOrigins': ['https://*.cloudfront.net']}),
            [
                'trustedOrigins[0] "https://*.cloudfront.net" is refused: a '
                'wildcard directly over cloudfront.net matches hosts other '
                'customers own; list each origin exactly, or use a domain you own'
            ],
        )

    def test_trusted_origins_the_service_keeps(self):
        config = {
            'trustedOrigins': [
                'https://app.example.com',
                'https://*.example.com',
                'https://*--d1234abcd.amplify.app',
                'http://localhost:*',
                'myapp://*',
            ]
        }
        self.assertEqual(service_refusals(config), [])

    def test_a_cookie_domain(self):
        for domain, reason in (
            (
                'amplify.app',
                "it is a zone other customers' hosts share; use a domain of your "
                'app, as in <branch>--<app-id>.amplify.app or a domain you own',
            ),
            (
                'amplifyapp.com',
                "it is a public suffix, which other people's sites share; use a "
                'domain you own',
            ),
        ):
            with self.subTest(domain=domain):
                config = {
                    'advanced': {
                        'crossSubDomainCookies': {
                            'enabled': True,
                            'domain': domain,
                        }
                    }
                }
                self.assertEqual(
                    service_refusals(config),
                    [
                        f'advanced.crossSubDomainCookies.domain is refused: {reason}'
                    ],
                )

    def test_a_cookie_domain_of_the_app(self):
        for domain in ('pr-1--d123.amplify.app', 'customer.example'):
            with self.subTest(domain=domain):
                config = {
                    'advanced': {
                        'crossSubDomainCookies': {
                            'enabled': True,
                            'domain': domain,
                        }
                    }
                }
                self.assertEqual(service_refusals(config), [])

    def test_a_mis_shaped_config_is_left_to_the_schema(self):
        # The schema reports these; the rules must not crash on them.
        for config in (
            {'plugins': 'x'},
            {'plugins': {'genericOAuth': {'providers': 'x'}}},
            {
                'plugins': {
                    'genericOAuth': {'providers': [1, {'providerId': 2}]}
                }
            },
            {'trustedOrigins': 'x'},
            {'trustedOrigins': [1, None]},
            {
                'emailAndPassword': {
                    'minPasswordLength': '20',
                    'maxPasswordLength': 8,
                }
            },
            {
                'emailAndPassword': {
                    'minPasswordLength': True,
                    'maxPasswordLength': 0,
                }
            },
            {'emailVerification': {'sendOnSignIn': 'true'}},
            {'advanced': {'crossSubDomainCookies': 'x'}},
            {'advanced': {'crossSubDomainCookies': {'domain': 3}}},
        ):
            with self.subTest(config=config):
                self.assertEqual(service_refusals(config), [])


class TestOnlyForAConfigSentToTheService(unittest.TestCase):
    """``local run`` checks the schema alone: these are the service's rules."""

    CONFIG = {'appName': 'Acme', 'trustedOrigins': ['https://*.com']}

    def test_local_checks_do_not_apply_them(self):
        self.assertEqual(auth_config_problems(self.CONFIG), [])

    def test_the_shipped_default_is_held_to_them_and_passes(self):
        default = parse_auth_config_text(default_auth_config())
        self.assertEqual(auth_config_problems(default, to_service=True), [])

    def test_a_config_sent_to_the_service_is_held_to_them(self):
        problems = auth_config_problems(self.CONFIG, to_service=True)
        self.assertEqual(len(problems), 1, problems)
        self.assertTrue(problems[0].startswith('trustedOrigins[0] '), problems)


class TestShown(unittest.TestCase):
    def test_a_value_is_escaped_onto_one_line_and_cut(self):
        self.assertEqual(shown('a"b\n'), 'a\\"b\\n')
        self.assertEqual(shown('x' * 65), 'x' * 64 + '...')
        self.assertEqual(shown('x' * 64), 'x' * 64)
        self.assertEqual(shown('a\x00b\x7f'), 'a\\0b\\u{7f}')
        self.assertEqual(shown("it's \\"), "it\\'s \\\\")
        self.assertEqual(shown('\u0301a\u0301'), '\\u{301}a\u0301')


if __name__ == '__main__':
    unittest.main()
