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
import json
import logging
import os
import sys

from botocore.exceptions import BotoCoreError, ClientError

from awscli.customizations.amplifygen3._progress import (
    Ticker,
    format_elapsed,
    progress_enabled,
)
from awscli.customizations.amplifygen3.api import (
    configured_region,
    resolve_account_id,
)
from awscli.customizations.amplifygen3.arn_utils import build_environment_arn
from awscli.customizations.amplifygen3.constants import SERVICE_PRINCIPAL
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyQuotaExceededError,
    AuthError,
)
from awscli.customizations.amplifygen3.clients import create_aux_client
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK

logger = logging.getLogger(__name__)

# IAM is eventually consistent: after CreateRole + AttachRolePolicy land on
# one IAM plane, replication to the regional read endpoints and to downstream
# services' caches takes a few seconds. Amplify's CreateApp /
# CreateDeployment eagerly assumes the role to validate it — if that happens
# during the replication window, the assume-role call fails with
# NoSuchEntity or AccessDenied, both of which surface as
# RoleNotAssumableException.
#
# We can't ``sts:AssumeRole`` from the CLI to probe directly because the
# role's trust policy only allows the Amplify service principals (the CLI's
# identity is not on it). What we *can* observe from here is IAM's own
# read-after-write consistency: poll ``list_attached_role_policies`` until
# the role and its ``PowerUserAccess`` attachment show up. That covers
# the dominant component of the propagation window. Any residual
# cross-service replication that lags surfaces later as a normal Amplify API
# error the user can retry.
#
# Schedule: probe immediately, then sleep 1s, 2s, 3s, 4s, 5s between
# subsequent probes (6 probes total, 15s budget, exits early on first
# success). Tests skip the wait via the env var below.
_INTER_PROBE_SLEEPS_SECONDS = (1, 2, 3, 4, 5)
_SKIP_PROPAGATION_WAIT_ENV_VAR = 'AWS_AMPLIFY_SKIP_IAM_PROPAGATION_WAIT'


def _build_environment_arn(region, account_id, app_name, env_name):
    """Build the ``EnvironmentArn`` that scopes the role's trust policy.

    The ARN is built client-side because the role is created before the
    environment exists (CreateRole precedes CreateEnvironment). ``region`` is
    the one the service places the environment in: the user's configured
    region (:func:`~awscli.customizations.amplifygen3.api.configured_region`).
    """
    return build_environment_arn(region, account_id, app_name, env_name)


def _build_assume_role_policy(account_id, environment_arn):
    """Build the trust policy letting the Amplify Gen3 service principal
    assume the role.

    The two ``Condition`` keys are confused-deputy guards: the principal can
    only assume the role for this account (``aws:SourceAccount``) and this
    environment (``aws:SourceArn``). Both vary per call, so the document is
    built here rather than kept as a constant.
    """
    return json.dumps(
        {
            'Version': '2012-10-17',
            'Statement': [
                {
                    'Sid': 'AWSAmplifyGen3Service',
                    'Effect': 'Allow',
                    'Principal': {'Service': SERVICE_PRINCIPAL},
                    'Action': 'sts:AssumeRole',
                    'Condition': {
                        'StringEquals': {
                            'aws:SourceAccount': account_id,
                        },
                        'ArnEquals': {
                            'aws:SourceArn': environment_arn,
                        },
                    },
                },
            ],
        }
    )


_ROLE_NAME_PREFIX = 'Amplify'
_ROLE_APP_MAX_LEN = 18
_ROLE_ENV_MAX_LEN = 16
_ROLE_HASH_LEN = 8


def _build_role_name(app_name, env_name):
    """Build a unique IAM role name that fits within 64 characters.

    Format: Amplify-{app|trunc:18}-{env|trunc:16}-role-{hash|trunc:8}

    The hash is derived from random bytes (``os.urandom``) so each invocation
    produces a distinct role name. Callers must persist the returned name if
    they need to reference the role later (e.g. for deletion).

    Maximum length: 7 + 1 + 18 + 1 + 16 + 6 + 8 = 57 characters, inside
    IAM's 64-character role-name limit.
    """
    app_part = app_name[:_ROLE_APP_MAX_LEN]
    env_part = env_name[:_ROLE_ENV_MAX_LEN]
    digest = os.urandom(16).hex()[:_ROLE_HASH_LEN]
    return f'{_ROLE_NAME_PREFIX}-{app_part}-{env_part}-role-{digest}'


def get_amplify_role_name_for_env(role_arn, app_name, env_name):
    """Extract the role name from an IAM role ARN if it is an Amplify-managed
    role for the given app and environment.

    The expected role name format is:
    ``Amplify-{app|trunc:18}-{env|trunc:16}-role-{hash}``.

    Returns the role name string if the ARN matches the expected prefix,
    app part, and environment part. Returns None otherwise (e.g., the
    environment uses a customer-provided role, or the role belongs to a
    different app/environment).
    """
    if not role_arn:
        return None
    try:
        role_name = role_arn.split(':role/')[-1]
    except (AttributeError, IndexError):
        return None
    app_part = app_name[:_ROLE_APP_MAX_LEN]
    env_part = env_name[:_ROLE_ENV_MAX_LEN]
    expected_prefix = f'{_ROLE_NAME_PREFIX}-{app_part}-{env_part}-role-'
    if role_name.startswith(expected_prefix):
        return role_name
    return None


_POWER_USER_ACCESS_POLICY_ARN = 'arn:aws:iam::aws:policy/PowerUserAccess'

# IAM's wire code for an exhausted quota is ``LimitExceeded`` (the modeled
# shape is ``LimitExceededException``); accept both, as the other checks in
# this module do for ``NoSuchEntity`` and ``EntityAlreadyExists``.
_IAM_QUOTA_ERROR_CODES = ('LimitExceeded', 'LimitExceededException')
_ROLE_QUOTA_HINT = (
    'Each environment of an app has its own IAM role in this account. '
    "Delete apps you no longer need with 'aws amplifygen3 app delete', or "
    'request a higher IAM roles quota in Service Quotas.'
)

# CreateRole with Tags also needs iam:TagRole. Without it IAM denies the
# whole call, naming iam:TagRole in the message, and no role is created.
_ACCESS_DENIED_CODES = ('AccessDenied', 'AccessDeniedException')
_TAG_ROLE_ACTION = 'iam:TagRole'
_TAG_ROLE_DENIED_HINT = (
    '--tags also tags the IAM roles this command creates, which needs the '
    'iam:TagRole permission as well as iam:CreateRole. Add iam:TagRole to '
    'your permissions, or run the command without --tags.'
)


def _role_tags(tags):
    """Return the ``--tags`` map as the ``Tags`` list of ``CreateRole``,
    or ``None`` when there are no tags to send.

    *tags* is already checked by ``resource_tags.validate_tags``, whose
    rules, the limit of 50 tags included, IAM also applies.
    """
    if not tags:
        return None
    return [{'Key': key, 'Value': value} for key, value in tags.items()]


def _is_tag_role_denied(exc):
    """Return True when a CreateRole error is IAM refusing the role's
    tags because the caller lacks ``iam:TagRole``."""
    if _error_code(exc) not in _ACCESS_DENIED_CODES:
        return False
    return _TAG_ROLE_ACTION in _error_message(exc)


def _error_code(exc):
    """Extract the AWS error code from any botocore ClientError-shaped
    exception, regardless of which ClientError class it is.

    The vendored botocore is importable as both ``botocore`` and
    ``awscli.botocore`` (see ``awscli.TopLevelImportAliasFinder``), which
    load the same files as two separate modules with distinct
    ``ClientError`` classes. Clients raise the ``botocore`` one, which is
    what the ``except`` clauses here catch; duck-typing on ``response``
    reads the code from either.
    """
    response = getattr(exc, 'response', None)
    if isinstance(response, dict):
        return response.get('Error', {}).get('Code', '')
    return ''


def _error_message(exc):
    """Extract the error message from any ClientError-shaped exception.

    Duck-types on the ``response`` attribute for the same reason
    :func:`_error_code` does, falling back to ``str(exc)`` when the shape is
    absent.
    """
    response = getattr(exc, 'response', None)
    if isinstance(response, dict):
        return response.get('Error', {}).get('Message', str(exc))
    return str(exc)


def _get_role_arn_if_exists(iam, role_name):
    """Return the role ARN if it exists, or None if it does not.

    Any other error is raised as an AmplifyError.
    """
    try:
        response = iam.get_role(RoleName=role_name)
        return response['Role']['Arn']
    except (ClientError, BotoCoreError) as e:
        code = _error_code(e)
        if code in ('NoSuchEntity', 'NoSuchEntityException'):
            return None
        raise AmplifyError(
            f'Failed to check role {role_name}: {_error_message(e)}'
        ) from e


def _create_or_get_role(iam, role_name, assume_role_policy, tags=None):
    """Return the ARN of an existing role or create a new one.

    ``assume_role_policy`` is the trust policy document sent to CreateRole.
    ``tags`` is the ``Tags`` list from :func:`_role_tags`, sent only to a
    role this call creates; a reused role keeps the tags it has.

    Returns a (arn, was_created) tuple. ``was_created`` is True only when a
    fresh CreateRole call succeeded; reused roles return False so callers
    can skip the IAM propagation wait when no new role was provisioned.
    """
    existing_arn = _get_role_arn_if_exists(iam, role_name)
    if existing_arn is not None:
        logger.warning(
            'Role %s already exists and will be reused. '
            'Verify its trust policy is correctly configured.',
            role_name,
        )
        return existing_arn, False

    try:
        kwargs = {
            'RoleName': role_name,
            'AssumeRolePolicyDocument': assume_role_policy,
        }
        if tags:
            kwargs['Tags'] = tags
        response = iam.create_role(**kwargs)
        return response['Role']['Arn'], True
    except (ClientError, BotoCoreError) as e:
        code = _error_code(e)
        if code in ('EntityAlreadyExists', 'EntityAlreadyExistsException'):
            # A concurrent caller created the role between our get_role
            # probe and our create_role call. Re-read the ARN and reuse.
            existing_arn = _get_role_arn_if_exists(iam, role_name)
            if existing_arn is not None:
                logger.warning(
                    'Role %s was created concurrently and will be reused.',
                    role_name,
                )
                return existing_arn, False
        if code in _IAM_QUOTA_ERROR_CODES:
            # The account is at its IAM roles quota (RolesPerAccount). A
            # retry cannot succeed until roles are deleted or the quota is
            # raised, so this is a quota error (exit 247), not a generic
            # failure.
            raise AmplifyQuotaExceededError.from_client_error(
                e,
                f'Failed to create app role: {_error_message(e)}',
                hint=_ROLE_QUOTA_HINT,
                retryable=False,
            ) from e
        if tags and _is_tag_role_denied(e):
            raise AuthError.from_client_error(
                e,
                f'Failed to create app role: {_error_message(e)}',
                hint=_TAG_ROLE_DENIED_HINT,
                retryable=False,
            ) from e
        raise AmplifyError(
            f'Failed to create app role: {_error_message(e)}'
        ) from e


def _attach_power_user_access(iam, role_name):
    """Attach the AWS-managed PowerUserAccess policy to the role.

    Idempotent: AttachRolePolicy returns success when the policy is already
    attached, so no special-case handling is needed for re-runs.
    """
    try:
        iam.attach_role_policy(
            RoleName=role_name,
            PolicyArn=_POWER_USER_ACCESS_POLICY_ARN,
        )
    except (ClientError, BotoCoreError) as e:
        raise AmplifyError(
            f'Failed to attach PowerUserAccess to role {role_name}: '
            f'{_error_message(e)}'
        ) from e


def _is_role_visible(iam, role_name):
    """Return True iff the role and its PowerUserAccess attachment
    are visible to IAM read APIs.

    Treats NoSuchEntity as "not visible yet" (the role hasn't replicated
    to the read plane). An empty AttachedPolicies list means the role
    exists but the attach hasn't replicated — also "not visible yet."
    Any other error propagates so callers see the actual failure rather
    than burning the full retry budget on a permission error.
    """
    try:
        response = iam.list_attached_role_policies(RoleName=role_name)
    except Exception as e:
        if _error_code(e) in ('NoSuchEntity', 'NoSuchEntityException'):
            return False
        raise
    attached = response.get('AttachedPolicies', [])
    return any(
        policy.get('PolicyArn') == _POWER_USER_ACCESS_POLICY_ARN
        for policy in attached
    )


def _wait_for_role_visibility(iam, role_names):
    """Poll IAM read APIs until each freshly-created role is visible.

    Without this, callers like Amplify's CreateApp / CreateDeployment
    race the IAM service and surface RoleNotAssumableException for
    the first 5-15 seconds after CreateRole.

    Probes immediately, then retries with incremental backoff (1s, 2s, 3s,
    4s, 5s) — 6 attempts total, 15s budget, exits early per-role on first
    success. On budget exhaustion logs a warning and returns; downstream
    Amplify API calls may still race the residual cross-service replication
    and the user can retry. Skippable via env var so tests and re-runs
    don't pay the cost.
    """
    if os.environ.get(_SKIP_PROPAGATION_WAIT_ENV_VAR) == '1':
        return
    pending = set(role_names)
    if not pending:
        return

    # On a terminal the wait animates with a clock, so a developer can see
    # it is probing rather than stuck; elsewhere (a pipe, a CI log) the
    # static line is still printed, since an in-place redraw would only
    # leave a trail of half-erased frames in a file.
    #
    # No indent: this command's other lines ("Creating IAM roles for ...")
    # start at column 0, so the spinner and the line that replaces it share
    # that column instead of stepping right and then back.
    ticker = Ticker(enabled=progress_enabled(), indent='')
    label = 'Waiting for IAM role to become available'
    if not ticker.enabled:
        sys.stdout.write(label + '...\n')
        sys.stdout.flush()

    pending = {name for name in pending if not _is_role_visible(iam, name)}
    if not pending:
        # Visible on the first probe, so nothing was waited for and there
        # is nothing to report.
        return

    # The probe re-raises anything but NoSuchEntity (AccessDenied, a
    # throttle), so the line is cleared on every way out: an error message
    # must never print over a spinner frame.
    try:
        for delay in _INTER_PROBE_SLEEPS_SECONDS:
            ticker.sleep_for(label, delay)
            pending = {
                name for name in pending if not _is_role_visible(iam, name)
            }
            if not pending:
                break
    finally:
        ticker.clear()
    # A permanent line once the wait took time, on a terminal, where the
    # ticker replaced the static line: it says what the pause was for, which
    # is otherwise an unexplained gap between "Creating IAM roles" and the
    # next step. When the budget runs out it says so, because the next call
    # may then fail with RoleNotAssumableException.
    if ticker.enabled:
        waited = format_elapsed(ticker.elapsed)
        if pending:
            sys.stdout.write(
                f'IAM role not visible yet after {waited}; continuing\n'
            )
        else:
            sys.stdout.write(f'{CHECK_MARK} IAM role available in {waited}\n')
        sys.stdout.flush()
    if not pending:
        return

    logger.warning(
        'IAM role(s) %s not visible to read APIs after %ds; proceeding '
        'anyway. If the next Amplify API call fails with '
        'RoleNotAssumableException, retry in a few seconds.',
        ', '.join(sorted(pending)),
        sum(_INTER_PROBE_SLEEPS_SECONDS),
    )


def create_iam_role_for_env(
    session,
    app_name,
    env_name,
    region_name=None,
    account_id=None,
    parsed_globals=None,
    tags=None,
):
    """Create the IAM role for a single custom environment.

    Uses :func:`_build_role_name` to generate a unique role name from the app
    and environment names (with a random hash suffix). A name-collision guard
    reuses an existing role if one happens to share the generated name, but
    this is purely defensive against ``os.urandom`` collisions and is not an
    idempotency mechanism — re-running generates a new distinct role.
    ``PowerUserAccess`` is attached after creation. If attaching it or the
    propagation wait fails (Ctrl-C included), the role this call created is
    deleted before the error propagates.

    The trust policy is scoped to the caller's account and the environment's
    ARN (see :func:`_build_assume_role_policy`). Pass ``account_id`` to reuse
    one the caller already resolved via ``validate_aws_credentials`` and skip
    a redundant STS call; when omitted it is resolved here.

    ``tags`` is the command's ``--tags`` map, put on the role when this
    call creates it. Tagging needs ``iam:TagRole`` as well as
    ``iam:CreateRole``.

    Returns a dict: ``{'role_name': '...', 'role_arn': '...'}``.

    Because role names are non-deterministic (random hash), callers must
    persist the returned ``role_name`` if they need to reference the role
    later (e.g. for deletion).
    """
    role_tags = _role_tags(tags)
    iam = create_aux_client(
        session, 'iam', parsed_globals, region_name=region_name
    )
    account_id = account_id or resolve_account_id(session, parsed_globals)
    role_name = _build_role_name(app_name, env_name)
    environment_arn = _build_environment_arn(
        region_name or configured_region(session, parsed_globals),
        account_id,
        app_name,
        env_name,
    )
    assume_role_policy = _build_assume_role_policy(account_id, environment_arn)
    arn, was_created = _create_or_get_role(
        iam, role_name, assume_role_policy, tags=role_tags
    )
    try:
        _attach_power_user_access(iam, role_name)
        if was_created:
            _wait_for_role_visibility(iam, [role_name])
    except BaseException:
        if was_created:
            _delete_created_roles(iam, [role_name])
        raise
    return {'role_name': role_name, 'role_arn': arn}


def warn_role_left_behind(role_name, error):
    """Say on stderr that ``role_name`` could not be deleted after a failure,
    and how to delete it by hand: the role has ``PowerUserAccess`` attached,
    which IAM requires detached before the role can be deleted."""
    sys.stderr.write(
        f'Warning: could not delete IAM role {role_name} after the '
        f'failure ({_error_message(error)}). Delete it with: aws iam '
        f'detach-role-policy --role-name {role_name} --policy-arn '
        f'{_POWER_USER_ACCESS_POLICY_ARN} && aws iam delete-role '
        f'--role-name {role_name}\n'
    )


def _delete_created_roles(iam, role_names):
    """Best-effort rollback of roles a failed create call made.

    Runs while another error is propagating, so a failure here is reported
    on stderr (naming the role, so it can be deleted by hand) rather than
    raised, which would hide the original error. Returns the names of the
    roles it could not delete.
    """
    left_behind = []
    for role_name in role_names:
        try:
            _detach_all_managed_policies(iam, role_name)
            iam.delete_role(RoleName=role_name)
        except Exception as e:
            left_behind.append(role_name)
            warn_role_left_behind(role_name, e)
    return left_behind


def _detach_all_managed_policies(iam, role_name):
    """Detach all managed policies from an IAM role before deletion."""
    try:
        response = iam.list_attached_role_policies(RoleName=role_name)
        for policy in response.get('AttachedPolicies', []):
            iam.detach_role_policy(
                RoleName=role_name,
                PolicyArn=policy['PolicyArn'],
            )
    except (ClientError, BotoCoreError) as e:
        raise AmplifyError(
            f'Failed to detach policies from role {role_name}: '
            f'{_error_message(e)}'
        ) from e


def delete_iam_role_for_env(
    session, role_name, region_name=None, parsed_globals=None
):
    """Delete the Amplify-managed IAM role for a custom environment, if it exists.

    Accepts the ``role_name`` to delete. Checks whether it exists, and if so
    detaches all managed policies then deletes the role.

    Returns True when the role was found and deleted, False when no matching
    Amplify-managed role exists (e.g., the environment used a customer-provided
    role, or the role was already deleted).
    """
    iam = create_aux_client(
        session, 'iam', parsed_globals, region_name=region_name
    )

    if _get_role_arn_if_exists(iam, role_name) is None:
        return False

    _detach_all_managed_policies(iam, role_name)

    try:
        iam.delete_role(RoleName=role_name)
    except (ClientError, BotoCoreError) as e:
        raise AmplifyError(
            f'Failed to delete role {role_name}: {_error_message(e)}'
        ) from e

    return True


def create_iam_roles(
    session,
    app_name,
    region_name=None,
    account_id=None,
    parsed_globals=None,
    tags=None,
):
    """Create IAM roles for the Amplify app's prod and preview environments.

    A unique role name is generated for each environment via :func:`_build_role_name`
    (random hash suffix). A name-collision guard reuses an existing role if one
    happens to share the generated name, but this is purely defensive against
    ``os.urandom`` collisions and is not an idempotency mechanism — re-running
    will generate new distinct roles. ``PowerUserAccess`` is attached to
    each role after creation. If any step fails part-way (Ctrl-C during the
    propagation wait included), the roles this call created are deleted
    before the error propagates; reused roles are left alone. The names of
    any it could not delete are on the error as ``left_behind_roles``.

    Each role's trust policy is scoped to the caller's account and that
    environment's ARN (see :func:`_build_assume_role_policy`). Pass
    ``account_id`` to reuse one the caller already resolved via
    ``validate_aws_credentials`` and skip a redundant STS call; when omitted
    it is resolved here.

    ``tags`` is the command's ``--tags`` map, put on each role this call
    creates. Tagging needs ``iam:TagRole`` as well as ``iam:CreateRole``.

    Returns a list of dicts:
      [
        {'environment_type': 'production', 'role_arn': '...', 'role_name': '...'},
        {'environment_type': 'preview',    'role_arn': '...', 'role_name': '...'},
      ]

    Because role names are non-deterministic (random hash), callers must
    persist the returned ``role_name`` values if they need to reference
    the roles later (e.g. for deletion).
    """
    environments = [
        ('production', 'production'),
        ('preview', 'preview'),
    ]

    role_tags = _role_tags(tags)
    iam = create_aux_client(
        session, 'iam', parsed_globals, region_name=region_name
    )
    account_id = account_id or resolve_account_id(session, parsed_globals)
    region = region_name or configured_region(session, parsed_globals)

    result = []
    created_role_names = []
    # The caller only learns the role names from the return value, so a
    # failure part-way (the second CreateRole, an AttachRolePolicy, or a
    # Ctrl-C during the propagation wait) must delete what this call created
    # here; otherwise those roles are orphaned. Reused roles are left alone.
    try:
        for env_type, env_suffix in environments:
            role_name = _build_role_name(app_name, env_suffix)
            environment_arn = _build_environment_arn(
                region,
                account_id,
                app_name,
                env_suffix,
            )
            assume_role_policy = _build_assume_role_policy(
                account_id,
                environment_arn,
            )
            arn, was_created = _create_or_get_role(
                iam,
                role_name,
                assume_role_policy,
                tags=role_tags,
            )
            if was_created:
                created_role_names.append(role_name)
            _attach_power_user_access(iam, role_name)
            result.append(
                {
                    'environment_type': env_type,
                    'role_arn': arn,
                    'role_name': role_name,
                }
            )

        if created_role_names:
            _wait_for_role_visibility(iam, created_role_names)
    except BaseException as e:
        left_behind = _delete_created_roles(iam, created_role_names)
        if left_behind:
            # For the command to report, beside the warning already printed.
            e.left_behind_roles = left_behind
        raise

    return result
