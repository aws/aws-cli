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
from io import StringIO
import json
import re
from unittest.mock import MagicMock, patch

import pytest

from awscli.customizations.amplifygen3.access_control import utils
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    AmplifyThrottledError,
    ReportedFailure,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_NOT_FOUND_RC,
)
from awscli.customizations.amplifygen3.waiter import WaitTimeout


def test_parse_valid_lowercase_translates_to_wire():
    raw = '[{"key": "groups", "operator": "contains", "value": "eng"}]'
    conditions = utils.parse_rule_conditions(raw)
    assert conditions == [
        {'Key': 'groups', 'Operator': 'CONTAINS', 'Value': 'eng'}
    ]


def test_parse_equals_operator_translates():
    raw = '[{"key": "tenant", "operator": "equals", "value": "acme"}]'
    conditions = utils.parse_rule_conditions(raw)
    assert conditions == [
        {'Key': 'tenant', 'Operator': 'EQUALS', 'Value': 'acme'}
    ]


@pytest.mark.parametrize(
    'cli,wire',
    [
        ('begins-with', 'BEGINS_WITH'),
        ('ends-with', 'ENDS_WITH'),
    ],
)
def test_parse_prefix_suffix_operators_translate(cli, wire):
    raw = '[{"key": "email", "operator": "%s", "value": "@amazon.com"}]' % cli
    assert utils.parse_rule_conditions(raw) == [
        {'Key': 'email', 'Operator': wire, 'Value': '@amazon.com'}
    ]


@pytest.mark.parametrize(
    'condition, bad',
    [
        ('{"key": "email", "operator": "equals", "value": 123}', 'value'),
        ('{"key": 7, "operator": "equals", "value": "v"}', 'key'),
        ('{"key": "g", "operator": "equals", "value": ["a", "b"]}', 'value'),
        ('{"key": "g", "operator": ["equals"], "value": "v"}', 'operator'),
        ('{"key": "g", "operator": "equals", "value": true}', 'value'),
    ],
)
def test_parse_rejects_a_non_string_field(condition, bad):
    # Forwarded to the service as is, so a non-string would surface as a
    # botocore type error, which telemetry counts as a CLI defect.
    with pytest.raises(ValidationError) as exc:
        utils.parse_rule_conditions(f'[{condition}]')
    assert f'must be strings: {bad}.' in str(exc.value)


def test_parse_rejects_snake_case_operator():
    raw = '[{"key": "g", "operator": "ends_with", "value": "v"}]'
    with pytest.raises(ValidationError) as exc:
        utils.parse_rule_conditions(raw)
    assert 'ends-with' in str(exc.value)


def test_parse_rejects_unknown_operator():
    raw = '[{"key": "g", "operator": "startswith", "value": "v"}]'
    with pytest.raises(ValidationError) as exc:
        utils.parse_rule_conditions(raw)
    # Error names the offending operator and lists valid ones.
    assert 'startswith' in str(exc.value)
    assert 'equals' in str(exc.value)
    assert 'contains' in str(exc.value)
    assert 'begins-with' in str(exc.value)
    assert 'ends-with' in str(exc.value)


def test_parse_rejects_uppercase_operator():
    # The CLI takes the lowercase operator names, not the API's uppercase ones.
    raw = '[{"key": "g", "operator": "CONTAINS", "value": "v"}]'
    with pytest.raises(ValidationError):
        utils.parse_rule_conditions(raw)


def test_parse_not_an_array():
    with pytest.raises(ValidationError):
        utils.parse_rule_conditions('{"key": "g"}')


def test_parse_element_missing_field():
    with pytest.raises(ValidationError) as exc:
        utils.parse_rule_conditions('[{"key": "g", "operator": "equals"}]')
    assert 'value' in str(exc.value)


def test_parse_element_not_object():
    with pytest.raises(ValidationError):
        utils.parse_rule_conditions('["nope"]')


def test_parse_invalid_json():
    with pytest.raises(ValidationError):
        utils.parse_rule_conditions('nope')


def test_parse_exceeds_max_conditions():
    one = '{"key": "k", "operator": "equals", "value": "v"}'
    raw = '[' + ','.join([one] * 26) + ']'
    with pytest.raises(ValidationError):
        utils.parse_rule_conditions(raw)


def test_parse_at_max_conditions_ok():
    one = '{"key": "k", "operator": "equals", "value": "v"}'
    raw = '[' + ','.join([one] * 25) + ']'
    conditions = utils.parse_rule_conditions(raw)
    assert len(conditions) == 25


def test_validate_user_claims_requires_conditions():
    with pytest.raises(ValidationError):
        utils.validate_rule_and_conditions('USER_CLAIMS', [])


def test_validate_any_authenticated_forbids_conditions():
    with pytest.raises(ValidationError):
        utils.validate_rule_and_conditions(
            'ANY_AUTHENTICATED_USER', [{'Key': 'k'}]
        )


def test_validate_default_rule_forbids_conditions():
    with pytest.raises(ValidationError):
        utils.validate_rule_and_conditions(None, [{'Key': 'k'}])


def test_validate_ok_paths():
    # Should not raise.
    utils.validate_rule_and_conditions('USER_CLAIMS', [{'Key': 'k'}])
    utils.validate_rule_and_conditions('ANY_AUTHENTICATED_USER', [])
    utils.validate_rule_and_conditions(None, [])


_DETAIL = {
    'EnvironmentName': 'preview',
    'ProviderType': 'OIDC',
    'Rule': {
        'UserClaims': [
            {'Key': 'email', 'Operator': 'CONTAINS', 'Value': '@amazon.com'}
        ]
    },
    'Scope': 'ALL_DEPLOYMENTS',
    'Status': 'ENABLED',
    'EnabledAt': '2025-01-15T10:30:00Z',
    'UpdatedAt': '2025-01-20T14:00:00Z',
}


def _detail(response):
    out = StringIO()
    utils.render_access_control_detail(response, stream=out)
    return out.getvalue()


def _table(summaries):
    out = StringIO()
    utils.render_access_control_table(summaries, stream=out)
    return out.getvalue()


def test_detail_renders_core_fields():
    output = _detail(_DETAIL)
    assert 'preview' in output
    assert 'OIDC' in output
    # Scope/Rule render in CLI spellings, not wire enums (R16).
    assert 'user-claims' in output
    assert 'USER_CLAIMS' not in output
    assert 'all' in output
    assert 'ALL' not in output
    assert 'ENABLED' in output
    assert '@amazon.com' in output
    # Conditions render in CLI form (lowercase key/operator/value), not wire.
    assert '"operator": "contains"' in output
    assert 'CONTAINS' not in output
    assert '"Operator"' not in output


def test_detail_includes_status_reason_when_present():
    output = _detail(dict(_DETAIL, StatusReason='ENABLE_FAILED: avp error'))
    assert 'avp error' in output


def test_detail_omits_conditions_when_absent():
    response = {
        'EnvironmentName': 'prod',
        'ProviderType': 'IDC',
        'Rule': 'ANY_AUTHENTICATED_USER',
        'Scope': 'ALL',
        'Status': 'ENABLING',
    }
    output = _detail(response)
    assert 'rule conditions' not in output
    assert 'enabled' not in output


def test_table_empty_shows_notice():
    output = _table([])
    assert 'No environments' in output


def test_table_renders_rows_and_headers():
    summaries = [
        {
            'EnvironmentName': 'preview',
            'ProviderType': 'OIDC',
            'Rule': 'USER_CLAIMS',
            'Scope': 'ALL',
            'Status': 'ENABLED',
            'EnabledAt': '2025-01-15',
        },
        {
            'EnvironmentName': 'production',
            'ProviderType': 'IDC',
            'Rule': 'ANY_AUTHENTICATED_USER',
            'Scope': 'ONLY_PREVIEW',
            'Status': 'ENABLING',
            'EnabledAt': '2025-02-01',
        },
    ]
    output = _table(summaries)
    assert 'ENVIRONMENT' in output
    assert 'PROVIDER' in output
    assert 'STATUS' in output
    assert 'preview' in output
    assert 'production' in output
    # column alignment: header and rows start ENVIRONMENT/value at col 0
    lines = output.splitlines()
    assert lines[0].startswith('ENVIRONMENT')


def test_table_has_no_enabled_at_column():
    # An ENABLED heading over timestamps read as a duplicate of the STATUS
    # column, whose values include 'ENABLED'.
    summaries = [
        {
            'EnvironmentName': 'preview',
            'ProviderType': 'OIDC',
            'Rule': {'AnyAuthenticatedUser': {}},
            'Scope': 'ALL_DEPLOYMENTS',
            'Status': 'ENABLED',
            'EnabledAt': '2025-01-15',
        },
    ]
    output = _table(summaries)
    header = output.splitlines()[0]
    assert header.split() == [
        'ENVIRONMENT',
        'PROVIDER',
        'RULE',
        'SCOPE',
        'STATUS',
    ]
    assert '2025-01-15' not in output


def test_enabled_at_survives_in_structured_output():
    # Dropping the column is a rendering decision; scripts reading
    # --output json still get the timestamp.
    summary = {
        'EnvironmentName': 'preview',
        'Scope': 'ALL_DEPLOYMENTS',
        'Rule': {'AnyAuthenticatedUser': {}},
        'Status': 'ENABLED',
        'EnabledAt': '2025-01-15',
    }
    assert (
        utils.reverse_summary_spellings([summary])[0]['EnabledAt']
        == '2025-01-15'
    )


def test_resolve_app_or_raise_uses_arg():
    with patch(
        'awscli.customizations.amplifygen3.access_control.utils.'
        'resolve_app_name',
        return_value='resolved-app',
    ):
        assert utils.resolve_app_or_raise('x') == 'resolved-app'


def test_resolve_app_or_raise_empty_raises_validation_error():
    # 252, not the unclassified code. Asserting the class AND the code
    # keeps this honest: ``ValidationError`` subclasses ``AmplifyError``,
    # so a bare ``AmplifyError`` assertion would pass either way. Six
    # access-control leaves share this helper, so this is the single
    # site that decides their code for this condition.
    with patch(
        'awscli.customizations.amplifygen3.access_control.utils.'
        'resolve_app_name',
        return_value='',
    ):
        with pytest.raises(ValidationError) as excinfo:
            utils.resolve_app_or_raise(None)
    assert excinfo.value.exit_code == PARAM_VALIDATION_ERROR_RC


# --- value mapping (scope / rule) ---------------------------------------


@pytest.mark.parametrize(
    'cli,wire',
    [
        ('all', 'ALL_DEPLOYMENTS'),
        ('non-active', 'NON_ACTIVE_DEPLOYMENTS'),
    ],
)
def test_map_scope_forward(cli, wire):
    assert utils.map_scope(cli) == wire
    assert utils.reverse_scope(wire) == cli


@pytest.mark.parametrize(
    'cli,wire',
    [
        ('any-authenticated-user', 'ANY_AUTHENTICATED_USER'),
        ('user-claims', 'USER_CLAIMS'),
    ],
)
def test_map_rule_forward(cli, wire):
    assert utils.map_rule(cli) == wire
    assert utils.reverse_rule(wire) == cli


@pytest.mark.parametrize('cli', ['all', 'non-active'])
def test_scope_round_trip(cli):
    assert utils.reverse_scope(utils.map_scope(cli)) == cli


@pytest.mark.parametrize('cli', ['any-authenticated-user', 'user-claims'])
def test_rule_round_trip(cli):
    assert utils.reverse_rule(utils.map_rule(cli)) == cli


def test_map_scope_unknown_raises_and_names_value():
    with pytest.raises(ValidationError) as exc:
        utils.map_scope('ALL')
    assert 'ALL' in str(exc.value)
    assert 'all' in str(exc.value)
    assert 'non-active' in str(exc.value)


def test_map_rule_unknown_raises_and_names_value():
    with pytest.raises(ValidationError) as exc:
        utils.map_rule('bogus')
    assert 'bogus' in str(exc.value)
    assert 'user-claims' in str(exc.value)


def test_reverse_scope_unknown_raises():
    with pytest.raises(ValidationError):
        utils.reverse_scope('NOPE')


def test_reverse_rule_unknown_raises():
    with pytest.raises(ValidationError):
        utils.reverse_rule('NOPE')


def test_operator_map_and_reverse_are_consistent():
    assert utils.OPERATOR_CLI_TO_WIRE == {
        'equals': 'EQUALS',
        'contains': 'CONTAINS',
        'begins-with': 'BEGINS_WITH',
        'ends-with': 'ENDS_WITH',
    }
    for cli, wire in utils.OPERATOR_CLI_TO_WIRE.items():
        assert utils.OPERATOR_WIRE_TO_CLI[wire] == cli


# --- run_multi_env / render_multi_env_results ---------------------------


def _run_multi_env(envs, op):
    """Return the command's exit code and output.

    A failed env ends in :class:`ReportedFailure`, which ``_run_main``
    turns into the exit code, so the code is read off it here.
    """
    out = StringIO()
    with patch(
        'awscli.customizations.amplifygen3.access_control.utils.sys.stdout',
        out,
    ):
        try:
            rc = utils.run_multi_env(envs, op)
        except ReportedFailure as e:
            rc = e.exit_code
    return rc, out.getvalue()


def test_run_multi_env_failure_carries_every_env_error():
    errors = {
        'a': AmplifyResourceNotFoundError('gone'),
        'c': AmplifyThrottledError('slow down'),
    }

    def op(env):
        if env in errors:
            raise errors[env]

    out = StringIO()
    with patch(
        'awscli.customizations.amplifygen3.access_control.utils.sys.stdout',
        out,
    ):
        with pytest.raises(ReportedFailure) as raised:
            utils.run_multi_env(['a', 'b', 'c'], op)
    # Every env's line is out before the failure ends the command.
    assert len(out.getvalue().strip().splitlines()) == 3
    assert raised.value.errors == (errors['a'], errors['c'])
    assert raised.value.exit_code == GENERAL_ERROR_RC


def test_run_multi_env_all_succeed_rc0():
    calls = []
    rc, output = _run_multi_env(['a', 'b', 'c'], calls.append)
    assert rc == 0
    assert calls == ['a', 'b', 'c']
    # One line per env.
    assert len(output.strip().splitlines()) == 3


def test_run_multi_env_one_failure_reports_its_code_and_continues():
    attempted = []

    def op(env):
        attempted.append(env)
        if env == 'b':
            raise AmplifyError('boom on b')

    rc, output = _run_multi_env(['a', 'b', 'c'], op)
    # The single failure's own code, not a code invented for the
    # fan-out.
    assert rc == GENERAL_ERROR_RC
    # Every env is still attempted despite the middle failure.
    assert attempted == ['a', 'b', 'c']
    lines = output.strip().splitlines()
    assert len(lines) == 3
    assert 'boom on b' in output


def test_run_multi_env_single_env_success():
    rc, output = _run_multi_env(['only'], lambda env: None)
    assert rc == 0
    assert len(output.strip().splitlines()) == 1


def test_run_multi_env_all_fail_same_way_reports_that_code():
    def op(env):
        raise AmplifyError(f'fail {env}')

    rc, output = _run_multi_env(['a', 'b'], op)
    assert rc == GENERAL_ERROR_RC
    assert output.count('\u2717') == 2


def test_run_multi_env_single_env_matches_the_single_env_command():
    # The whole point of the aggregate rule: one -e reports what the
    # equivalent standalone command would, not a generic fan-out code.
    def op(env):
        raise AmplifyResourceNotFoundError('no such app')

    rc, _ = _run_multi_env(['prod'], op)
    assert rc == SERVICE_NOT_FOUND_RC


def test_run_multi_env_unanimous_failures_report_the_shared_code():
    def op(env):
        raise AmplifyResourceNotFoundError(f'no such app for {env}')

    rc, _ = _run_multi_env(['a', 'b', 'c'], op)
    assert rc == SERVICE_NOT_FOUND_RC


def test_run_multi_env_mixed_failures_are_unclassified():
    # Half not-found and half throttled is neither, so the honest
    # answer is the unclassified code.
    def op(env):
        if env == 'a':
            raise AmplifyResourceNotFoundError('gone')
        raise AmplifyThrottledError('slow down')

    rc, _ = _run_multi_env(['a', 'b'], op)
    assert rc == GENERAL_ERROR_RC


def test_run_multi_env_a_success_does_not_dilute_the_failure_code():
    def op(env):
        if env == 'ok':
            return
        raise AmplifyResourceNotFoundError('gone')

    rc, _ = _run_multi_env(['ok', 'missing'], op)
    assert rc == SERVICE_NOT_FOUND_RC


def test_render_multi_env_results_one_line_per_env():
    out = StringIO()
    utils.render_multi_env_results(
        [('a', True, None), ('b', False, 'nope')], stream=out
    )
    lines = out.getvalue().splitlines()
    assert len(lines) == 2
    assert lines[0] == '\u2713 a'
    assert lines[1] == '\u2717 b: nope'


# --- repeatable --env argument builder ----------------------------------


def test_build_env_argument_append_semantics():
    import argparse

    arg = utils.build_env_argument()
    parser = argparse.ArgumentParser()
    arg.add_to_parser(parser)

    parsed = parser.parse_args(['--env', 'preview', '--env', 'staging'])
    assert parsed.env == ['preview', 'staging']


def test_build_env_argument_short_alias():
    import argparse

    arg = utils.build_env_argument()
    parser = argparse.ArgumentParser()
    arg.add_to_parser(parser)

    parsed = parser.parse_args(['-e', 'preview', '-e', 'staging'])
    assert parsed.env == ['preview', 'staging']


def test_build_env_argument_single_env_is_one_element_list():
    import argparse

    arg = utils.build_env_argument()
    parser = argparse.ArgumentParser()
    arg.add_to_parser(parser)

    parsed = parser.parse_args(['--env', 'preview'])
    assert parsed.env == ['preview']


def test_build_env_argument_required_flag():
    assert utils.build_env_argument(required=True).required is True
    assert utils.build_env_argument(required=False).required is False


# --- identity provider rendering (moved from identity_provider) ---------

_IDP_OIDC_RESPONSE = {
    'AppName': 'my-app',
    'IdentityProviderName': 'AmplifyAccessControl',
    'Status': 'ACTIVE',
    'IdentityProviderConfig': {
        'Oidc': {
            'IssuerUrl': 'https://issuer.example.com',
            'ClientId': 'client-123',
            'ClientSecret': 'super-secret-value',
            'TokenType': 'ID',
        }
    },
    'CreatedAt': '2025-01-15T10:30:00Z',
    'UpdatedAt': '2025-01-20T14:00:00Z',
}


def _render_idp(response):
    out = StringIO()
    utils.render_identity_provider_detail(response, stream=out)
    return out.getvalue()


def test_render_idp_never_prints_client_secret():
    output = _render_idp(_IDP_OIDC_RESPONSE)
    assert 'super-secret-value' not in output
    assert 'ClientSecret' not in output


def test_render_idp_shows_core_fields():
    output = _render_idp(_IDP_OIDC_RESPONSE)
    assert 'my-app' in output
    assert 'AmplifyAccessControl' in output
    assert 'OIDC' in output
    assert 'ACTIVE' in output
    assert 'https://issuer.example.com' in output
    assert 'client-123' in output


def test_render_idp_indents_the_config_list_under_a_header():
    # Rendered as one flat block the provider's config fields were
    # indistinguishable from the record's own fields.
    output = _render_idp(_IDP_OIDC_RESPONSE)
    assert 'Provider config:' in output
    lines = output.split('\n')
    header = lines.index('Provider config:')
    config = [ln for ln in lines[header + 1 :] if ln.strip()]
    assert config, 'expected at least one config row'
    for line in config:
        assert line.startswith('  '), f'config row not indented: {line!r}'


def test_render_idp_leaves_record_fields_flush_left():
    output = _render_idp(_IDP_OIDC_RESPONSE)
    lines = output.split('\n')
    header = lines.index('Provider config:')
    record = [ln for ln in lines[:header] if ln.strip()]
    for line in record:
        assert not line.startswith(' '), f'record row indented: {line!r}'
    # The identity and the timestamps stay in that top group.
    joined = '\n'.join(record)
    assert 'App name:' in joined
    assert 'CreatedAt' in joined
    assert 'UpdatedAt' in joined


def test_render_idp_formats_its_times():
    with patch(
        'awscli.customizations.amplifygen3.output.format_timestamp',
        side_effect=lambda v: f'<{v}>',
    ):
        output = _render_idp(_IDP_OIDC_RESPONSE)
    # Each label shows its own field: the fixture's two times differ.
    assert re.search(r'(?m)^CreatedAt: +<2025-01-15T10:30:00Z>$', output)
    assert re.search(r'(?m)^UpdatedAt: +<2025-01-20T14:00:00Z>$', output)


def test_detail_formats_its_times():
    with patch(
        'awscli.customizations.amplifygen3.output.format_timestamp',
        side_effect=lambda v: f'<{v}>',
    ):
        output = _detail(_DETAIL)
    # Each label shows its own field: the fixture's two times differ.
    assert re.search(r'(?m)^EnabledAt: +<2025-01-15T10:30:00Z>$', output)
    assert re.search(r'(?m)^UpdatedAt: +<2025-01-20T14:00:00Z>$', output)


def test_detail_labels_the_times_as_their_json_keys():
    output = _detail(_DETAIL)
    assert re.search(r'(?m)^EnabledAt: +\S', output)
    assert re.search(r'(?m)^UpdatedAt: +\S', output)
    assert not re.search(r'(?m)^Enabled: ', output)


def test_detail_labels_are_sentence_case_with_a_colon():
    output = _detail(dict(_DETAIL, StatusReason='ENABLE_FAILED: avp error'))
    rows = output.splitlines()
    assert [row.split(':', 1)[0] for row in rows] == [
        'Environment',
        'Provider',
        'Rule',
        'Scope',
        'Status',
        'Status reason',
        'Rule conditions',
        'EnabledAt',
        'UpdatedAt',
    ]
    # Every value starts in one column, after the longest label.
    assert {len(row) - len(row.split(':', 1)[1].lstrip()) for row in rows} == {
        len('Rule conditions:  '),
    }


def test_render_idp_labels_are_sentence_case_with_a_colon():
    output = _render_idp(_IDP_OIDC_RESPONSE)
    record, config = output.split('\n\nProvider config:\n')
    record_rows = record.splitlines()
    assert [row.split(':', 1)[0] for row in record_rows] == [
        'App name',
        'Provider name',
        'Type',
        'Status',
        'CreatedAt',
        'UpdatedAt',
    ]
    assert {
        len(row) - len(row.split(':', 1)[1].lstrip()) for row in record_rows
    } == {len('Provider name:  ')}
    # The config rows keep the service's field names, with a colon.
    config_rows = config.splitlines()
    assert [row.split(':', 1)[0].strip() for row in config_rows] == [
        'IssuerUrl',
        'ClientId',
        'TokenType',
    ]
    assert {
        len(row) - len(row.split(':', 1)[1].lstrip()) for row in config_rows
    } == {len('  IssuerUrl:  ')}


def test_render_idp_config_rows_use_the_service_field_names():
    # A field the CLI has no fixed position for is still listed, with its
    # service name, like the others.
    response = dict(
        _IDP_OIDC_RESPONSE,
        IdentityProviderConfig={
            'Oidc': dict(
                _IDP_OIDC_RESPONSE['IdentityProviderConfig']['Oidc'],
                PkceMode='S256',
            )
        },
    )
    output = _render_idp(response)
    config = output.split('Provider config:\n', 1)[1].splitlines()
    assert [row.split(':', 1)[0].strip() for row in config] == [
        'IssuerUrl',
        'ClientId',
        'TokenType',
        'PkceMode',
    ]


def test_change_summary_labels_end_with_a_colon():
    out = StringIO()
    utils.render_access_control_change(
        'my-app',
        ['preview'],
        scope='all',
        rule='any-authenticated-user',
        conditions=[{}],
        stream=out,
    )
    labels = [
        line.split()[0]
        for line in out.getvalue().splitlines()[1:]
        if line.startswith('  ') and not line.startswith('   ')
    ]
    assert labels == ['Scope:', 'Rule:', 'Conditions:']


def test_render_idp_config_header_is_separated_by_a_blank_line():
    output = _render_idp(_IDP_OIDC_RESPONSE)
    lines = output.split('\n')
    header = lines.index('Provider config:')
    assert lines[header - 1] == ''


def _render_change(**kwargs):
    out = StringIO()
    utils.render_access_control_change(stream=out, **kwargs)
    return out.getvalue()


def _flat(text):
    """Collapse whitespace so assertions survive the effect wrapping.

    The renderer wraps long effect strings across lines, so a phrase can
    straddle a newline plus the hanging indent; asserting on the raw text
    would be asserting on where the wrap happened to land.
    """
    return ' '.join(text.split())


def test_change_summary_names_app_and_single_environment():
    output = _render_change(
        app_name='my-app',
        envs=['preview'],
        scope='all',
    )
    assert "environment preview of app 'my-app'" in output


def test_change_summary_pluralizes_multiple_environments():
    output = _render_change(
        app_name='my-app',
        envs=['preview', 'production'],
        scope='all',
    )
    assert 'environments preview, production' in output


def test_change_summary_explains_each_scope_value():
    all_out = _flat(_render_change(app_name='a', envs=['e'], scope='all'))
    assert 'including the active deployment' in all_out
    non_active = _flat(
        _render_change(app_name='a', envs=['e'], scope='non-active')
    )
    assert 'which stays public' in non_active


def test_change_summary_explains_each_rule_value():
    any_user = _flat(
        _render_change(
            app_name='a',
            envs=['e'],
            rule='any-authenticated-user',
        )
    )
    assert 'any user who signs in' in any_user
    claims = _flat(
        _render_change(app_name='a', envs=['e'], rule='user-claims')
    )
    assert 'token claims match any one of the conditions' in claims


def test_change_summary_omits_fields_the_user_did_not_pass():
    # An edit only writes what it was given; naming an untouched field
    # would misreport what changed.
    output = _render_change(app_name='a', envs=['e'], scope='all')
    assert 'rule' not in output
    assert 'conditions' not in output


def test_change_summary_counts_conditions_with_pluralization():
    one = _render_change(
        app_name='a',
        envs=['e'],
        conditions=[{'key': 'k'}],
    )
    assert '1 condition' in one
    assert '1 conditions' not in one
    two = _render_change(
        app_name='a',
        envs=['e'],
        conditions=[{'key': 'k'}, {'key': 'j'}],
    )
    assert '2 conditions' in two


def test_change_summary_heads_with_the_caller_supplied_action():
    for action in ('Updating', 'Enabling', 'Disabling'):
        output = _render_change(
            app_name='a',
            envs=['e'],
            action=action,
            scope='all',
        )
        assert output.startswith(f'{action} access control on')


def test_change_summary_writes_each_note_as_its_own_paragraph():
    output = _render_change(
        app_name='a',
        envs=['e'],
        scope='all',
        notes=('First.', 'Second.'),
    )
    assert '\nFirst.\n\nSecond.\n' in output


def test_change_summary_wraps_notes_within_terminal_width():
    output = _render_change(
        app_name='a',
        envs=['e'],
        notes=utils.DISABLE_NOTES,
    )
    for line in output.split('\n'):
        assert len(line) <= 79, f'line too long ({len(line)}): {line!r}'
    flat = _flat(output)
    for note in utils.DISABLE_NOTES:
        assert note in flat


def test_change_summary_heading_ends_in_a_period_when_there_are_no_rows():
    # ``disable`` takes no --scope/--rule, so a colon would introduce
    # nothing.
    output = _render_change(
        app_name='a',
        envs=['e'],
        action='Disabling',
        notes=('Note.',),
    )
    assert output.startswith(
        "Disabling access control on environment e of app 'a'.\n"
    )


def test_change_summary_heading_ends_in_a_colon_when_rows_follow():
    output = _render_change(app_name='a', envs=['e'], scope='all')
    assert "of app 'a':\n" in output


def test_edit_note_says_the_update_is_confirmed_against_the_record():
    assert 'asynchronous' in utils.EDIT_ASYNC_NOTE
    assert (
        'confirmed once the record carries the new values'
        in utils.EDIT_ASYNC_NOTE
    )


def test_enable_note_says_provisioning_is_confirmed():
    assert 'asynchronous' in utils.ENABLE_ASYNC_NOTE
    assert (
        'confirmed once it reaches a terminal state' in utils.ENABLE_ASYNC_NOTE
    )


def test_disable_notes_say_deployments_become_public_and_the_idp_survives():
    joined = ' '.join(utils.DISABLE_NOTES)
    assert 'publicly reachable again' in joined
    assert 'identity provider is left configured' in joined
    # Disable never reads the record back, so the check marks must not be
    # read as proof the removal finished.
    assert 'not confirmed by this command' in joined


def test_describe_identity_provider_names_the_oidc_issuer():
    line = utils.describe_identity_provider(
        {'IdentityProviderConfig': {'Oidc': {'IssuerUrl': 'https://idp'}}}
    )
    assert line == 'Users sign in through OIDC at https://idp.'


def test_describe_identity_provider_names_iam_identity_center():
    line = utils.describe_identity_provider(
        {'IdentityProviderConfig': {'IamIdentityCenter': {'GroupId': 'g'}}}
    )
    assert line == 'Users sign in through IAM_IDENTITY_CENTER.'


def test_describe_identity_provider_is_none_when_unconfigured():
    assert utils.describe_identity_provider({}) is None
    assert utils.describe_identity_provider(None) is None


def test_change_summary_wraps_within_terminal_width():
    # The longest effect string; unwrapped it runs well past 79 columns.
    output = _render_change(
        app_name='my-app',
        envs=['preview'],
        scope='non-active',
        rule='user-claims',
        conditions=[{'key': 'k'}],
    )
    for line in output.split('\n'):
        assert len(line) <= 79, f'line too long ({len(line)}): {line!r}'


def test_change_summary_wrapped_effect_is_indented_past_the_value():
    output = _render_change(
        app_name='my-app',
        envs=['preview'],
        scope='non-active',
    )
    lines = [ln for ln in output.split('\n') if ln.startswith('  ')]
    # The continuation line is blank up to the effect column.
    assert len(lines) >= 2
    continuation = lines[1]
    assert continuation.startswith('    ')
    assert 'non-active' not in continuation


def test_render_idp_omits_the_header_when_there_is_no_config():
    # A team/IDC provider carries an empty config body; a bare header
    # with nothing under it would be worse than no header.
    response = dict(_IDP_OIDC_RESPONSE)
    response['IdentityProviderConfig'] = {'IamIdentityCenter': {}}
    output = _render_idp(response)
    assert 'Provider config:' not in output
    assert 'my-app' in output


def test_render_idp_shows_client_secret_arn_when_present():
    response = dict(_IDP_OIDC_RESPONSE)
    response['IdentityProviderConfig'] = {
        'Oidc': {
            'IssuerUrl': 'https://issuer.example.com',
            'ClientId': 'client-123',
            'ClientSecret': 'super-secret-value',
            'ClientSecretArn': 'arn:aws:secretsmanager:us-east-1:1234:secret:amplify-x',
        }
    }
    output = _render_idp(response)
    assert 'arn:aws:secretsmanager:us-east-1:1234:secret:amplify-x' in output
    assert 'super-secret-value' not in output


def test_render_idp_includes_status_reason_when_present():
    response = dict(_IDP_OIDC_RESPONSE, StatusReason='rolled back: bad issuer')
    output = _render_idp(response)
    assert 'rolled back: bad issuer' in output


def test_render_idp_omits_created_updated_when_absent():
    response = {
        'AppName': 'p',
        'IdentityProviderName': 'n',
        'Status': 'ACTIVE',
    }
    output = _render_idp(response)
    assert 'CreatedAt' not in output
    assert 'UpdatedAt' not in output


def test_render_idp_idc_empty_config():
    response = {
        'AppName': 'p',
        'IdentityProviderName': 'n',
        'Status': 'ACTIVE',
        'IdentityProviderConfig': {'IamIdentityCenter': {}},
    }
    output = _render_idp(response)
    # The IdentityProviderType enum was deleted, so the type is derived from
    # the union member and labelled with the surviving ProviderType value.
    assert 'IAM_IDENTITY_CENTER' in output


def test_scrub_secrets_removes_top_level():
    scrubbed = utils.scrub_secrets({'ClientSecret': 's', 'ClientId': 'c'})
    assert scrubbed == {'ClientId': 'c'}


def test_scrub_secrets_removes_nested_in_union():
    response = {
        'AppName': 'p',
        'IdentityProviderConfig': {
            'Oidc': {'ClientId': 'c', 'ClientSecret': 'leak-me'}
        },
    }
    scrubbed = utils.scrub_secrets(response)
    assert scrubbed['IdentityProviderConfig']['Oidc'] == {'ClientId': 'c'}
    assert 'ClientSecret' not in str(scrubbed)


def test_scrub_secrets_handles_lists():
    scrubbed = utils.scrub_secrets(
        {'items': [{'ClientSecret': 'x', 'k': 1}, {'k': 2}]}
    )
    assert scrubbed == {'items': [{'k': 1}, {'k': 2}]}


def test_scrub_secrets_does_not_mutate_input():
    original = {'ClientSecret': 's', 'ClientId': 'c'}
    utils.scrub_secrets(original)
    assert original == {'ClientSecret': 's', 'ClientId': 'c'}


# --- render_app_access_control_view ---------------------------------


def _render_app_view(idp_response, ac_summaries):
    out = StringIO()
    utils.render_app_access_control_view(
        idp_response, ac_summaries, stream=out
    )
    return out.getvalue()


def test_app_view_not_configured_guidance():
    output = _render_app_view(None, [])
    assert 'No identity provider is configured' in output
    assert 'amplifygen3 access-control edit --type <oidc|team>' in output


def test_app_view_empty_response_treated_as_not_configured():
    output = _render_app_view({}, [])
    assert 'No identity provider is configured' in output


def test_app_view_renders_idp_and_envs_in_cli_spellings():
    summaries = [
        {
            'EnvironmentName': 'preview',
            'Scope': 'ALL_DEPLOYMENTS',
            'Rule': {'AnyAuthenticatedUser': {}},
            'Status': 'ACTIVE',
        },
        {
            'EnvironmentName': 'production',
            'Scope': 'NON_ACTIVE_DEPLOYMENTS',
            'Rule': {
                'UserClaims': [
                    {'Key': 'email', 'Operator': 'CONTAINS', 'Value': '@a.com'}
                ]
            },
            'Status': 'ACTIVE',
        },
    ]
    output = _render_app_view(_IDP_OIDC_RESPONSE, summaries)
    # IdP block rendered.
    assert 'OIDC' in output
    assert 'https://issuer.example.com' in output
    # Scope/rule rendered in CLI spellings, not wire enums.
    assert 'all' in output
    assert 'non-active' in output
    assert 'any-authenticated-user' in output
    assert 'user-claims' in output
    assert 'ONLY_PREVIEW' not in output
    assert 'ANY_AUTHENTICATED_USER' not in output
    assert 'preview' in output
    assert 'production' in output


def test_app_view_never_prints_secret():
    summaries = [
        {
            'EnvironmentName': 'preview',
            'Scope': 'ALL',
            'Rule': 'ANY_AUTHENTICATED_USER',
            'Status': 'ACTIVE',
        },
    ]
    output = _render_app_view(_IDP_OIDC_RESPONSE, summaries)
    assert 'super-secret-value' not in output


def test_app_view_configured_but_no_enabled_envs():
    output = _render_app_view(_IDP_OIDC_RESPONSE, [])
    assert 'Access control enabled on:' in output
    assert 'no environments have access control enabled' in output


def test_app_view_env_block_has_column_headings():
    summaries = [
        {
            'EnvironmentName': 'preview',
            'Scope': 'ALL_DEPLOYMENTS',
            'Rule': {'AnyAuthenticatedUser': {}},
            'Status': 'ENABLED',
        },
    ]
    output = _render_app_view(_IDP_OIDC_RESPONSE, summaries)
    lines = output.split('\n')
    heading = lines.index('Access control enabled on:')
    assert (
        lines[heading + 1]
        == '  ENVIRONMENT  SCOPE  RULE                    STATUS'
    )


def test_app_view_env_rows_align_under_the_headings():
    summaries = [
        {
            'EnvironmentName': 'preview',
            'Scope': 'ALL_DEPLOYMENTS',
            'Rule': {'AnyAuthenticatedUser': {}},
            'Status': 'ENABLED',
        },
        {
            'EnvironmentName': 'production',
            'Scope': 'NON_ACTIVE_DEPLOYMENTS',
            'Rule': {'UserClaims': [{'Key': 'e'}]},
            'Status': 'UPDATING',
        },
    ]
    lines = _render_app_view(_IDP_OIDC_RESPONSE, summaries).split('\n')
    start = lines.index('Access control enabled on:')
    header, *body = lines[start + 1 : start + 1 + len(summaries) + 1]
    # Each value starts at the same offset as its column heading.
    for label in ('ENVIRONMENT', 'SCOPE', 'RULE', 'STATUS'):
        column = header.index(label)
        for row in body:
            assert row[column] != ' ', f'{label} misaligned in {row!r}'


def test_app_view_env_block_drops_the_inline_labels():
    summaries = [
        {
            'EnvironmentName': 'preview',
            'Scope': 'ALL_DEPLOYMENTS',
            'Rule': {'AnyAuthenticatedUser': {}},
            'Status': 'ENABLED',
        },
    ]
    output = _render_app_view(_IDP_OIDC_RESPONSE, summaries)
    # The identity provider block above has its own 'Status:' row; the
    # environment block below its heading has column headings instead.
    env_block = output.split('Access control enabled on:', 1)[1]
    assert 'Scope:' not in env_block
    assert 'Rule:' not in env_block
    assert 'Status:' not in env_block


def test_app_view_omits_headings_when_no_env_is_enabled():
    output = _render_app_view(_IDP_OIDC_RESPONSE, [])
    assert 'STATUS' not in output


def test_app_view_unknown_enum_renders_verbatim():
    summaries = [
        {
            'EnvironmentName': 'weird',
            'Scope': 'FUTURE_SCOPE',
            'Rule': {'FutureRule': {}},
            'Status': 'ACTIVE',
        },
    ]
    # Rendering must not raise on an unrecognized service enum.
    output = _render_app_view(_IDP_OIDC_RESPONSE, summaries)
    assert 'FUTURE_SCOPE' in output
    assert 'FutureRule' in output


# --- Rule union on the read side ------------------------------------------


def test_detail_renders_live_union_body():
    # A GetAccessControl body as the service returns it, with the rule as a
    # union.
    live = {
        'EnvironmentName': 'production',
        'ProviderType': 'OIDC',
        'Rule': {'AnyAuthenticatedUser': {}},
        'Scope': 'NON_ACTIVE_DEPLOYMENTS',
        'Status': 'ENABLED',
    }
    output = _detail(live)
    assert 'any-authenticated-user' in output
    assert 'non-active' in output
    assert 'rule conditions' not in output


def test_reverse_spellings_flattens_user_claims_union():
    conditions = [{'Key': 'email', 'Operator': 'CONTAINS', 'Value': '@a.com'}]
    item = {'Rule': {'UserClaims': conditions}, 'Scope': 'ALL_DEPLOYMENTS'}
    out = utils.reverse_spellings(item)
    # Structured output keeps the flat shape scripts consume, in the CLI
    # vocabulary --rule-conditions accepts (lowercase keys, kebab operator).
    assert out['Rule'] == 'user-claims'
    assert out['RuleConditions'] == [
        {'key': 'email', 'operator': 'contains', 'value': '@a.com'}
    ]
    assert out['Scope'] == 'all'
    # Input is not mutated.
    assert item['Rule'] == {'UserClaims': conditions}


def test_get_conditions_round_trip_into_rule_conditions():
    item = {
        'Rule': {
            'UserClaims': [
                {'Key': 'email', 'Operator': 'ENDS_WITH', 'Value': '@acme.com'}
            ]
        },
        'Scope': 'ALL_DEPLOYMENTS',
    }
    rendered = utils.reverse_spellings(item)['RuleConditions']
    # What get prints parses back unchanged into the wire list.
    assert utils.parse_rule_conditions(json.dumps(rendered)) == [
        {'Key': 'email', 'Operator': 'ENDS_WITH', 'Value': '@acme.com'}
    ]


def test_conditions_render_unknown_operator_verbatim():
    item = {
        'Rule': {
            'UserClaims': [
                {'Key': 'k', 'Operator': 'MATCHES_XB', 'Value': 'v'}
            ]
        },
        'Scope': 'ALL_DEPLOYMENTS',
    }
    assert utils.reverse_spellings(item)['RuleConditions'] == [
        {'key': 'k', 'operator': 'MATCHES_XB', 'value': 'v'}
    ]


def test_reverse_spellings_any_authenticated_user_has_no_conditions():
    out = utils.reverse_spellings(
        {
            'Rule': {'AnyAuthenticatedUser': {}},
            'Scope': 'NON_ACTIVE_DEPLOYMENTS',
        }
    )
    assert out['Rule'] == 'any-authenticated-user'
    assert 'RuleConditions' not in out
    assert out['Scope'] == 'non-active'


# --- confirm_access_control (shared bounded confirm) -------------------


def test_confirm_polls_with_bounded_timeout_and_interval():
    with patch.object(utils, 'wait_for_access_control') as waiter:
        utils.confirm_access_control(object(), 'my-app', 'preview')
    waiter.assert_called_once()
    assert waiter.call_args.args[2] == 'preview'
    assert waiter.call_args.kwargs['timeout'] == utils.CONFIRM_TIMEOUT_SECONDS
    assert (
        waiter.call_args.kwargs['interval']
        == utils.CONFIRM_POLL_INTERVAL_SECONDS
    )


def test_confirm_timeout_reraises_with_actionable_get_message():
    with patch.object(
        utils,
        'wait_for_access_control',
        side_effect=WaitTimeout('orig', last_status='UPDATING'),
    ):
        with pytest.raises(WaitTimeout) as excinfo:
            utils.confirm_access_control(object(), 'my-app', 'preview')
    message = str(excinfo.value)
    assert 'still provisioning' in message
    assert 'access-control get --env preview' in message
    # The original terminal status is preserved for the caller to render.
    assert excinfo.value.last_status == 'UPDATING'


def test_confirm_failure_propagates_unchanged():
    # A real terminal failure (not a timeout) propagates as-is -> the caller
    # reports the env as a failure, not in-progress.
    with patch.object(
        utils,
        'wait_for_access_control',
        side_effect=AmplifyError(
            'access control failed (status UPDATE_FAILED): denied'
        ),
    ):
        with pytest.raises(AmplifyError) as excinfo:
            utils.confirm_access_control(object(), 'my-app', 'preview')
    assert 'UPDATE_FAILED' in str(excinfo.value)
    assert not isinstance(excinfo.value, WaitTimeout)


# --- the edit gates: a pre-update record must not pass as the update -------

_ANY_AUTH = {'AnyAuthenticatedUser': {}}
_CLAIMS = {
    'UserClaims': [
        {'Key': 'email', 'Operator': 'CONTAINS', 'Value': '@amazon.com'},
    ]
}


def _confirm(responses, **kwargs):
    """Run the real waiter over a scripted GetAccessControl sequence.

    The sleeper is injected rather than patched: ``wait_for_status`` captures
    ``_sleep=time.sleep`` as a default at definition time, so patching
    ``time.sleep`` leaves the captured reference intact and the poll interval
    is slept for real.
    """
    api = MagicMock()
    api.get_access_control.side_effect = list(responses)
    kwargs.setdefault('_sleep', lambda *_: None)
    utils.confirm_access_control(api, 'my-app', 'preview', **kwargs)
    return api.get_access_control.call_count


def test_confirm_rejects_the_pre_update_record():
    # Observed live: ~400ms after the accept, GetAccessControl still returned
    # a terminal ENABLED holding the OLD rule, because a rule update runs in
    # an async worker that had not yet published UPDATING. Status alone would
    # have stopped on that first response and printed a check mark.
    reads = [
        {'Status': 'ENABLED', 'Rule': _ANY_AUTH},  # pre-update record
        {'Status': 'UPDATING', 'Rule': _CLAIMS},  # worker published
        {'Status': 'ENABLED', 'Rule': _CLAIMS},  # applied
    ]
    assert _confirm(reads, expected={'Rule': _CLAIMS}) == 3


def test_confirm_accepts_a_resubmission_of_the_current_values():
    # Re-submitting the live rule (a pipeline reapplying desired state) is
    # reported as success on the first read. The record carries what was asked
    # for, which is the honest answer about the end state; waiting for the
    # worker's transient status instead would mean betting on a window the
    # service does not promise, and would hang this case whenever the update
    # is a no-op.
    reads = [{'Status': 'ENABLED', 'Rule': _CLAIMS}]
    assert _confirm(reads, expected={'Rule': _CLAIMS}) == 1


def test_confirm_scope_edit_settles_on_the_first_read():
    # The service applies a scope change synchronously, so the value is
    # already on the record by the time the accept returns.
    reads = [{'Status': 'ENABLED', 'Scope': 'NON_ACTIVE_DEPLOYMENTS'}]
    assert _confirm(reads, expected={'Scope': 'NON_ACTIVE_DEPLOYMENTS'}) == 1


def test_confirm_conditions_match_regardless_of_echo_order():
    submitted = {
        'UserClaims': [
            {'Key': 'email', 'Operator': 'CONTAINS', 'Value': '@amazon.com'},
            {'Key': 'group', 'Operator': 'EQUALS', 'Value': 'admin'},
        ]
    }
    echoed = {'UserClaims': list(reversed(submitted['UserClaims']))}
    reads = [
        {'Status': 'UPDATING', 'Rule': echoed},
        {'Status': 'ENABLED', 'Rule': echoed},
    ]
    assert _confirm(reads, expected={'Rule': submitted}) == 2


def test_confirm_without_gates_is_unchanged_for_enable():
    # enable seeds a row before returning, so its own status is the first thing
    # a poll can see and it needs neither gate.
    with patch.object(utils, 'wait_for_access_control') as waiter:
        utils.confirm_access_control(object(), 'my-app', 'preview')
    assert waiter.call_args.kwargs['success_predicate'] is None
    assert 'prior' not in waiter.call_args.kwargs


# --- attributing UPDATE_FAILED: whose failure is it? -----------------------

_STALE = {
    'Status': 'UPDATE_FAILED',
    'Rule': _ANY_AUTH,
    'StatusReason': 'AVP policy store creation failed',
}


def test_confirm_ignores_a_failure_the_record_already_carried():
    # The service accepts an update while a previous UPDATE_FAILED is
    # still on the record, and the hosting service overlays that status onto
    # every read until the worker replaces it. Honouring it here would report
    # the previous attempt's failure as this edit's.
    reads = [
        _STALE,  # leftover, ours not staged
        {'Status': 'UPDATING', 'Rule': _CLAIMS},  # worker took over
        {'Status': 'ENABLED', 'Rule': _CLAIMS},  # applied
    ]
    assert _confirm(reads, expected={'Rule': _CLAIMS}, prior=_STALE) == 3


def test_confirm_reports_this_updates_failure_after_a_stale_one():
    # Same leftover, but this update then fails for a *different* reason. The
    # verdict is new, so it is ours and must surface.
    fresh = dict(_STALE, StatusReason='AVP policy store limit exceeded')
    reads = [_STALE, {'Status': 'UPDATING', 'Rule': _CLAIMS}, fresh]
    with pytest.raises(AmplifyError) as excinfo:
        _confirm(reads, expected={'Rule': _CLAIMS}, prior=_STALE)
    assert 'limit exceeded' in str(excinfo.value)


def test_confirm_reports_a_failure_when_the_record_was_healthy_before():
    # The common case: nothing was wrong beforehand, so the verdict is ours and
    # is reported the moment it is seen.
    with pytest.raises(AmplifyError) as excinfo:
        _confirm(
            [_STALE],
            expected={'Rule': _CLAIMS},
            prior={'Status': 'ENABLED', 'Rule': _ANY_AUTH},
        )
    assert 'UPDATE_FAILED' in str(excinfo.value)


def test_confirm_reports_a_failure_when_there_was_no_preflight():
    # A pre-flight read that failed leaves prior=None, which must not excuse
    # anything -- the confirm behaves as it would without the gate.
    with pytest.raises(AmplifyError):
        _confirm([_STALE], expected={'Rule': _CLAIMS}, prior=None)


def test_confirm_accepts_values_that_landed_under_a_stale_failure_overlay():
    # A scope change is applied synchronously, so it is on the live row even
    # while a leftover UPDATE_FAILED is overlaid on top of it. The values are
    # ground truth: the change the user asked for is in place.
    reads = [
        {
            'Status': 'UPDATE_FAILED',
            'Scope': 'ALL_DEPLOYMENTS',
            'StatusReason': 'AVP policy store creation failed',
        }
    ]
    assert _confirm(reads, expected={'Scope': 'ALL_DEPLOYMENTS'}) == 1


def test_read_access_control_or_none_swallows_a_failed_preflight():
    # The pre-flight exists only to attribute a verdict, so a throttle or an
    # eventual-consistency miss must not fail the edit.
    api = MagicMock()
    api.get_access_control.side_effect = AmplifyError('throttled')
    assert utils.read_access_control_or_none(api, 'my-app', 'preview') is None
