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
"""``aws amplifygen3 backend publishable-key`` -- read publishable keys.

The ``list``, ``get`` and ``revoke`` subcommands map to ``ListApiKeys``,
``GetApiKey`` and ``RevokeApiKey``. They address the branch by its
branch ARN, so they target ``--app``/``--env`` (the environment's
branch, from ``ListBranches``) or ``--branch-arn``.

There is no create leaf. The service mints a branch's key when it
provisions the backend branch, so this command only reads and revokes
what already exists. ``publishable-key`` is therefore a pure group.

A deployment injects its branch's key as ``AMPLIFY_BACKEND_PUBLISHABLE_KEY``,
so revoking that key breaks the deployed app until the next successful
deployment, which injects a new key: a deployment reuses the recorded key
only while it is active. ``list`` marks the keys the environment's live
deployment carries and ``revoke`` refuses one unless
``--allow-deployed-key`` is given (``--yes`` alone is not enough: agents
always pass it).

Rotating a key is therefore two commands in one order: deploy with
``aws amplifygen3 deploy --create-publishable-key``, which mints a new
key and moves that deployment and every later one onto it, and only then
``revoke`` the old one. Revoking first leaves the running app holding a
dead key, which is what the ``--allow-deployed-key`` guard exists to
prevent.

Which key is live is read from the deployment the environment's alias
serves (``_live_deployment_ids``). That deployment names the key by id
(``Branch.Backend.PublishableKeyId``), which is the id ``ListApiKeys``
returns, so the match needs no key value. A deployment that reports no id
falls back to the value of ``AMPLIFY_BACKEND_PUBLISHABLE_KEY`` it recorded,
compared with ``GetApiKey``. With ``--branch-arn`` the environment is the
one the ARN names. A failed read only warns: it never blocks revoking a
leaked key.
"""

import sys
from collections import OrderedDict

from botocore.exceptions import BotoCoreError

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.arn_utils import parse_branch_arn
from awscli.customizations.amplifygen3.backend.utils import (
    build_branch_arg_table,
    resolve_branch_arn,
)
from awscli.customizations.amplifygen3.constants import (
    BACKEND_PUBLISHABLE_KEY_ENV,
)
from awscli.customizations.amplifygen3.base import (
    AmplifyBaseCommand,
    AmplifyGroupCommand,
    safe_stderr_write,
)
from awscli.customizations.amplifygen3.deploy._timestamps import (
    format_timestamp,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.output import (
    UPDATED_HEADER,
    strip_response_metadata,
    updated_time,
    wants_structured_output,
    write_table,
)
from awscli.customizations.amplifygen3.prompts import (
    confirm_deletion,
    pick_required_option,
    require_interactive,
)
from awscli.customizations.amplifygen3.var.utils import resolve_target_env
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)


_ENV_HELP = (
    "Environment whose backend branch holds the key. Defaults to preview. "
    "Shorthand: -e."
)

#: The variable a deployment carries its branch's publishable key in.
DEPLOYED_KEY_VARIABLE = BACKEND_PUBLISHABLE_KEY_ENV

#: At most this many key values ``list`` reads to find the deployed key:
#: more than a branch's ACTIVE keys (the service caps those, and they are
#: read first), so only a long tail of revoked keys goes unchecked.
MAX_KEY_VALUES_READ = 10

_DEPLOYED_KEY_CONSEQUENCE = (
    "the deployed app's requests are refused until the next successful "
    'deployment, which injects a new key'
)


def _api_client(command, parsed_globals):
    validate_aws_credentials(command._session)
    return AmplifyApiClient(
        command._session,
        region_name=parsed_globals.region,
        endpoint_url=parsed_globals.endpoint_url,
    )


def _resolve_target(api, parsed_args):
    """Return ``(arn, label, environment)``: the branch ARN, how to name
    it, and the ``(app, env)`` it belongs to. With ``--branch-arn`` that is
    the app and environment the ARN names, or ``None`` for a value that
    names none (the service judges its shape)."""
    env_name = resolve_target_env(parsed_args)
    arn, app_name = resolve_branch_arn(api, parsed_args, env_name)
    if app_name is None:
        parsed = parse_branch_arn(arn)
        return arn, arn, parsed[1:3] if parsed else None
    label = f"environment '{env_name}' of app '{app_name}'"
    return arn, label, (app_name, env_name)


def _build_key_id_arg(help_text):
    argument = CustomArgument(
        name='id',
        help_text=(
            help_text + ' If omitted, the command lists the keys to pick '
            'from; in CI (CI=true) you must pass it.'
        ),
        required=False,
    )
    # Not required at the argparse layer so the leaf can prompt; flagged
    # for the docs so the help shows [required].
    argument._DOCUMENT_AS_REQUIRED = True
    return argument


def _pick_key_id(api, arn, target, verb, status=None):
    """The id of the key to ``verb``, picked from one ``ListApiKeys``.

    For ``get`` and ``revoke`` run without ``--id``; the caller has already
    passed :func:`require_interactive`. ``status`` narrows the list the way
    ``list --status`` does (``revoke`` offers only ACTIVE keys).
    """
    keys = api.list_api_keys(arn, status=status)
    if not keys:
        kind = f'{status.lower()} ' if status else ''
        raise AmplifyResourceNotFoundError(
            f'No {kind}publishable keys for {target} to {verb}.'
        )
    rows = OrderedDict(
        (
            f"{key.get('ApiKeyId', '')} ({key.get('Status', '')}, created "
            f"{format_timestamp(key.get('CreatedAt'))})",
            key.get('ApiKeyId', ''),
        )
        for key in keys
    )
    return pick_required_option(f'Select the key to {verb}:', rows)


def _live_deployment_ids(api, app_name, environment):
    """The deployments the environment's own alias serves.

    That is the deployment its ``RoutingConfig`` names and, while a
    gradual rollout is ``IN_PROGRESS``, the rollout's source and target,
    which only ``GetAlias`` reports. Not the latest deployment: a rollback
    or a failed deployment leaves the alias on an older one. Not read: git
    branch and pull request aliases, each deployment's own preview URL, and
    a deployment still running, which goes live only when it succeeds.
    """
    alias = api.get_environment_alias(app_name, environment)
    if alias is None:
        return []
    alias = api.get_alias(app_name, environment, alias['AliasName'])
    routing = list(alias.get('RoutingConfig') or [])
    rollout = alias.get('GradualRolloutState') or {}
    if rollout.get('Status') == 'IN_PROGRESS':
        routing += rollout.get('SourceRoutingConfig') or []
        routing += rollout.get('TargetRoutingConfig') or []
    return list(dict.fromkeys(entry['DeploymentId'] for entry in routing))


def _reported_key_id(deployment):
    """The id of the key a deployment reports it was built with, or None.

    ``GetDeployment``'s ``Branch.Backend.PublishableKeyId``, which the
    service model points at ``GetApiKey`` and ``RevokeApiKey``. Absent on a
    deployment whose branch does not exist -- a frontend-only app has no
    branch and no key -- and on one made before the service reported it.
    """
    branch = deployment.get('Branch') or {}
    return (branch.get('Backend') or {}).get('PublishableKeyId')


def _read_live_deployments(api, app_name, environment):
    """``[(deployment id, deployment, problem)]`` for each deployment the
    environment's alias serves, as ``GetDeployment`` returns it.

    ``problem`` is why one could not be read (its ``deployment`` is then
    None). Raises when the alias itself cannot be read. A caller that needs
    more than the keys (``backend info`` also wants each deployment's branch
    and ``AMPLIFY_BACKEND_URL``) reads once and passes the result to
    :func:`_keys_of`.
    """
    live = []
    for deployment_id in _live_deployment_ids(api, app_name, environment):
        try:
            deployment = api.get_deployment(
                app_name,
                environment,
                deployment_id,
            )
        except (AmplifyError, BotoCoreError) as e:
            live.append(
                (deployment_id, None, f"deployment '{deployment_id}': {e}")
            )
        else:
            live.append((deployment_id, deployment, None))
    return live


def _keys_of(live):
    """``(ids, values, unread)`` for ``live``, from
    :func:`_read_live_deployments`: :func:`_deployed_keys` without the reads."""
    ids, values, unread = set(), set(), []
    for deployment_id, deployment, problem in live:
        if problem:
            unread.append(problem)
            continue
        key_id = _reported_key_id(deployment)
        if key_id:
            ids.add(key_id)
            continue
        variables = deployment.get('EnvironmentVariables')
        if variables is None:
            unread.append(
                f"deployment '{deployment_id}' has no recorded variables"
            )
            continue
        for variable in variables:
            if variable.get('Key') != DEPLOYED_KEY_VARIABLE:
                continue
            if variable.get('Value'):
                values.add(variable['Value'])
            else:
                unread.append(
                    f"deployment '{deployment_id}' does not return the "
                    f'value of {DEPLOYED_KEY_VARIABLE}'
                )
    return ids, values, unread


def _deployed_keys(api, app_name, environment):
    """``(ids, values, unread)``: which keys the environment's live
    deployments inject, and why any live deployment's key is unknown.

    A deployment names the key it was built with by id
    (:func:`_reported_key_id`), which is what ``ListApiKeys`` returns, so an
    id settles the question against the deployment's own record and needs no
    key value at all.

    Where no id is reported, the value of ``AMPLIFY_BACKEND_PUBLISHABLE_KEY``
    in ``EnvironmentVariables`` -- the deployment's own recorded set, the
    variables Amplify injected included -- is the fallback, compared with
    ``GetApiKey`` by the callers. It is only a fallback because it depends on
    the service returning the value: ``GetDeployment`` can type that variable
    SENSITIVE and withhold it, and then the comparison is blind for as long
    as the backend does so, which an id is not.

    ``unread`` carries why a live deployment's key could not be determined:
    its read failed, it recorded no variables, or it withheld the value. A
    deployment that reported an id never lands there. The deployments that
    can be read still are, so one unreadable end of a rollout does not hide
    the key the other end injects.
    """
    return _keys_of(_read_live_deployments(api, app_name, environment))


def _deployed_marks(api, arn, environment, items):
    """``({key id: Deployed}, unread)`` for ``items``.

    ``True`` when a live deployment injects the key. ``False`` when none
    does, or ``None`` when that is unknown: some live deployment's key could
    not be determined (``unread``, from :func:`_deployed_keys`), or the
    key's own value was not read.

    A key a live deployment named by id is marked from that id alone -- no
    ``GetApiKey``, and no cap, so a branch with more keys than
    ``MAX_KEY_VALUES_READ`` is still marked exactly. Only the deployments
    that reported no id leave values behind, and only those make this read
    key values: one ``GetApiKey`` per key, ACTIVE keys first, until every
    remaining value is matched or ``MAX_KEY_VALUES_READ`` are read.
    """
    ids, remaining, unread = _deployed_keys(api, *environment)
    unmatched = None if unread else False
    marks, reads = {}, 0
    for item in sorted(items, key=lambda i: i.get('Status') != 'ACTIVE'):
        key_id = item['ApiKeyId']
        if key_id in ids:
            marks[key_id] = True
        elif not remaining:
            marks[key_id] = unmatched
        elif reads == MAX_KEY_VALUES_READ:
            marks[key_id] = None
        else:
            reads += 1
            value = api.get_api_key(arn, key_id).get('ApiKey')
            marks[key_id] = True if value in remaining else unmatched
            remaining.discard(value)
    return marks, unread


def _is_live_key(api, arn, environment, key_id):
    """Whether ``key_id`` is ACTIVE and a live deployment injects it.

    A live deployment that names ``key_id`` by id answers this from its own
    record; otherwise the key's value decides, against the values the
    deployments that reported no id injected. The one ``GetApiKey`` is made
    either way, for the key's status: an already-revoked key is not the one
    the deployed app runs with, whichever way it was identified, and
    revoking it again is a no-op the guard must not refuse.

    Raises ``AmplifyError`` when the answer is unknown: the key matches
    nothing that could be determined and some live deployment's key could
    not be (``unread``).
    """
    ids, values, unread = _deployed_keys(api, *environment)
    if ids or values:
        try:
            key = api.get_api_key(arn, key_id)
        except AmplifyResourceNotFoundError:
            return False  # The revoke reports the unknown id.
        if key.get('Status') != 'ACTIVE':
            return False
        if key_id in ids or key.get('ApiKey') in values:
            return True
    if unread:
        # Never ends a command: the one caller runs this through
        # _check_live, which warns and revokes anyway (fail open), so it
        # carries no telemetry category.
        raise AmplifyError('; '.join(unread))
    return False


def _warn_unchecked(label, reason):
    safe_stderr_write(
        'Warning: could not check which key the active deployment of '
        f'{label} uses: {reason}\n'
    )


def _check_live(label, check):
    """``check()``, or ``None`` after a warning when its reads fail.

    Fail open: the check exists to stop an accident, and a read the
    caller may not be allowed (or a throttle, or a response the bundled
    model rejects) must not block revoking a leaked key.
    """
    try:
        return check()
    except (AmplifyError, BotoCoreError) as e:
        _warn_unchecked(label, e)
        return None


class PublishableKeyListCommand(AmplifyBaseCommand):
    NAME = 'list'
    DESCRIPTION = (
        "List the keys of an environment's backend branch: id, status "
        'and last update time. Every key the service creates is a '
        'publishable key, so in practice these are the publishable '
        'keys; a key of an older kind on a development branch would be '
        'listed here too, and cannot be told apart. Key values are '
        'never listed; use ``publishable-key get --id <api-key-id>`` to read '
        'one.\n'
        '\n'
        "The key the environment's active deployment injects as "
        'AMPLIFY_BACKEND_PUBLISHABLE_KEY is marked [deployed] ("Deployed": '
        'true in --output json; null when it could not be checked): '
        'revoking it breaks the deployed app. To find it, the command reads '
        "the environment's alias and its active deployment, which names "
        'the '
        'key by id. Only a deployment that reports no id makes the command '
        f'read key values (GetApiKey, at most {MAX_KEY_VALUES_READ}); it '
        'never '
        'prints a value, and a read it is not allowed only warns.'
    )

    def _build_arg_table(self):
        arg_table = build_branch_arg_table(_ENV_HELP)
        arg_table['status'] = CustomArgument(
            name='status',
            help_text='List only ACTIVE or INACTIVE (revoked) keys.',
            choices=['ACTIVE', 'INACTIVE'],
            required=False,
        )
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        api = _api_client(self, parsed_globals)
        arn, target, environment = _resolve_target(api, parsed_args)
        items = api.list_api_keys(arn, status=parsed_args.status)
        marks = {}
        if environment is not None and items:
            marks, unread = _check_live(
                target,
                lambda: _deployed_marks(api, arn, environment, items),
            ) or ({}, [])
            unknown = sum(1 for mark in marks.values() if mark is None)
            if unread:
                _warn_unchecked(target, '; '.join(unread))
            elif unknown:
                keys, were = (
                    ('key', 'was') if unknown == 1 else ('keys', 'were')
                )
                safe_stderr_write(
                    f'Warning: {unknown} {keys} of {target} {were} not '
                    'checked against the active deployment: list reads at '
                    f'most {MAX_KEY_VALUES_READ} key values.\n'
                )
        items = [
            dict(item, Deployed=marks.get(item['ApiKeyId'])) for item in items
        ]
        if wants_structured_output(parsed_globals):
            self._display_structured({'ApiKeys': items}, parsed_globals)
            return 0
        _print_keys(target, items, unmarked=environment is None)
        return 0


def _print_keys(target, items, stream=None, unmarked=False):
    """The human ``list``: one line per key, never its value.

    ``unmarked``: the target names no environment, so the key the live
    deployment uses could not be marked; say so.
    """
    out = stream if stream is not None else sys.stdout
    if not items:
        out.write(f'No publishable keys for {target}.\n')
        return
    out.write(f'Publishable keys for {target}:\n')
    write_table(
        out,
        ('KEY ID', 'STATUS', UPDATED_HEADER, 'NOTE'),
        [
            (
                item.get('ApiKeyId', ''),
                item.get('Status', ''),
                # When the key last changed (a revoke or revive).
                format_timestamp(updated_time(item)),
                '[deployed]' if item.get('Deployed') else '',
            )
            for item in items
        ],
        indent='  ',
    )
    if unmarked:
        out.write(
            '\nThe key the active deployment uses is not marked: the '
            '--branch-arn value names no environment. Pass --app and --env '
            'to mark it.\n'
        )
    # No Next section, as no other list command has one, and an
    # `--id <api-key-id>` step does not run as pasted.


class PublishableKeyGetCommand(AmplifyBaseCommand):
    NAME = 'get'
    DESCRIPTION = (
        'Print one key of a backend branch: its value, status and auth '
        'scheme. This also reads the key a deployment injected as '
        'AMPLIFY_BACKEND_PUBLISHABLE_KEY; find its id with '
        '``publishable-key list``.'
    )

    def _build_arg_table(self):
        arg_table = build_branch_arg_table(_ENV_HELP)
        arg_table['id'] = _build_key_id_arg(
            'Id of the key to print (from ``publishable-key list``).'
        )
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        key_id = parsed_args.id
        if not key_id:
            require_interactive('--id')
        api = _api_client(self, parsed_globals)
        arn, target, _ = _resolve_target(api, parsed_args)
        if not key_id:
            key_id = _pick_key_id(api, arn, target, 'print')
        response = strip_response_metadata(api.get_api_key(arn, key_id))
        if wants_structured_output(parsed_globals):
            self._display_structured(response, parsed_globals)
            return 0
        _print_key(response)
        return 0


#: Printed under a key's value wherever the human view shows one
#: (``publishable-key get``, ``backend info``), so that a key that fills a
#: screen says what it is. A publishable key is public by design: it is the
#: key every visitor's browser receives, it grants only the anonymous role
#: (``anon``), and the row level security policies decide what that role
#: reaches. It is not the ``service_role`` signature, which is the one to
#: keep out of source control. Structured output carries no note.
CLIENT_SAFE_NOTE = (
    'Client-safe, not a secret: it may be embedded in frontend code.',
    'It grants only the anonymous role; your row level security policies '
    'decide what that role can reach.',
)


def _print_key(payload, stream=None):
    """The human ``get``: the key's status, then its value."""
    out = stream if stream is not None else sys.stdout
    details = f"status: {payload.get('Status', '')}"
    out.write(
        f"Publishable key {payload.get('ApiKeyId', '')} ({details})\n\n"
        f"  {payload.get('ApiKey', '')}\n\n"
        + '\n'.join(CLIENT_SAFE_NOTE) + '\n'
    )


class PublishableKeyRevokeCommand(AmplifyBaseCommand):
    NAME = 'revoke'
    DESCRIPTION = (
        'Revoke a key of a backend branch, after asking for confirmation. '
        'The key stops working and is listed as INACTIVE; it cannot be '
        're-activated.\n'
        '\n'
        "The key the environment's active deployment injects as "
        'AMPLIFY_BACKEND_PUBLISHABLE_KEY is refused unless '
        '--allow-deployed-key is given, even with --yes: if it is revoked, '
        f'{_DEPLOYED_KEY_CONSEQUENCE}. When that cannot be checked (a read '
        'fails, or the --branch-arn value names no environment) revoke '
        'warns and goes ahead.\n'
        '\n'
        'Pass --yes to skip the prompt; it is required in a headless '
        'session such as CI (CI=true), where there is no prompt to '
        'answer.'
    )

    def _build_arg_table(self):
        arg_table = build_branch_arg_table(_ENV_HELP)
        arg_table['id'] = _build_key_id_arg(
            'Id of the key to revoke (from ``publishable-key list``).'
        )
        arg_table['yes'] = _ShortAliasArgument(
            name='yes',
            short_name='-y',
            help_text=(
                'Skip the confirmation prompt and revoke the key '
                'immediately. Required in a headless CI (CI=true) session, '
                'where there is no prompt to answer.'
            ),
            action='store_true',
            default=False,
            required=False,
        )
        arg_table['allow-deployed-key'] = CustomArgument(
            name='allow-deployed-key',
            help_text=(
                "Revoke the key even if it is the one the environment's "
                f'active deployment injects; then '
                f'{_DEPLOYED_KEY_CONSEQUENCE}. '
                '--yes does not imply it.'
            ),
            action='store_true',
            default=False,
            required=False,
        )
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        # Confirm before any wire call, like ``env delete`` and
        # ``integration delete``: a declined or headless (CI) run sends
        # nothing and needs no credentials. A wrong-form --branch-arn is
        # refused before the prompt, not after it is answered. The
        # deployed-key check reads, so it runs only after consent. Without
        # --id the key is picked from the branch's keys, so that path reads
        # the branch before it asks.
        key_id = parsed_args.id
        api = resolved = None
        if not key_id:
            require_interactive('--id')
            api = _api_client(self, parsed_globals)
            resolved = _resolve_target(api, parsed_args)
            key_id = _pick_key_id(
                api,
                resolved[0],
                resolved[1],
                'revoke',
                status='ACTIVE',
            )
        if parsed_args.branch_arn:
            target = parsed_args.branch_arn
        else:
            target = f"environment '{resolve_target_env(parsed_args)}'"
        if not confirm_deletion(
            f"Revoke key '{key_id}' of {target}? Clients using it will be "
            "refused: if the environment's active deployment uses it, "
            f'{_DEPLOYED_KEY_CONSEQUENCE}. This action cannot be undone.',
            skip=parsed_args.yes,
        ):
            self._render_declined(key_id, parsed_globals)
            return 0
        if api is None:
            api = _api_client(self, parsed_globals)
            resolved = _resolve_target(api, parsed_args)
        arn, label, environment = resolved
        if environment is None:
            safe_stderr_write(
                f"Warning: whether the active deployment uses key "
                f"'{key_id}' "
                'was not checked: the --branch-arn value names no '
                'environment.\n'
            )
            live = None
        else:
            live = _check_live(
                label,
                lambda: _is_live_key(api, arn, environment, key_id),
            )
        if live and not parsed_args.allow_deployed_key:
            raise ValidationError(
                f"Key '{key_id}' is the one the active deployment of "
                f'{label} uses: if it is revoked, '
                f'{_DEPLOYED_KEY_CONSEQUENCE}. '
                'Nothing was revoked.',
                hint='Pass --allow-deployed-key to revoke it anyway.',
            )
        response = strip_response_metadata(api.revoke_api_key(arn, key_id))
        if live:
            safe_stderr_write(
                f"Warning: key '{key_id}' was the one the active deployment "
                f'of {label} uses: {_DEPLOYED_KEY_CONSEQUENCE}.\n'
            )
        if wants_structured_output(parsed_globals):
            self._display_structured(response, parsed_globals)
            return 0
        sys.stdout.write(
            f"{CHECK_MARK} Revoked key {response.get('ApiKeyId', key_id)} "
            f"(status: {response.get('Status', 'INACTIVE')})\n"
        )
        return 0

    def _render_declined(self, key_id, parsed_globals):
        """Emit the declined-confirmation ("not revoked") output; a
        structured caller still gets one JSON document on stdout."""
        message = f"Key '{key_id}' was not revoked."
        if wants_structured_output(parsed_globals):
            self._display_structured(
                {'ApiKeyId': key_id, 'revoked': False, 'message': message},
                parsed_globals,
            )
            return
        sys.stdout.write(message + '\n')


class PublishableKeyCommand(AmplifyGroupCommand):
    NAME = 'publishable-key'
    DESCRIPTION = (
        "Read and revoke the publishable keys of an environment's backend "
        'branch. A publishable key grants the anonymous role and is safe to '
        'ship to a client.\n'
        '\n'
        'Use ``publishable-key list`` to see the keys, ``publishable-key get '
        '--id <api-key-id>`` to print one, and ``publishable-key revoke '
        '--id <api-key-id>`` to turn one off. There is no create leaf: the '
        'service mints a branch key when it provisions the backend branch.\n'
        '\n'
        "``list`` marks the key the environment's active deployment "
        'injects, '
        'and ``revoke`` refuses that key without --allow-deployed-key: '
        "revoking it refuses the deployed app's requests."
    )
    SUBCOMMANDS = [
        {
            'name': 'list',
            'command_class': PublishableKeyListCommand,
            'summary': "List a backend branch's publishable keys.",
        },
        {
            'name': 'get',
            'command_class': PublishableKeyGetCommand,
            'summary': "Print one key's value, status and auth scheme.",
        },
        {
            'name': 'revoke',
            'command_class': PublishableKeyRevokeCommand,
            'summary': 'Revoke a key, after confirmation.',
        },
    ]
