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
"""Unit tests for ``DomainListCommand`` (``aws amplifygen3 domain list``)."""

import io
import json
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.domain.list import (
    DomainListCommand,
    _print_domain_table,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AuthError,
    ConfigError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
)


def _alias_arn(env):
    return (
        f'arn:aws:amplifygen3:us-east-1:123456789012:'
        f'app/my-app/environment/{env}/alias/leader'
    )


SERVING = {
    'DomainName': 'www.acme.com',
    'DomainStatus': 'ACTIVE',
    'Routing': {'alias': {'AliasArn': _alias_arn('production')}},
}
REDIRECT = {
    'DomainName': 'acme.com',
    'DomainStatus': 'ACTIVE',
    'Routing': {
        'redirect': {
            'TargetUrl': 'https://www.acme.com',
            'StatusCode': 'HTTP_301',
        }
    },
}
ACCOUNT_ITEM = {
    'DomainName': 'shop.example.com',
    'AppName': 'other-app',
    'DomainStatus': 'PROVISIONING',
    'Routing': {'alias': {'AliasArn': _alias_arn('production')}},
}


def _make_session():
    session = MagicMock()
    sts = MagicMock()
    sts.get_caller_identity.return_value = {'Account': '1'}
    session.create_client.return_value = sts
    return session


def _make_args(all_apps=False, app=None, config=None):
    args = MagicMock()
    args.all_apps = all_apps
    args.app = app
    args.config = config
    return args


def _make_globals(output=None):
    pg = MagicMock()
    pg.region = 'us-east-1'
    pg.endpoint_url = None
    pg.output = output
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
    list_result=_DEFAULT,
    list_side_effect=None,
    account_result=_DEFAULT,
    account_side_effect=None,
    resolve_return='my-app',
    resolve_side_effect=None,
    creds_side_effect=None,
    environments=(),
    alias_urls=None,
    env_side_effect=None,
    alias_side_effect=None,
):
    cmd = DomainListCommand(_make_session())
    args = args or _make_args()
    globals_ = globals_ or _make_globals()
    with (
        patch(
            'awscli.customizations.amplifygen3.domain.list.AmplifyApiClient'
        ) as api_cls,
        patch(
            'awscli.customizations.amplifygen3.domain.list.validate_aws_credentials'
        ) as creds,
        patch(
            'awscli.customizations.amplifygen3.domain.list._resolve_app_or_exit'
        ) as resolve,
    ):
        api = api_cls.return_value
        if list_side_effect is not None:
            api.list_domain_associations.side_effect = list_side_effect
        elif list_result is _DEFAULT:
            api.list_domain_associations.return_value = [
                dict(SERVING),
                dict(REDIRECT),
            ]
        else:
            api.list_domain_associations.return_value = list_result

        if account_side_effect is not None:
            api.list_domain_associations_for_account.side_effect = (
                account_side_effect
            )
        elif account_result is _DEFAULT:
            api.list_domain_associations_for_account.return_value = [
                dict(ACCOUNT_ITEM)
            ]
        else:
            api.list_domain_associations_for_account.return_value = (
                account_result
            )

        # Amplify-provided ("Default") domains: ListEnvironments plus one
        # leader-alias read per environment. Defaults to no environments so
        # the custom-domain tests stay focused on the association rows.
        if env_side_effect is not None:
            api.list_environments.side_effect = env_side_effect
        else:
            api.list_environments.return_value = [
                {'EnvironmentName': name} for name in environments
            ]
        urls = alias_urls or {}
        if alias_side_effect is not None:
            api.get_environment_alias.side_effect = alias_side_effect
        else:
            api.get_environment_alias.side_effect = lambda _app, env: (
                {'Url': urls[env]} if env in urls else None
            )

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


class TestPopulatedTable(unittest.TestCase):
    def test_rc0_and_headers(self):
        rc, out, err, _ = _run()
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        self.assertIn('DOMAIN', out)
        self.assertIn('ENVIRONMENT', out)
        self.assertIn('STATUS', out)
        self.assertIn('TYPE', out)
        self.assertIn('TARGET', out)

    def test_serving_row(self):
        rc, out, _, _ = _run()
        self.assertIn('www.acme.com', out)
        self.assertIn('production', out)
        self.assertIn('Active', out)

    def test_domain_associations_are_typed_custom(self):
        # TYPE names provenance, matching the console: every domain
        # association is a customer-added domain. The routing kind
        # ('Serving' / 'Redirect') is shown in TARGET.
        rc, out, _, _ = _run()
        self.assertIn('Custom', out)
        self.assertNotIn('Serving', out)
        self.assertNotIn('Redirect', out)

    def test_alias_routing_target_names_the_environment(self):
        rc, out, _, _ = _run()
        line = next(
            candidate
            for candidate in out.splitlines()
            if candidate.startswith('www.acme.com')
        )
        self.assertIn('production environment', line)

    def test_redirect_target_names_status_code_and_bare_host(self):
        rc, out, _, _ = _run()
        lines = [
            line for line in out.splitlines() if line.startswith('acme.com')
        ]
        self.assertEqual(len(lines), 1)
        self.assertIn('301 redirect to www.acme.com', lines[0])
        # The console renders a bare hostname; the wire carries the scheme.
        self.assertNotIn('https://', lines[0])

    def test_no_app_resolution_call_without_all_apps(self):
        # app resolution IS expected when not --all-apps
        rc, _, _, api_cls = _run()
        api_cls.return_value.list_domain_associations.assert_called_once_with(
            'my-app'
        )

    def test_target_column_present_when_a_redirect_exists(self):
        # default fixture includes a redirect row
        rc, out, _, _ = _run()
        self.assertIn('TARGET', out)

    def test_target_column_kept_when_nothing_redirects(self):
        # TARGET carries the routing for every row, so it stays even when
        # nothing redirects.
        rc, out, _, _ = _run(list_result=[dict(SERVING)])
        self.assertEqual(rc, 0)
        self.assertIn('TARGET', out)
        self.assertIn('production environment', out)


class TestEmpty(unittest.TestCase):
    def test_says_the_app_has_no_domains(self):
        rc, out, _, _ = _run(list_result=[])
        self.assertEqual(rc, 0)
        self.assertEqual(
            out,
            "No domains for app 'my-app'.\n"
            "Add one with 'aws amplifygen3 domain add DOMAIN'.\n",
        )


_ENVS = ('production', 'preview')
_URLS = {
    'production': 'https://prod.my-app.example.com',
    'preview': 'https://preview.my-app.example.com',
}


def _with_defaults(**kwargs):
    kwargs.setdefault('environments', _ENVS)
    kwargs.setdefault('alias_urls', _URLS)
    return _run(**kwargs)


class TestDefaultDomains(unittest.TestCase):
    """The Amplify-provided per-environment URLs, typed ``Default``.

    The console sources these from each environment's leader alias rather
    than from ListDomainAssociations, which is the distinction ``TYPE``
    records.
    """

    def test_default_rows_are_listed(self):
        rc, out, _, _ = _with_defaults(list_result=[])
        self.assertEqual(rc, 0)
        self.assertIn('prod.my-app.example.com', out)
        self.assertIn('preview.my-app.example.com', out)
        self.assertIn('Default', out)

    def test_default_rows_strip_the_scheme(self):
        rc, out, _, _ = _with_defaults(list_result=[])
        self.assertNotIn('https://', out)

    def test_default_rows_are_active_and_target_their_environment(self):
        rc, out, _, _ = _with_defaults(list_result=[])
        line = next(
            candidate
            for candidate in out.splitlines()
            if candidate.startswith('prod.my-app.example.com')
        )
        self.assertIn('production', line)
        self.assertIn('Active', line)
        self.assertIn('Default', line)
        self.assertIn('production environment', line)

    def test_environment_without_a_leader_alias_is_omitted(self):
        # No URL exists until the environment has been deployed; a blank
        # row would imply a domain that is not reachable.
        rc, out, _, _ = _run(
            list_result=[],
            environments=('production', 'staging'),
            alias_urls={'production': 'https://prod.my-app.example.com'},
        )
        self.assertIn('prod.my-app.example.com', out)
        self.assertNotIn('staging', out)

    def test_custom_rows_precede_default_rows(self):
        rc, out, _, _ = _with_defaults()
        rows = out.splitlines()[1:]
        types = ['Custom' if 'Custom' in row else 'Default' for row in rows]
        self.assertEqual(types, sorted(types, key=lambda t: t != 'Custom'))

    def test_rows_ordered_production_then_preview_then_other(self):
        staging = {
            'DomainName': 'staging.acme.com',
            'DomainStatus': 'ACTIVE',
            'Routing': {'alias': {'AliasArn': _alias_arn('staging')}},
        }
        rc, out, _, _ = _with_defaults(
            list_result=[staging, dict(SERVING)],
        )
        names = [row.split()[0] for row in out.splitlines()[1:]]
        self.assertEqual(
            names,
            [
                'www.acme.com',  # Custom / production
                'staging.acme.com',  # Custom / other
                'prod.my-app.example.com',  # Default / production
                'preview.my-app.example.com',  # Default / preview
            ],
        )

    def test_single_app_is_sorted_even_with_no_default_rows(self):
        # An app whose environments are all undeployed has no Default rows.
        # Ordering must not depend on that, or the same command would order
        # its output two different ways.
        staging = {
            'DomainName': 'staging.acme.com',
            'DomainStatus': 'ACTIVE',
            'Routing': {'alias': {'AliasArn': _alias_arn('staging')}},
        }
        rc, out, _, _ = _run(list_result=[staging, dict(SERVING)])
        self.assertEqual(rc, 0)
        names = [row.split()[0] for row in out.splitlines()[1:]]
        # production sorts above 'other' despite arriving second.
        self.assertEqual(names, ['www.acme.com', 'staging.acme.com'])

    def test_a_failed_environment_read_degrades_to_custom_only(self):
        # The default rows are a second source layered on; losing them must
        # not fail a listing that already has its custom domains.
        rc, out, _, _ = _run(env_side_effect=AmplifyError('throttled'))
        self.assertEqual(rc, 0)
        self.assertIn('www.acme.com', out)
        self.assertNotIn('Default', out)

    def test_a_failed_alias_read_skips_only_that_environment(self):
        rc, out, _, _ = _run(
            list_result=[],
            environments=_ENVS,
            alias_side_effect=[
                AmplifyError('throttled'),
                {'Url': 'https://preview.my-app.example.com'},
            ],
        )
        self.assertEqual(rc, 0)
        self.assertIn('preview.my-app.example.com', out)
        self.assertNotIn('prod.my-app.example.com', out)


class TestAllAppsSkipsDefaultDomains(unittest.TestCase):
    """``--all-apps`` would need ListEnvironments + N alias reads per
    app, so the Amplify-provided rows are deliberately left out there.
    """

    def test_no_environment_calls_made(self):
        rc, out, _, api_cls = _run(
            args=_make_args(all_apps=True),
            environments=_ENVS,
            alias_urls=_URLS,
        )
        self.assertEqual(rc, 0)
        api_cls.return_value.list_environments.assert_not_called()
        api_cls.return_value.get_environment_alias.assert_not_called()

    def test_every_row_is_custom(self):
        rc, out, _, _ = _run(
            args=_make_args(all_apps=True),
            environments=_ENVS,
            alias_urls=_URLS,
        )
        self.assertIn('Custom', out)
        self.assertNotIn('Default', out)


def _account_item(app, domain, env):
    return {
        'DomainName': domain,
        'AppName': app,
        'DomainStatus': 'ACTIVE',
        'Routing': {'alias': {'AliasArn': _alias_arn(env)}},
    }


class TestAllAppsPreservesServiceOrder(unittest.TestCase):
    """``--all-apps`` is not client-side sorted.

    The single-app sort exists to interleave Custom and Default rows the way
    the console does. Account-wide has no Default rows, so sorting there
    would only reorder -- splitting an app's domains apart and discarding the
    per-app grouping the service returned.
    """

    # Deliberately adversarial: if the single-app key (type, env-priority,
    # domain) were applied, production would be pulled above staging and the
    # two apps would interleave.
    _ITEMS = [
        _account_item('zebra-app', 'www.zebra.com', 'production'),
        _account_item('zebra-app', 'stg.zebra.com', 'staging'),
        _account_item('alpha-app', 'www.alpha.com', 'staging'),
        _account_item('alpha-app', 'api.alpha.com', 'production'),
    ]

    def _rows(self):
        rc, out, _, _ = _run(
            args=_make_args(all_apps=True),
            account_result=self._ITEMS,
        )
        self.assertEqual(rc, 0)
        return [line.split() for line in out.splitlines()[1:]]

    def test_rows_appear_in_the_order_the_service_returned(self):
        self.assertEqual(
            [(row[0], row[1]) for row in self._rows()],
            [
                ('zebra-app', 'www.zebra.com'),
                ('zebra-app', 'stg.zebra.com'),
                ('alpha-app', 'www.alpha.com'),
                ('alpha-app', 'api.alpha.com'),
            ],
        )

    def test_each_app_rows_stay_contiguous(self):
        apps = [row[0] for row in self._rows()]
        # An app must not reappear after a different one intervened.
        first_seen = {}
        for index, app_name in enumerate(apps):
            first_seen.setdefault(app_name, index)
        for app_name, start in first_seen.items():
            span = [i for i, p in enumerate(apps) if p == app_name]
            self.assertEqual(
                span,
                list(range(start, start + len(span))),
                f'{app_name} rows are not contiguous: {apps}',
            )


class TestJson(unittest.TestCase):
    def test_json_wraps_domains(self):
        rc, out, _, _ = _run(globals_=_make_globals(output='json'))
        payload = json.loads(out)
        self.assertIn('domains', payload)
        self.assertEqual(len(payload['domains']), 2)

    def test_json_domains_stay_verbatim_wire_shapes(self):
        # A script consuming 'domains' must keep seeing exactly what
        # ListDomainAssociations returned -- the alias-derived rows are a
        # different shape and must not be mixed in.
        rc, out, _, _ = _with_defaults(globals_=_make_globals(output='json'))
        payload = json.loads(out)
        self.assertEqual(payload['domains'], [dict(SERVING), dict(REDIRECT)])

    def test_json_exposes_default_domains_under_their_own_key(self):
        rc, out, _, _ = _with_defaults(globals_=_make_globals(output='json'))
        payload = json.loads(out)
        names = [d['DomainName'] for d in payload['defaultDomains']]
        self.assertEqual(
            sorted(names),
            ['preview.my-app.example.com', 'prod.my-app.example.com'],
        )
        # The scheme-bearing URL is kept alongside the bare name.
        self.assertEqual(
            payload['defaultDomains'][0]['Url'],
            'https://prod.my-app.example.com',
        )

    def test_json_omits_the_key_when_there_are_no_default_domains(self):
        rc, out, _, _ = _run(globals_=_make_globals(output='json'))
        self.assertNotIn('defaultDomains', json.loads(out))


class TestAllApps(unittest.TestCase):
    def test_calls_account_api_and_skips_resolution(self):
        rc, out, _, api_cls = _run(_make_args(all_apps=True))
        self.assertEqual(rc, 0)
        api = api_cls.return_value
        api.list_domain_associations_for_account.assert_called_once_with()
        api.list_domain_associations.assert_not_called()

    def test_app_column_present(self):
        rc, out, _, _ = _run(_make_args(all_apps=True))
        self.assertIn('APP', out)
        self.assertIn('other-app', out)
        self.assertIn('shop.example.com', out)

    def test_resolution_not_required(self):
        # Even if resolution would fail, --all-apps must not call it.
        rc, _, _, _ = _run(
            _make_args(all_apps=True),
            resolve_side_effect=ConfigError('should not be called'),
        )
        self.assertEqual(rc, 0)

    def test_json_account_items_keep_app_name(self):
        rc, out, _, _ = _run(
            _make_args(all_apps=True),
            globals_=_make_globals(output='json'),
        )
        payload = json.loads(out)
        self.assertEqual(payload['domains'][0]['AppName'], 'other-app')


class TestValidationAndErrors(unittest.TestCase):
    def test_app_unresolved_rc2(self):
        rc, _, err, _ = _run(
            resolve_side_effect=ConfigError('Could not resolve app name.')
        )
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)

    def test_throttle_surfaced(self):
        rc, _, err, _ = _run(list_side_effect=AmplifyError('Throttled: x'))
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('Throttled', err)

    def test_auth_failure_no_wire_call(self):
        rc, _, _, api_cls = _run(creds_side_effect=AuthError('nope'))
        self.assertEqual(rc, CONFIGURATION_ERROR_RC)
        api_cls.return_value.list_domain_associations.assert_not_called()


class TestNoLocalMutations(unittest.TestCase):
    def test_no_amplify_jsonc_write(self):
        with patch(
            'awscli.customizations.amplifygen3.config.AmplifyConfigWriter.write'
        ) as mock_write:
            _run()
        mock_write.assert_not_called()


class TestTableRenderer(unittest.TestCase):
    def test_empty_renders_a_sentence_instead_of_headers(self):
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_domain_table([], all_apps=False, app_name='my-app')
        self.assertTrue(
            out.getvalue().startswith("No domains for app 'my-app'.")
        )
        self.assertNotIn('DOMAIN ', out.getvalue())

    def test_empty_all_apps_renders_a_sentence(self):
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_domain_table([], all_apps=True)
        self.assertEqual(
            out.getvalue(),
            'No custom domains in any app in this account and region.\n',
        )

    def test_default_domains_alone_still_render_the_table(self):
        out = io.StringIO()
        default = {
            'EnvironmentName': 'preview',
            'DomainName': 'preview.my-app.example.com',
        }
        with patch('sys.stdout', out):
            _print_domain_table([], all_apps=False, default_domains=[default])
        self.assertTrue(out.getvalue().startswith('DOMAIN'))

    def test_all_apps_header_order(self):
        out = io.StringIO()
        with patch('sys.stdout', out):
            _print_domain_table([dict(ACCOUNT_ITEM)], all_apps=True)
        header = out.getvalue().splitlines()[0]
        self.assertTrue(header.startswith('APP'))


if __name__ == '__main__':
    unittest.main()
