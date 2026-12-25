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
"""Amplify service API client.

Backed by a botocore client created from the service model at
awscli/botocore/data/amplifygen3/2025-09-18/service-2.json.

The public interface (method signatures and exception types) is
unchanged from the original hand-rolled REST client so all callers
continue to work without modification.
"""

import argparse
import logging
import os

import urllib3
from botocore.endpoint import DEFAULT_TIMEOUT
from botocore.exceptions import BotoCoreError, ClientError, NoRegionError

import awscli.botocore as _botocore
from awscli.botocore.utils import get_environ_proxies
from awscli.customizations.amplifygen3.exit_codes import (
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.customizations.amplifygen3.exceptions import (
    AuthError,
    GitConnectionError,
    GitLabConnectionError,
    AmplifyError,
    AmplifyQuotaExceededError,
    AmplifyResourceConflictError,
    AmplifyResourceNotFoundError,
    AmplifyServiceError,
    ValidationError,
    translate_client_error,
    translate_connection_error,
    translate_urllib3_error,
    InternalCLIError,
    UnexpectedResponseError,
)

from awscli.customizations.amplifygen3.constants import (
    CONSOLE_PATH_PREFIX,
    CONSOLE_URL_HOST,
)
from awscli.customizations.utils import create_client_from_parsed_globals
from awscli.customizations.amplifygen3.clients import create_aux_client
from awscli.customizations.amplifygen3.framework import (
    DEFAULT_OUTPUT_DIRECTORY,
)

# botocore service name for the Amplify service. This is the
# model's ``serviceId`` / data directory name
# (``awscli/botocore/data/amplifygen3``) -- NOT the ``aws amplifygen3``
# command name or the endpoint prefix.
SERVICE_NAME = 'amplifygen3'

# The region an STS client uses when the user has configured none.
_STS_FALLBACK_REGION = 'us-east-1'

NO_REGION_MESSAGE = 'No AWS region is configured.'
NO_REGION_HINT = (
    'Pass --region, set AWS_REGION or AWS_DEFAULT_REGION, or set a region in '
    'your profile (aws configure).'
)


def configured_region(session, parsed_globals=None):
    """The region the user configured: ``--region``, else ``AWS_REGION`` /
    ``AWS_DEFAULT_REGION``, else the profile's -- what every AWS CLI service
    uses, and where the service and the resources named by ARN are.

    Raises :class:`ValidationError` when none is set, rather than guessing one.
    """
    region = getattr(parsed_globals, 'region', None) or (
        session.get_config_variable('region') if session is not None else None
    )
    if not region:
        raise ValidationError(NO_REGION_MESSAGE, hint=NO_REGION_HINT)
    return region


# Region for the wafv2 client behind ``app edit --firewall-web-acl``.
# Amplify serves through CloudFront, so the firewall is a global
# (CloudFront-scope) web ACL, and WAF serves global scope only from
# us-east-1. Fixed: it is a property of WAF's global scope, and the app
# region (us-east-2, say) is rejected --
# ``WAFInvalidParameterException``, reported against RESOURCE_ARN even
# though the region is what is wrong.
WAF_REGION = 'us-east-1'


def resolve_sts_region(session):
    """Return the region to use when creating an STS client for
    credential/account-id checks.

    Always passing an explicit ``region_name`` to ``create_client``
    matters here: leaving it unset lets botocore fall through to its
    region-provider chain, which can include a slow network lookup on
    hosts where that lookup doesn't resolve quickly. Supplying any
    region up front -- the session's configured one, or
    :data:`_STS_FALLBACK_REGION` -- avoids that chain entirely. STS
    validates credentials and resolves the account ID the same way
    regardless of which region is passed, so the exact value only
    determines which partition's STS endpoint is contacted, which is
    why the session's own configured region is preferred. With none
    configured the Amplify call that follows reports the missing region.
    """
    return session.get_config_variable('region') or _STS_FALLBACK_REGION


def resolve_account_id(session, parsed_globals=None):
    """Resolve the AWS account ID via STS ``GetCallerIdentity``.

    Raises :class:`AmplifyError` on a failed call or a missing ``Account``
    field; the messages don't mention credentials because every caller runs
    ``validate_aws_credentials`` first, so anything reaching here is
    transient. Only botocore errors are wrapped; others propagate.

    Shared by the ``iam``, ``var``, and integration callers; lives here next
    to :func:`resolve_sts_region` so none of them import across packages.
    """
    try:
        sts = create_aux_client(
            session,
            'sts',
            parsed_globals,
            region_name=resolve_sts_region(session),
        )
        account = sts.get_caller_identity().get('Account', '')
    except (BotoCoreError, ClientError) as e:
        raise AmplifyError(
            'Could not resolve AWS account ID: the call to AWS STS failed.',
            hint='Retry the command.',
        ) from e
    if not account:
        raise UnexpectedResponseError(
            'Could not resolve AWS account ID: the response did not '
            'include one.',
            hint='Retry the command.',
        )
    return account


def console_url_host(region):
    """The console's origin for ``region``, the one the command runs in: the app,
    its deployments and the git connect page are in that region's console."""
    return CONSOLE_URL_HOST.format(region=region)


def git_connect_url(provider, region):
    """The console page that connects a git ``provider`` account, in ``region``."""
    return (
        f"{console_url_host(region)}/{CONSOLE_PATH_PREFIX}/create"
        f"?provider={provider}&region={region}&source=git"
    )


def git_authorization_redirect_url(region):
    """Where the browser lands after the user authorizes a git account through
    StartAuthorizationFlow. The service accepts only https URLs on AWS console
    domains, so the CLI cannot receive the redirect itself. The console home
    page, in ``region``, is a neutral place to land."""
    return f"{console_url_host(region)}/{CONSOLE_PATH_PREFIX}/home"


# Wire code ListGitBranches returns when the stored connection for the
# requested owner cannot reach the repository.
_GIT_CONNECTION_DISCONNECTED_CODE = 'GitConnectionDisconnectedException'

# The two git failures CreateApp and UpdateApp report. They set
# GitConnectionError.code, so a command can word its guidance for the
# case it hit (see git.raise_git_access_error).
#
# GIT_REPOSITORY_ACCESS_DENIED: an account is connected for the
# repository's owner, but it can't reach the repository. For GitHub this
# includes an AWS Amplify GitHub App that is installed but not given this
# repository. The service also answers this way for a repository that
# doesn't exist.
GIT_REPOSITORY_ACCESS_DENIED = 'GIT_REPOSITORY_ACCESS_DENIED'
# GIT_ACCOUNT_NOT_CONNECTED: no account is connected for the owner.
GIT_ACCOUNT_NOT_CONNECTED = 'GIT_ACCOUNT_NOT_CONNECTED'

# The failures have no dedicated wire code. The service raises
# AccessDeniedException carrying AppErrorMessages.GIT_REPO_ACCESS_DENIED,
# and ValidationException carrying GIT_CONNECTION_NOT_FOUND, so matching
# the message is the only way to tell them apart. Replace this with a code
# check once the service exposes one.
_GIT_FAILURE_MESSAGE_FRAGMENTS = (
    (
        GIT_REPOSITORY_ACCESS_DENIED,
        ('does not exist or we do not have permissions',),
    ),
    (
        GIT_ACCOUNT_NOT_CONNECTED,
        (
            'git account is not connected',
            'check the app in your account',
            'unable to connect to',
        ),
    ),
)

# The wording used when a caller does not replace it with guidance for
# the provider. app create and app edit always replace it.
_GIT_FAILURE_MESSAGES = {
    GIT_REPOSITORY_ACCESS_DENIED: (
        "Amplify can't access the repository. Check that the repository "
        'URL is correct and that the connected Git account can access it.'
    ),
    GIT_ACCOUNT_NOT_CONNECTED: (
        'The Git account that owns the repository is not connected to '
        'Amplify. Connect it and try again.'
    ),
}

# EnvironmentRolePermissionMode wire enum. SCOPED is the service
# default when the field is omitted.
ROLE_PERMISSIONS_MODES = ('SCOPED', 'FULL')

# The environment types CreateApp must supply a configuration for. The
# model constrains DefaultEnvironmentsConfiguration to min: 2, max: 2 --
# one entry per built-in environment type. CUSTOM is also an
# EnvironmentType value, but custom environments are provisioned later
# through CreateEnvironment and carry their own role, so they never
# appear here.
ENVIRONMENT_ROLE_TYPES = ('PRODUCTION', 'PREVIEW')

_REQUIRED_ENVIRONMENT_ROLE_COUNT = len(ENVIRONMENT_ROLE_TYPES)

# Outcome values from the AcceptForkPullRequestDeploymentOutcome enum.
# Modeled as an enum so future
# outcomes (e.g., refreshed-after-expiry, superseded-by-newer-commit)
# can be added compatibly.
# The most deployments the service returns in one ListDeployments* response.
DEPLOYMENTS_PAGE_LIMIT = 50

FORK_PR_OUTCOME_ACCEPTED = 'ACCEPTED'
FORK_PR_OUTCOME_ALREADY_ACCEPTED = 'ALREADY_ACCEPTED'

#: Internal identity-provider token -> ``IdentityProviderConfig`` union
#: member. The CLI token and the wire member are different strings
#: (``oidc`` -> ``Oidc``, ``idc`` -> ``IamIdentityCenter``), so the mapping
#: is explicit.
#:
#: The keys are the internal tokens, not the user-facing ``--type`` values:
#: ``access-control edit`` accepts ``oidc`` / ``team`` and maps ``team`` to
#: ``idc`` before reaching this layer.
IDP_TYPE_TO_WIRE_MEMBER = {
    'oidc': 'Oidc',
    'idc': 'IamIdentityCenter',
}

#: Reverse of :data:`IDP_TYPE_TO_WIRE_MEMBER`, for resolving which variant
#: a response carries. ``GetIdentityProviderConfig`` returns no ``Type``
#: discriminator, so the union member present IS the type.
IDP_WIRE_MEMBER_TO_TYPE = {
    member: token for token, member in IDP_TYPE_TO_WIRE_MEMBER.items()
}

#: ``AccessControlRule`` is a tagged union on the wire; the member present IS
#: the rule kind. The CLI keeps its flat vocabulary (``ANY_AUTHENTICATED_USER``
#: / ``USER_CLAIMS`` + a conditions list) internally and translates here.
RULE_MEMBER_ANY_AUTHENTICATED_USER = 'AnyAuthenticatedUser'
RULE_MEMBER_USER_CLAIMS = 'UserClaims'

RULE_TYPE_TO_WIRE_MEMBER = {
    'ANY_AUTHENTICATED_USER': RULE_MEMBER_ANY_AUTHENTICATED_USER,
    'USER_CLAIMS': RULE_MEMBER_USER_CLAIMS,
}

RULE_WIRE_MEMBER_TO_TYPE = {
    member: token for token, member in RULE_TYPE_TO_WIRE_MEMBER.items()
}


def build_access_control_rule(rule, rule_conditions):
    """Flat ``(rule, conditions)`` -> wire ``AccessControlRule`` union.

    Returns ``None`` when neither is given so the caller omits ``Rule``.
    """
    if rule is None and not rule_conditions:
        return None
    if rule is None:
        # Conditions with no explicit rule select UserClaims -- the only
        # variant that carries them. The empty case is handled above, so
        # the list here is non-empty. The service rejects this if the env is
        # not on a user-claims rule, which is the right outcome.
        return {RULE_MEMBER_USER_CLAIMS: rule_conditions}
    member = RULE_TYPE_TO_WIRE_MEMBER.get(rule)
    if member is None:
        raise ValidationError(f"Unknown access control rule '{rule}'.")
    if member == RULE_MEMBER_USER_CLAIMS:
        if not rule_conditions:
            raise ValidationError(
                'A USER_CLAIMS rule requires at least one rule condition.'
            )
        return {member: rule_conditions}
    if rule_conditions:
        raise ValidationError(
            f"Rule conditions are only valid for a USER_CLAIMS rule, "
            f"not '{rule}'."
        )
    return {member: {}}


def split_access_control_rule(rule_union):
    """Wire ``AccessControlRule`` union -> flat ``(rule, conditions)``.

    Unknown members pass through as the rule so rendering degrades to the
    raw name instead of crashing. Absent/empty -> ``(None, None)``.
    """
    if not rule_union or not isinstance(rule_union, dict):
        return None, None
    member, payload = next(iter(rule_union.items()))
    rule = RULE_WIRE_MEMBER_TO_TYPE.get(member, member)
    conditions = payload if member == RULE_MEMBER_USER_CLAIMS else None
    return rule, conditions


ROLE_PERMISSIONS_MODE_HELP = (
    "How much of its IAM role your app can use: 'scoped' (the "
    "default) or 'full'. 'scoped' limits the role to what the app's "
    "integrations need. 'full' gives the app every permission "
    'attached to the role; use it for custom integrations, or when '
    'the scoped policy would be longer than the 2,048-character '
    'limit AWS sets for it.'
)

LOG = logging.getLogger(__name__)


class _Unset:
    """Sentinel type distinguishing "omit" from an explicit value.

    Used for request fields where omitting the field (leave unchanged)
    must be distinguishable from sending an empty string (remove).
    """

    def __repr__(self):
        return 'UNSET'


# Module-level sentinel for "argument not supplied". Distinct from ``None``
# and ``''`` so callers can pass ``''`` to mean "remove" while omission
# means "leave unchanged".
UNSET = _Unset()


class PermissionModeValidationError(ValidationError):
    """Invalid ``--role-permissions-mode`` value.

    Raised while normalising the flag, before any service call, so this
    is a rejected command line rather than a rejected request. That is
    the CLI-wide ``PARAM_VALIDATION_ERROR_RC``, not the service-side
    code its ``ValidationError`` parent carries.
    """

    exit_code = PARAM_VALIDATION_ERROR_RC


def normalize_role_permissions_mode(value):
    """Normalize an ``--role-permissions-mode`` flag value.

    Accepts either case (``full`` → ``FULL``) and returns ``None``
    unchanged so callers can omit the field from the request entirely.
    """
    if value is None:
        return None
    normalized = value.strip().upper()
    if normalized not in ROLE_PERMISSIONS_MODES:
        raise PermissionModeValidationError(
            '--role-permissions-mode must be SCOPED or FULL.'
        )
    return normalized


def _delivery_status(sampling_rate):
    """Map a log sampling rate onto the wire status enum.

    Every log-delivery destination gates on a ``Status`` enum:
    ``CloudWatchLogsDeliveryConfigRequest`` and
    ``S3DeliveryConfigRequest`` for access logs, and their ``Waf*`` and
    ``Database*`` counterparts for firewall and database logs. Every
    family is spelled the same way, so one helper covers them all. The
    enums are declared per feature (``CloudWatchLogsDeliveryStatus``,
    ``S3DeliveryStatus``, ``WafS3DeliveryStatus``, ...) so they can
    diverge later, but today they share the ENABLED/DISABLED values.

    A rate of 0 means "stop delivering", so it maps to ``DISABLED``
    rather than leaving the destination enabled at 0%.
    """
    return 'DISABLED' if sampling_rate == 0 else 'ENABLED'


def check_deployment_environment(
    deployment, app_name, environment, deployment_id
):
    """Raise ``AmplifyResourceNotFoundError`` (RC 249) when ``deployment``,
    a ``GetDeployment`` response, belongs to another environment.

    ``GetDeployment`` looks a deployment up by app and id, so it answers for
    another environment's id under this environment's path too. Its
    ``EnvironmentName`` names the environment the deployment belongs to; a
    response without one is accepted.

    Only for an id the user supplied. A deployment an alias serves is read
    with ``get_deployment`` alone, since an earlier promote may have left an
    environment serving another environment's build.
    """
    owner = (deployment or {}).get('EnvironmentName')
    if owner and owner != environment:
        raise AmplifyResourceNotFoundError(
            f"Deployment '{deployment_id}' was not found in environment "
            f"'{environment}' of app '{app_name}'. It is a deployment of "
            f"environment '{owner}'.",
            hint=(
                "Find IDs with 'aws amplifygen3 deployment list "
                f"--env {owner}'."
            ),
        )


def _attach_bucket_arn(log_config, bucket_arn, bucket_kwarg, needs_kwarg):
    """Set ``BucketArn`` on ``log_config['S3Config']`` when a bucket is
    given. Every S3 delivery shape requires ``Status``, so the bucket can
    only ride on a destination the call already sends; a bucket without
    one is a caller bug and raises rather than being dropped.
    """
    if bucket_arn is None:
        return
    if 'S3Config' not in log_config:
        raise InternalCLIError(
            f'{bucket_kwarg} requires {needs_kwarg} to be supplied '
            'alongside it.',
        )
    log_config['S3Config']['BucketArn'] = bucket_arn


def _git_source_config(repository_url, production_branch=None, owner=None):
    """Build the ``SourceConfig`` git union member for a repository URL.

    ``AppSourceConfigRequest`` is a union of ``GitHubSource`` and
    ``GitLabSource``. The provider matters: it selects which union member is
    sent, and the two shapes carry different ``Owner`` contracts.

    ``ProductionBranch`` is CreateApp-only: the CreateApp git members
    require it, and the UpdateApp ones (``AppUpdateGitHubSourceRequest`` /
    ``AppUpdateGitLabSourceRequest``) don't declare it. So it is sent only
    when *production_branch* is given, and update_app never gives it.

    * ``AppGitLabSourceRequest`` **requires** ``Owner``. GitLab has no
      equivalent of the Amplify GitHub App, so the connected account has
      to be named on every request.
    * ``AppGitHubSourceRequest`` does not declare ``Owner`` at all,
      because GitHub authorizes through the Amplify GitHub App.

    Sending ``Owner`` to GitHub, or omitting it for GitLab, is a
    botocore parameter-validation failure. Both are checked here so the
    error names the flag the user actually passed instead of surfacing a
    shape name. This mirrors the rule the CLI already applied before the
    model enforced it: ``app create`` resolves an owner only for
    GitLab URLs and warns that ``--git-owner`` is inert elsewhere.
    """
    # Deferred import: git.py imports the console URL builders from this module,
    # so importing it at module scope would close an import cycle.
    from awscli.customizations.amplifygen3.git import is_gitlab_url

    body = {'RepositoryUrl': repository_url}
    if production_branch is not None:
        body['ProductionBranch'] = production_branch
    if is_gitlab_url(repository_url):
        if not owner:
            raise ValidationError(
                'A GitLab repository requires an owner. Pass --git-owner '
                '<account> with the connected GitLab account.'
            )
        body['Owner'] = owner
        return {'GitLabSource': body}
    return {'GitHubSource': body}


def _git_connection_error(error):
    """Return a GitConnectionError for a CreateApp/UpdateApp *error*, or None.

    None when *error* is not one of the two git failures. The new error's
    ``code`` is GIT_REPOSITORY_ACCESS_DENIED or GIT_ACCOUNT_NOT_CONNECTED.
    It keeps the request id for structured error output but not the
    wire code, so its
    exit code stays CONFIGURATION_ERROR_RC.
    """
    message = str(error).lower()
    for code, fragments in _GIT_FAILURE_MESSAGE_FRAGMENTS:
        if any(fragment in message for fragment in fragments):
            return GitConnectionError(
                _GIT_FAILURE_MESSAGES[code],
                code=code,
                request_id=getattr(error, 'request_id', None),
            )
    return None


def _error_code(error):
    """Extract the error code from a translated error or ``ClientError``.

    Accepts both so the ``except`` bodies in this module read the same
    whether the error came through :class:`_TranslatingClient` (the
    normal path) or straight from botocore.
    """
    wire_code = getattr(error, 'wire_code', None)
    if wire_code is not None:
        return wire_code
    return error.response['Error'].get('Code', '')


class _TranslatingOperation:
    """A single client operation that translates its wire errors.

    Callable like the operation it wraps; every other attribute access
    forwards to it, so the wrapper is indistinguishable from the real
    operation to anything that introspects it.
    """

    def __init__(self, operation):
        object.__setattr__(self, '_operation', operation)

    def __call__(self, *args, **kwargs):
        try:
            return self._operation(*args, **kwargs)
        except ClientError as e:
            raise translate_client_error(e) from e
        except BotoCoreError as e:
            # A transport failure, which is disjoint from ClientError:
            # no response came back, so there is no wire code to read.
            translated = translate_connection_error(e)
            if translated is None:
                # A BotoCoreError that is not a transport failure (e.g.
                # a parameter the model rejects). Not ours to relabel.
                raise
            raise translated from e

    def __getattr__(self, name):
        return getattr(self._operation, name)

    def __setattr__(self, name, value):
        setattr(self._operation, name, value)

    def __repr__(self):
        return f'<translating {self._operation!r}>'


class _TranslatingClient:
    """Wraps a botocore client so wire errors arrive as ``AmplifyError``.

    Every operation is proxied; a ``ClientError`` raised by the
    underlying client is converted through
    :func:`translate_client_error`, which picks the right
    ``AmplifyError`` subclass and carries the message, retryability,
    request id, wire code and HTTP status.

    This means an operation with no ``except`` block of its own still
    produces a proper envelope instead of letting a raw ``ClientError``
    escape to the top-level handler as a traceback, and the handlers
    that do exist only have to add resource-specific wording rather
    than repeat the translation.

    The wrapper aims to be indistinguishable from the client it wraps:
    non-callable attributes (``meta``, ``exceptions``, ``waiter_names``)
    pass straight through, callables come back as
    :class:`_TranslatingOperation` which forwards its own attributes,
    and assignment is forwarded to the wrapped client so replacing an
    operation cannot accidentally shadow the translation on the wrapper.
    Wrappers are built per access rather than memoised, so a replaced
    operation is always picked up.
    """

    def __init__(self, client):
        # Bypass our own __setattr__, which forwards to the wrapped client.
        object.__setattr__(self, '_wrapped', client)

    def __getattr__(self, name):
        attr = getattr(self._wrapped, name)
        if not callable(attr):
            return attr
        return _TranslatingOperation(attr)

    def __setattr__(self, name, value):
        setattr(self._wrapped, name, value)


def _presigned_timeout(parsed_globals, name, default):
    """The presigned upload's timeout for ``name`` (``connect_timeout`` or
    ``read_timeout``): the global flag's value, or ``default``.

    The CLI resolves both flags before any command runs: an omitted flag
    becomes botocore's ``DEFAULT_TIMEOUT``, and ``0`` becomes ``None``,
    meaning no timeout. So ``None`` passes through as no timeout, and
    ``DEFAULT_TIMEOUT`` is read as "not passed". An explicit value equal to
    it cannot be told apart from an omitted flag, so it gets ``default``
    too.
    """
    value = getattr(parsed_globals, name, DEFAULT_TIMEOUT)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if value == DEFAULT_TIMEOUT:
        return default
    return value


class AmplifyApiClient:
    """Botocore-backed client for the Amplify service.

    Each operation delegates to the botocore client created from the
    service model. The client is wrapped in
    :class:`_TranslatingClient`, so a wire error surfaces as the
    matching ``AmplifyError`` subclass with its envelope already
    populated; the ``except AmplifyError`` blocks below only add
    resource-specific wording on top.
    """

    def __init__(
        self,
        session,
        region_name=None,
        endpoint_url=None,
        parsed_globals=None,
    ):
        self._session = session
        # The global TLS verification options all arrive collapsed into
        # ``parsed_globals.verify_ssl`` (see
        # :func:`awscli.customizations.globalargs.resolve_verify_ssl`), so
        # that one attribute carries either ``False``, a CA bundle path, or
        # ``None``. Kept on the instance for the presigned upload pool,
        # which does not go through botocore and so cannot inherit it.
        self._verify = getattr(parsed_globals, 'verify_ssl', None)
        # The region and endpoint are the standard ones: the user's configured
        # region (--region, AWS_REGION, the profile) and the endpoint the
        # service's rule set derives from it, unless one is named -- by
        # --endpoint-url or AWS_ENDPOINT_URL_AMPLIFYGEN3. They are passed on
        # only when given, so botocore resolves the rest itself.
        overrides = {
            name: value
            for name, value in (
                ('region_name', region_name),
                ('endpoint_url', endpoint_url),
            )
            if value
        }
        try:
            client = create_client_from_parsed_globals(
                session,
                SERVICE_NAME,
                parsed_globals
                if parsed_globals is not None
                else argparse.Namespace(),
                overrides=overrides,
            )
        except NoRegionError as e:
            raise ValidationError(
                NO_REGION_MESSAGE,
                hint=NO_REGION_HINT,
            ) from e
        self._client = _TranslatingClient(client)
        # Cache the urllib3 pool used for presigned PUT uploads. It is kept
        # separate from the botocore client because presigned URLs carry
        # their own credentials and must not be re-signed.
        self._presigned_pool = None
        self._presigned_pool_proxy = None
        # That pool also inherits none of botocore's client config, so it
        # reads --cli-connect-timeout and --cli-read-timeout itself.
        self._presigned_connect_timeout = _presigned_timeout(
            parsed_globals,
            'connect_timeout',
            self._PRESIGNED_CONNECT_TIMEOUT,
        )
        self._presigned_read_timeout = _presigned_timeout(
            parsed_globals,
            'read_timeout',
            self._PRESIGNED_READ_TIMEOUT,
        )
        # Built on first firewall call; see the _waf_client property.
        self._waf_client_cache = None

    @property
    def region_name(self):
        """The region this client calls: the one the user configured, or the
        one it was given."""
        return self._client.meta.region_name

    # ------------------------------------------------------------------
    # Operations
    # ------------------------------------------------------------------

    def get_app(self, app_name):
        """GET /apps/{AppName} — returns None if not found."""
        try:
            return self._client.get_app(AppName=app_name)
        except AmplifyResourceNotFoundError:
            return None
        except AmplifyError as e:
            raise e.with_message(f'Failed to check app: {e}')

    def create_integration_configuration(
        self,
        integration_name,
        integration_type,
        resource_configuration,
        environment_variables=None,
        tags=None,
    ):
        """POST /integration-configurations — create a new integration config.

        ``environment_variables`` entries are sent verbatim: the request
        builders own the entry shape (``Key`` plus any of ``Value``,
        ``Type``, deployed-key field), so no field filtering happens here.
        """
        kwargs = {
            'IntegrationName': integration_name,
            'IntegrationTypeId': integration_type,
            'ResourceConfiguration': resource_configuration,
        }
        if environment_variables is not None:
            kwargs['EnvironmentVariables'] = environment_variables
        if tags is not None:
            kwargs['Tags'] = tags
        try:
            return self._client.create_integration_configuration(**kwargs)
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to create integration: {e}')

    def update_integration_configuration(
        self,
        integration_name,
        integration_type,
        resource_configuration=None,
        environment_variables=None,
        remove_environment_variable_keys=None,
    ):
        """PUT /integration-configurations/{IntegrationName} — update in place.

        The wire contract is a PATCH-style merge: omitted fields keep their
        stored value. ``resource_configuration=None`` therefore omits
        ``ResourceConfiguration`` entirely, which is what an env-var-only
        edit sends. ``environment_variables`` entries are sent verbatim
        (``Key`` plus any of ``Value``, ``Type``, deployed-key field) —
        the request builders own the entry shape.
        ``remove_environment_variable_keys`` is a list of keys to delete;
        it is omitted when None or empty.
        """
        kwargs = {
            'IntegrationName': integration_name,
            'IntegrationTypeId': integration_type,
        }
        if resource_configuration is not None:
            kwargs['ResourceConfiguration'] = resource_configuration
        if environment_variables is not None:
            kwargs['EnvironmentVariables'] = environment_variables
        if remove_environment_variable_keys:
            kwargs['RemoveEnvironmentVariableKeys'] = (
                remove_environment_variable_keys
            )
        try:
            return self._client.update_integration_configuration(**kwargs)
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to update integration: {e}')

    def create_integration_connection(
        self,
        integration_arn,
        environment_arn,
    ):
        """POST /integration-connections — bind an integration to an env."""
        try:
            return self._client.create_integration_connection(
                IntegrationArn=integration_arn,
                EnvironmentArn=environment_arn,
            )
        except AmplifyResourceConflictError as e:
            raise e.with_message(
                'Integration is already connected to this environment.'
            )
        except ValidationError:
            raise
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(
                f'Failed to create integration connection: {e}'
            )

    def get_integration_configuration(self, integration_name):
        """GET /integration-configurations/{IntegrationName}.

        Returns the integration dict on success, None on 404.
        """
        try:
            return self._client.get_integration_configuration(
                IntegrationName=integration_name,
            )
        except AmplifyResourceNotFoundError:
            return None
        except AmplifyError as e:
            raise e.with_message(f'Failed to get integration: {e}')

    def list_integration_configurations(self):
        """GET /integration-configurations — auto-paginates via NextToken."""
        results = []
        next_token = None
        while True:
            kwargs = {}
            if next_token:
                kwargs['NextToken'] = next_token
            page = self._client.list_integration_configurations(**kwargs)
            results.extend(page.get('IntegrationConfigurations', []))
            next_token = page.get('NextToken')
            if not next_token:
                break
        return results

    def delete_integration_configuration(self, integration_name):
        """DELETE /integration-configurations/{IntegrationName}.

        Idempotent: 404 returns None.
        """
        try:
            return self._client.delete_integration_configuration(
                IntegrationName=integration_name,
            )
        except AmplifyResourceNotFoundError:
            return None
        except AmplifyResourceConflictError as e:
            # The service refuses to delete a configuration that is still
            # connected to an environment. Naming the disconnect as the
            # fix matters: the previous message pointed only at
            # ``integration get``, which shows the connections but not
            # what to do about them, so the user learned what was wrong
            # without learning how to resolve it.
            raise e.with_message(
                f"Integration '{integration_name}' is still connected to "
                f"one or more app environments and cannot be deleted.\n"
                f"\n"
                f"Disconnect it from each environment first, then retry "
                f"the delete:\n"
                f"  aws amplifygen3 integ disconnect --name "
                f"{integration_name} -e <env>\n"
                f"\n"
                f"To see which apps and environments are still using it, "
                f"run:\n"
                f"  aws amplifygen3 integ list"
            )

    def list_integration_connections(
        self,
        integration_arn=None,
        environment_arn=None,
    ):
        """GET /integration-connections — auto-paginates via NextToken."""
        results = []
        next_token = None
        while True:
            kwargs = {}
            if integration_arn is not None:
                kwargs['IntegrationArn'] = integration_arn
            if environment_arn is not None:
                kwargs['EnvironmentArn'] = environment_arn
            if next_token:
                kwargs['NextToken'] = next_token
            try:
                page = self._client.list_integration_connections(**kwargs)
            except AmplifyResourceNotFoundError:
                raise
            except AmplifyError as e:
                raise e.with_message(
                    f'Failed to list integration connections: {e}'
                )
            results.extend(page.get('IntegrationConnections', []))
            next_token = page.get('NextToken')
            if not next_token:
                break
        return results

    def delete_integration_connection(self, connection_id):
        """DELETE /integration-connections/{ConnectionId}.

        Idempotent: 404 returns None.
        """
        try:
            return self._client.delete_integration_connection(
                ConnectionId=connection_id,
            )
        except AmplifyResourceNotFoundError:
            return None
        except ValidationError:
            raise
        except AmplifyError as e:
            raise e.with_message(
                f'Failed to delete integration connection: {e}'
            )

    def list_deployments(self, app_name, environment=None, max_results=None):
        """List deployments for an app, or for one of its environments.

        Auto-paginates, to the end unless ``max_results`` caps it: then it
        asks for no more than the rest of that many per page, stops following
        ``NextToken`` once it has them, and returns at most ``max_results``,
        in the order the service returns them. Fans out to one of two wire
        operations:

        * ``GET /apps/{AppName}/deployments`` (``ListDeploymentsForApp``)
        * ``GET /apps/{AppName}/environments/{EnvironmentName}/deployments``
          (``ListDeploymentsForEnvironment``)

        Each of the two has one unambiguous authorization path against
        a single resource ARN. ``EnvironmentName`` is not a member of
        the app-level input, so the choice of operation — not a request field —
        is what scopes the call. The branch is kept here rather than pushed
        onto callers because this wrapper exists to insulate them from the wire
        contract.
        """
        results = []
        next_token = None
        while True:
            kwargs = {'AppName': app_name}
            if environment is not None:
                kwargs['EnvironmentName'] = environment
                operation = self._client.list_deployments_for_environment
            else:
                operation = self._client.list_deployments_for_app
            if next_token:
                kwargs['NextToken'] = next_token
            if max_results is not None:
                # The service allows 1 to 50 per page.
                kwargs['MaxResults'] = min(
                    max_results - len(results), DEPLOYMENTS_PAGE_LIMIT
                )
            try:
                page = operation(**kwargs)
            except AmplifyResourceNotFoundError:
                raise
            except AmplifyError as e:
                raise e.with_message(f'Failed to list deployments: {e}')
            results.extend(page.get('Deployments', []))
            if max_results is not None and len(results) >= max_results:
                return results[:max_results]
            next_token = page.get('NextToken')
            if not next_token:
                break
        return results

    def list_environment_variables(self, app_name, environment):
        """GET /apps/{A}/environments/{E}/environment-variables.

        Auto-paginates via NextToken: the service returns an
        environment's variables one page at a time. An error on any
        page raises, so a caller never gets part of the collection.
        """
        results = []
        next_token = None
        while True:
            kwargs = {
                'AppName': app_name,
                'EnvironmentName': environment,
            }
            if next_token:
                kwargs['NextToken'] = next_token
            try:
                page = self._client.list_environment_variables(**kwargs)
            except AmplifyResourceNotFoundError:
                raise
            except AmplifyError as e:
                raise e.with_message(
                    f'Failed to list environment variables: {e}'
                )
            results.extend(page.get('EnvironmentVariables') or [])
            next_token = page.get('NextToken')
            if not next_token:
                break
        return results

    def put_environment_variables(self, app_name, environment, variables):
        """PUT /apps/{A}/environments/{E}/environment-variables."""
        if not variables:
            raise InternalCLIError(
                'At least one environment variable is required when '
                'calling PutEnvironmentVariables.',
            )
        try:
            return self._client.put_environment_variables(
                AppName=app_name,
                EnvironmentName=environment,
                EnvironmentVariables=list(variables),
            )
        except ValidationError:
            raise
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to put environment variables: {e}')

    def delete_environment_variables(self, app_name, environment, keys):
        """DELETE /apps/{A}/environments/{E}/environment-variables."""
        if not keys:
            raise InternalCLIError(
                'At least one key is required when calling '
                'DeleteEnvironmentVariables.',
            )
        try:
            self._client.delete_environment_variables(
                AppName=app_name,
                EnvironmentName=environment,
                Keys=list(keys),
            )
        except AmplifyResourceNotFoundError as e:
            # The service names the missing keys; only the all-or-nothing
            # guarantee is ours to add.
            raise e.with_message(f"{str(e).rstrip('.')}. No changes made.")
        except AmplifyError as e:
            raise e.with_message(
                f'Failed to delete environment variables: {e}'
            )
        return None

    def list_integration_types(self):
        """GET /integration-types — return the catalog of supported types."""
        try:
            response = self._client.list_integration_types()
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to list integration types: {e}')
        return response.get('IntegrationTypes', [])

    def create_app(
        self,
        app_name,
        role_arns,
        git_source=None,
        environments=None,
        build_config=None,
        owner=None,
        role_permissions_mode=None,
        backend_config=None,
        production_branch=None,
        tags=None,
    ):
        """POST /apps — create a new Amplify app.

        Each built-in environment is described by one
        ``DefaultEnvironmentConfiguration`` entry in the required
        ``DefaultEnvironmentsConfiguration`` list. The role lives in a
        nested ``EnvironmentPermissionsConfig`` block as
        ``ExecutionRoleArn``, next to its optional ``PermissionMode``.
        (This replaced the flat ``EnvironmentRoles`` /
        ``EnvironmentRoleConfig`` field, which has been removed from the
        model.)

        ``role_permissions_mode`` ('SCOPED' | 'FULL') is a
        per-environment field, so it is stamped onto every entry's
        ``EnvironmentPermissionsConfig.PermissionMode`` when supplied.
        Omitting it lets the service apply its default (SCOPED).

        The optional ``EnvironmentNetworkConfig`` block is not sent:
        ``create`` has no network-connector flags, and connectors are
        attached afterwards with ``network connect``.

        ``DefaultEnvironmentsConfiguration`` is modeled with
        ``min: 2, max: 2`` -- exactly one entry per environment type,
        PRODUCTION and PREVIEW -- so ``role_arns`` must carry both. The
        count is checked here rather than left to botocore so the message
        says which environment types are missing instead of reporting a
        list length.

        ``build_config`` is nested under ``Web`` rather than sent at the
        top level, and ``Web`` is only emitted when there is a build
        config to put in it, since ``BuildConfig`` is its only member.

        ``backend_config`` decides whether the app is created with a
        backend. When supplied it is sent as ``Backend`` exactly as
        given, and when is ``None``, no ``Backend`` is sent, so the
        app is frontend-only. An empty ``backend`` section (``{}``) still
        counts as "create with a backend" and is sent as ``{}``.

        The app-level shape (``ProjectBackendConfigRequest``) carries only
        where the migrations live. The backend's auth and database
        settings are per-environment: send them in each
        ``DefaultEnvironmentsConfiguration`` entry's own ``BackendConfig``
        (``EnvironmentBackendConfigRequest``), or afterwards with
        :meth:`update_environment`. Passing either here fails client-side
        parameter validation, since the shape has no member for them.

        ``production_branch`` sets the git member's required
        ``ProductionBranch`` and defaults to ``main``. The service
        builds both environments' branch tracking from it: production
        tracks that branch, and preview tracks every other branch. It
        needs a ``git_source``; sending one without the other is a
        caller bug and raises.

        ``tags`` is sent as ``Tags`` when given. The service also puts
        them on the preview and production environments it creates with
        the app.
        """
        if production_branch is not None and git_source is None:
            raise InternalCLIError(
                'A production branch requires a repository URL; '
                'git_source must be supplied alongside it.',
            )

        default_environments = []
        for r in role_arns:
            permissions = {'ExecutionRoleArn': r['role_arn']}
            if role_permissions_mode is not None:
                permissions['PermissionMode'] = role_permissions_mode
            default_environments.append(
                {
                    'EnvironmentType': r['environment_type'].upper(),
                    'EnvironmentPermissionsConfig': permissions,
                }
            )

        if len(default_environments) != _REQUIRED_ENVIRONMENT_ROLE_COUNT:
            supplied = sorted(
                e['EnvironmentType'] for e in default_environments
            )
            raise ValidationError(
                'Creating an app requires exactly one role for each of '
                f'{" and ".join(ENVIRONMENT_ROLE_TYPES)}; got '
                f'{len(default_environments)} '
                f'({", ".join(supplied) if supplied else "none"}).'
            )

        kwargs = {
            'AppName': app_name,
            'DefaultEnvironmentsConfiguration': default_environments,
        }

        if git_source is not None:
            if isinstance(git_source, str):
                repo_url = git_source
                branch = production_branch or 'main'
            else:
                repo_url = git_source['repository_url']
                branch = production_branch or git_source.get(
                    'production_branch', 'main'
                )
            kwargs['SourceConfig'] = _git_source_config(
                repo_url, branch, owner
            )

        if build_config is not None:
            bc = {
                'InstallCommand': build_config.get('install', 'npm ci'),
                'BuildCommand': build_config.get('build', 'npm run build'),
                # 'amplifygen3 app create' and 'amplifygen3 deploy' fill in
                # missing build settings first
                # (framework.complete_build_config). These defaults are only
                # a last resort.
                'OutputDirectory': build_config.get(
                    'output_directory',
                    DEFAULT_OUTPUT_DIRECTORY,
                ),
            }
            if build_config.get('root_directory'):
                bc['RootDirectory'] = build_config['root_directory']
            kwargs['Web'] = {'BuildConfig': bc}

        # ``{}`` is a real "empty backend", so gate on ``is not None``.
        if backend_config is not None:
            kwargs['Backend'] = backend_config

        if tags is not None:
            kwargs['Tags'] = tags

        try:
            return self._client.create_app(**kwargs)
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            # The service names the problem but can't know the page
            # that fixes it, so the caller words the guidance; see
            # _git_connection_error for the two cases.
            if git_source is not None:
                git_error = _git_connection_error(e)
                if git_error is not None:
                    raise git_error from e
            raise e.with_message(f'Failed to create app: {e}')

    def update_app(
        self,
        app_name,
        *,
        install_command=None,
        build_command=None,
        output_dir=None,
        root_dir=None,
        git_source=None,
        git_owner=None,
        backend_config=None,
    ):
        """PATCH /apps/{AppName} — atomically update app settings.

        ``backend_config`` is sent as ``Backend`` exactly as given.
        It is gated on ``is not None``, so an empty ``backend`` section
        (``{}``) still adds a backend and is sent as ``{}``, while
        ``None`` leaves the app's backend unchanged. UpdateApp can add
        or update a backend but cannot remove one.

        On an app that already has a backend, only where the migrations
        live can change: the app-level shape
        (``ProjectBackendConfigRequest``) has no other member, and the
        service rejects rather than stores a request that changes
        anything else, because the backend exposes no way to apply it.
        The auth and database settings are per-environment -- see
        :meth:`update_environment`.

        ``git_source`` drives the ``SourceConfig`` union
        (``AppUpdateSourceConfigRequest``) and distinguishes three cases,
        following the same empty-string-clears convention as the
        build-setting fields:

          * ``None``          -- omit ``SourceConfig`` (leave unchanged)
          * ``''``            -- send the ``NoSource`` member,
            disconnecting the repository so the app reverts to
            local-asset deploys
          * a non-empty URL   -- send the ``GitHubSource`` or
            ``GitLabSource`` member, connecting the repository or
            changing an existing connection

        The UpdateApp git members carry no ``ProductionBranch``: an app's
        production branch is the branch its production environment
        tracks, so changing it is an UpdateEnvironment call the caller
        makes after this one. Because the union admits exactly one
        member, an owner cannot accompany a disconnect, and cannot be
        sent without a repository URL at all. That is a caller bug and
        raises rather than emitting a request the service would
        reject.

        See :func:`_git_source_config` for how the provider selects the
        union member and why ``Owner`` is GitLab-only.
        """
        # BuildConfig sub-object, nested under Web. RootDirectory
        # belongs here, not under the git source member:
        # AppUpdateBuildConfigRequest declares RootDirectory, while the
        # git shapes have only RepositoryUrl (/ Owner for GitLab).
        # Sending it under the git member fails botocore
        # parameter validation outright, so --root-dir could never be
        # applied on the update path. This mirrors where create_app
        # writes it.
        build_config = {}
        if install_command is not None:
            build_config['InstallCommand'] = install_command
        if build_command is not None:
            build_config['BuildCommand'] = build_command
        if output_dir is not None:
            build_config['OutputDirectory'] = output_dir
        if root_dir is not None:
            build_config['RootDirectory'] = root_dir

        # Top-level body. Empty sub-objects are NOT sent.
        kwargs = {'AppName': app_name}
        if build_config:
            kwargs['Web'] = {'BuildConfig': build_config}

        # ``{}`` is a real "empty backend", so gate on ``is not None``.
        if backend_config is not None:
            kwargs['Backend'] = backend_config

        # SourceConfig is a union (AppUpdateSourceConfigRequest): exactly
        # one of GitHubSource / GitLabSource / NoSource may be set, so an
        # owner can travel only with a non-empty repository URL.
        if git_source is None or git_source == '':
            if git_owner is not None:
                raise InternalCLIError(
                    'A git owner requires a repository URL; git_source '
                    'must be supplied alongside it.',
                )
            if git_source == '':
                kwargs['SourceConfig'] = {'NoSource': {}}
        else:
            kwargs['SourceConfig'] = _git_source_config(
                git_source,
                owner=git_owner,
            )

        # Defensive guard.
        if len(kwargs) == 1:  # Only AppName, nothing to update
            raise InternalCLIError(
                'update_app called with no fields to update',
            )

        try:
            return self._client.update_app(**kwargs)
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            # Connecting a repository fails for the same reasons as
            # create_app, so it gets the same translation. This runs before
            # the ValidationError pass-through below because the service
            # reports "no account connected" as a
            # ValidationException. Guarded on a truthy git_source so the
            # remove path ('') never gets guidance for a repository it is
            # detaching.
            if git_source:
                git_error = _git_connection_error(e)
                if git_error is not None:
                    raise git_error from e
            if isinstance(e, ValidationError):
                raise
            raise e.with_message(f'Failed to update app: {e}')

    @property
    def _waf_client(self):
        """The wafv2 client used for firewall association, built on first
        use and cached.

        Lazy because most commands never touch the firewall, and a
        client built eagerly in ``__init__`` would make every single
        command pay for loading the wafv2 service model (59
        operations).
        """
        if self._waf_client_cache is None:
            self._waf_client_cache = _TranslatingClient(
                create_aux_client(
                    self._session,
                    'wafv2',
                    argparse.Namespace(verify_ssl=self._verify),
                    region_name=WAF_REGION,
                )
            )
        return self._waf_client_cache

    def associate_web_acl(self, app_arn, web_acl_arn):
        """wafv2 AssociateWebACL — associate a web ACL with an app.

        ``app_arn`` is the app ARN (obtained from GetApp), which
        WAF accepts as a protected resource; ``web_acl_arn`` is a
        CLOUDFRONT (global) scope web ACL ARN, since Amplify serves
        through CloudFront.

        Goes to the public WAF API rather than the service's
        identically named operation. WAF propagates the change back to
        the app, so association stays asynchronous and observable in
        the same place as before: the app's WafStatus progresses
        ASSOCIATING then ASSOCIATED, which ``app get`` reads off
        ``WafConfigs``.

        Note the member spelling. WAF models this as ``WebACLArn``;
        the service modeled it ``WebAclArn``. Passing the old
        spelling here fails botocore parameter validation.
        """
        return self._waf_client.associate_web_acl(
            WebACLArn=web_acl_arn,
            ResourceArn=app_arn,
        )

    def disassociate_web_acl(self, app_arn):
        """wafv2 DisassociateWebACL — remove an app's web ACL.

        ``app_arn`` is the app ARN (obtained from GetApp).
        Asynchronous in the same way as the association: WafStatus
        progresses DISASSOCIATING, and the app reverts to the
        managed default once it clears.

        Unlike the service's operation, the WAF response body is
        empty -- it does not echo the removed web ACL ARN. No
        caller reads the return value.
        """
        return self._waf_client.disassociate_web_acl(
            ResourceArn=app_arn,
        )

    def delete_app(self, app_name):
        """DELETE /apps/{AppName}."""
        self._client.delete_app(AppName=app_name)
        return None

    def delete_backend_from_app(self, app_name):
        """DELETE /apps/{AppName}/backend — remove an app's backend.

        This is the only way to remove a backend: UpdateApp can add or
        update one but it doesn't have the ability to remove it.
        """
        self._client.delete_backend_from_app(AppName=app_name)
        return None

    def resume_backend(self, app_name):
        """POST /apps/{AppName}/backend/resume -- resume a paused backend.

        Asynchronous: returns the backend ``Status``, ``RESUMING``, or
        ``PAUSING`` when a pause is still finishing and the resume is
        queued behind it. Poll ``GetApp`` for the status to reach
        ``READY``.

        Only a ``PAUSED`` or ``PAUSING`` backend can be resumed; any
        other status is a ``ConflictException``, and so is a repeat call
        once the backend is already ``RESUMING`` or ``READY``. A backend
        paused because its database hit the storage limit cannot be
        resumed at all.

        There is no matching pause: the service removed it, so pausing is
        service-initiated and resume is the only customer action.
        """
        return self._client.resume_backend(AppName=app_name)

    def list_apps(self):
        """GET /apps — auto-paginates via NextToken."""
        results = []
        next_token = None
        while True:
            kwargs = {}
            if next_token:
                kwargs['NextToken'] = next_token
            page = self._client.list_apps(**kwargs)
            results.extend(page.get('Apps', []))
            next_token = page.get('NextToken')
            if not next_token:
                break
        return results

    def list_git_accounts(self, provider=None):
        """GET /git-connections/connections -- auto-paginates via NextToken.

        Each ``GitConnections`` entry is ``{Provider, Owner}``, where
        ``Provider`` is the uppercase ``GitProvider`` enum (``GITHUB`` /
        ``GITLAB``). The request has no provider filter, so ``provider``
        is matched client-side. It is case-insensitive, so ``'gitlab'``
        and ``'GITLAB'`` select the same accounts.

        Returns ``[{'Username': owner}, ...]``.
        """
        connections = []
        next_token = None
        try:
            while True:
                kwargs = {}
                if next_token:
                    kwargs['NextToken'] = next_token
                page = self._client.list_git_connections(**kwargs)
                connections.extend(page.get('GitConnections', []))
                next_token = page.get('NextToken')
                if not next_token:
                    break
        except AuthError as e:
            raise e.with_message(
                'Not authorized to list connected Git accounts. '
                'Ensure your IAM role has the '
                'amplifygen3:ListGitConnections permission.'
            )
        if provider is not None:
            wanted = provider.upper()
            connections = [
                c for c in connections if c.get('Provider') == wanted
            ]
        return [
            {'Username': c['Owner']} for c in connections if c.get('Owner')
        ]

    def can_access_git_repository(
        self,
        provider,
        owner,
        repository_name,
        repository_path,
    ):
        """Check whether Amplify can reach one repository.

        Calls ListGitBranches with ``MaxResults=1``. The service
        looks up the stored connection for ``owner`` the same way
        CreateApp does, so the answer predicts whether CreateApp can
        reach the repository.

        Returns ``True`` when the call succeeds, and ``False`` when the
        service answers ``GitConnectionDisconnectedException``.
        That one code covers several cases the service does not tell
        apart: no connection for ``owner``, no access to the repository,
        a repository that does not exist, or a revoked token. Every other
        error (missing IAM permission, throttling, 5xx) propagates, so
        the caller can tell "no" from "could not check".
        """
        try:
            self._client.list_git_branches(
                Provider=provider.upper(),
                Owner=owner,
                RepositoryName=repository_name,
                RepositoryPath=repository_path,
                MaxResults=1,
            )
        except AmplifyError as e:
            if e.wire_code == _GIT_CONNECTION_DISCONNECTED_CODE:
                return False
            raise
        return True

    # ListRepositories pages searched for one repository. 100 pages of 50
    # is 5,000 repositories; past that the search stops without an answer
    # and the service decides.
    _MAX_REPOSITORY_PAGES = 100

    def find_git_repository(self, provider, owner, repository_path):
        """Return the ListRepositories entry for a repository.

        Looks for *repository_path* (``owner/name``, matched without regard
        to case) in ListRepositories for *owner*, reading pages until it is
        found. For GitHub that list is the repositories the AWS Amplify
        GitHub App installation covers, and it is the list the console
        offers when it connects a repository. CreateApp and UpdateApp only
        check that the repository can be read, so they accept a public
        repository that the installation leaves out, and GitHub never
        sends Amplify its push events. For GitLab it is the projects the
        connected account *owner* can access.

        Returns the ``RepositorySummary`` dict (which carries
        ``DefaultBranch``), or ``None`` when the list is longer than
        ``_MAX_REPOSITORY_PAGES`` pages and the search stops without an
        answer.

        Raises :class:`GitConnectionError` with ``code`` set, the same
        way create_app and update_app report these failures:

          * ``GIT_REPOSITORY_ACCESS_DENIED`` when the repository is not
            listed
          * ``GIT_ACCOUNT_NOT_CONNECTED`` when the service answers
            ``GitConnectionDisconnectedException``: no connection for
            *owner*, or a revoked one

        Every other error (missing IAM permission, throttling, 5xx)
        propagates unchanged, so the caller can tell "no" from "could not
        check".
        """
        wanted = repository_path.lower()
        next_token = None
        for _ in range(self._MAX_REPOSITORY_PAGES):
            kwargs = {
                'Provider': provider.upper(),
                'Owner': owner,
                'MaxResults': 50,
            }
            if next_token:
                kwargs['NextToken'] = next_token
            try:
                page = self._client.list_repositories(**kwargs)
            except AmplifyError as e:
                if e.wire_code == _GIT_CONNECTION_DISCONNECTED_CODE:
                    raise GitConnectionError(
                        _GIT_FAILURE_MESSAGES[GIT_ACCOUNT_NOT_CONNECTED],
                        code=GIT_ACCOUNT_NOT_CONNECTED,
                        request_id=e.request_id,
                    ) from e
                raise
            for repository in page.get('Repositories') or []:
                path = repository.get('RepositoryPath') or ''
                if path.lower() == wanted:
                    return repository
            next_token = page.get('NextToken')
            if not next_token:
                raise GitConnectionError(
                    _GIT_FAILURE_MESSAGES[GIT_REPOSITORY_ACCESS_DENIED],
                    code=GIT_REPOSITORY_ACCESS_DENIED,
                )
        return None

    def start_git_authorization(self, provider, redirect_url):
        """POST /git-connections/authorization/start.

        Returns the provider's OAuth authorization URL (for GitLab,
        ``https://gitlab.com/oauth/authorize?...``). This is the flow the
        console's "connect a new account" button uses. It always asks the
        provider to authorize a new connection, even when an account is
        already connected. The URL carries a one-time state that expires
        10 minutes after this call. When the user approves, the provider
        calls back to the service, which stores the connection and
        then sends the browser to ``redirect_url``.
        """
        response = self._client.start_authorization_flow(
            Provider=provider.upper(),
            RedirectUrl=redirect_url,
        )
        return response['GitProviderAuthorizationUrl']

    # ------------------------------------------------------------------
    # Network connector operations
    # ------------------------------------------------------------------

    def create_network_connector(
        self,
        name,
        subnet_ids,
        security_group_ids,
        role_arn,
        tags=None,
    ):
        """POST /network-connectors — create an egress network connector.

        The connector provisions VPC networking asynchronously; the
        response carries ``NetworkConnectorArn``, ``Status`` (``CREATING``),
        and ``CreatedAt``. Poll :meth:`get_network_connector` until the
        status is terminal (``ACTIVE`` / ``FAILED``).

        ``VpcId`` is deliberately not sent. The VPC is identified by the
        subnets, as in other AWS services' VPC configuration, and the
        field is being removed from the model.
        """
        kwargs = {
            'NetworkConnectorName': name,
            'SubnetIds': list(subnet_ids),
            'SecurityGroupIds': list(security_group_ids),
            'NetworkConnectorRoleArn': role_arn,
        }
        if tags is not None:
            kwargs['Tags'] = tags
        try:
            return self._client.create_network_connector(**kwargs)
        except AmplifyQuotaExceededError as e:
            raise e.with_message(
                f'Per-account network connector quota exceeded: {e}'
            )

    def get_network_connector(self, name):
        """GET /network-connectors/{NetworkConnectorName}."""
        try:
            return self._client.get_network_connector(
                NetworkConnectorName=name,
            )
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to get network connector: {e}')

    def list_network_connectors(self, status_filter=None):
        """GET /network-connectors — auto-paginates via NextToken.

        Follows ``NextToken`` to completion and returns the flattened list
        of ``NetworkConnectorSummary`` items (possibly empty).
        ``status_filter`` restricts the listing to a single connector
        status when supplied.
        """
        results = []
        next_token = None
        while True:
            kwargs = {}
            if status_filter is not None:
                kwargs['StatusFilter'] = status_filter
            if next_token:
                kwargs['NextToken'] = next_token
            try:
                page = self._client.list_network_connectors(**kwargs)
            except ValidationError:
                raise
            except AmplifyResourceNotFoundError:
                raise
            except AmplifyError as e:
                raise e.with_message(f'Failed to list network connectors: {e}')
            results.extend(page.get('NetworkConnectors', []))
            next_token = page.get('NextToken')
            if not next_token:
                break
        return results

    def update_network_connector(
        self,
        name,
        subnet_ids=None,
        security_group_ids=None,
        role_arn=None,
    ):
        """PATCH /network-connectors/{NetworkConnectorName}.

        Sends only the fields the caller provided (whole-set replace for
        the lists); an omitted field is left unchanged, which is why each
        one is tested against ``None`` rather than truthiness -- an empty
        list would otherwise be indistinguishable from "not supplied".
        ``role_arn`` goes on the wire as ``NetworkConnectorRoleArn`` and
        must name a role in the caller's own account; the service rejects a
        cross-account role the same way it does on create. The connector
        enters ``UPDATING`` on success.
        """
        kwargs = {'NetworkConnectorName': name}
        if subnet_ids is not None:
            kwargs['SubnetIds'] = list(subnet_ids)
        if security_group_ids is not None:
            kwargs['SecurityGroupIds'] = list(security_group_ids)
        if role_arn is not None:
            kwargs['NetworkConnectorRoleArn'] = role_arn
        return self._client.update_network_connector(**kwargs)

    def delete_network_connector(self, name):
        """DELETE /network-connectors/{NetworkConnectorName}.

        Returns the response (``Status`` will be ``DELETING``). A
        ``ResourceConflictException`` (the connector is still attached to
        one or more environments) is surfaced as
        ``AmplifyResourceConflictError`` -- an ``AmplifyError`` subclass, so
        plain ``except AmplifyError`` callers are unaffected, while the
        command layer can catch the conflict specifically and enrich the
        generic reason below with the environments still using the
        connector. ``ResourceNotFoundException`` (unknown connector) maps to
        ``AmplifyResourceNotFoundError`` so the command layer can treat the
        delete as an idempotent no-op.
        """
        try:
            return self._client.delete_network_connector(
                NetworkConnectorName=name,
            )
        except AmplifyResourceConflictError as e:
            raise e.with_message(
                f"Network connector '{name}' is still attached to one "
                f"or more environments. Run "
                f"'aws amplifygen3 network disconnect' first."
            )
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to delete network connector: {e}')

    def get_environments_for_network_connector(self, name):
        """GET /network-connectors/{NetworkConnectorName}/environments.

        Auto-paginates via ``NextToken`` and returns the flattened list of
        ``ConnectorReferenceSummary`` items (possibly empty). An
        environment is reported when either its build connector or its
        compute connector references the connector; ``ConnectionTypes``
        records which of the two apply (``BUILD``, ``COMPUTE``, or both).
        """
        results = []
        next_token = None
        while True:
            kwargs = {'NetworkConnectorName': name}
            if next_token:
                kwargs['NextToken'] = next_token
            try:
                page = self._client.get_environments_for_network_connector(
                    **kwargs
                )
            except ValidationError:
                raise
            except AmplifyResourceNotFoundError:
                raise
            except AmplifyError as e:
                raise e.with_message(
                    f'Failed to list environments for network connector: {e}'
                )
            results.extend(page.get('ConnectorReferences', []))
            next_token = page.get('NextToken')
            if not next_token:
                break
        return results

    # ------------------------------------------------------------------
    # Environment-level operations
    # ------------------------------------------------------------------

    def create_environment(
        self,
        app_name,
        environment_name,
        role_arn,
        role_permissions_mode=None,
        backend_config=None,
        git_branch=None,
        tags=None,
    ):
        """POST /apps/{AppName}/environments — create a custom env.

        ``backend_config`` (``Auth`` and/or ``Database``) is sent as
        ``Backend`` (``EnvironmentBackendConfigRequest``) when supplied;
        an omitted member starts the environment on the default auth
        config or the plan's database settings. The service
        rejects either on an app without a backend, and drops both
        without an error for an account that cannot use backends.

        ``git_branch`` is the new environment's list of branch-match
        patterns, sent as ``SourceConfig.GitSource.BranchMatchPatterns``.
        No ``DeploymentTriggerEvents`` are sent, so the service
        applies its defaults (deploy on push only), as the console's
        create flow does. Omitted or empty, no ``SourceConfig`` is sent
        and the environment tracks no branches.

        ``tags`` is sent as ``Tags`` when given.
        """
        kwargs = {
            'AppName': app_name,
            'EnvironmentName': environment_name,
            'EnvironmentRoleArn': role_arn,
        }
        if role_permissions_mode is not None:
            kwargs['EnvironmentRolePermissionMode'] = role_permissions_mode
        if backend_config:
            kwargs['Backend'] = backend_config
        if git_branch:
            kwargs['SourceConfig'] = {
                'GitSource': {'BranchMatchPatterns': list(git_branch)},
            }
        if tags is not None:
            kwargs['Tags'] = tags
        return self._client.create_environment(**kwargs)

    def delete_environment(self, app_name, environment_name):
        """DELETE /apps/{AppName}/environments/{EnvironmentName}."""
        try:
            self._client.delete_environment(
                AppName=app_name,
                EnvironmentName=environment_name,
            )
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to delete environment: {e}')
        return None

    def get_environment(self, app_name, environment_name):
        """GET /apps/{AppName}/environments/{EnvironmentName}."""
        try:
            return self._client.get_environment(
                AppName=app_name,
                EnvironmentName=environment_name,
            )
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to get environment: {e}')

    def list_environments(self, app_name, max_results=None):
        """GET /apps/{AppName}/environments — auto-paginates."""
        results = []
        next_token = None
        while True:
            kwargs = {'AppName': app_name}
            if max_results is not None:
                kwargs['MaxResults'] = int(max_results)
            if next_token:
                kwargs['NextToken'] = next_token
            try:
                page = self._client.list_environments(**kwargs)
            except ValidationError:
                raise
            except AmplifyResourceNotFoundError:
                raise
            except AmplifyError as e:
                raise e.with_message(f'Failed to list environments: {e}')
            results.extend(page.get('Environments', []))
            next_token = page.get('NextToken')
            if not next_token:
                break
        return results

    def update_environment(
        self,
        app_name,
        environment_name,
        *,
        role_arn=None,
        auto_promote=None,
        skew_protection=None,
        access_log_cwl_sampling_rate=None,
        access_log_s3_sampling_rate=None,
        access_log_s3_bucket_arn=None,
        firewall_log_cwl_sampling_rate=None,
        firewall_log_s3_sampling_rate=None,
        firewall_log_s3_bucket_arn=None,
        firewall_log_scope=None,
        database_log_cwl_sampling_rate=None,
        database_log_s3_sampling_rate=None,
        database_log_s3_bucket_arn=None,
        rollout=None,
        role_permissions_mode=None,
        skew_cookie_max_age=None,
        build_network_connector_name=UNSET,
        compute_network_connector_name=UNSET,
        git_branch=UNSET,
        deploy_on_push=None,
        deploy_on_pull_request=None,
        deploy_on_fork_pull_request=None,
        backend_config=None,
    ):
        """PATCH /apps/{AppName}/environments/{EnvironmentName}.

        ``role_permissions_mode`` ('SCOPED' | 'FULL') is sent as
        a top-level ``EnvironmentRolePermissionMode`` only when supplied;
        omitting it leaves the stored value untouched by the service's
        merge.

        ``skew_cookie_max_age`` sets
        ``Web.SkewProtectionConfig.CookieMaxAgeSeconds`` (0 to 604800).
        It travels in the same block as ``skew_protection`` and either
        may be sent alone. The pairing matters: the service merges
        the block over the stored one and then rejects an ENABLED result
        whose cookie age is 0, so enabling on an environment that has
        never carried an age needs the age supplied in the same call.

        ``firewall_log_cwl_sampling_rate`` / ``firewall_log_s3_sampling_rate``
        map to ``WafLogConfigs[0].CloudWatchLogsConfig`` /
        ``WafLogConfigs[0].S3Config`` for the Secured-by-default WAF request
        logs, mirroring the access-log rates above (including the "rate 0
        disables the destination" rule, carried by the WAF shapes' required
        ``Status`` enum). Only the destinations whose rate was supplied are
        sent, so the service's merge leaves the other one untouched.

        ``firewall_log_scope`` ('ALL_REQUESTS' | 'BLOCKED_ONLY') sets
        ``Scope`` on every WAF destination this call is already sending --
        i.e. whichever of ``CloudWatchLogsConfig`` / ``S3Config`` a
        sampling rate was supplied for above. ``Scope`` cannot be sent on
        its own: both destination shapes require ``Status``, which is
        only known when a rate accompanies it, so a caller wanting to
        change ``Scope`` without changing a rate must first read the
        environment's current rate for that destination and pass it back
        unchanged (the same pattern
        :mod:`awscli.customizations.amplifygen3.logs_config.edit` already
        uses to default-inject the access-log CloudWatch rate). Supplying
        ``firewall_log_scope`` with neither firewall rate raises, since
        the field would otherwise be silently dropped.

        The database log config lives in
        ``Backend.DatabaseLogConfig``, with a CloudWatch
        Logs and an S3 destination, each carrying a ``Status`` and a
        ``SamplingRate``. ``database_log_cwl_sampling_rate`` /
        ``database_log_s3_sampling_rate`` map to those destinations the
        same way the access-log and firewall-log rates do, including the
        "rate 0 disables the destination" rule. Only the destinations
        whose rate was supplied are sent, so the service's merge
        leaves the other untouched.

        ``access_log_s3_bucket_arn`` / ``firewall_log_s3_bucket_arn`` /
        ``database_log_s3_bucket_arn`` set ``BucketArn`` on the matching
        S3 destination. Like ``Scope``, a bucket rides on a destination
        this call is already sending, so supplying one without that
        destination's rate raises.
        The caller picks the bucket, carrying the stored one forward
        where it has to: see :mod:`logs.s3_buckets`.

        ``build_network_connector_name`` / ``compute_network_connector_name``
        map to ``NetworkConfig.BuildNetworkConnectorArn`` /
        ``NetworkConfig.ComputeNetworkConnectorArn`` (the shipped
        service model identifies the connector by ARN). They use the
        ``UNSET`` sentinel so three cases stay distinct: omit (leave
        ``UNSET``) does not send the field (leave unchanged); ``''`` sends an
        empty string (remove the assignment); a value sends it (assign).

        ``git_branch`` carries the environment's tracked branch-match
        patterns and drives the ``SourceConfig`` union
        (``EnvironmentUpdateSourceConfigRequest``). It uses the ``UNSET``
        sentinel so three cases stay distinct:

          * ``UNSET``            -- omit ``SourceConfig`` (leave unchanged)
          * ``[]`` (empty list)  -- send ``SourceConfig.NoSource``,
            which stops the environment tracking any branch
          * a non-empty list    -- send
            ``SourceConfig.GitSource.BranchMatchPatterns``, replacing the
            stored set wholesale

        ``deploy_on_push`` / ``deploy_on_pull_request`` /
        ``deploy_on_fork_pull_request`` ('enable' | 'disable', or a bool for
        values carried over from a prior read) are collapsed into the
        ``DeploymentTriggerEvents`` set on the same ``GitSource``, whose
        members are ``PUSH`` / ``PULL_REQUEST`` / ``FORK_PULL_REQUEST``.
        The set replaces three ``EnableDeployOn*`` booleans, so it is sent
        whole: an event left out of it reads as disabled, not as
        unchanged. Because ``EnvironmentGitSourceRequest`` also requires
        ``BranchMatchPatterns``, these triggers can only ride along with a
        non-empty ``git_branch``: the caller is responsible for carrying
        the environment's existing patterns *and* its existing triggers
        forward when the user only changed one of them. Supplying a
        trigger without patterns is a caller bug and raises rather than
        emitting a request the service would reject.

        ``backend_config`` carries the environment's backend settings,
        ``Auth`` (a JSON document in the backend's ``AuthConfiguration``
        shape) and ``Database``, sent in ``Backend``
        (``EnvironmentUpdateBackendRequest``) beside the backend log
        configs above. The service keeps a member that is left
        out: an omitted ``Auth`` keeps the stored auth config, and an
        omitted ``Database`` the stored database settings. A sent
        ``Database`` replaces the stored one whole, so a member missing
        from it takes the plan's default; a caller changing one database
        setting must carry the others forward. Accepted only on an app
        that owns a backend; the service rejects it otherwise, and
        drops ``Auth`` and ``Database`` without an error for an account
        that cannot use backends.
        """
        kwargs = {
            'AppName': app_name,
            'EnvironmentName': environment_name,
        }
        # Fields that live under Web
        # (EnvironmentUpdateWebConfigRequest): alias routing, skew
        # protection and access logs. WafLogConfig, GradualRolloutConfig,
        # NetworkConfig and the role fields are their own top-level members.
        web_config = {}
        if role_arn is not None:
            kwargs['EnvironmentRoleArn'] = role_arn
        if role_permissions_mode is not None:
            kwargs['EnvironmentRolePermissionMode'] = role_permissions_mode
        if auto_promote is not None:
            # EnableRouteToLatest (boolean) became RoutingMode (enum), so
            # the two-value door is now a named choice that can gain a
            # third value without another field.
            web_config['EnvironmentAliasConfig'] = {
                'RoutingMode': (
                    'AUTO_ROUTE_TO_LATEST'
                    if auto_promote == 'enable'
                    else 'MANUAL'
                ),
            }
        if skew_protection is not None or skew_cookie_max_age is not None:
            # Enabled (boolean) became Status (SkewProtectionStatus enum).
            skew = {}
            if skew_protection is not None:
                skew['Status'] = (
                    'ENABLED' if skew_protection == 'enable' else 'DISABLED'
                )
            if skew_cookie_max_age is not None:
                skew['CookieMaxAgeSeconds'] = skew_cookie_max_age
            web_config['SkewProtectionConfig'] = skew
        if rollout is not None:
            # Rollout is ALWAYS a full config value (never a null clear).
            # The friendly preset (including 'instant' -> ALL_AT_ONCE) maps
            # to its service RolloutPreset enum via ROLLOUT_PRESET_TO_SERVICE, the
            # single source of truth in env/utils.py. Imported locally to
            # avoid the api -> env.utils -> integration.utils -> api cycle.
            from awscli.customizations.amplifygen3.env.utils import (
                ROLLOUT_PRESET_TO_SERVICE,
            )

            kwargs['GradualRolloutConfig'] = {
                'PresetConfig': {'Preset': ROLLOUT_PRESET_TO_SERVICE[rollout]},
            }
        access_log_config = {}
        if access_log_cwl_sampling_rate is not None:
            # CwlConfig was spelled out to CloudWatchLogsConfig, and the
            # Enabled boolean became a Status enum, so access logs now use
            # the same shape as the WAF destinations below.
            access_log_config['CloudWatchLogsConfig'] = {
                'Status': _delivery_status(access_log_cwl_sampling_rate),
                'SamplingRate': access_log_cwl_sampling_rate,
            }
        if access_log_s3_sampling_rate is not None:
            access_log_config['S3Config'] = {
                'Status': _delivery_status(access_log_s3_sampling_rate),
                'SamplingRate': access_log_s3_sampling_rate,
            }
        _attach_bucket_arn(
            access_log_config,
            access_log_s3_bucket_arn,
            'access_log_s3_bucket_arn',
            'access_log_s3_sampling_rate',
        )
        if access_log_config:
            web_config['AccessLogConfig'] = access_log_config
        if (
            firewall_log_scope is not None
            and firewall_log_cwl_sampling_rate is None
            and firewall_log_s3_sampling_rate is None
        ):
            # Scope has nowhere to attach: both WAF destination shapes
            # require Status, which is only sent alongside a rate. See
            # the docstring above for the caller-side workaround.
            raise InternalCLIError(
                'firewall_log_scope requires firewall_log_cwl_sampling_rate '
                'and/or firewall_log_s3_sampling_rate to be supplied '
                'alongside it.',
            )
        waf_log_config = {}
        if firewall_log_cwl_sampling_rate is not None:
            waf_log_config['CloudWatchLogsConfig'] = {
                'Status': _delivery_status(firewall_log_cwl_sampling_rate),
                'SamplingRate': firewall_log_cwl_sampling_rate,
            }
            if firewall_log_scope is not None:
                waf_log_config['CloudWatchLogsConfig']['Scope'] = (
                    firewall_log_scope
                )
        if firewall_log_s3_sampling_rate is not None:
            waf_log_config['S3Config'] = {
                'Status': _delivery_status(firewall_log_s3_sampling_rate),
                'SamplingRate': firewall_log_s3_sampling_rate,
            }
            if firewall_log_scope is not None:
                waf_log_config['S3Config']['Scope'] = firewall_log_scope
        _attach_bucket_arn(
            waf_log_config,
            firewall_log_s3_bucket_arn,
            'firewall_log_s3_bucket_arn',
            'firewall_log_s3_sampling_rate',
        )
        if waf_log_config:
            # WafLogConfigs is still a top-level member, not part of
            # Web. The list is bounded to exactly one entry today
            # (the frontend surface).
            kwargs['WafLogConfigs'] = [waf_log_config]
        # The database log config lives under ``Backend``
        # (EnvironmentUpdateBackendRequest). Its destinations
        # take the same Status/SamplingRate pair as the access-log ones.
        backend = {}
        database_log_config = {}
        if database_log_cwl_sampling_rate is not None:
            database_log_config['CloudWatchLogsConfig'] = {
                'Status': _delivery_status(database_log_cwl_sampling_rate),
                'SamplingRate': database_log_cwl_sampling_rate,
            }
        if database_log_s3_sampling_rate is not None:
            database_log_config['S3Config'] = {
                'Status': _delivery_status(database_log_s3_sampling_rate),
                'SamplingRate': database_log_s3_sampling_rate,
            }
        _attach_bucket_arn(
            database_log_config,
            database_log_s3_bucket_arn,
            'database_log_s3_bucket_arn',
            'database_log_s3_sampling_rate',
        )
        if database_log_config:
            backend['DatabaseLogConfig'] = database_log_config
        # The environment's auth config and database settings share the
        # same Backend block.
        if backend_config:
            backend.update(backend_config)
        # Sent only when non-empty: the service rejects an empty Backend.
        if backend:
            kwargs['Backend'] = backend
        # The two connectors live under NetworkConfig
        # (EnvironmentUpdateNetworkConfigRequest), not Web: the model
        # split them out of the web-serving group into their own member.
        # Sending them under Web fails botocore parameter validation
        # outright, so connect/disconnect could never reach the service.
        network_config = {}
        if build_network_connector_name is not UNSET:
            network_config['BuildNetworkConnectorArn'] = (
                build_network_connector_name
            )
        if compute_network_connector_name is not UNSET:
            network_config['ComputeNetworkConnectorArn'] = (
                compute_network_connector_name
            )
        if network_config:
            kwargs['NetworkConfig'] = network_config
        if web_config:
            kwargs['Web'] = web_config

        # SourceConfig is a union (EnvironmentUpdateSourceConfigRequest):
        # exactly one of GitSource / NoSource may be set, so the "clear"
        # case cannot carry deploy triggers.
        #
        # The three EnableDeployOn* booleans collapsed into a single
        # DeploymentTriggerEvents set of PUSH / PULL_REQUEST /
        # FORK_PULL_REQUEST. That changes the semantics of a partial
        # update: a set is sent whole, so an omitted event reads as
        # "disabled" rather than "unchanged". Callers therefore have to
        # supply every trigger they want to keep, the same obligation
        # BranchMatchPatterns already carries.
        triggers = {
            'PUSH': deploy_on_push,
            'PULL_REQUEST': deploy_on_pull_request,
            'FORK_PULL_REQUEST': deploy_on_fork_pull_request,
        }
        supplied_triggers = {
            event: value
            for event, value in triggers.items()
            if value is not None
        }
        if git_branch is UNSET:
            if supplied_triggers:
                raise InternalCLIError(
                    'Deploy triggers require branch-match patterns; '
                    'git_branch must be supplied alongside them.',
                )
        elif git_branch:
            git_source = {'BranchMatchPatterns': list(git_branch)}
            if supplied_triggers:
                # Accept the CLI's 'enable'/'disable' spelling as well as
                # a bool carried over from a prior GetEnvironment read.
                enabled = [
                    event
                    for event, value in supplied_triggers.items()
                    if (
                        value if isinstance(value, bool) else value == 'enable'
                    )
                ]
                # Order the set by the wire enum rather than by the order
                # the caller happened to pass the flags, so the request
                # body is stable and diffable.
                git_source['DeploymentTriggerEvents'] = [
                    event for event in triggers if event in enabled
                ]
            kwargs['SourceConfig'] = {'GitSource': git_source}
        else:
            if supplied_triggers:
                raise InternalCLIError(
                    'Deploy triggers cannot be combined with clearing all '
                    'branch-match patterns.',
                )
            kwargs['SourceConfig'] = {'NoSource': {}}

        # Only AppName + EnvironmentName means nothing to update.
        if len(kwargs) == 2:
            raise InternalCLIError(
                'At least one setting kwarg is required.',
            )

        try:
            return self._client.update_environment(**kwargs)
        except AmplifyResourceNotFoundError:
            raise
        except ValidationError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to update environment: {e}')

    def create_source_upload(self, digest):
        """POST /source-uploads."""
        try:
            return self._client.create_source_upload(
                ZipUpload={'Digest': digest},
            )
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to create source upload: {e}')

    def create_deployment(
        self,
        app_name,
        environment,
        source,
        description,
        branch_arn=None,
        publishable_key_action=None,
        tags=None,
    ):
        """POST /apps/{AppName}/environments/{EnvironmentName}/deployments.

        ``branch_arn`` is sent as ``BranchArn`` only when given. It names
        the branch the deployment runs against, for an app with a backend
        (a frontend-only app has no branches). The branch must already
        exist in the same app and environment, and in the production
        environment it must be the production branch; the service never
        creates a branch for it. Without it the service picks the branch
        and creates it if it does not exist yet: the production branch in
        the production environment, and in any other environment the
        ``source-upload`` branch for a source upload, which is every CLI
        deploy.

        ``publishable_key_action`` is sent as ``PublishableKeyAction``
        only when given, and the only value the CLI sends is
        ``CREATE_NEW`` (from ``deploy --create-publishable-key``), which
        mints a fresh publishable key for the branch and injects it into
        this deployment and every later one. Omitting the field leaves
        the service on its own default, which reuses the branch's
        current key -- so a plain deploy never rotates a key by
        accident.

        There is no per-deployment promotion control. Whether the
        environment's leader alias follows this deployment is decided
        asynchronously by the service from the environment's
        ``EnvironmentAliasConfig.RoutingMode`` (``AUTO_ROUTE_TO_LATEST`` or
        ``MANUAL``), which is managed by
        ``amplifygen3 env edit --auto-promote``, not by anything sent here.

        ``tags`` is sent as ``Tags`` when given. They go on the deployment
        only.
        """
        kwargs = {
            'AppName': app_name,
            'EnvironmentName': environment,
            'SourceConfig': source,
            'Description': description,
        }
        if branch_arn is not None:
            kwargs['BranchArn'] = branch_arn
        if publishable_key_action is not None:
            kwargs['PublishableKeyAction'] = publishable_key_action
        if tags is not None:
            kwargs['Tags'] = tags
        try:
            return self._client.create_deployment(**kwargs)
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to create deployment: {e}')

    def get_deployment(self, app_name, environment, deployment_id):
        """GET /apps/{A}/environments/{E}/deployments/{DeploymentId}.

        A 404 (``ResourceNotFoundException`` / ``NotFoundException``) is
        surfaced as ``AmplifyResourceNotFoundError`` naming the deployment id,
        environment, and app, mirroring ``delete_deployment``. This lets
        callers (e.g. the cache ``DeploymentResolver``) distinguish a
        non-existent ``--deployment-id`` from other failures. Any other
        ``ClientError`` is translated to a generic ``AmplifyError``.
        """
        try:
            return self._client.get_deployment(
                AppName=app_name,
                EnvironmentName=environment,
                DeploymentId=deployment_id,
            )
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to get deployment: {e}')

    def delete_deployment(self, app_name, environment, deployment_id):
        """DELETE /apps/{A}/environments/{E}/deployments/{DeploymentId}."""
        try:
            return self._client.delete_deployment(
                AppName=app_name,
                EnvironmentName=environment,
                DeploymentId=deployment_id,
            )
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to delete deployment: {e}')

    def authorize_fork_pr_deployment(
        self,
        app_name,
        environment,
        commit_sha,
        pull_request_number=None,
    ):
        """POST /apps/{AppName}/fork-pr-authorizations.

        Calls ``AcceptForkPullRequestDeployment``. Records maintainer
        authorization for one fork pull-request commit to be deployed to
        ``environment``. Fork PRs carry untrusted code, so Amplify does
        not build them automatically; the Block-Fork gate reads the row
        written here when ``CreateDeployment`` runs for a fork-PR commit
        and permits the deployment only when a matching row exists.

        Authorization is scoped to the exact commit, which is the
        security guarantee: a later push to the same pull request has a
        different ``CommitSha`` and needs authorizing again.

        Idempotent. A repeat call for the same
        ``(app, environment, commit)`` returns 200 with
        ``Outcome: ALREADY_ACCEPTED``. The outcome says only whether the
        authorization was newly recorded. Every call, first or repeat,
        replays the commit's waiting event if there is one, and the response
        does not say whether there was, so a caller cannot tell from it
        whether a build started.

        There is no pending-event-specific error, so a
        ``ResourceNotFoundException`` -- meaning the
        app, environment, or fork-PR event itself is not found -- maps
        to a plain ``AmplifyResourceNotFoundError`` with the service's
        own message.
        """
        kwargs = {
            'AppName': app_name,
            'EnvironmentName': environment,
            'CommitSha': commit_sha,
        }
        if pull_request_number is not None:
            kwargs['PullRequestNumber'] = pull_request_number
        try:
            return self._client.accept_fork_pull_request_deployment(**kwargs)
        except AmplifyResourceNotFoundError:
            raise
        except ValidationError:
            raise
        except AmplifyError as e:
            raise e.with_message(
                f'Failed to authorize fork pull-request deployment: {e}'
            )

    def get_alias(self, app_name, environment_name, alias_name):
        """GET /apps/{A}/environments/{E}/aliases/{AliasName}."""
        try:
            return self._client.get_alias(
                AppName=app_name,
                EnvironmentName=environment_name,
                AliasName=alias_name,
            )
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to get alias: {e}')

    def list_aliases(self, app_name, environment_name):
        """GET /apps/{A}/environments/{E}/aliases — auto-paginates."""
        results = []
        next_token = None
        while True:
            kwargs = {
                'AppName': app_name,
                'EnvironmentName': environment_name,
            }
            if next_token:
                kwargs['NextToken'] = next_token
            try:
                page = self._client.list_aliases(**kwargs)
            except AmplifyResourceNotFoundError:
                raise
            except AmplifyError as e:
                raise e.with_message(f'Failed to list aliases: {e}')
            results.extend(page.get('Aliases', []))
            next_token = page.get('NextToken')
            if not next_token:
                break
        return results

    def get_environment_alias(self, app_name, environment_name):
        """Return the environment's leader alias, or ``None``.

        Lists the environment's aliases and returns the one whose
        ``Type == 'ENVIRONMENT'`` — the leader/domain pointer that always
        exists once the environment has an active deployment. Resolving by
        type rather than by name means callers do NOT need to know the
        alias-naming convention, which differs between custom environments
        (``env-<name>``) and the built-in ``preview`` / ``production``
        aliases.

        Returns ``None`` when the environment has no leader alias yet
        (e.g. before the first deploy is promoted). Propagates
        :class:`AmplifyResourceNotFoundError` from :meth:`list_aliases` when
        the *environment itself* does not exist, and :class:`AmplifyError`
        on other failures; callers decide how to degrade.
        """
        aliases = self.list_aliases(app_name, environment_name)
        return next(
            (a for a in aliases if a.get('Type') == 'ENVIRONMENT'),
            None,
        )

    def update_alias_routing(
        self,
        app_name,
        environment_name,
        alias_name,
        deployment_id,
    ):
        """PATCH /apps/{A}/environments/{E}/aliases/{AliasName}/routing.

        Repoints an ENVIRONMENT-type alias (the environment leader/domain
        pointer) at ``deployment_id`` with a single 100%-weight routing
        entry — an instant, rebuild-free traffic switch used by
        ``aws amplifygen3 deployment promote`` to roll back or forward.
        """
        try:
            return self._client.update_alias_routing(
                AppName=app_name,
                EnvironmentName=environment_name,
                AliasName=alias_name,
                RoutingConfig=[{'DeploymentId': deployment_id, 'Weight': 100}],
            )
        except AmplifyResourceNotFoundError:
            raise
        except ValidationError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to promote deployment: {e}')

    def delete_alias(self, app_name, environment_name, alias_name):
        """DELETE /apps/{A}/environments/{E}/aliases/{AliasName}.

        Removes a routing alias (e.g. a branch or pull-request preview
        URL). The alias is tombstoned server-side; the deployment it
        routed to is untouched and remains in history.
        """
        try:
            return self._client.delete_alias(
                AppName=app_name,
                EnvironmentName=environment_name,
                AliasName=alias_name,
            )
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to delete alias: {e}')

    def stop_gradual_rollout(
        self,
        app_name,
        environment_name,
        alias_name,
    ):
        """POST /apps/{A}/environments/{E}/aliases/{AliasName}/rollout/cancel.

        Stops an in-progress gradual rollout for the environment (leader)
        alias and shifts 100% of traffic back to the previous stable
        deployment within seconds. The aborted canary deployment's
        artifacts are retained (the deployment is removed from the rollout,
        not deleted). The request body is empty; the alias is keyed by
        ``(AppName, EnvironmentName, AliasName)``, not by a canary
        deployment id.

        Only a rollout that is IN_PROGRESS can be cancelled. For any other
        (CANCELLED, COMPLETED, or already at 100%) the service returns
        a ValidationException, not a 404, so it surfaces as
        ``ValidationError``; a ``ResourceNotFoundError`` here means the
        app, environment, or alias itself does not exist.
        """
        return self._client.cancel_gradual_rollout(
            AppName=app_name,
            EnvironmentName=environment_name,
            AliasName=alias_name,
        )

    # ------------------------------------------------------------------
    # Branch-level operations
    # ------------------------------------------------------------------

    def list_branches(self, app_name, environment_name, max_results=None):
        """GET /apps/{AppName}/environments/{EnvironmentName}/branches.

        Auto-paginates and returns the flattened ``Branches`` list. Each
        item is a summary -- ``BranchName``, ``BranchArn``, ``CreatedAt``
        and, for a branch created from a git branch, ``GitBranchName``. A
        summary carries no backend URL; :meth:`get_branch` returns it.

        A ``BranchArn`` from here is what :meth:`list_api_keys`,
        :meth:`get_api_key` and :meth:`revoke_api_key` take. An app
        without a backend has no branches.

        Not to be confused with :meth:`can_access_git_repository`, which
        calls the git-connection ``ListGitBranches``: the service reused
        the ``ListBranches`` name for this Branch-resource operation.
        """
        results = []
        next_token = None
        while True:
            kwargs = {
                'AppName': app_name,
                'EnvironmentName': environment_name,
            }
            if max_results is not None:
                kwargs['MaxResults'] = int(max_results)
            if next_token:
                kwargs['NextToken'] = next_token
            try:
                page = self._client.list_branches(**kwargs)
            except ValidationError:
                raise
            except AmplifyResourceNotFoundError:
                raise
            except AmplifyError as e:
                raise e.with_message(f'Failed to list branches: {e}')
            results.extend(page.get('Branches', []))
            next_token = page.get('NextToken')
            if not next_token:
                break
        return results

    def get_branch(self, app_name, environment_name, branch_name):
        """GET /apps/{AppName}/environments/{EnvironmentName}/branches/{BranchName}.

        The response carries the branch's identifiers, ``BranchArn``,
        ``CreatedAt``, and -- once the backend is provisioned --
        ``Backend.Url``, the branch's backend endpoint. ``Backend`` can
        also carry ``DatabaseConfig`` (the database settings applied to
        the branch's cluster), ``DatabaseConnection`` (how to reach the
        branch's database through the Postgres relay: ``Host``, ``Port``,
        ``Username``, ``DatabaseName``) and ``Auth`` (the auth config its
        live deployment sent); the service leaves each out when the
        backend service does not report it.
        """
        try:
            return self._client.get_branch(
                AppName=app_name,
                EnvironmentName=environment_name,
                BranchName=branch_name,
            )
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to get branch: {e}')

    def delete_branch(self, app_name, environment_name, branch_name):
        """DELETE /apps/{AppName}/environments/{EnvironmentName}/branches/{BranchName}.

        The service deletes the branch and its data
        asynchronously, so a successful call means the deletion was
        accepted rather than finished. It refuses the production branch
        with a ``ValidationException``, which arrives here as
        :class:`ValidationError` and is re-raised unwrapped so the
        caller reports the service's own wording.
        """
        try:
            self._client.delete_branch(
                AppName=app_name,
                EnvironmentName=environment_name,
                BranchName=branch_name,
            )
        except ValidationError:
            raise
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to delete branch: {e}')
        return None

    def get_restore_window(self, branch_arn):
        """GET /branches/restore-window -- the restorable time range.

        ``branch_arn`` must be the production branch of the Production
        environment; any other branch is a ``ValidationException``.

        Returns ``EarliestRestorableTime`` and ``LatestRestorableTime``,
        the inclusive range a :meth:`restore_branch` call may target.
        Both are absent together, with a 200 rather than an error, when
        no restorable window exists yet -- a backend too new for
        continuous backups, or a production branch with no completed
        deployment. The window is read live per call, so its latest bound
        advances continuously.
        """
        return self._client.get_restore_window(BranchArn=branch_arn)

    def restore_branch(self, branch_arn, restore_to_time):
        """POST /branches/restore -- restore production into a new branch.

        ``branch_arn`` must be the production branch. The restore is
        connect-and-read only: production is left untouched and no
        deployment is repointed. Returns the new branch's ``BranchArn``;
        the restore itself runs asynchronously.

        Idempotent by ``RestoreToTime`` truncated to whole seconds, so a
        retry of the same point returns the branch the first call made
        rather than creating a second. A point whose restore *failed* is
        the one exception: that is a ``ConflictException`` naming the
        branch to delete before trying again.
        """
        return self._client.restore_branch(
            BranchArn=branch_arn,
            RestoreToTime=restore_to_time,
        )

    # ------------------------------------------------------------------
    # Tagging operations
    # ------------------------------------------------------------------

    def list_tags_for_resource(self, resource_arn):
        """GET /tags/{resourceArn} — the tags on one resource, as a dict.

        Takes the ARN of any taggable resource: an app, environment,
        branch, alias, deployment, domain association, network connector
        or integration. A resource with no tags gives ``{}``. Errors are
        left to the caller, which knows which resource it asked about.
        """
        response = self._client.list_tags_for_resource(
            resourceArn=resource_arn
        )
        return response.get('Tags') or {}

    # ------------------------------------------------------------------
    # ISR cache operations
    # ------------------------------------------------------------------

    def purge_cache(
        self,
        app_name,
        environment,
        deployment_id,
        cache_tags,
    ):
        """POST /runtime/reset-cache — drop matching ISR cache entries (202).

        Calls ``ResetCache``. Submits a single request scoped to ``cache_tags``
        for the target deployment and returns the response dict (the service
        echoes the request). Wire errors are translated by the client wrapper,
        so no local handling is needed.
        """
        return self._client.reset_cache(
            AppName=app_name,
            EnvironmentName=environment,
            DeploymentId=deployment_id,
            CacheTags=cache_tags,
        )

    def revalidate_cache(
        self,
        app_name,
        environment,
        deployment_id,
        cache_tags,
        expiration_period=None,
    ):
        """POST /runtime/start-cache-revalidation — mark entries stale (202).

        Calls ``StartCacheRevalidation``. Submits a
        single request scoped to ``cache_tags`` for the target
        deployment and returns the response dict. ``expiration_period``
        is the value of the optional ``--expiration-period`` CLI option
        (a non-negative integer); it is included in the request only
        when not ``None`` and omitted otherwise. Wire errors are
        translated by the client wrapper, so no local handling is
        needed.
        """
        kwargs = {
            'AppName': app_name,
            'EnvironmentName': environment,
            'DeploymentId': deployment_id,
            'CacheTags': cache_tags,
        }
        if expiration_period is not None:
            kwargs['ExpirationPeriodSeconds'] = expiration_period
        return self._client.start_cache_revalidation(**kwargs)

    # ------------------------------------------------------------------
    # Backend-branch key operations
    # ------------------------------------------------------------------

    def list_api_keys(self, branch_arn, status=None):
        """GET /backend-branches/api-keys -- auto-paginates via NextToken.

        ``branch_arn`` is a branch ARN (``.../environment/<env>/branch/
        <name>``, see :meth:`list_branches`), not the backend branch ARN
        the backend-branch operations take. Returns the flattened
        ``ApiKeys`` list: metadata only (``ApiKeyId``, ``Status``, and the
        created/updated timestamps). The key value is never listed;
        :meth:`get_api_key` returns it. ``status``
        (``ACTIVE``/``INACTIVE``) filters server-side; omitted, both
        match.

        There is no key-type filter, and the key shapes carry no
        ``KeyType``, ``Name`` or ``AuthScheme``: every key the service
        creates is a publishable bearer key with no name. A development
        branch's backend can hold a key of another kind, which is listed
        alongside the rest and cannot be told apart.
        """
        results = []
        next_token = None
        while True:
            kwargs = {'BranchArn': branch_arn}
            if status:
                kwargs['Status'] = status
            if next_token:
                kwargs['NextToken'] = next_token
            page = self._client.list_api_keys(**kwargs)
            results.extend(page.get('ApiKeys', []))
            next_token = page.get('NextToken')
            if not next_token:
                break
        return results

    def get_api_key(self, branch_arn, api_key_id):
        """GET /backend-branches/api-keys/{ApiKeyId} -- one key, with value.

        ``branch_arn`` is a branch ARN, as for :meth:`list_api_keys`. The
        response carries ``ApiKey`` (a bearer credential; never log it)
        alongside the key's metadata and ``Status``.
        """
        return self._client.get_api_key(
            BranchArn=branch_arn,
            ApiKeyId=api_key_id,
        )

    def revoke_api_key(self, branch_arn, api_key_id):
        """POST /backend-branches/api-keys/{ApiKeyId}/revoke.

        ``branch_arn`` is a branch ARN, as for :meth:`list_api_keys`. Sets
        the key's ``Status`` to ``INACTIVE`` (the record is kept, not
        deleted). The response carries ``ApiKeyId`` and the new
        ``Status``.
        """
        return self._client.revoke_api_key(
            BranchArn=branch_arn,
            ApiKeyId=api_key_id,
        )

    # ------------------------------------------------------------------
    # Domain association operations
    # ------------------------------------------------------------------

    def create_domain_association(
        self,
        app_name,
        domain_name,
        routing,
        dns_management_type,
        tags=None,
    ):
        """POST /apps/{AppName}/domains — associate a custom domain.

        ``CertificateSettings`` is deliberately absent. The model dropped
        it from both domain-association requests when CUSTOM certificate
        support was deferred past GA, so there is no member to send. No
        CLI command ever populated it.

        ``tags`` is sent as ``Tags`` when given.
        """
        kwargs = {
            'AppName': app_name,
            'DomainName': domain_name,
            'Routing': routing,
            'DnsManagementType': dns_management_type,
        }
        if tags is not None:
            kwargs['Tags'] = tags
        try:
            return self._client.create_domain_association(**kwargs)
        except AmplifyQuotaExceededError as e:
            raise e.with_message(
                f"App '{app_name}' has reached the custom-domain limit: {e}"
            )

    def get_domain_association(self, app_name, domain_name):
        """GET /apps/{AppName}/domains/{DomainName}."""
        try:
            return self._client.get_domain_association(
                AppName=app_name,
                DomainName=domain_name,
            )
        except ValidationError:
            raise
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to get domain association: {e}')

    def update_domain_association(
        self,
        app_name,
        domain_name,
        *,
        routing=None,
        dns_management_type=None,
    ):
        """PATCH /apps/{AppName}/domains/{DomainName} — PATCH update.

        ``CertificateSettings`` is deliberately absent; see
        :meth:`create_domain_association`.
        """
        kwargs = {
            'AppName': app_name,
            'DomainName': domain_name,
        }
        if routing is not None:
            kwargs['Routing'] = routing
        if dns_management_type is not None:
            kwargs['DnsManagementType'] = dns_management_type

        # Only AppName + DomainName means nothing to update.
        if len(kwargs) == 2:
            raise InternalCLIError(
                'update_domain_association called with no fields to update',
            )

        return self._client.update_domain_association(**kwargs)

    def delete_domain_association(self, app_name, domain_name):
        """DELETE /apps/{AppName}/domains/{DomainName}.

        Returns the response (status DELETING) on success.
        """
        try:
            return self._client.delete_domain_association(
                AppName=app_name,
                DomainName=domain_name,
            )
        except ValidationError:
            raise
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to delete domain association: {e}')

    def list_domain_associations(self, app_name):
        """GET /apps/{AppName}/domains — auto-paginates via NextToken.

        Returns the flattened list of DomainAssociation summaries (possibly
        empty).
        """
        results = []
        next_token = None
        while True:
            kwargs = {'AppName': app_name}
            if next_token:
                kwargs['NextToken'] = next_token
            try:
                page = self._client.list_domain_associations_for_app(**kwargs)
            except ValidationError:
                raise
            except AmplifyResourceNotFoundError:
                raise
            except AmplifyError as e:
                raise e.with_message(
                    f'Failed to list domain associations: {e}'
                )
            results.extend(page.get('DomainAssociations', []))
            next_token = page.get('NextToken')
            if not next_token:
                break
        return results

    def list_domain_associations_for_account(self):
        """GET /domains — auto-paginates via NextToken.

        Returns the flattened list of account-wide DomainAssociation
        account summaries (each carries AppName for attribution),
        unchanged. Not app-scoped, so it never returns
        ResourceNotFoundException.
        """
        results = []
        next_token = None
        while True:
            kwargs = {}
            if next_token:
                kwargs['NextToken'] = next_token
            try:
                page = self._client.list_domain_associations_for_account(
                    **kwargs
                )
            except ValidationError:
                raise
            except AmplifyResourceNotFoundError:
                raise
            except AmplifyError as e:
                raise e.with_message(
                    f'Failed to list domain associations for account: {e}'
                )
            results.extend(page.get('DomainAssociations', []))
            next_token = page.get('NextToken')
            if not next_token:
                break
        return results

    # ------------------------------------------------------------------
    # Identity provider configuration operations
    # ------------------------------------------------------------------

    def put_identity_provider_config(
        self,
        app_name,
        identity_provider_name,
        idp_type,
        config,
        client_token=None,
    ):
        """PUT /apps/{AppName}/identity-provider-config.

        IdentityProviderConfig is a tagged union; ``idp_type`` selects the
        variant ('oidc' or 'idc') and ``config`` is its body. The internal
        token is mapped to the wire member through
        :data:`IDP_TYPE_TO_WIRE_MEMBER` -- the union members are not the
        lowercase tokens the CLI uses.
        """
        idp_type = idp_type.lower()
        if idp_type not in IDP_TYPE_TO_WIRE_MEMBER:
            expected = ' or '.join(repr(t) for t in IDP_TYPE_TO_WIRE_MEMBER)
            raise InternalCLIError(
                f"Unsupported identity provider type '{idp_type}'. "
                f"Expected {expected}.",
            )
        kwargs = {
            'AppName': app_name,
            'IdentityProviderName': identity_provider_name,
            'IdentityProviderConfig': {
                IDP_TYPE_TO_WIRE_MEMBER[idp_type]: config,
            },
        }
        if client_token is not None:
            kwargs['ClientToken'] = client_token
        try:
            return self._client.put_identity_provider_config(**kwargs)
        except ValidationError:
            raise
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(
                f'Failed to set identity provider config: {e}'
            )

    def get_identity_provider_config(self, app_name):
        """GET /apps/{AppName}/identity-provider-config."""
        try:
            return self._client.get_identity_provider_config(
                AppName=app_name,
            )
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(
                f'Failed to get identity provider config: {e}'
            )

    def delete_identity_provider_config(self, app_name):
        """DELETE /apps/{AppName}/identity-provider-config.

        Blocked by the service while any environment still has
        access control enabled.
        """
        try:
            return self._client.delete_identity_provider_config(
                AppName=app_name,
            )
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(
                f'Failed to delete identity provider config: {e}'
            )

    # ------------------------------------------------------------------
    # Access control operations
    # ------------------------------------------------------------------

    def enable_access_control(
        self,
        app_name,
        environment_name,
        *,
        scope=None,
        rule=None,
        rule_conditions=None,
        client_token=None,
    ):
        """POST /apps/{A}/environments/{E}/access-control."""
        kwargs = {
            'AppName': app_name,
            'EnvironmentName': environment_name,
        }
        if scope is not None:
            kwargs['Scope'] = scope
        rule_union = build_access_control_rule(rule, rule_conditions)
        if rule_union is not None:
            kwargs['Rule'] = rule_union
        if client_token is not None:
            kwargs['ClientToken'] = client_token
        try:
            return self._client.enable_access_control(**kwargs)
        except ValidationError:
            raise
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to enable access control: {e}')

    def get_access_control(self, app_name, environment_name):
        """GET /apps/{A}/environments/{E}/access-control."""
        try:
            return self._client.get_access_control(
                AppName=app_name,
                EnvironmentName=environment_name,
            )
        except AmplifyResourceNotFoundError:
            raise
        except AmplifyError as e:
            raise e.with_message(f'Failed to get access control: {e}')

    def update_access_control(
        self,
        app_name,
        environment_name,
        *,
        scope=None,
        rule=None,
        rule_conditions=None,
        client_token=None,
    ):
        """PATCH /apps/{A}/environments/{E}/access-control."""
        kwargs = {
            'AppName': app_name,
            'EnvironmentName': environment_name,
        }
        if scope is not None:
            kwargs['Scope'] = scope
        rule_union = build_access_control_rule(rule, rule_conditions)
        if rule_union is not None:
            kwargs['Rule'] = rule_union
        if client_token is not None:
            kwargs['ClientToken'] = client_token

        # ClientToken alone is not an update; require a mutable field.
        if not any(k in kwargs for k in ('Scope', 'Rule')):
            raise InternalCLIError(
                'update_access_control called with no fields to update',
            )

        return self._client.update_access_control(**kwargs)

    def disable_access_control(self, app_name, environment_name):
        """DELETE /apps/{A}/environments/{E}/access-control."""
        return self._client.disable_access_control(
            AppName=app_name,
            EnvironmentName=environment_name,
        )

    def list_access_controls(self, app_name, max_results=None):
        """GET /apps/{AppName}/access-controls — auto-paginates.

        Returns the flattened list of AccessControlSummary items (possibly
        empty).
        """
        results = []
        next_token = None
        while True:
            kwargs = {'AppName': app_name}
            if max_results is not None:
                kwargs['MaxResults'] = int(max_results)
            if next_token:
                kwargs['NextToken'] = next_token
            try:
                page = self._client.list_access_controls(**kwargs)
            except ValidationError:
                raise
            except AmplifyResourceNotFoundError:
                raise
            except AmplifyError as e:
                raise e.with_message(f'Failed to list access controls: {e}')
            results.extend(page.get('AccessControls', []))
            next_token = page.get('NextToken')
            if not next_token:
                break
        return results

    # ------------------------------------------------------------------
    # Presigned URL upload (not a modeled operation)
    # ------------------------------------------------------------------

    # Timeouts for presigned PUT uploads when --cli-connect-timeout and
    # --cli-read-timeout are not passed.
    _PRESIGNED_CONNECT_TIMEOUT = 10
    _PRESIGNED_READ_TIMEOUT = 300

    def _presigned_tls_kwargs(self):
        """TLS pool settings honouring the global TLS verification options.

        botocore applies ``verify`` for the service client, but the
        presigned PUT builds its own urllib3 pool and so inherits nothing.
        Without this, disabling certificate verification would fix the API
        calls and still fail the upload, and a custom CA bundle would be
        honoured on one leg of the same command but not the other.

        Mirrors :meth:`botocore.httpsession.URLLib3Session._setup_ssl_cert`:
        a falsy ``verify`` disables verification outright, a truthy one
        selects the bundle. ``None`` means neither flag was passed, so the
        session's ``ca_bundle`` config/env value applies, then the bundled
        CA file.
        """
        if self._verify is False:
            return {'cert_reqs': 'CERT_NONE', 'ca_certs': None}
        ca_bundle = self._verify if isinstance(self._verify, str) else None
        if not ca_bundle:
            ca_bundle = self._session.get_config_variable('ca_bundle')
        if not ca_bundle:
            ca_bundle = os.path.join(
                os.path.dirname(_botocore.__file__), 'cacert.pem'
            )
        return {'cert_reqs': 'CERT_REQUIRED', 'ca_certs': ca_bundle}

    def _get_presigned_pool(self, url):
        """Return a urllib3 PoolManager/ProxyManager for presigned PUTs."""
        proxies = get_environ_proxies(url)
        proxy_url = proxies.get('https') or proxies.get('http') or None

        if (
            self._presigned_pool is not None
            and self._presigned_pool_proxy == proxy_url
        ):
            return self._presigned_pool

        tls_kwargs = self._presigned_tls_kwargs()

        timeout = urllib3.Timeout(
            connect=self._presigned_connect_timeout,
            read=self._presigned_read_timeout,
        )

        if proxy_url:
            self._presigned_pool = urllib3.ProxyManager(
                proxy_url, timeout=timeout, **tls_kwargs
            )
        else:
            self._presigned_pool = urllib3.PoolManager(
                timeout=timeout, **tls_kwargs
            )
        self._presigned_pool_proxy = proxy_url
        return self._presigned_pool

    def put_presigned_url(self, url, data, checksum=None):
        """PUT data to a presigned URL (e.g. a source upload URL).

        Presigned URLs carry their own auth credentials in the query
        string, so no SigV4 signing is applied -- which is also why no
        failure here may quote the URL back to the customer.

        Transport failures are classified by whether the upload could
        have landed, because this is a large non-idempotent PUT and
        "did it land?" is the question the caller has to answer before
        retrying. A non-2xx response is the endpoint answering rather
        than a transport failure: a 5xx is the endpoint failing
        internally and is worth retrying, anything else is not
        classified further here. The message is specified, so it is
        left alone.
        """
        headers = {'Content-Type': 'application/zip'}
        if checksum:
            headers['x-amz-checksum-sha256'] = checksum

        pool = self._get_presigned_pool(url)
        try:
            resp = pool.request('PUT', url, body=data, headers=headers)
        except urllib3.exceptions.HTTPError as e:
            raise translate_urllib3_error(e) from e
        if resp.status >= 500:
            # AmplifyServiceError is documented as needing a request id so
            # the failure can be correlated service-side. from_client_error
            # cannot be used here (no botocore ClientError), so the id is
            # lifted off the S3 response headers directly.
            resp_headers = getattr(resp, 'headers', None) or {}
            raise AmplifyServiceError(
                f'Failed to upload source: HTTP {resp.status}',
                request_id=resp_headers.get('x-amz-request-id'),
                status=resp.status,
            )
        if resp.status not in (200, 204):
            raise UnexpectedResponseError(
                f'Failed to upload source: HTTP {resp.status}',
            )
