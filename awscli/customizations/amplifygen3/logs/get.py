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
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from awscli.customizations.amplifygen3.base import (
    AmplifyBaseCommand,
    safe_stderr_write,
)
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.arn_utils import (
    parse_branch_arn,
)
from awscli.customizations.amplifygen3.cache.utils import (
    validate_deployment_id,
)
from awscli.customizations.amplifygen3.ci_wait import (
    CI_WAIT_CAP_SECONDS,
    announce_cap,
    parse_duration,
    report_cap_reached,
    resolve_wait_timeout,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.multi_env import _ShortAliasArgument
from awscli.customizations.amplifygen3.logs.deployment import (
    check_environment_mismatch,
    resolve_deployment_active,
    resolve_deployment_by_id,
    resolve_deployment_latest,
)
from awscli.customizations.amplifygen3.logs.logs import (
    CloudWatchTarget,
    BRANCH_RECORD_FIELD,
    LogGroupResolver,
    LogPrinter,
    OutputClosed,
    backend_log_status,
    check_sampling,
    database_logs_enabled,
    delivery_off_message,
    filter_delivery_note,
    no_backend_logs_message,
    no_filter_match_message,
    no_logs_message,
    read_environment,
    waf_log_group,
)
from awscli.customizations.amplifygen3.logs.retriever import (
    CloudWatchLogRetriever,
)
from awscli.customizations.amplifygen3.logs.time_parser import (
    parse_since,
    parse_time_expression,
    timestamp_to_ms,
    validate_range,
)
from awscli.customizations.amplifygen3.app.utils import (
    APP_ARG_HELP_TEXT,
    resolve_app_name,
    validate_aws_credentials,
)

# --log-type deployment follow tuning. A build is a bounded event tied to a
# single deployment, so its --follow loop terminates once the deployment
# reaches a terminal state rather than running indefinitely.
_BUILD_POLL_INTERVAL = 2.0
# CloudWatch can lag the deployment state, so after a terminal state is
# observed we drain a few more times to capture the final build lines.
_BUILD_TERMINAL_DRAIN_POLLS = 3
# Upper bound on follow polling (~30 minutes at the poll interval) so a
# build that never reports a terminal state cannot hang the CLI forever.
_BUILD_FOLLOW_MAX_POLLS = 900
# Deployment states that mean the build is done (succeeded or otherwise
# finished). Mirrors deploy/deployer.py; kept local to avoid importing the
# whole deploy package for one constant.
_BUILD_TERMINAL_STATES = frozenset(
    {'SUCCEEDED', 'FAILED', 'CANCELLED', 'EXPIRED'}
)

# A deployment's database lines can reach CloudWatch after the deployment
# ends (up to about a minute when measured), so -d <id> --log-type database
# reads, and --follow keeps polling, this long past the deployment's EndedAt.
_DEPLOYMENT_DB_GRACE_MS = 2 * 60 * 1000

# The CI/agent --follow cap for --log-type database. Its lines reach
# CloudWatch later than the other types' (up to 66 s measured in prod), so
# the 60 s cap every other log type gets could end the tail before a line
# written at its start arrives.
_DATABASE_FOLLOW_CAP_SECONDS = 120

# The log types --branch-arn can narrow to one branch.
_BRANCH_LOG_TYPES = ('database',)


def _no_database_error(branch, status):
    """The error for a branch whose ``GetBranch`` names no database.

    The service leaves the connection out while the branch's backend is
    coming up, going away or paused, so the backend's ``Status`` says what
    to do: resume it, wait, or look at what remains. Without a status (no
    backend, or one not provisioned yet) or with an unfamiliar one, the
    cause is not known and the message asks for the two things that would
    make it so.
    """
    lead = (
        f"Branch '{branch.name}' in environment '{branch.env}' reports no "
        'database'
    )
    status_command = (
        f'aws amplifygen3 branch get --app {branch.app} --env {branch.env} '
        f'--name {branch.name}'
    )
    if status in ('PAUSED', 'PAUSING'):
        return AmplifyResourceNotFoundError(
            f'{lead}, so its database lines cannot be picked out: its '
            f'backend is {status}.',
            hint=(
                f"Run 'aws amplifygen3 backend resume --app {branch.app}', "
                f"wait until '{status_command}' shows READY, then retry. On "
                'the Basic plan a backend paused for its storage limit '
                'stays paused, and resuming it is refused until the plan '
                'is upgraded or the database over the limit is deleted.'
            ),
        )
    if status in ('CREATING', 'RESUMING'):
        return AmplifyResourceNotFoundError(
            f'{lead} yet, so its database lines cannot be picked out: its '
            f'backend is {status}.',
            hint=f"Retry once '{status_command}' shows READY.",
        )
    if status == 'DELETING':
        return AmplifyResourceNotFoundError(
            f'{lead}: the branch is being deleted.',
            hint=(
                f"'aws amplifygen3 branch list --app {branch.app} --env "
                f"{branch.env}' shows the branches that remain."
            ),
        )
    if status == 'FAILED_TO_CREATE':
        return AmplifyResourceNotFoundError(
            f'{lead}: its backend failed to create, so it has no database.',
            hint=f"'{status_command}' shows its status.",
        )
    return AmplifyResourceNotFoundError(
        f'{lead}, so its database lines cannot be picked out. Check that '
        f'the app has a backend and a deployment has provisioned this '
        f'branch.'
    )


@dataclass(frozen=True)
class _BranchArg:
    """The branch --branch-arn names."""

    app: str
    env: str
    name: str


def _follow_cap(log_type):
    """The CI/agent ``--follow`` cap for ``log_type``, in seconds."""
    if log_type == 'database':
        return _DATABASE_FOLLOW_CAP_SECONDS
    return CI_WAIT_CAP_SECONDS


def _fields_filter(fields, json_filter=None):
    """The pattern matching every ``{field: value}`` of ``fields``, ANDed
    with a JSON --filter if given."""
    matches = [f'$.{field} = "{value}"' for field, value in fields.items()]
    if json_filter is not None:
        matches.append(json_filter.strip()[1:-1].strip())
    if len(matches) == 1:
        return f'{{ {matches[0]} }}'
    return '{ ' + ' && '.join(f'({m})' for m in matches) + ' }'


def _selection(fields, user_filter):
    """Return ``(pattern, keep)`` selecting the lines whose ``fields`` have
    the given values, narrowed by --filter.

    ``keep`` is ``None`` when the pattern alone selects them. CloudWatch
    cannot AND a text pattern with a JSON one, so a text --filter is sent
    as given and ``keep`` checks the fields.
    """
    if user_filter is None or _is_json_pattern(user_filter):
        return _fields_filter(fields, user_filter), None
    return user_filter, (
        lambda event: all(
            _message_field(event, field) == value
            for field, value in fields.items()
        )
    )


def _message_field(event, field):
    """The value of ``field`` in a JSON log line, or ``None``."""
    try:
        record = json.loads(event.get('message', ''))
    except ValueError:
        return None
    return record.get(field) if isinstance(record, dict) else None


def _is_json_pattern(pattern):
    stripped = pattern.strip()
    return stripped.startswith('{') and stripped.endswith('}')


def _kept(events, keep):
    return events if keep is None else (e for e in events if keep(e))


class _KeptRetriever:
    """A retriever that yields only the events ``keep`` accepts, for a
    selection the filter pattern cannot express alone."""

    def __init__(self, retriever, keep):
        self._retriever = retriever
        self._keep = keep

    def iter_events(self, *args, **kwargs):
        return _kept(self._retriever.iter_events(*args, **kwargs), self._keep)

    def follow(self, *args, **kwargs):
        return _kept(self._retriever.follow(*args, **kwargs), self._keep)


def _now_ms():
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return int((datetime.now(timezone.utc) - epoch).total_seconds() * 1000)


def _deployment_status_line(deployment, dep_id):
    """How the deployment ended (or that it is still running), e.g.
    ``Deployment abc FAILED (MIGRATION_FAILED): <reason>``."""
    line = f"Deployment {dep_id} {deployment.get('Status') or 'UNKNOWN'}"
    if deployment.get('StatusReasonCode'):
        line += f" ({deployment['StatusReasonCode']})"
    if deployment.get('StatusReason'):
        line += f": {deployment['StatusReason'].strip()}"
    return line + '\n'


# Reason codes of a deployment that failed in its build, so it wrote a
# deployment log. Any other code on a deployment with no stream means it
# ended before its build started.
_BUILD_RAN_REASON_CODES = frozenset(
    {'BUILD_FAILED', 'BUILD_TIMEOUT', 'OUTPUT_DIRECTORY_NOT_FOUND'}
)

# How long after a deployment ends its build lines can still be on their
# way to CloudWatch.
_BUILD_LOG_DELAY_MS = 3 * 60 * 1000


def _no_lines_message(log_type, env, filter_expr, start_ms, end_ms):
    """What to say when the log group exists but the read found no lines,
    so an empty result is not mistaken for a command that did nothing.
    With ``--filter`` it says the filter matched nothing, since lines may
    be in the window without matching.
    """
    if filter_expr:
        return no_filter_match_message(
            f"{log_type} lines for environment '{env}'",
            filter_expr,
            start_ms,
            end_ms,
        )
    return (
        f"No {log_type} lines for environment '{env}' in this time window. "
        f"Widen the window with --since.\n"
    )


def _no_log_group_message(api, app_name, env, log_type, env_body):
    """What to say when a runtime, access or firewall log group does not
    exist: that delivery is off when it is (access, firewall), else that
    nothing has been logged yet. ``env_body`` is a GetEnvironment body the
    caller already read, or None."""
    if log_type in ('access', 'firewall'):
        if env_body is None:
            env_body = read_environment(api, app_name, env)
        off = delivery_off_message(env_body, env, log_type)
        if off:
            return off
    return no_logs_message(app_name, env, None, log_type)


def _no_build_log_message(
    deployment, dep_id, app_name, env, db_logs_off=False, retriever=None
):
    """What to say when a deployment has no deployment log stream, from what
    GetDeployment says about it. Only a deployment that is still running,
    or that ended moments ago after building, is worth a retry: the rest
    never had a build and never will. A deployment that should have one
    names where it was looked for, read from ``retriever``.
    """
    status = deployment.get('Status') or 'UNKNOWN'
    code = deployment.get('StatusReasonCode')
    source = (deployment.get('SourceConfig') or {}).get(
        'ManualUploadSource'
    ) or {}
    if source.get('SourceType') == 'PREBUILT_ARTIFACT':
        return (
            f'Deployment {dep_id} was deployed from prebuilt files, so it '
            f'has no deployment log: prebuilt deployments skip the '
            f'server-side build.\n'
        )
    if status not in _BUILD_TERMINAL_STATES:
        return no_logs_message(app_name, env, dep_id, 'deployment')
    if code == 'COLLAPSED':
        return (
            f'Deployment {dep_id} was cancelled while queued (COLLAPSED): a '
            f'newer deployment replaced it. It never built, so it has no '
            f'deployment log.\n'
        )
    if code and code not in _BUILD_RAN_REASON_CODES:
        message = (
            f'Deployment {dep_id} ended {status} ({code}) before its build '
            f'started, so it has no deployment log. '
        )
        if code == 'MIGRATION_FAILED' and not db_logs_off:
            return message + (
                f"Read its migration's database lines (they can take up to "
                f"2 minutes after it ends to arrive) with:\n"
                f'  aws amplifygen3 logs get --log-type database -d {dep_id} '
                f'-a {app_name} -e {env}\n'
            )
        return message + (
            f"Its StatusReason says why: 'aws amplifygen3 deployment get "
            f"--id {dep_id} -a {app_name} -e {env}'\n"
        )
    ended_ms = timestamp_to_ms(deployment.get('EndedAt'))
    if ended_ms is None or _now_ms() - ended_ms < _BUILD_LOG_DELAY_MS:
        return (
            f'No deployment log for deployment {dep_id} has reached '
            f'CloudWatch yet. It can arrive up to 3 minutes after the '
            f'deployment ends; retry in a minute.\n'
        )
    exists = retriever.log_group_exists() if retriever is not None else None
    if exists is False:
        return (
            f'Deployment {dep_id} ended {status}, but log group '
            f'{retriever.log_group} does not exist in CloudWatch Logs '
            f'({retriever.region}). If it was deleted, the next '
            f"deployment's build creates it again.\n"
        )
    if exists is True:
        return (
            f'Deployment {dep_id} ended {status}, but log group '
            f'{retriever.log_group} in CloudWatch Logs ({retriever.region}) '
            f'has no stream {dep_id}.\n'
        )
    return (
        f'Deployment {dep_id} ended {status} without writing a deployment '
        f'log, so there is none to show.\n'
    )


class GetLogsCommand(AmplifyBaseCommand):
    NAME = 'get'
    DESCRIPTION = (
        'Print the logs of an environment, or the deployment log of one '
        'deployment. Choose which logs with --log-type; runtime logs are '
        'the default.\n'
        '\n'
        'Runtime, access, firewall and database logs cover the whole environment, '
        'from the last hour by default. The deployment log covers one '
        'deployment, the newest by default, even if its build failed; '
        'pick another with --active or --deployment-id. It holds the '
        "deployment's build output and, for an app with a backend, its "
        'migration lines, prefixed [migrate]. The whole log is shown by '
        'default. With --deployment-id, database logs show only that '
        "deployment's migration lines, from when it started until 2 "
        'minutes after it ended. '
        'Database logs can be narrowed to one branch with '
        '--branch-arn. Pass --follow to keep printing new lines '
        'as they arrive; for the deployment log, it stops when the '
        'deployment ends, and for database logs with --deployment-id, 2 '
        'minutes after it ends. In CI or when run by an agent, --follow '
        'stops after 1 minute (2 minutes for database logs) unless you '
        'pass --timeout.\n'
        '\n'
        'A new environment has no runtime, access, or firewall logs '
        'until it serves its first request; the command says so and '
        'exits successfully. A static site never has runtime logs, '
        'since only server code writes them, and an app with no backend '
        'has no database logs. Access logs include the backend\'s requests. '
        'Access and firewall logs can be sampled, so '
        'they may not include every request; check the rates with '
        '``aws amplifygen3 logs-config get``.'
    )
    ARG_TABLE = [
        {
            'name': 'env',
            'cli_type_name': 'string',
            'help_text': (
                'Environment to read logs from. Defaults to preview. '
                'Shorthand: -e.'
            ),
            'default': 'preview',
            'required': False,
        },
        {
            'name': 'app',
            'cli_type_name': 'string',
            'help_text': APP_ARG_HELP_TEXT,
            'default': None,
            'required': False,
        },
        {
            'name': 'log-type',
            'cli_type_name': 'string',
            'choices': [
                'runtime',
                'access',
                'deployment',
                'build',
                'firewall',
                'database',
            ],
            'help_text': (
                "Which logs to show: 'runtime' (the default) for what your "
                "app writes while it runs, 'access' for the requests the "
                "environment served, the backend's included (sampled), "
                "'firewall' for the requests checked "
                "by the firewall (AWS WAF), 'deployment' (alias 'build') for "
                "one deployment's migration lines and build output, or "
                '``database`` for the backend database\'s Postgres logs. '
            ),
            'default': 'runtime',
            'required': False,
        },
        {
            'name': 'start-time',
            'cli_type_name': 'string',
            'help_text': (
                'Start of the time range, for example "3 hours ago", '
                '"yesterday" (midnight UTC), or 2026-04-30T12:00:00Z. '
                'Defaults to 1 hour ago, or to the start of the build '
                'with --log-type deployment. Cannot be used with --since.'
            ),
            'default': None,
            'required': False,
        },
        {
            'name': 'since',
            'cli_type_name': 'string',
            'help_text': (
                'Start the time range this long ago, for example 30m, 3h, '
                'or 7d. Units are s, m, h, d, and w. Cannot be used with '
                '--start-time.'
            ),
            'default': None,
            'required': False,
        },
        {
            'name': 'end-time',
            'cli_type_name': 'string',
            'help_text': (
                'End of the time range, in the same formats as '
                '--start-time. Defaults to now.'
            ),
            'default': 'now',
            'required': False,
        },
        {
            'name': 'filter',
            'cli_type_name': 'string',
            'help_text': (
                'Only show lines that match this CloudWatch Logs filter '
                'pattern, for example ERROR.'
            ),
            'default': None,
            'required': False,
        },
        {
            'name': 'branch-arn',
            'cli_type_name': 'string',
            # Angle brackets HTML-escaped: help text goes through an
            # HTMLParser, which drops a bare <region> as a start tag.
            'help_text': (
                'Show only the lines of this branch '
                '(``arn:aws:amplifygen3:&lt;region&gt;:&lt;account&gt;:app/'
                '&lt;app&gt;/environment/&lt;env&gt;/branch/&lt;name&gt;``). '
                'Requires ``--log-type database``. The app and environment '
                'are read from the ARN, and --env is ignored. '
                '``aws amplifygen3 branch get --name &lt;branch&gt; --env '
                "&lt;env&gt;`` shows a branch's ARN, and ``aws amplifygen3 "
                'branch list --env &lt;env&gt; --output json`` lists them.'
            ),
            'default': None,
            'required': False,
        },
        {
            'name': 'follow',
            'help_text': (
                'Keep running and print new lines as they arrive, until '
                'you press Ctrl+C. With --log-type deployment, it stops when '
                'the deployment ends; with --deployment-id and --log-type '
                'database, 2 minutes after the deployment ends. In '
                'CI or when run by an agent, it stops after 60 seconds '
                '(2 minutes with --log-type database) unless you pass '
                '--timeout. '
                'Shorthand: -f.'
            ),
            'action': 'store_true',
            'default': False,
            'required': False,
        },
        {
            'name': 'timeout',
            'cli_type_name': 'string',
            'help_text': (
                'How long --follow runs before it stops, for example 30s, '
                '5m, or 1h. Defaults to no limit in a terminal (30m with '
                '--log-type deployment, and with --log-type database and '
                '--deployment-id) and, in CI or when run by an agent, '
                '60s (2m with --log-type database). '
                'Has no effect without --follow.'
            ),
            'default': None,
            'required': False,
        },
        # --- deployment scope flags (mutually exclusive) ---
        {
            'name': 'latest',
            'help_text': (
                'Use the newest deployment, even if it is still building '
                'or failed. This is the default. Use only one of '
                '--latest, --active, and --deployment-id.'
            ),
            'action': 'store_true',
            'default': False,
            'required': False,
        },
        {
            'name': 'active',
            'help_text': (
                "Use the environment's active deployment. "
                'This picks which deployment log --log-type deployment '
                'shows. Runtime, access, firewall, and database logs '
                'cover the whole environment, so --active does not '
                'narrow them, and each line is shown once even when '
                'traffic is split between deployments.'
            ),
            'action': 'store_true',
            'default': False,
            'required': False,
        },
        {
            'name': 'deployment-id',
            'cli_type_name': 'string',
            'help_text': (
                'Use this deployment. If it belongs to a different '
                'environment than --env, the command warns and uses that '
                'environment. With --log-type database, shows only this '
                "deployment's migration lines. Shorthand: -d."
            ),
            'default': None,
            'required': False,
        },
    ]

    #: Long option name -> short alias, for the options typed most often.
    #: ``-e``/``-a`` match every other amplifygen3 command that takes
    #: ``--env``/``--app``, ``-d`` matches ``--deployment-id``, ``-f``
    #: matches ``--follow``.
    _SHORT_ALIASES = {
        'env': '-e',
        'app': '-a',
        'deployment-id': '-d',
        'follow': '-f',
    }

    def _build_arg_table(self):
        """Build the table from ARG_TABLE, then re-bind the options in
        :attr:`_SHORT_ALIASES` so argparse accepts the short form too.

        Entries are swapped in place rather than hand-building the whole
        table, so ARG_TABLE stays the single source of help text and
        defaults. Re-assigning an existing dict key keeps its original
        insertion position, so help output order is unchanged. The
        whole ARG_TABLE spec is forwarded to :class:`_ShortAliasArgument`
        (minus ``name``) so any attribute an aliased entry declares
        (``action='store_true'``, ``choices``, ``synopsis``) survives
        the rebinding.
        """
        arg_table = super()._build_arg_table()
        specs = {arg['name']: arg for arg in self.ARG_TABLE}
        for name, short_name in self._SHORT_ALIASES.items():
            spec = {
                key: value
                for key, value in specs[name].items()
                if key != 'name'
            }
            arg_table[name] = _ShortAliasArgument(
                name=name, short_name=short_name, **spec
            )
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        try:
            return self._get_logs(parsed_args, parsed_globals)
        except OutputClosed:
            # The reader closed the pipe (``logs get | head``) and has the
            # lines it wanted, so stop without a traceback.
            return 0

    def _get_logs(self, parsed_args, parsed_globals):
        scope_flags = [
            bool(parsed_args.latest),
            bool(parsed_args.active),
            bool(parsed_args.deployment_id),
        ]
        if sum(scope_flags) > 1:
            raise ValidationError(
                '--latest, --active, and --deployment-id are mutually '
                'exclusive. Provide at most one.'
            )

        log_type = parsed_args.log_type
        if log_type == 'build':
            log_type = 'deployment'

        # These checks read only parsed_args, so they run before any
        # deployment lookup: a request the CLI rejects outright never
        # reaches the service, and no round trip is spent on an
        # invocation that was never valid.
        if (
            parsed_args.since is not None
            and parsed_args.start_time is not None
        ):
            raise ValidationError(
                '--since and --start-time are mutually exclusive. '
                'Provide at most one.'
            )
        branch = self._parse_branch_arg(parsed_args, log_type)
        # The service takes only a 10-character id and answers any other
        # with its raw pattern error, so a malformed one is refused here.
        # The id is also put into the database logs' filter pattern, which
        # these characters cannot change.
        if parsed_args.deployment_id is not None:
            parsed_args.deployment_id = validate_deployment_id(
                parsed_args.deployment_id
            )
        deployment_db = log_type == 'database' and bool(
            parsed_args.deployment_id
        )
        if log_type == 'deployment':
            start_ms, end_ms = self._resolve_build_window(parsed_args)
        else:
            start_ms, end_ms = self._resolve_stream_window(parsed_args)
        validate_range(start_ms, end_ms)

        if branch:
            app_name, env = branch.app, branch.env
            self._warn_branch_arn_target(parsed_args, branch)
        else:
            app_name = resolve_app_name(
                parsed_args.app, config_path='amplify.jsonc'
            )
            env = parsed_args.env
        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        arn_branch_id = (
            self._branch_database_name(api, branch) if branch else None
        )
        # Every branch's database lines share the environment's stream, so
        # the branch's are picked by the field that names its database.
        branch_fields = (
            {BRANCH_RECORD_FIELD: arn_branch_id} if arn_branch_id else {}
        )
        filter_expr, keep = parsed_args.filter, None
        if deployment_db:
            filter_expr, keep = _selection(
                {'deployment_id': parsed_args.deployment_id, **branch_fields},
                filter_expr,
            )
        elif branch_fields:
            filter_expr, keep = _selection(branch_fields, filter_expr)

        if parsed_args.deployment_id:
            deployments = resolve_deployment_by_id(
                api,
                app_name,
                parsed_args.deployment_id,
                env,
            )
        elif parsed_args.active:
            deployments = resolve_deployment_active(api, app_name, env)
        else:
            deployments = resolve_deployment_latest(api, app_name, env)

        if log_type == 'deployment':
            return self._get_build_logs(
                parsed_args,
                parsed_globals,
                api,
                app_name,
                env,
                deployments,
                start_ms,
                end_ms,
            )
        if deployment_db:
            return self._get_deployment_database_logs(
                parsed_args,
                parsed_globals,
                api,
                app_name,
                env,
                deployments[0],
                start_ms,
                end_ms,
                filter_expr,
                keep,
                arn_branch_id=arn_branch_id,
            )

        printer = LogPrinter()

        # Runtime, access, firewall and database logs live in one log group
        # per environment, and every deployment writes to it. So the group
        # is read once, even when --active resolves to several deployments
        # during a gradual rollout: reading it once per deployment printed
        # every line once per deployment, each tagged with a deployment that
        # may not have served it. Every active deployment belongs to the
        # same environment, so the first one names it.
        deployment = deployments[0]
        # check_environment_mismatch can correct the requested env.
        target_env = check_environment_mismatch(deployment, env)
        dep_id = deployment.get('DeploymentId', '')
        target = LogGroupResolver().resolve(
            app_name,
            target_env,
            dep_id,
            log_type,
            branch_id=arn_branch_id,
        )
        # The caller's region. Firewall logs use the region in their log
        # group ARN when there is one (below).
        log_region = parsed_globals.region
        # GetEnvironment, read once for firewall logs: it names their log
        # group and also feeds the sampling note below.
        env_body = None
        if log_type == 'firewall':
            env_body = read_environment(api, app_name, target_env)
            # The ARN names the log group and its region, so nothing has to
            # be guessed when it is there.
            from_arn = waf_log_group(env_body)
            if from_arn is not None:
                target = CloudWatchTarget(log_group=from_arn[0])
                log_region = from_arn[1]
        retriever = CloudWatchLogRetriever(
            self._session,
            target,
            region_name=log_region,
            parsed_globals=parsed_globals,
        )
        if keep is not None:
            retriever = _KeptRetriever(retriever, keep)

        # Before the fetch: at 0% sampling the user reads "not being
        # delivered" first, so a later empty-result message needs no caveat
        # of its own.
        check_sampling(api, app_name, target_env, log_type, body=env_body)

        # Initial fetch: collect the events, sort by timestamp, then print.
        events = []
        try:
            for event in retriever.iter_events(
                start_ms,
                end_ms,
                filter_expr,
            ):
                events.append(event)
        except AmplifyResourceNotFoundError:
            # CloudWatch creates a log group on first write, so an
            # environment that hasn't logged anything yet has none. Report
            # it and exit 0 rather than failing (also covers --follow,
            # since it returns here).
            #
            # Only claim there are no logs when none were read: events
            # already in hand mean the group does exist, so the message
            # would be false and the lines dropped -- print them instead
            # and let a later read fail on its own terms.
            if not events:
                safe_stderr_write(
                    no_backend_logs_message(
                        api,
                        app_name,
                        target_env,
                        log_type,
                        group_exists=False,
                    )
                    if log_type in _BRANCH_LOG_TYPES
                    else _no_log_group_message(
                        api,
                        app_name,
                        target_env,
                        log_type,
                        env_body,
                    )
                )
                return 0

        events.sort(key=lambda e: e.get('timestamp', 0))
        for event in events:
            printer.print_event(event)

        if not parsed_args.follow:
            if not events and log_type in _BRANCH_LOG_TYPES:
                safe_stderr_write(
                    no_backend_logs_message(
                        api,
                        app_name,
                        target_env,
                        log_type,
                        group_exists=True,
                        user_filter=parsed_args.filter,
                        start_ms=start_ms,
                        end_ms=end_ms,
                    )
                )
            elif not events:
                safe_stderr_write(
                    _no_lines_message(
                        log_type,
                        target_env,
                        parsed_args.filter,
                        start_ms,
                        end_ms,
                    )
                )
            return 0

        # Follow mode. The ids the initial fetch printed and its newest
        # timestamp, so follow re-reads from the newest line and does not
        # print those lines again.
        seen_ids = {}
        newest_ms = None
        for event in events:
            ts = event.get('timestamp', 0)
            newest_ms = ts if newest_ms is None else max(newest_ms, ts)
            if 'eventId' in event:
                seen_ids[event['eventId']] = ts
        now_ms = _now_ms()
        if parsed_args.end_time.strip().lower() != 'now':
            initial_ms = now_ms
            # The window ended in the past, so follow starts from now.
            follow_floor_ms = now_ms + 1
        else:
            initial_ms = newest_ms if newest_ms is not None else now_ms
            # A line can reach CloudWatch after the initial fetch with a
            # timestamp inside its window, so follow may re-read back to
            # the window's start.
            follow_floor_ms = start_ms

        # A tail has no natural end, so the interactive default is
        # unbounded (None) and CI/agent mode is what supplies a deadline.
        timeout_seconds, capped = self._resolve_follow_timeout(
            parsed_args,
            log_type,
        )
        if capped:
            announce_cap('--follow', timeout_seconds)
        deadline = (
            time.monotonic() + timeout_seconds
            if timeout_seconds is not None
            else None
        )

        for event in retriever.follow(
            initial_ms,
            filter_expr,
            deadline=deadline,
            floor_ms=follow_floor_ms,
            seen_ids=seen_ids,
        ):
            printer.print_event(event)
        if deadline is not None:
            self._report_follow_stopped(timeout_seconds, capped)
        return 0

    def _parse_branch_arg(self, parsed_args, log_type):
        """The :class:`_BranchArg` of --branch-arn, else ``None``. Reads
        only ``parsed_args``, so it runs before any call."""
        arn = getattr(parsed_args, 'branch_arn', None)
        if not arn:
            return None
        if log_type not in _BRANCH_LOG_TYPES:
            raise ValidationError('--branch-arn requires --log-type database.')
        parsed = parse_branch_arn(arn)
        if parsed is None:
            raise ValidationError(
                f'--branch-arn "{arn}" is not a branch ARN. Pass one such '
                'as arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/'
                "environment/preview/branch/main. 'aws amplifygen3 branch "
                "get --name <branch> --env <env>' shows a branch's ARN, and "
                "'aws amplifygen3 branch list --env <env> --output json' "
                'lists them.'
            )
        _, app, env, name = parsed
        return _BranchArg(app, env, name)

    def _branch_database_name(self, api, branch):
        """The name of ``branch``'s database, which its database lines
        carry in :data:`BRANCH_RECORD_FIELD`: ``GetBranch``'s
        ``Backend.DatabaseConnection.DatabaseName``."""
        try:
            body = api.get_branch(branch.app, branch.env, branch.name) or {}
        except AmplifyResourceNotFoundError as e:
            raise e.with_message(
                f"Branch '{branch.name}' not found in environment "
                f"'{branch.env}' of app '{branch.app}'. 'aws amplifygen3 "
                "branch list' shows the branches."
            )
        connection = (body.get('Backend') or {}).get(
            'DatabaseConnection'
        ) or {}
        database_name = connection.get('DatabaseName')
        if not database_name:
            raise _no_database_error(
                branch, (body.get('Backend') or {}).get('Status')
            )
        return database_name

    def _warn_branch_arn_target(self, parsed_args, branch):
        """The ARN names the app and environment, so it wins over --app and
        --env. Only --app is checked: --env defaults to preview, so a
        differing --env cannot be told from an omitted one."""
        if parsed_args.app and parsed_args.app != branch.app:
            safe_stderr_write(
                f'Warning: --branch-arn belongs to app {branch.app}, '
                f'not {parsed_args.app}. Showing logs for {branch.app}.\n'
            )

    def _resolve_follow_timeout(self, parsed_args, log_type=None):
        """Resolve ``--follow``'s deadline, honoring ``--timeout``.
        Returns ``(timeout_seconds, capped)``; ``timeout_seconds`` is
        ``None`` for an unbounded tail (already known to parse --
        the base envelope rejects a malformed one before any command
        body, whether or not ``--follow`` was passed).
        """
        explicit = getattr(parsed_args, 'timeout', None)
        explicit_seconds = (
            parse_duration(explicit) if explicit is not None else None
        )
        return resolve_wait_timeout(
            explicit_seconds,
            default=None,
            cap=_follow_cap(log_type),
        )

    def _report_follow_stopped(
        self,
        timeout_seconds,
        capped,
        what='Stopped following logs',
        detail=None,
        explicit=True,
    ):
        """Say why the tail ended, so a truncated stream is never silent.

        Three endings, three framings: the CI/agent cap gets the
        "re-run to continue" wording from :func:`report_cap_reached`; an
        explicit ``--timeout`` elapsing is named plainly as the caller's
        own deadline; a deadline from a surface's own interactive
        default (e.g. ``--log-type deployment``'s 30-minute ceiling) is
        neither, so attributing it to ``--timeout`` would describe a
        flag the caller never passed.

        ``explicit`` defaults to ``True`` because the runtime tail's
        default is unbounded, so a non-capped deadline there can only
        have come from ``--timeout``. ``what``/``detail`` let the build
        follow share this instead of branching on ``capped`` itself.
        """
        if capped:
            report_cap_reached(what, timeout_seconds, detail=detail)
            return
        reason = '--timeout' if explicit else 'maximum follow time'
        message = f'{what} after {timeout_seconds}s ({reason}).'
        if detail:
            message += f' {detail}'
        if not explicit:
            message += ' Pass --timeout to wait longer.'
        safe_stderr_write(message + '\n')

    # ── One deployment's database lines (-d <id> --log-type database) ────
    def _get_deployment_database_logs(
        self,
        parsed_args,
        parsed_globals,
        api,
        app_name,
        env,
        deployment,
        start_ms,
        end_ms,
        filter_expr,
        keep,
        arn_branch_id=None,
    ):
        """Print the database lines the backend tagged with this deployment's
        id: its migration. They are read over the deployment's own window
        rather than the last hour, and ``--follow`` stops a grace period
        after the deployment ends rather than tailing forever.
        """
        actual_env = check_environment_mismatch(deployment, env)
        dep_id = deployment.get('DeploymentId') or parsed_args.deployment_id
        target = LogGroupResolver().resolve(
            app_name,
            actual_env,
            dep_id,
            'database',
            branch_id=arn_branch_id,
        )
        retriever = CloudWatchLogRetriever(
            self._session,
            target,
            region_name=parsed_globals.region,
        )
        start_ms, end_ms = self._deployment_window(
            parsed_args,
            deployment,
            start_ms,
            end_ms,
        )
        validate_range(start_ms, end_ms)
        printer = LogPrinter()
        kept = []

        def counted(event):
            if keep is None or keep(event):
                kept.append(event)
                return True
            return False

        try:
            last_event_ms = self._drain_build_events(
                retriever,
                start_ms,
                end_ms,
                filter_expr,
                printer,
                keep=counted,
            )
        except AmplifyResourceNotFoundError:
            safe_stderr_write(
                no_backend_logs_message(
                    api,
                    app_name,
                    actual_env,
                    'database',
                    group_exists=False,
                )
            )
            return 0

        if not parsed_args.follow:
            if not kept:
                safe_stderr_write(
                    self._no_deployment_db_lines_message(
                        api,
                        app_name,
                        actual_env,
                        dep_id,
                        deployment,
                        end_ms,
                        user_filter=parsed_args.filter,
                        start_ms=start_ms,
                    )
                )
            return 0

        timeout_seconds, capped = self._resolve_follow_timeout_for_build(
            parsed_args,
            log_type='database',
        )
        return self._follow_build(
            api,
            retriever,
            app_name,
            actual_env,
            dep_id,
            filter_expr,
            printer,
            last_event_ms,
            timeout_seconds=timeout_seconds,
            capped=capped,
            explicit=getattr(parsed_args, 'timeout', None) is not None,
            keep=keep,
            grace_ms=_DEPLOYMENT_DB_GRACE_MS,
            what='Stopped following the deployment',
            detail='The deployment is still running.',
        )

    def _no_deployment_db_lines_message(
        self,
        api,
        app_name,
        env,
        dep_id,
        deployment,
        end_ms,
        user_filter=None,
        start_ms=None,
    ):
        """What to say when ``-d <id> --log-type database`` read no lines:
        delivery is off, the lines may still arrive (the deployment runs, or
        ended less than the grace period ago), no line matched
        ``user_filter`` (the caller's --filter), or it wrote none."""
        status = backend_log_status(api, app_name, env, 'database')
        if status is not None and status != 'ENABLED':
            return no_backend_logs_message(
                api,
                app_name,
                env,
                'database',
                group_exists=True,
                status=status,
            )
        if (
            deployment.get('Status') not in _BUILD_TERMINAL_STATES
            or _now_ms() < end_ms
        ):
            return (
                f'No database lines for deployment {dep_id} yet. They can '
                f'arrive up to 2 minutes after it ends; retry then, or add '
                f'--follow to wait for them.\n'
            )
        if user_filter:
            return no_filter_match_message(
                f'database lines for deployment {dep_id}',
                user_filter,
                start_ms,
                end_ms,
                note=filter_delivery_note(status, env, 'database'),
            )
        return (
            f'Deployment {dep_id} wrote no database lines. '
            + _deployment_status_line(deployment, dep_id)
        )

    def _deployment_window(self, parsed_args, deployment, start_ms, end_ms):
        """The deployment's ``StartedAt`` (else ``CreatedAt``) to
        ``EndedAt`` plus the grace period (now while it runs). An explicit
        --since/--start-time or --end-time replaces its side.
        """
        if parsed_args.since is None and parsed_args.start_time is None:
            started_ms = timestamp_to_ms(deployment.get('StartedAt'))
            if started_ms is None:
                started_ms = timestamp_to_ms(deployment.get('CreatedAt'))
            if started_ms is not None:
                start_ms = started_ms
        if parsed_args.end_time.strip().lower() == 'now':
            ended_ms = timestamp_to_ms(deployment.get('EndedAt'))
            end_ms = (
                ended_ms + _DEPLOYMENT_DB_GRACE_MS
                if ended_ms is not None
                else _now_ms()
            )
        return start_ms, end_ms

    # ── Deployment log (--log-type deployment) ───────────────────────────
    def _get_build_logs(
        self,
        parsed_args,
        parsed_globals,
        api,
        app_name,
        env,
        deployments,
        start_ms,
        end_ms,
    ):
        """Retrieve the full deployment log of a single deployment.

        The deployment log lives in a deployment-scoped CloudWatch stream
        (``/aws/amplifygen3/{app}/build`` -> stream
        ``{deployment_id}``), so the whole stream is read regardless of
        the default time window, yielding the complete build output
        rather than the truncated StatusReason tail a failed deploy
        prints. A build belongs to a single deployment, so only the
        first resolved deployment is used (the latest by default, or
        the ``--deployment-id`` target).

        ``start_ms``/``end_ms`` are resolved and range-checked by the
        caller before any wire call.

        With ``--follow`` an in-progress build is tailed until the
        deployment reaches a terminal state; a build that has already
        finished simply prints its full logs and exits.
        """
        deployment = deployments[0]
        actual_env = check_environment_mismatch(deployment, env)
        # Deployment logs are not sampled, so this returns without a wire call.
        # Kept so every log type routes through one sampling decision.
        check_sampling(api, app_name, actual_env, 'deployment')
        dep_id = (
            deployment.get('DeploymentId') or parsed_args.deployment_id or ''
        )
        target = LogGroupResolver().resolve(
            app_name,
            actual_env,
            dep_id,
            'deployment',
        )
        retriever = CloudWatchLogRetriever(
            self._session,
            target,
            region_name=parsed_globals.region,
            parsed_globals=parsed_globals,
        )
        printer = LogPrinter()
        if parsed_args.deployment_id:
            return self._get_deployment_log(
                parsed_args,
                api,
                app_name,
                actual_env,
                deployment,
                dep_id,
                retriever,
                printer,
                start_ms,
                end_ms,
            )

        try:
            last_event_ms = self._drain_build_events(
                retriever,
                start_ms,
                end_ms,
                parsed_args.filter,
                printer,
            )
        except AmplifyResourceNotFoundError:
            # The stream is created by the deployment's first write, so a
            # deployment that hasn't written yet has none. Reported the
            # same way as the other log types (exit 0, not a failure);
            # returning here also covers --follow.
            safe_stderr_write(
                self._no_deployment_log_message(
                    api,
                    deployment,
                    dep_id,
                    app_name,
                    actual_env,
                    retriever,
                )
            )
            return 0

        if not parsed_args.follow:
            return 0

        # A build follow already terminates on its own once the deployment
        # goes terminal, so the interactive default is that 30-minute
        # ceiling rather than "forever".
        timeout_seconds, capped = self._resolve_follow_timeout_for_build(
            parsed_args
        )

        return self._follow_build(
            api,
            retriever,
            app_name,
            actual_env,
            dep_id,
            parsed_args.filter,
            printer,
            last_event_ms,
            timeout_seconds=timeout_seconds,
            capped=capped,
            explicit=getattr(parsed_args, 'timeout', None) is not None,
        )

    def _get_deployment_log(
        self,
        parsed_args,
        api,
        app_name,
        env,
        deployment,
        dep_id,
        retriever,
        printer,
        start_ms,
        end_ms,
    ):
        """``-d <id> --log-type deployment``: the deployment's stream,
        then a closing line with how the deployment ended.

        The backend writes the migration lines into the stream before the
        build starts, so a running deployment is followed even before
        its stream exists.
        """
        found = False

        def read(from_ms, to_ms):
            nonlocal found
            try:
                last_ms = self._drain_build_events(
                    retriever,
                    from_ms,
                    to_ms,
                    parsed_args.filter,
                    printer,
                )
            except AmplifyResourceNotFoundError:
                return from_ms
            found = True
            return last_ms

        last_event_ms = read(start_ms, end_ms)
        running = deployment.get('Status') not in _BUILD_TERMINAL_STATES
        followed = parsed_args.follow and (found or running)
        if followed:
            timeout_seconds, capped = self._resolve_follow_timeout_for_build(
                parsed_args
            )
            self._follow_build(
                api,
                retriever,
                app_name,
                env,
                dep_id,
                None,
                printer,
                last_event_ms,
                timeout_seconds=timeout_seconds,
                capped=capped,
                explicit=getattr(parsed_args, 'timeout', None) is not None,
                what='Stopped following the deployment',
                detail='The deployment is still running.',
                drain=lambda last_ms: read(last_ms + 1, _now_ms()),
            )
            deployment = self._latest_deployment(
                api,
                app_name,
                env,
                dep_id,
                deployment,
            )
        if not found:
            safe_stderr_write(
                self._no_deployment_log_message(
                    api,
                    deployment,
                    dep_id,
                    app_name,
                    env,
                    retriever,
                )
            )
        safe_stderr_write(_deployment_status_line(deployment, dep_id))
        return 0

    def _no_deployment_log_message(
        self, api, deployment, dep_id, app_name, env, retriever
    ):
        """:func:`_no_build_log_message`, reading the database-log setting
        only for a failed migration, the one message that depends on it."""
        db_off = (
            deployment.get('StatusReasonCode') == 'MIGRATION_FAILED'
            and database_logs_enabled(api, app_name, env) is False
        )
        return _no_build_log_message(
            deployment,
            dep_id,
            app_name,
            env,
            db_logs_off=db_off,
            retriever=retriever,
        )

    def _resolve_follow_timeout_for_build(self, parsed_args, log_type=None):
        """``--follow`` deadline for ``--log-type deployment``: same
        resolution as :meth:`_resolve_follow_timeout` but the
        interactive default is the existing poll ceiling instead of
        unbounded, so a terminal keeps today's behavior exactly.
        """
        explicit = getattr(parsed_args, 'timeout', None)
        explicit_seconds = (
            parse_duration(explicit) if explicit is not None else None
        )
        return resolve_wait_timeout(
            explicit_seconds,
            default=_BUILD_FOLLOW_MAX_POLLS * _BUILD_POLL_INTERVAL,
            cap=_follow_cap(log_type),
        )

    def _resolve_build_window(self, parsed_args):
        """Resolve the [start, end] window for a deployment log fetch.

        Unless the user narrows it with ``--since``/``--start-time``, the
        start defaults to the epoch so the entire deployment-scoped
        stream is returned (the "full deployment log" behavior).
        """
        if parsed_args.since is not None:
            start_ms = parse_since(parsed_args.since)
        elif parsed_args.start_time is not None:
            start_ms = parse_time_expression(parsed_args.start_time)
        else:
            start_ms = 0
        end_ms = parse_time_expression(parsed_args.end_time)
        return start_ms, end_ms

    def _resolve_stream_window(self, parsed_args):
        """Resolve the [start, end] window for a runtime/access fetch.
        The start defaults to one hour ago when neither ``--since`` nor
        ``--start-time`` narrows it.
        """
        if parsed_args.since is not None:
            start_ms = parse_since(parsed_args.since)
        else:
            start_ms = parse_time_expression(
                parsed_args.start_time or '1 hour ago'
            )
        end_ms = parse_time_expression(parsed_args.end_time)
        return start_ms, end_ms

    def _drain_build_events(
        self, retriever, start_ms, end_ms, filter_expr, printer, keep=None
    ):
        """Print every event in [start_ms, end_ms] that ``keep`` accepts
        (all of them when ``None``) and return the highest timestamp seen
        (or ``start_ms`` when no events)."""
        last_event_ms = start_ms
        for event in _kept(
            retriever.iter_events(start_ms, end_ms, filter_expr),
            keep,
        ):
            printer.print_event(event)
            ts = event.get('timestamp', 0)
            if ts > last_event_ms:
                last_event_ms = ts
        return last_event_ms

    def _follow_build(
        self,
        api,
        retriever,
        app_name,
        env,
        dep_id,
        filter_expr,
        printer,
        last_event_ms,
        timeout_seconds=None,
        capped=False,
        explicit=True,
        keep=None,
        grace_ms=None,
        what='Stopped following the build',
        detail='The build is still running.',
        drain=None,
        _now=time.monotonic,
    ):
        """Tail an in-progress build until its deployment reaches a
        terminal state, then return RC 0.

        Each iteration drains newly available events, then checks the
        deployment state. Once terminal, a few extra drains flush any
        build lines CloudWatch delivers slightly after the state
        transition, so the final output isn't lost.

        ``timeout_seconds`` bounds the whole loop. Reaching it is not a
        failure -- the build is still running, we just stopped watching
        -- so the return is still 0 and the reason goes to stderr. The
        terminal drain is deliberately outside the deadline check, so a
        build that finishes on the very last poll still gets its final
        lines printed.

        The cap notice is announced here, not by the caller, and only
        after a poll confirms the build is still running: a build that
        had already finished prints its logs and exits without waiting,
        so announcing a bound up front would warn about a truncation
        that couldn't happen.

        With ``grace_ms``, a terminal deployment is followed on until
        ``grace_ms`` past its ``EndedAt`` instead of for a few drains, for
        lines delivered after the deployment ends. ``drain`` replaces the
        single-stream read: it takes the last timestamp printed and returns
        the new one.
        """
        if drain is None:

            def drain(last_ms):
                return self._drain_build_events(
                    retriever,
                    last_ms + 1,
                    _now_ms(),
                    filter_expr,
                    printer,
                    keep=keep,
                )

        deadline = (
            _now() + timeout_seconds if timeout_seconds is not None else None
        )
        announced = False
        while deadline is None or _now() < deadline:
            last_event_ms = drain(last_event_ms)
            deployment = self._build_reached_terminal(
                api,
                app_name,
                env,
                dep_id,
            )
            if deployment and grace_ms is not None:
                return self._follow_late_lines(
                    drain,
                    dep_id,
                    deployment,
                    last_event_ms,
                    grace_ms,
                    deadline,
                    timeout_seconds,
                    capped,
                    explicit,
                    what,
                    _now,
                )
            if deployment:
                for _ in range(_BUILD_TERMINAL_DRAIN_POLLS):
                    time.sleep(_BUILD_POLL_INTERVAL)
                    last_event_ms = drain(last_event_ms)
                return 0
            if capped and not announced:
                announce_cap('--follow', timeout_seconds)
                announced = True
            if (
                deadline is not None
                and _now() + _BUILD_POLL_INTERVAL >= deadline
            ):
                break
            time.sleep(_BUILD_POLL_INTERVAL)
        if timeout_seconds is not None:
            self._report_follow_stopped(
                timeout_seconds,
                capped,
                what=what,
                detail=detail,
                explicit=explicit,
            )
        return 0

    def _follow_late_lines(
        self,
        drain,
        dep_id,
        deployment,
        last_event_ms,
        grace_ms,
        deadline,
        timeout_seconds,
        capped,
        explicit,
        what,
        _now,
    ):
        """Keep draining a terminal deployment's lines until ``grace_ms``
        past its ``EndedAt`` (past now when it has none), then return 0."""
        ended_ms = timestamp_to_ms(deployment.get('EndedAt'))
        until_ms = (ended_ms if ended_ms is not None else _now_ms()) + grace_ms
        if _now_ms() >= until_ms:
            return 0
        safe_stderr_write(
            f'Deployment {dep_id} has ended. Still collecting late database '
            f'lines until {grace_ms // 60000} minutes after it ended.\n'
        )
        while _now_ms() < until_ms:
            if (
                deadline is not None
                and _now() + _BUILD_POLL_INTERVAL >= deadline
            ):
                self._report_follow_stopped(
                    timeout_seconds,
                    capped,
                    what=what,
                    detail='Late database lines may still arrive.',
                    explicit=explicit,
                )
                return 0
            time.sleep(_BUILD_POLL_INTERVAL)
            last_event_ms = drain(last_event_ms)
        return 0

    def _latest_deployment(self, api, app_name, env, dep_id, fallback):
        """The deployment as it is now, or ``fallback`` when it can't be
        read."""
        try:
            return api.get_deployment(app_name, env, dep_id) or fallback
        except AmplifyError:
            return fallback

    def _build_reached_terminal(self, api, app_name, env, dep_id):
        """Return the deployment once it is in a terminal state, else
        ``None``. A transient read failure is treated as non-terminal so
        the follow loop keeps tailing rather than exiting early on a blip.
        """
        try:
            deployment = api.get_deployment(app_name, env, dep_id)
        except AmplifyError:
            return None
        if (deployment or {}).get('Status') in _BUILD_TERMINAL_STATES:
            return deployment
        return None
