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
"""Pure assembly of the ``IdentityProviderConfig`` variant body.

This module has no I/O, no argparse, and no command imports. It turns the
discrete ``access-control edit`` OIDC/IDC flags into the wire body the
service expects. The flag -> wire enum tables here are the single
source of truth for the token-type / grant-type / refresh-strategy
vocabulary.
"""

from awscli.customizations.amplifygen3.exceptions import ValidationError

# The wire's ``IdentityProviderName`` is @required and must match
# ``^[a-zA-Z][a-zA-Z0-9_-]*$`` (len 1..64). The flags expose no
# name (the service treats the IdP as an app singleton), so the
# CLI synthesizes this fixed, pattern-valid constant rather than deriving
# it from the app name (whose npmName spelling can start with a digit
# or contain ``.`` and would violate the pattern).
IDENTITY_PROVIDER_NAME = 'AmplifyAccessControl'

# CLI value spellings -> service wire enums (design → Data Models).
TOKEN_TYPE_MAP = {'id': 'ID', 'access': 'ACCESS'}
GRANT_TYPE_MAP = {'code': 'CODE', 'code-with-pkce': 'CODE_WITH_PKCE'}
REFRESH_MAP = {
    'offline-access-scope': 'OFFLINE_ACCESS_SCOPE',
    'no-scope': 'NO_SCOPE',
}


def _parse_kv(pairs):
    """Parse repeatable ``key=value`` options into a dict.

    Each entry is split on the FIRST ``=`` so values may themselves
    contain ``=``. An entry with no ``=`` is rejected with a
    ``ValidationError`` naming the offending token.
    """
    result = {}
    for pair in pairs:
        if '=' not in pair:
            raise ValidationError(
                f"Invalid key=value pair '{pair}': expected the form "
                f"key=value."
            )
        key, value = pair.split('=', 1)
        result[key] = value
    return result


def build_oidc(args, client_secret):
    """Assemble the ``OidcConfig`` body from discrete flags.

    ``client_secret`` is the resolved raw secret value — the caller
    obtains it either from a hidden prompt / piped stdin (``--client-secret``)
    or by resolving ``--client-secret-arn`` via Secrets Manager — because
    the wire's ``OidcConfig.ClientSecret`` is a @required raw string with
    no ARN field. The required triple (``IssuerUrl``/``ClientId``/
    ``ClientSecret``) is always present; each advanced flag adds its
    override key only when set.
    """
    body = {
        'IssuerUrl': args.issuer,
        'ClientId': args.client_id,
        'ClientSecret': client_secret,
    }
    if args.token_type is not None:
        body['TokenType'] = TOKEN_TYPE_MAP[args.token_type]
    if args.token_validation:
        body['TokenValidations'] = list(args.token_validation)
    if args.authorization_endpoint:
        body['AuthorizationEndpoint'] = args.authorization_endpoint
    if args.token_endpoint:
        body['TokenEndpoint'] = args.token_endpoint
    if args.grant_type is not None:
        body['GrantType'] = GRANT_TYPE_MAP[args.grant_type]
    if args.refresh_token_strategy is not None:
        body['RefreshTokenStrategy'] = REFRESH_MAP[args.refresh_token_strategy]
    if args.authorize_request_param:
        body['AuthorizeRequestParams'] = _parse_kv(
            args.authorize_request_param
        )
    if args.token_request_param:
        body['TokenRequestParams'] = _parse_kv(args.token_request_param)
    return body


def build_idc(args):
    """Assemble the ``IdcConfig`` body from discrete flags.

    Both fields are optional: an omitted ``--instance-arn`` defaults to
    the account's IDC instance server-side, and ``--group-id`` is only
    added when supplied.
    """
    body = {}
    if args.instance_arn:
        body['InstanceArn'] = args.instance_arn
    if args.group_id:
        body['GroupId'] = args.group_id
    return body
