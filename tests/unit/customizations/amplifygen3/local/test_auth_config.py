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
"""Tests for the bundled copy of the AuthConfiguration JSON Schema.

The schema in ``local/auth-config.schema.json`` is a copy of the one
the service derives from its ``AuthConfiguration`` shape. Because it
is a copy it can drift, and because every container in the shape sets
``denyUnknownFields`` (``additionalProperties: false`` here) a stale copy does
not merely miss a feature -- it *rejects* configuration the service accepts.
That is what these tests guard.
"""

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from awscli.customizations.amplifygen3.local import _auth_config
from awscli.customizations.amplifygen3.local._auth_config import (
    APP_NAME_DEFAULT_CONFIG,
    APP_NAME_IS_DEFAULT,
    APP_NAME_NOT_SET,
    NO_SIGN_IN_METHOD,
    PASSWORD_SIGN_IN_OFF,
    app_name_warning,
    auth_config_schema,
    auth_config_warnings,
    default_auth_config,
    password_sign_in_warning,
    validate_auth_config,
)
from awscli.customizations.amplifygen3.local._shared import _secret_ref_regex

# ``jsonschema`` is a test dependency only: the AWS CLI does not ship it, so
# ``validate_auth_config`` must not need it. It is used here as the reference
# the CLI's own evaluator is held to (TestMatchesJsonschema).
try:
    import jsonschema

    HAS_JSONSCHEMA = True
except ImportError:  # pragma: no cover - depends on the environment
    HAS_JSONSCHEMA = False

_NEEDS_JSONSCHEMA = unittest.skipUnless(
    HAS_JSONSCHEMA, 'jsonschema is the reference these tests compare against'
)

# Every member of the service's AuthConfiguration shape. Listed explicitly
# rather than derived so a
# member going missing from the schema fails here instead of silently making a
# customer's config invalid.
AUTH_CONFIGURATION_MEMBERS = {
    'account',
    'advanced',
    'appName',
    'emailAndPassword',
    'emailVerification',
    'platform',
    'plugins',
    'rateLimit',
    'session',
    'socialProviders',
    'trustedOrigins',
    'user',
}

# The providers SocialProviders names in the model.
SOCIAL_PROVIDERS = {
    'apple',
    'cognito',
    'discord',
    'facebook',
    'github',
    'google',
    'linkedin',
    'microsoft',
    'slack',
    'spotify',
    'twitter',
}

# The plugins Plugins names in the model.
PLUGINS = {'magicLink', 'emailOtp', 'genericOAuth', 'twoFactor', 'passkey'}


def _validate(config):
    """Validate ``config`` as a backend.auth file; return the problem list.

    ``config`` is either the file's text or a dict, written as JSON.
    """
    if not isinstance(config, str):
        config = json.dumps(config)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'backend-auth.jsonc'
        path.write_text(config)
        return validate_auth_config(path)


class TestSchemaMatchesTheModel(unittest.TestCase):
    """The bundled copy must not drift from the Smithy shape."""

    def setUp(self):
        self.schema = auth_config_schema()

    def test_every_auth_configuration_member_is_present(self):
        self.assertEqual(
            set(self.schema['properties']), AUTH_CONFIGURATION_MEMBERS
        )

    def test_every_social_provider_is_present(self):
        providers = self.schema['definitions']['SocialProviders']['properties']
        self.assertEqual(set(providers), SOCIAL_PROVIDERS)

    def test_every_plugin_is_present(self):
        plugins = self.schema['definitions']['Plugins']['properties']
        self.assertEqual(set(plugins), PLUGINS)

    def test_trusted_origins_allows_a_hundred(self):
        # TrustedOriginList is @length(max: 100). `local run` refuses a file over the
        # copy's bound before Docker, so a stale, lower copy would refuse a config the
        # service and a current image accept.
        self.assertEqual(
            self.schema['properties']['trustedOrigins']['maxItems'], 100
        )

    def test_unknown_keys_are_still_rejected(self):
        # denyUnknownFields on every container: a typo must surface as an error
        # rather than a setting that quietly does nothing.
        self.assertFalse(self.schema['additionalProperties'])

    @_NEEDS_JSONSCHEMA
    @unittest.skipIf(
        sys.version_info >= (3, 14),
        'the pinned jsonschema fails check_schema on Python 3.14',
    )
    def test_schema_is_valid_draft_07(self):
        jsonschema.Draft7Validator.check_schema(self.schema)


class TestShippedDefault(unittest.TestCase):
    def test_the_default_validates_against_the_schema(self):
        self.assertEqual(_validate(default_auth_config()), [])

    def test_the_default_carries_app_name(self):
        # Parity with the backend's shipped default auth config.
        self.assertIn('appName', default_auth_config())

    def test_the_default_header_is_written_for_a_customer(self):
        header = default_auth_config().split('// Secrets are written as')[0]
        self.assertEqual(
            header,
            (
                '// Auth configuration for your backend.\n'
                '//\n'
                '// Every setting is optional; one you leave out takes its default.\n'
                '// This file is JSONC: JSON with // line and /* */ block comments.\n'
                '//\n'
            ),
        )


class TestRecommendsTheAppName(unittest.TestCase):
    """A config without appName is valid (the service shows "App"); the CLI only recommends one."""

    def test_a_config_without_an_app_name_is_valid_and_warned_about(self):
        config = {'emailAndPassword': {'enabled': True}}
        self.assertEqual(_validate(config), [])
        self.assertEqual(app_name_warning(config), APP_NAME_NOT_SET)
        self.assertIn(
            'Set appName to a friendly app name (recommended)',
            APP_NAME_NOT_SET,
        )

    def test_a_named_or_empty_config_is_not_warned_about(self):
        self.assertIsNone(
            app_name_warning(
                {
                    'appName': 'Acme Notes',
                    'emailAndPassword': {'enabled': True},
                }
            )
        )
        self.assertIsNone(app_name_warning({}))
        self.assertIsNone(app_name_warning(None))

    def test_no_or_an_empty_config_is_warned_about_where_the_default_applies(
        self,
    ):
        for config in (None, {}):
            self.assertEqual(
                app_name_warning(config, default_applies=True),
                APP_NAME_DEFAULT_CONFIG,
            )
        self.assertIn('"App"', APP_NAME_DEFAULT_CONFIG)
        # A named config is never warned about, wherever it applies.
        self.assertIsNone(
            app_name_warning({'appName': 'Acme Notes'}, default_applies=True)
        )

    def test_the_default_app_name_set_outright_is_warned_about(self):
        # The shipped default's placeholder, copied into a config, still shows
        # users "App".
        for default_applies in (False, True):
            with self.subTest(default_applies=default_applies):
                self.assertEqual(
                    app_name_warning(
                        {
                            'appName': 'App',
                            'emailAndPassword': {'enabled': True},
                        },
                        default_applies=default_applies,
                    ),
                    APP_NAME_IS_DEFAULT,
                )
        self.assertIn('sets appName to "App"', APP_NAME_IS_DEFAULT)
        # Only the exact placeholder: a name that contains it is the user's.
        self.assertIsNone(app_name_warning({'appName': 'App Store Notes'}))


class TestPasswordSignInWarning(unittest.TestCase):
    """An emailAndPassword block without "enabled": true turns password
    sign-in off, which the service accepts, so the CLI warns."""

    def test_a_block_without_enabled_is_warned_about(self):
        config = {
            'appName': 'Acme Notes',
            'emailAndPassword': {'minPasswordLength': 10},
        }
        self.assertEqual(_validate(config), [])
        self.assertEqual(auth_config_warnings(config), [PASSWORD_SIGN_IN_OFF])
        for code in (
            'EMAIL_PASSWORD_SIGN_UP_DISABLED',
            'EMAIL_PASSWORD_DISABLED',
            '"enabled": true',
        ):
            self.assertIn(code, PASSWORD_SIGN_IN_OFF)

    def test_an_empty_block_is_warned_about(self):
        self.assertEqual(
            auth_config_warnings(
                {'appName': 'Acme Notes', 'emailAndPassword': {}}
            ),
            [PASSWORD_SIGN_IN_OFF],
        )

    def test_enabled_either_way_or_no_block_is_not_warned_about(self):
        # An explicit false is a choice: another sign-in method, say.
        for config in (
            {'appName': 'Acme Notes', 'emailAndPassword': {'enabled': True}},
            {'appName': 'Acme Notes', 'emailAndPassword': {'enabled': False}},
            {
                'appName': 'Acme Notes',
                'plugins': {'magicLink': {'enabled': True}},
            },
            {},
            None,
        ):
            with self.subTest(config=config):
                self.assertEqual(auth_config_warnings(config), [])

    def test_a_config_with_no_sign_in_method_is_warned_about(self):
        # A config that sets anything replaces the default whole, so one with only
        # an appName has no way to sign in.
        config = {'appName': 'Acme Notes', 'session': {'expiresIn': 3600}}
        self.assertEqual(_validate(config), [])
        self.assertEqual(auth_config_warnings(config), [NO_SIGN_IN_METHOD])
        self.assertIn(
            '"emailAndPassword": {"enabled": true}', NO_SIGN_IN_METHOD
        )

    def test_a_social_provider_or_an_enabled_sign_in_plugin_is_a_sign_in_method(
        self,
    ):
        for extra in (
            {'socialProviders': {'google': {'clientId': 'a'}}},
            {'plugins': {'magicLink': {'enabled': True}}},
            {'plugins': {'emailOtp': {'enabled': True}}},
            {'plugins': {'passkey': {'enabled': True}}},
            {
                'plugins': {
                    'genericOAuth': {'providers': [{'providerId': 'acme'}]}
                }
            },
            {'emailAndPassword': {'enabled': False}},
        ):
            with self.subTest(extra=extra):
                self.assertIsNone(
                    password_sign_in_warning(
                        {'appName': 'Acme Notes', **extra}
                    )
                )

    def test_plugins_or_providers_that_sign_no_one_in_are_warned_about(self):
        # Each plugin is registered only with "enabled": true (genericOAuth
        # with a provider), and twoFactor only adds a step to another method.
        for extra in (
            {'socialProviders': {}},
            {'plugins': {}},
            {'plugins': {'magicLink': {}}},
            {'plugins': {'magicLink': {'enabled': False}}},
            {'plugins': {'twoFactor': {'enabled': True}}},
            {'plugins': {'genericOAuth': {'providers': []}}},
        ):
            with self.subTest(extra=extra):
                self.assertEqual(
                    password_sign_in_warning(
                        {'appName': 'Acme Notes', **extra}
                    ),
                    NO_SIGN_IN_METHOD,
                )

    def test_both_warnings_are_given_in_order(self):
        self.assertEqual(
            auth_config_warnings({'emailAndPassword': {}}),
            [APP_NAME_NOT_SET, PASSWORD_SIGN_IN_OFF],
        )


class TestLocalRunWarnsWhenTheDefaultNamesTheApp(unittest.TestCase):
    """`local run` boots the default auth settings for no or an empty backend.auth, so it warns."""

    class _Out:
        def __init__(self):
            self.warnings = []

        def warn(self, message):
            self.warnings.append(message)

        def error(self, *args, **kwargs):
            raise AssertionError(f"unexpected error: {args} {kwargs}")

    def _warnings(self, amplify_jsonc):
        from awscli.customizations.amplifygen3.local._shared import (
            check_auth_config,
        )

        with tempfile.TemporaryDirectory() as d:
            Path(d, "amplify.jsonc").write_text(
                amplify_jsonc, encoding="utf-8"
            )
            out = self._Out()
            check_auth_config(out, d)
            return out.warnings

    def test_no_or_an_empty_backend_auth_warns(self):
        for text in ('{"backend": {}}', '{"backend": {"auth": {}}}'):
            with self.subTest(text=text):
                [warning] = self._warnings(text)
                self.assertIn(APP_NAME_DEFAULT_CONFIG, warning)

    def test_a_password_block_without_enabled_warns(self):
        text = '{"backend": {"auth": {"appName": "Acme Notes", "emailAndPassword": {"minPasswordLength": 10}}}}'
        [warning] = self._warnings(text)
        self.assertIn(PASSWORD_SIGN_IN_OFF, warning)

    def test_a_named_backend_auth_does_not_warn(self):
        text = '{"backend": {"auth": {"appName": "Acme Notes", "emailAndPassword": {"enabled": true}}}}'
        self.assertEqual(self._warnings(text), [])


class TestAcceptsRealConfiguration(unittest.TestCase):
    """Config the service accepts must validate locally too."""

    def test_app_name(self):
        self.assertEqual(_validate({'appName': 'My-App'}), [])

    def test_plugins(self):
        self.assertEqual(
            _validate(
                {
                    'plugins': {
                        'magicLink': {'enabled': True, 'expiresIn': 900},
                        'emailOtp': {'enabled': True, 'otpLength': 6},
                        'passkey': {'enabled': True, 'rpId': 'example.com'},
                        'twoFactor': {
                            'enabled': True,
                            'otp': {'enabled': True},
                        },
                    }
                }
            ),
            [],
        )

    def test_generic_oauth(self):
        self.assertEqual(
            _validate(
                {
                    'plugins': {
                        'genericOAuth': {
                            'providers': [
                                {
                                    'providerId': 'my-idp',
                                    'clientId': 'abc',
                                    'clientSecret': '${env:IDP_SECRET}',
                                    'discoveryUrl': 'https://idp.example.com/.well-known/openid-configuration',
                                }
                            ]
                        }
                    }
                }
            ),
            [],
        )

    def test_email_verification_and_password_members(self):
        self.assertEqual(
            _validate(
                {
                    'emailAndPassword': {
                        'enabled': True,
                        'requireEmailVerification': True,
                        'autoSignIn': False,
                        'disableSignUp': True,
                        'resetPasswordTokenExpiresIn': 3600,
                    },
                    'emailVerification': {
                        'sendOnSignUp': True,
                        'expiresIn': 3600,
                    },
                }
            ),
            [],
        )

    def test_session_user_account_linking_advanced(self):
        self.assertEqual(
            _validate(
                {
                    'session': {
                        'expiresIn': 604800,
                        'updateAge': 86400,
                        'freshAge': 0,
                    },
                    'user': {
                        'changeEmail': {'enabled': True},
                        'deleteUser': {
                            'enabled': True,
                            'deleteTokenExpiresIn': 900,
                        },
                    },
                    'account': {
                        'accountLinking': {
                            'enabled': True,
                            'trustedProviders': ['google'],
                        }
                    },
                    'advanced': {
                        'crossSubDomainCookies': {
                            'enabled': True,
                            'domain': '.example.com',
                        },
                        'defaultCookieAttributes': {
                            'sameSite': 'None',
                            'partitioned': True,
                        },
                    },
                    'rateLimit': {'enabled': True},
                    'platform': {'hostedUi': {'enabled': True}},
                }
            ),
            [],
        )

    def test_a_non_cognito_social_provider(self):
        self.assertEqual(
            _validate(
                {
                    'socialProviders': {
                        'google': {
                            'clientId': 'abc',
                            'clientSecret': '${env:GOOGLE_SECRET}',
                        }
                    }
                }
            ),
            [],
        )

    def test_custom_smtp(self):
        self.assertEqual(
            _validate(
                {
                    'platform': {
                        'customEmail': {
                            'smtp': {
                                'host': 'smtp.example.com',
                                'port': 587,
                                'username': '${env:SMTP_USER}',
                                'password': '${env:SMTP_PASS}',
                                'from': 'Shop <hello@example.com>',
                                'replyTo': 'support@example.com',
                            }
                        }
                    }
                }
            ),
            [],
        )

    def test_the_old_top_level_keys_are_rejected(self):
        for key in ('customEmail', 'hostedUi', 'accountLinking'):
            self.assertTrue(_validate({key: {}}), key)

    def test_a_hundred_trusted_origins(self):
        origins = [f'https://a{n}.example.com' for n in range(100)]
        self.assertEqual(_validate({'trustedOrigins': origins}), [])


class TestStillRejectsBadConfiguration(unittest.TestCase):
    """Widening the schema must not have widened it into anything goes."""

    def test_unknown_key(self):
        self.assertTrue(_validate({'notARealKey': True}))

    def test_inline_secret_is_refused(self):
        # OAuthClientSecret admits only a ${env:NAME} reference, so a raw
        # secret cannot be committed to the config file.
        self.assertTrue(
            _validate(
                {
                    'socialProviders': {
                        'google': {'clientId': 'a', 'clientSecret': 'literal'}
                    }
                }
            )
        )

    def test_min_password_length_floor(self):
        self.assertTrue(
            _validate({'emailAndPassword': {'minPasswordLength': 5}})
        )

    def test_unknown_same_site_value(self):
        self.assertTrue(
            _validate(
                {'advanced': {'defaultCookieAttributes': {'sameSite': 'Nope'}}}
            )
        )

    def test_a_hundred_and_one_trusted_origins(self):
        origins = [f'https://a{n}.example.com' for n in range(101)]
        self.assertTrue(_validate({'trustedOrigins': origins}))

    def test_wildcard_origin_footgun(self):
        # A bare "*" would trust every origin and disable CORS + redirect
        # validation; the required scheme in the pattern is what rejects it.
        self.assertTrue(_validate({'trustedOrigins': ['*']}))

    def test_generic_oauth_needs_a_provider(self):
        self.assertTrue(
            _validate({'plugins': {'genericOAuth': {'providers': []}}})
        )


def _validate_without_jsonschema(config):
    """``_validate`` as the shipped CLI runs it, where ``jsonschema`` cannot be
    imported: an optional use of it would take its fallback here."""
    with patch.dict(sys.modules, {'jsonschema': None}):
        return _validate(config)


class TestValidatesInTheShippedCli(unittest.TestCase):
    """The shipped CLI has no ``jsonschema``, and ``local run`` must still refuse
    an invalid file before it touches the running stack: otherwise a password floor
    below 6 reaches the auth server, which then takes the stack down."""

    def test_a_number_below_its_minimum_names_the_member_and_the_bound(self):
        self.assertEqual(
            _validate_without_jsonschema(
                {'emailAndPassword': {'minPasswordLength': 4}}
            ),
            [
                'emailAndPassword.minPasswordLength: must be at least 6, found 4'
            ],
        )

    def test_a_string_breaking_its_pattern_names_the_member(self):
        problems = _validate_without_jsonschema(
            {'appName': 'Rivera: Conferences'}
        )
        self.assertEqual(len(problems), 1, problems)
        self.assertTrue(
            problems[0].startswith('appName: must match the pattern '),
            problems,
        )

    def test_an_unknown_member_is_named_with_the_known_ones(self):
        problems = _validate_without_jsonschema(
            {'emailAndPassword': {'minPassLength': 8}}
        )
        self.assertEqual(len(problems), 1, problems)
        self.assertTrue(
            problems[0].startswith(
                'emailAndPassword.minPassLength: is not a known member'
            ),
            problems,
        )
        self.assertIn('minPasswordLength', problems[0])

    def test_a_missing_required_member_is_named(self):
        self.assertEqual(
            _validate_without_jsonschema(
                {'socialProviders': {'google': {'clientId': 'a'}}}
            ),
            ['socialProviders.google.clientSecret: is required'],
        )

    def test_an_array_member_is_located_by_index(self):
        problems = _validate_without_jsonschema(
            {'trustedOrigins': ['https://ok.example.com', 'not an origin']}
        )
        self.assertEqual(len(problems), 1, problems)
        self.assertTrue(
            problems[0].startswith(
                'trustedOrigins[1]: must match the pattern '
            ),
            problems,
        )

    def test_a_wrong_type_is_named(self):
        self.assertEqual(
            _validate_without_jsonschema(
                {'emailAndPassword': {'minPasswordLength': '8'}}
            ),
            [
                'emailAndPassword.minPasswordLength: must be an integer, not a string'
            ],
        )

    def test_a_refused_value_is_never_echoed(self):
        # A pattern can guard a secret (OAuthClientSecret takes only ${env:NAME}): the
        # problem must not print the literal secret someone pasted.
        problems = _validate_without_jsonschema(
            {
                'socialProviders': {
                    'google': {
                        'clientId': 'a',
                        'clientSecret': 'hunter2-literal',
                    }
                }
            }
        )
        self.assertEqual(len(problems), 1, problems)
        self.assertNotIn('hunter2-literal', problems[0])
        self.assertTrue(
            problems[0].startswith('socialProviders.google.clientSecret: '),
            problems,
        )

    def test_a_final_newline_breaks_an_anchored_pattern_as_in_the_auth_server(
        self,
    ):
        # Python's `$` also matches before a final newline; the auth server's
        # (ECMA-262) does not, and refuses these.
        for config, member in (
            ({'appName': 'MyApp\n'}, 'appName'),
            (
                {
                    'socialProviders': {
                        'google': {
                            'clientId': 'a',
                            'clientSecret': '${env:GOOGLE_SECRET}\n',
                        }
                    }
                },
                'socialProviders.google.clientSecret',
            ),
        ):
            problems = _validate_without_jsonschema(config)
            self.assertEqual(len(problems), 1, problems)
            self.assertTrue(
                problems[0].startswith(f'{member}: must match the pattern '),
                problems,
            )

    def test_every_problem_is_reported(self):
        problems = _validate_without_jsonschema(
            {
                'appName': 'ab',
                'emailAndPassword': {'minPasswordLength': 4},
                'nope': 1,
            }
        )
        self.assertEqual(len(problems), 3, problems)

    def test_the_shipped_default_and_real_config_still_pass(self):
        self.assertEqual(
            _validate_without_jsonschema(default_auth_config()), []
        )
        self.assertEqual(
            _validate_without_jsonschema(
                {
                    'appName': "Ms. Rivera's Conferences",
                    'emailAndPassword': {
                        'enabled': True,
                        'minPasswordLength': 12,
                    },
                    'trustedOrigins': ['http://localhost:5173'],
                }
            ),
            [],
        )


class TestTheEvaluatorCoversTheSchema(unittest.TestCase):
    """A refreshed schema that starts using a JSON Schema keyword the CLI's
    evaluator does not implement would silently go unchecked: fail here instead."""

    def _walk(self, node, where):
        if not isinstance(node, dict):
            return
        for keyword, value in node.items():
            self.assertIn(
                keyword,
                _auth_config.VALIDATION_KEYWORDS
                | _auth_config.ANNOTATION_KEYWORDS,
                f'{where}: the evaluator does not implement {keyword!r}',
            )
            if keyword in ('properties', 'definitions'):
                for name, sub in value.items():
                    self._walk(sub, f'{where}/{keyword}/{name}')
            elif keyword in ('items', 'additionalProperties'):
                self._walk(value, f'{where}/{keyword}')

    def test_every_keyword_in_the_schema_is_evaluated(self):
        self._walk(auth_config_schema(), '#')

    def test_every_reference_is_local_and_resolves(self):
        schema = auth_config_schema()
        refs = []

        def collect(node):
            if isinstance(node, dict):
                if '$ref' in node:
                    refs.append(node['$ref'])
                for value in node.values():
                    collect(value)

        collect(schema)
        self.assertTrue(refs)
        for ref in refs:
            self.assertIsInstance(
                _auth_config._resolve_ref(schema, ref), dict, ref
            )


def _bad_values(schema):
    """Values that break each rule of ``schema`` (one subschema, $refs resolved by
    the caller), plus a value of the wrong JSON type."""
    values = [None, True, 1.5, 7, 'x', [], {}]
    if 'minimum' in schema:
        values += [schema['minimum'] - 1, float(schema['minimum'])]
    if 'maximum' in schema:
        values += [schema['maximum'] + 1, float(schema['maximum'])]
    if 'minLength' in schema:
        values.append('a' * max(schema['minLength'] - 1, 0))
    if 'maxLength' in schema:
        values.append('a' * (schema['maxLength'] + 1))
    if 'pattern' in schema:
        # No value ends in a newline: there jsonschema's Python `$` and the auth
        # server's ECMA-262 `$` differ, and the evaluator follows the auth server
        # (TestValidatesInTheShippedCli pins it).
        values += [
            '',
            ' ',
            'has space',
            'a:b',
            '${env:}',
            'http://',
            '\u00e9',
            'ok-value',
        ]
    if 'enum' in schema:
        values += [v.lower() for v in schema['enum'] if isinstance(v, str)]
    if 'items' in schema:
        values += [[None], ['x'] * (schema.get('maxItems', 1) + 1)]
    if 'minItems' in schema:
        values.append([])
    if 'properties' in schema:
        values += [
            {'notAMember': 1},
            {name: None for name in schema['properties']},
        ]
    return values


def _corpus(schema):
    """Configs that each break one rule somewhere in the schema, walked from the root:
    every member of every object gets each of its bad values at its own path."""
    root = schema

    def resolve(node):
        while '$ref' in node:
            node = _auth_config._resolve_ref(root, node['$ref'])
        return node

    cases = [
        {},
        json.loads(
            _auth_config._strip_comments(default_auth_config()) or '{}'
        ),
    ]

    def walk(node, build, depth):
        node = resolve(node)
        for bad in _bad_values(node):
            cases.append(build(copy.deepcopy(bad)))
        if depth > 6:
            return
        for name, sub in node.get('properties', {}).items():
            walk(sub, lambda v, name=name: build({name: v}), depth + 1)
        if 'items' in node:
            walk(node['items'], lambda v: build([v]), depth + 1)

    walk(schema, lambda v: v, 0)
    return cases


@_NEEDS_JSONSCHEMA
class TestMatchesJsonschema(unittest.TestCase):
    """The CLI's evaluator finds exactly the rule breaks ``jsonschema`` finds, at the
    same places, over configs that break every rule the bundled schema has."""

    def test_the_same_rules_break_at_the_same_paths(self):
        schema = auth_config_schema()
        reference = jsonschema.Draft7Validator(schema)
        cases = _corpus(schema)
        self.assertGreater(len(cases), 500)
        for instance in cases:
            expected = {
                (tuple(e.absolute_path), e.validator)
                for e in reference.iter_errors(instance)
            }
            found = {
                (e.path, e.keyword)
                for e in _auth_config.schema_errors(instance, schema)
            }
            self.assertEqual(found, expected, json.dumps(instance)[:500])


class TestSecretReferenceConvention(unittest.TestCase):
    """Secret refs are spelled ${env:NAME}, as in the model and the runtime.

    The regex ``_shared`` derives from this schema has to keep matching it, and
    the pre-JSONC ${secrets:NAME} spelling must not slip back in.
    """

    def test_regex_derives_from_the_schema(self):
        regex = _secret_ref_regex()
        self.assertTrue(regex.fullmatch('${env:MY_SECRET}'))
        self.assertEqual(
            regex.fullmatch('${env:MY_SECRET}').group(1), 'MY_SECRET'
        )

    def test_legacy_secrets_spelling_is_not_accepted(self):
        self.assertIsNone(
            _secret_ref_regex().fullmatch('${secrets:MY_SECRET}')
        )


# Whole backend.auth documents a client sends `local run` and `deploy`: each
# sign-in method on, combined as one app turns them on together. Values only:
# example names, example.com addresses and localhost origins.
_APP_ORIGIN = 'http://localhost:5173'
_LOCAL_ENDPOINT = 'http://localhost:3001'
CLIENT_DOCUMENTS = {
    'email and password': {
        'appName': 'Acme Notes',
        'emailAndPassword': {'enabled': True},
    },
    'email verification required': {
        'appName': 'Acme Notes',
        'emailAndPassword': {
            'enabled': True,
            'requireEmailVerification': True,
        },
        'trustedOrigins': [_APP_ORIGIN],
    },
    'hosted sign-in page with every method': {
        'appName': 'Acme Notes',
        'trustedOrigins': [_APP_ORIGIN],
        'emailAndPassword': {
            'enabled': True,
            'requireEmailVerification': False,
        },
        'platform': {'hostedUi': {'enabled': True}},
        'plugins': {
            'twoFactor': {'enabled': True, 'otp': {'enabled': True}},
            'emailOtp': {'enabled': True, 'disableSignUp': True},
            'magicLink': {'enabled': True, 'disableSignUp': True},
            'passkey': {
                'enabled': True,
                'rpId': 'localhost',
                'origins': [_APP_ORIGIN, _LOCAL_ENDPOINT],
            },
        },
    },
    'rate limiting off, account changes on': {
        'appName': "Ms. Rivera's Conferences",
        'trustedOrigins': [_APP_ORIGIN],
        'emailAndPassword': {
            'enabled': True,
            'requireEmailVerification': False,
        },
        'rateLimit': {'enabled': False},
        'platform': {'hostedUi': {'enabled': True}},
        'plugins': {
            'twoFactor': {'enabled': True, 'otp': {'enabled': True}},
            'emailOtp': {'enabled': True, 'disableSignUp': True},
            'magicLink': {'enabled': True, 'disableSignUp': True},
            'passkey': {
                'enabled': True,
                'rpId': 'localhost',
                'origins': [_APP_ORIGIN, _LOCAL_ENDPOINT],
            },
        },
        'user': {
            'changeEmail': {'enabled': True},
            'deleteUser': {'enabled': True},
        },
    },
    'passkey on a custom domain': {
        'appName': 'Acme Notes',
        'emailAndPassword': {'enabled': True},
        'trustedOrigins': ['https://app.example.com'],
        'plugins': {
            'passkey': {
                'enabled': True,
                'rpId': 'example.com',
                'origins': ['https://app.example.com'],
            },
        },
    },
    'no app name': {
        'emailAndPassword': {'enabled': True},
        'trustedOrigins': [_APP_ORIGIN],
    },
}


class TestAcceptsWhatClientsSend(unittest.TestCase):
    """Every document a client sends validates, in the shipped CLI too, and only
    the unnamed one is warned about. A tightened rule that refuses one of them
    fails here, before `local run` and `deploy` start refusing it for everyone
    who sends it."""

    def test_each_document_is_valid(self):
        for name, document in CLIENT_DOCUMENTS.items():
            with self.subTest(document=name):
                self.assertEqual(_validate(document), [])
                self.assertEqual(_validate_without_jsonschema(document), [])

    def test_only_the_unnamed_document_is_warned_about(self):
        for name, document in CLIENT_DOCUMENTS.items():
            with self.subTest(document=name):
                warning = app_name_warning(document)
                if 'appName' in document:
                    self.assertIsNone(warning)
                else:
                    self.assertEqual(warning, APP_NAME_NOT_SET)


class TestAppNameVectors(unittest.TestCase):
    """The display-name rule: 3 to 64 printable ASCII characters, no ":", no space
    at either end. Each refusal names the member."""

    ACCEPTED = (
        'App',
        'Acme',
        'Acme Notes',
        "Ms. Rivera's Conferences",
        'Acme & Co (beta)',
        'x' * 64,
    )
    REFUSED = (
        'ab',
        'x' * 65,
        ' Acme',
        'Acme ',
        'Acme\tNotes',
        'Café',
        'My App: Beta',
    )

    def test_accepted_names(self):
        for name in self.ACCEPTED:
            with self.subTest(name=name):
                self.assertEqual(_validate({'appName': name}), [])
                self.assertEqual(
                    _validate_without_jsonschema({'appName': name}), []
                )

    def test_refused_names_name_the_member(self):
        for name in self.REFUSED:
            with self.subTest(name=name):
                for problems in (
                    _validate({'appName': name}),
                    _validate_without_jsonschema({'appName': name}),
                ):
                    self.assertEqual(len(problems), 1, problems)
                    self.assertTrue(
                        problems[0].startswith('appName: '), problems
                    )


if __name__ == '__main__':
    unittest.main()
