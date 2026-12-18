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
"""``aws amplifygen3 backend info`` -- an environment's backend URL and key.

A deployed app reaches its backend with two values Amplify injects into every
deployment: ``AMPLIFY_BACKEND_URL`` and ``AMPLIFY_BACKEND_PUBLISHABLE_KEY``.
This prints the same pair for a script or a test that calls the backend
directly, so it need not dig them out of a built bundle.

An environment can hold more than one branch (an older deployment's, or one
``backend restore`` made); the one its app uses is the branch the live
deployment ran against, so that is the one printed, rather than refusing to
pick.

The URL is the ``AMPLIFY_BACKEND_URL`` the environment's live deployment
injected, from the ``GetDeployment`` record the key is read from. It can be
another host than the branch's own ``Backend.Url`` (``GetBranch``): a stage
can front the backend with another host, and an older deployment keeps the
URL it was built with. When no live deployment says which URL the app got
(:func:`_injected_url`), the branch's URL stands in, and the output says so.

The key is the one the environment's live deployment injects: the one
``publishable-key list`` marks ``[deployed]``, found the same way
(:func:`~awscli.customizations.amplifygen3.backend.publishable_key.
_deployed_keys`) and read with ``GetApiKey``. Before anything is deployed
there is no such key, so the branch's only ACTIVE key stands in for it. When
the key cannot be named (several candidates, or a read of the live
deployment's key that failed) the URL is still printed, and the key reads as
unknown with the reason, rather than guessing one: with a live deployment
whose key is unknown, the branch's only active key is not known to be the one
the app runs with.
"""

from botocore.exceptions import BotoCoreError

from awscli.customizations.amplifygen3.arn_utils import parse_branch_arn
from awscli.customizations.amplifygen3.backend.publishable_key import (
    _ENV_HELP,
    LIVE_CREDENTIAL_NOTE,
    _api_client,
    _keys_of,
    _read_live_deployments,
    _resolve_target,
)
from awscli.customizations.amplifygen3.backend.utils import (
    _resolve_app_or_exit,
    branch_arn_from,
    build_branch_arg_table,
)
from awscli.customizations.amplifygen3.base import (
    AmplifyBaseCommand,
    safe_stderr_write,
)
from awscli.customizations.amplifygen3.constants import (
    BACKEND_PUBLISHABLE_KEY_ENV,
    BACKEND_URL_ENV,
)
from awscli.customizations.amplifygen3.deploy.readiness import backend_url
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.output import (
    detail_lines,
    wants_structured_output,
)
from awscli.customizations.amplifygen3.var.utils import resolve_target_env

__all__ = ['BackendInfoCommand']

#: ``BackendUrlSource`` in ``--output json``: whether ``BackendUrl`` is the
#: ``AMPLIFY_BACKEND_URL`` the live deployment injected, or the branch's own
#: ``Backend.Url`` standing in for it.
URL_FROM_DEPLOYMENT = 'DEPLOYMENT'
URL_FROM_BRANCH = 'BRANCH'


def _read_live(api, environment):
    """``(deployments, problem)``: the environment's live deployments, read
    once for both the choice of branch and the choice of key (``problem`` says
    why they could not be read, and ``deployments`` is then None)."""
    try:
        return _read_live_deployments(api, *environment), None
    except (AmplifyError, BotoCoreError) as e:
        return None, f'could not read the active deployment: {e}'


def _live_branch_arns(live):
    """The branches the live deployments in ``live`` ran against.

    Empty when that cannot be told: nothing is live, a deployment could not be
    read, or one reports no branch (one from before the service reported it).
    """
    arns = set()
    for _, deployment, problem in (live[0] if live else None) or ():
        arn = ((deployment or {}).get('Branch') or {}).get('BranchArn')
        if problem or not arn:
            return set()
        arns.add(arn)
    return arns


def _the_live(deployment_ids, live, singular, plural):
    """``"the active deployment 'a' <singular>"``, or, while a gradual
    rollout runs, ``"the rollout's deployment(s) 'a', 'b' <plural>"``.

    ``live`` is every deployment the environment serves (the first item of
    :func:`_read_live`'s result). More than one means a rollout is running,
    and then ``deployment_ids`` may be its canary, which is not the active
    deployment, so they are named as the rollout's.
    """
    names = ', '.join(f"'{deployment_id}'" for deployment_id in deployment_ids)
    whose = "the rollout's" if len(live) > 1 else 'the active'
    if len(deployment_ids) == 1:
        return f'{whose} deployment {names} {singular}'
    return f'{whose} deployments {names} {plural}'


def _injected_url(live, arn):
    """``(url, why_not)``: the ``AMPLIFY_BACKEND_URL`` the live deployments
    in ``live`` (:func:`_read_live`'s result) injected for branch ``arn``, or
    None and why the URL is not taken from them.

    It is taken only when every live deployment was read, reports that it ran
    on ``arn``, and injected the same URL. A deployment on another branch
    injected that branch's URL, and one that names no branch may have. While a
    gradual rollout runs, both of its deployments serve the app, so one of
    their URLs alone is not the app's. That is also what keeps the URL and
    the key from coming from different deployments: :func:`_select_key` takes
    the key from the same live deployments, and any of them injected this
    URL. ``live`` None means no live deployment ran on the branch.
    """
    if live is None:
        return None, 'the active deployment did not run on this branch'
    deployments, problem = live
    if problem:
        return None, problem
    if not deployments:
        return None, 'the environment has no active deployment yet'
    urls, unread, elsewhere, unnamed, without = set(), [], [], [], []
    for deployment_id, deployment, problem in deployments:
        if problem:
            unread.append(problem)
            continue
        ran_on = (deployment.get('Branch') or {}).get('BranchArn')
        url = backend_url(deployment)
        if not ran_on:
            unnamed.append(deployment_id)
        elif ran_on != arn:
            elsewhere.append(deployment_id)
        elif url:
            urls.add(url)
        else:
            without.append(deployment_id)
    if unread:
        return None, '; '.join(unread)
    if elsewhere:
        return None, (
            _the_live(elsewhere, deployments, 'ran', 'ran')
            + ' on another branch'
        )
    if unnamed:
        return None, (
            _the_live(unnamed, deployments, 'names', 'name') + ' no branch'
        )
    if without:
        return None, (
            _the_live(without, deployments, 'returns', 'return')
            + f' no {BACKEND_URL_ENV}'
        )
    if len(urls) > 1:
        return None, "the rollout's deployments inject different URLs"
    return next(iter(urls)), None


def _resolve_branch(api, parsed_args):
    """``(arn, target, environment, live, chosen)``, as ``publishable-key``
    resolves the first three, except that an environment with several
    branches resolves to the one its live deployment ran against, where the
    others let the user pick one or refuse and list them. ``live`` is
    :func:`_read_live`'s result when resolving needed it, else None: it is
    read once, whoever needs it first. ``chosen``: the user named the branch,
    with ``--branch-arn`` or ``--branch-name`` or by picking it, rather than
    the live deployment or the environment having only one."""
    if (
        parsed_args.branch_arn
        or getattr(parsed_args, 'branch_name', None) is not None
    ):
        return (*_resolve_target(api, parsed_args), None, True)
    environment_name = resolve_target_env(parsed_args)
    app_name = _resolve_app_or_exit(parsed_args)
    environment = (app_name, environment_name)
    target = f"environment '{environment_name}' of app '{app_name}'"
    branches = api.list_branches(app_name, environment_name)
    live = None
    if len(branches) > 1:
        live = _read_live(api, environment)
        on = _live_branch_arns(live) & {b['BranchArn'] for b in branches}
        if len(on) == 1:
            return next(iter(on)), target, environment, live, False
    # One branch, none, or no telling which is live: the shared resolution,
    # which lets the user pick, or names the branches when it cannot ask. It
    # takes the branches already listed above, so ListBranches is called
    # once.
    arn = branch_arn_from(
        branches, app_name, environment_name, pick=True, by_name=True
    )
    return arn, target, environment, live, len(branches) > 1


def _read_key(api, arn, key_id):
    """``(value, problem)`` of key ``key_id``: its value, or why not."""
    try:
        value = api.get_api_key(arn, key_id).get('ApiKey')
    except (AmplifyError, BotoCoreError) as e:
        return None, f"could not read key '{key_id}': {e}"
    if not value:
        return None, f"key '{key_id}' came back with no value"
    return value, None


def _select_key(api, arn, live):
    """``(key id, value, problem)`` for the key the app runs with.

    ``problem`` says why the key could not be named, and is None when it was.
    Either a key is named (a value, with its id unless only a live
    deployment's recorded value named it) or there is a problem and neither
    the id nor the value is returned.

    A key is named only when it was determined. A live deployment whose key
    could not be read, or that names none, leaves it unknown, even when the
    branch has a single active key: that key may not be the one the app runs
    with. The branch's only active key stands in only when no live deployment
    is there to ask: ``live`` is None (no environment to read), or it read no
    deployment (nothing deployed yet).
    """
    ids, values = set(), set()
    if live is not None:
        deployments, problem = live
        if problem:
            return None, None, problem
        ids, values, unread = _keys_of(deployments)
        if unread:
            return None, None, '; '.join(unread)
        if deployments and not ids and not values:
            # Live, and carrying no key: a deployment from before the backend,
            # or one that recorded none. Not "nothing is deployed".
            return (
                None,
                None,
                _the_live(
                    [deployment[0] for deployment in deployments],
                    deployments,
                    'names',
                    'name',
                )
                + ' no publishable key',
            )
    if len(ids) > 1:
        # Two key ids are two keys.
        return None, None, "the rollout's deployments use different keys"
    if ids:
        key_id = next(iter(ids))
        value, problem = _read_key(api, arn, key_id)
        if problem:
            return None, None, problem
        # A live deployment that recorded only a value (a rollout reports its
        # two ends differently) can still be the same key: compare it.
        if values - {value}:
            return None, None, "the rollout's deployments use different keys"
        return key_id, value, None
    if len(values) == 1:
        return None, next(iter(values)), None
    if values:
        return None, None, "the rollout's deployments use different keys"
    # No live deployment names a key: the branch's one ACTIVE key is it.
    try:
        active = api.list_api_keys(arn, status='ACTIVE')
    except (AmplifyError, BotoCoreError) as e:
        return None, None, f'could not list the keys: {e}'
    if len(active) == 1:
        key_id = active[0]['ApiKeyId']
        value, problem = _read_key(api, arn, key_id)
        if problem:
            return None, None, problem
        return key_id, value, None
    return (
        None,
        None,
        (
            'the environment has no active deployment, and the branch '
            f'has {len(active)} active keys'
        ),
    )


class BackendInfoCommand(AmplifyBaseCommand):
    NAME = 'info'
    DESCRIPTION = (
        "Print an environment's backend URL and publishable key: the two "
        'values a deployed app receives as '
        f'{BACKEND_URL_ENV} and {BACKEND_PUBLISHABLE_KEY_ENV}. Use it to '
        'call the backend from a script or a test, for example to check '
        'row level security, without reading them out of a built bundle.\n'
        '\n'
        "Both come from the environment's active deployment. The URL is "
        f'the {BACKEND_URL_ENV} it injected, which can be another host '
        "than the branch's own URL that ``branch get`` shows. Before the "
        'first deployment, or when the active deployment does not say, the '
        "branch's own URL is printed with a note that says so, and "
        f'--output json gives BackendUrlSource {URL_FROM_BRANCH} instead '
        f'of {URL_FROM_DEPLOYMENT}.\n'
        '\n'
        'The key is the one ``publishable-key list`` marks [deployed]. '
        "Before the first deployment it is the branch's only active key. "
        'If it cannot be told which key that is, the URL is still printed '
        'and the key is shown as unknown, with the reason. A publishable '
        'key grants the '
        'anonymous role and is safe to ship to a client. For one script, '
        'use --output json or --query, for example ``--query BackendUrl '
        '--output text``.'
    )

    def _build_arg_table(self):
        return build_branch_arg_table(_ENV_HELP)

    def _execute(self, parsed_args, parsed_globals):
        api = _api_client(self, parsed_globals)
        arn, target, environment, live, chosen = _resolve_branch(
            api,
            parsed_args,
        )
        parsed = parse_branch_arn(arn)
        if parsed is None:
            raise ValidationError(
                '--branch-arn must name a branch: arn:aws:amplifygen3:'
                '<region>:<account>:app/<app>/environment/<env>/branch/<name>.'
            )
        _, app_name, environment_name, branch_name = parsed
        backend = (
            api.get_branch(
                app_name,
                environment_name,
                branch_name,
            ).get('Backend')
            or {}
        )
        url = backend.get('Url')
        if not url:
            status = backend.get('Status')
            raise AmplifyError(
                f'The backend of {target} has no URL yet'
                + (f' (status {status}).' if status else '.'),
                hint="Try again once the backend is ready: 'aws amplifygen3 "
                "app get' shows its status.",
            )
        if environment is not None and live is None:
            live = _read_live(api, environment)
        if chosen:
            # A branch no live deployment ran on has no deployed key: the
            # live deployment's belongs to another branch.
            on = _live_branch_arns(live)
            if on and arn not in on:
                live = None
        key_id, value, problem = _select_key(api, arn, live)
        if problem:
            safe_stderr_write(
                f'Warning: could not tell which publishable key {target} '
                f"uses: {problem}. List its keys with: 'aws amplifygen3 "
                "backend publishable-key list'\n"
            )
        injected, url_problem = _injected_url(live, arn)
        info = {
            'AppName': app_name,
            'EnvironmentName': environment_name,
            'BranchArn': arn,
            'BackendUrl': injected or url,
            'BackendUrlSource': (
                URL_FROM_DEPLOYMENT if injected else URL_FROM_BRANCH
            ),
            'PublishableKeyId': key_id,
            'PublishableKey': value,
        }
        if wants_structured_output(parsed_globals):
            self._display_structured(info, parsed_globals)
        else:
            _print_info(target, info, problem, url_problem)
        return 0


def _print_info(target, info, key_problem, url_problem):
    """The human output: the URL, then the key and its id. ``key_problem``
    is why the key is unknown, which the warning above it said, and
    ``url_problem`` why the URL is the branch's own, not the injected one."""
    rows = [('URL', info['BackendUrl'])]
    if info['PublishableKey']:
        rows.append(('Publishable key', info['PublishableKey']))
    elif key_problem:
        rows.append(('Publishable key', '(unknown: see the warning above)'))
    if info['PublishableKeyId']:
        rows.append(('Key ID', info['PublishableKeyId']))
    lines = [f'Backend of {target}:', '']
    lines += detail_lines(rows, indent='  ')
    lines.append('')
    if url_problem:
        reason = (
            'see the warning above'
            if url_problem == key_problem
            else url_problem.rstrip('.')
        )
        lines += [
            "The URL is the branch's own, the one 'aws amplifygen3 branch "
            f"get' shows, not the {BACKEND_URL_ENV} a deployment injects: "
            f'{reason}.',
            'A deployed app receives the key as '
            f'{BACKEND_PUBLISHABLE_KEY_ENV}.',
        ]
    else:
        lines.append(
            f'A deployed app receives these as {BACKEND_URL_ENV} and '
            f'{BACKEND_PUBLISHABLE_KEY_ENV}.'
        )
    if info['PublishableKey']:
        # The same note publishable-key get prints under the key's value.
        lines += ['', LIVE_CREDENTIAL_NOTE]
    print('\n'.join(lines))
