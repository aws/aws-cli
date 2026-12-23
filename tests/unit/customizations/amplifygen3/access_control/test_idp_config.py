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
import re
from types import SimpleNamespace

import pytest

from awscli.customizations.amplifygen3.access_control import idp_config
from awscli.customizations.amplifygen3.exceptions import ValidationError


def _oidc_args(**overrides):
    """Build a parsed-args-like object with all OIDC flags unset.

    Mirrors the shape ``EditCommand`` hands to ``build_oidc`` after
    argparse: the required triple plus every advanced flag defaulting to
    ``None`` / empty so ``overrides`` isolates one behavior at a time.
    """
    defaults = {
        'issuer': 'https://login.example.com',
        'client_id': '0oaabc123',
        'token_type': None,
        'token_validation': None,
        'authorization_endpoint': None,
        'token_endpoint': None,
        'grant_type': None,
        'refresh_token_strategy': None,
        'authorize_request_param': None,
        'token_request_param': None,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _idc_args(**overrides):
    defaults = {'instance_arn': None, 'group_id': None}
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


# --- constant / name pattern --------------------------------------------


def test_identity_provider_name_matches_wire_pattern():
    assert idp_config.IDENTITY_PROVIDER_NAME == 'AmplifyAccessControl'
    assert re.match(
        r'^[a-zA-Z][a-zA-Z0-9_-]*$', idp_config.IDENTITY_PROVIDER_NAME
    )
    assert 1 <= len(idp_config.IDENTITY_PROVIDER_NAME) <= 64


# --- enum maps are the single source of truth ---------------------------


def test_enum_maps_match_design():
    assert idp_config.TOKEN_TYPE_MAP == {'id': 'ID', 'access': 'ACCESS'}
    assert idp_config.GRANT_TYPE_MAP == {
        'code': 'CODE',
        'code-with-pkce': 'CODE_WITH_PKCE',
    }
    assert idp_config.REFRESH_MAP == {
        'offline-access-scope': 'OFFLINE_ACCESS_SCOPE',
        'no-scope': 'NO_SCOPE',
    }


# --- OIDC required fields ------------------------------------------------


def test_build_oidc_always_includes_required_triple():
    body = idp_config.build_oidc(_oidc_args(), 'resolved-secret')
    assert body['IssuerUrl'] == 'https://login.example.com'
    assert body['ClientId'] == '0oaabc123'
    assert body['ClientSecret'] == 'resolved-secret'


def test_build_oidc_happy_path_sends_no_advanced_keys():
    body = idp_config.build_oidc(_oidc_args(), 'resolved-secret')
    assert set(body) == {'IssuerUrl', 'ClientId', 'ClientSecret'}


def test_build_oidc_uses_resolved_secret_value_not_arn():
    # The wire ClientSecret is the resolved raw value, not the ARN.
    body = idp_config.build_oidc(_oidc_args(), 'the-raw-value')
    assert body['ClientSecret'] == 'the-raw-value'


# --- per-flag key/enum mapping ------------------------------------------


@pytest.mark.parametrize('cli,wire', [('id', 'ID'), ('access', 'ACCESS')])
def test_build_oidc_token_type_maps_to_wire_enum(cli, wire):
    body = idp_config.build_oidc(_oidc_args(token_type=cli), 's')
    assert body['TokenType'] == wire


@pytest.mark.parametrize(
    'cli,wire',
    [
        ('code', 'CODE'),
        ('code-with-pkce', 'CODE_WITH_PKCE'),
    ],
)
def test_build_oidc_grant_type_maps_to_wire_enum(cli, wire):
    body = idp_config.build_oidc(_oidc_args(grant_type=cli), 's')
    assert body['GrantType'] == wire


@pytest.mark.parametrize(
    'cli,wire',
    [
        ('offline-access-scope', 'OFFLINE_ACCESS_SCOPE'),
        ('no-scope', 'NO_SCOPE'),
    ],
)
def test_build_oidc_refresh_strategy_maps_to_wire_enum(cli, wire):
    body = idp_config.build_oidc(_oidc_args(refresh_token_strategy=cli), 's')
    assert body['RefreshTokenStrategy'] == wire


def test_build_oidc_endpoints_passed_through():
    body = idp_config.build_oidc(
        _oidc_args(
            authorization_endpoint='https://a.example.com/authorize',
            token_endpoint='https://a.example.com/token',
        ),
        's',
    )
    assert body['AuthorizationEndpoint'] == 'https://a.example.com/authorize'
    assert body['TokenEndpoint'] == 'https://a.example.com/token'


def test_build_oidc_token_validations_passed_through_as_list():
    body = idp_config.build_oidc(
        _oidc_args(token_validation=['aud=my-api', 'iss=trusted']), 's'
    )
    assert body['TokenValidations'] == ['aud=my-api', 'iss=trusted']


# --- omitted flags send no key ------------------------------------------


def test_build_oidc_omitted_flags_send_no_key():
    body = idp_config.build_oidc(_oidc_args(), 's')
    for key in (
        'TokenType',
        'TokenValidations',
        'AuthorizationEndpoint',
        'TokenEndpoint',
        'GrantType',
        'RefreshTokenStrategy',
        'AuthorizeRequestParams',
        'TokenRequestParams',
    ):
        assert key not in body


def test_build_oidc_empty_repeatable_flags_send_no_key():
    # Empty lists behave like "unset" -> no override key.
    body = idp_config.build_oidc(
        _oidc_args(
            token_validation=[],
            authorize_request_param=[],
            token_request_param=[],
        ),
        's',
    )
    assert 'TokenValidations' not in body
    assert 'AuthorizeRequestParams' not in body
    assert 'TokenRequestParams' not in body


# --- key=value parse + rejection ----------------------------------------


def test_build_oidc_authorize_request_params_parsed_to_map():
    body = idp_config.build_oidc(
        _oidc_args(
            authorize_request_param=[
                'prompt=select_account',
                'audience=my-api',
            ]
        ),
        's',
    )
    assert body['AuthorizeRequestParams'] == {
        'prompt': 'select_account',
        'audience': 'my-api',
    }


def test_build_oidc_token_request_params_parsed_to_map():
    body = idp_config.build_oidc(
        _oidc_args(token_request_param=['resource=urn:api']), 's'
    )
    assert body['TokenRequestParams'] == {'resource': 'urn:api'}


def test_parse_kv_splits_on_first_equals_only():
    assert idp_config._parse_kv(['k=a=b=c']) == {'k': 'a=b=c'}


def test_parse_kv_rejects_missing_equals_and_names_token():
    with pytest.raises(ValidationError) as exc:
        idp_config._parse_kv(['prompt=ok', 'bogus'])
    assert 'bogus' in str(exc.value)


def test_build_oidc_rejects_param_missing_equals():
    with pytest.raises(ValidationError) as exc:
        idp_config.build_oidc(
            _oidc_args(authorize_request_param=['noequals']), 's'
        )
    assert 'noequals' in str(exc.value)


# --- IDC optional fields -------------------------------------------------


def test_build_idc_empty_when_nothing_set():
    assert idp_config.build_idc(_idc_args()) == {}


def test_build_idc_includes_instance_arn_when_set():
    body = idp_config.build_idc(
        _idc_args(instance_arn='arn:aws:sso:::instance/ssoins-123')
    )
    assert body == {'InstanceArn': 'arn:aws:sso:::instance/ssoins-123'}


def test_build_idc_includes_group_id_when_set():
    body = idp_config.build_idc(_idc_args(group_id='group-uuid'))
    assert body == {'GroupId': 'group-uuid'}


def test_build_idc_includes_both_when_set():
    body = idp_config.build_idc(
        _idc_args(instance_arn='arn:aws:sso:::instance/x', group_id='g')
    )
    assert body == {'InstanceArn': 'arn:aws:sso:::instance/x', 'GroupId': 'g'}
