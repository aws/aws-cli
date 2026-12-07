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
import os
import sys
from dataclasses import dataclass

from awscli.commands import help_requested
from awscli.customizations.amplifygen3.app.utils import stored_backend_status
from awscli.customizations.amplifygen3.base import AmplifyGroupCommand
from awscli.customizations.amplifygen3.deploy._timestamps import (
    format_timestamp,
)
from awscli.customizations.amplifygen3.display import (
    strict_stdout,
    write_utf8,
)
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.output import NextStep, next_steps_text


def _get_subcommands():
    from awscli.customizations.amplifygen3.logs.get import GetLogsCommand
    from awscli.customizations.amplifygen3.logs_config.edit import (
        LogsConfigEditCommand,
    )

    return [
        {'name': 'get', 'command_class': GetLogsCommand},
        {
            'name': 'edit',
            'command_class': LogsConfigEditCommand,
            'summary': 'Set access and firewall log sampling rates.',
        },
        # Future: {'name': 'export', 'command_class': ExportLogsCommand},
    ]


class LogsCommand(AmplifyGroupCommand):
    NAME = 'logs'
    DESCRIPTION = (
        'Read the logs of an Amplify app: runtime, access, firewall, '
        'and deployment logs. Running ``aws amplifygen3 logs`` without a '
        'subcommand is the same as ``aws amplifygen3 logs get``, so '
        'flags such as -e work directly.\n'
        '\n'
        'To change how much traffic is logged, use '
        '``aws amplifygen3 logs edit``; to see the current rates, '
        '``aws amplifygen3 logs-config get``.'
    )
    SUBCOMMANDS = []
    DEFAULT_SUBCOMMAND = 'get'

    def _build_subcommand_table(self):
        if not self.SUBCOMMANDS:
            self.SUBCOMMANDS = _get_subcommands()
        return super()._build_subcommand_table()

    def __call__(self, args, parsed_globals):
        # The main parser consumes --help as a global, so bare
        # ``logs --help`` arrives as no args with parsed_globals.help set;
        # it is the group's page, as ``logs help`` is.
        bare_help = not args and help_requested(parsed_globals)
        if not bare_help and self._should_use_default_subcommand(args):
            subcommand_table = self._build_subcommand_table()
            self._subcommand_table = subcommand_table
            self._arg_table = self._build_arg_table()
            return subcommand_table[self.DEFAULT_SUBCOMMAND](
                args, parsed_globals
            )
        return super().__call__(args, parsed_globals)

    def _should_use_default_subcommand(self, args):
        if 'help' in args:
            return False
        subcommand_names = {entry['name'] for entry in _get_subcommands()}
        return not any(arg in subcommand_names for arg in args)


# ---------------------------------------------------------------------------
# Log printer
# ---------------------------------------------------------------------------


class OutputClosed(Exception):
    """The reader of the printed logs closed its end of the pipe, as
    ``head`` does once it has its lines. There is no one left to print
    to, so the command stops; this is not a failure."""


def _discard_closed_stream(stream):
    """Point ``stream``'s file descriptor at the null device.

    The stream still holds the lines the closed pipe refused, and Python
    flushes it at exit, which would raise BrokenPipeError again and print
    "Exception ignored in: <stdout>". A stream with no descriptor (a test
    buffer) is left alone.
    """
    try:
        fd = stream.fileno()
        devnull = os.open(os.devnull, os.O_WRONLY)
    except (OSError, ValueError, AttributeError):
        return
    try:
        os.dup2(devnull, fd)
    except OSError:
        pass
    finally:
        os.close(devnull)


class LogPrinter:
    """Writes log events to stdout verbatim.

    No formatting, colorization, or JSON parsing. Each event ends on its
    own line and is flushed immediately so --follow output appears live.
    A reader that closes the pipe early (``logs get | head``) raises
    :class:`OutputClosed`.
    """

    def __init__(self, stream=None):
        self._stream = stream or strict_stdout()

    def print_event(self, event):
        message = event.get('message', '')
        # Build events already carry a trailing newline; runtime, access,
        # and firewall events (JSON records) don't, so only terminate the
        # line when needed. LogStreamer (deploy --logs) reads the same build
        # stream and guards this the same way -- the two readers of one
        # stream must not disagree on spacing.
        if not message.endswith('\n'):
            message += '\n'
        try:
            # UTF-8, whatever the stream's encoding: a build's check marks
            # and box drawing are neither lost nor a reason to fail.
            write_utf8(message, self._stream, flush=True)
        except BrokenPipeError:
            _discard_closed_stream(self._stream)
            raise OutputClosed() from None


# ---------------------------------------------------------------------------
# Sampling check
# ---------------------------------------------------------------------------

# Rate ``logs-config edit`` writes when it has to supply one.
#
# NOT a display fallback: reporting it as the effective rate whenever the
# environment did not state one is exactly the bug that made every
# access-log read claim 5%. What is unknown is left unsaid -- see
# _report_delivery.
DEFAULT_CW_SAMPLING_RATE = 5


# Where each sampled log type's CloudWatch delivery config sits inside a
# GetEnvironment response. Access logs hang off the web config; WAF logs
# sit in the top-level WafLogConfigs list. Both terminate in a
# *DeliveryConfig carrying Status / SamplingRate.
#
# The ``WafLogConfig`` scalar is deliberately not read: only the
# ``WafLogConfigs`` list is, as everywhere else in the CLI.
_ACCESS_CWL_PATHS = (('Web', 'AccessLogConfig', 'CloudWatchLogsConfig'),)
#: The S3 leg of the same ``AccessLogConfig``. Nothing in this module
#: samples it -- S3 delivery has no sampling report -- but it lives
#: beside its CloudWatch twin so the two read the same members.
_ACCESS_S3_PATHS = (('Web', 'AccessLogConfig', 'S3Config'),)
#: Where the web config itself sits, for a reader that wants the whole
#: ``AccessLogConfig`` rather than one delivery leg.
_ACCESS_LOG_CONFIG_PATHS = (('Web', 'AccessLogConfig'),)
_WAF_CWL_PATHS = (('WafLogConfigs', 0, 'CloudWatchLogsConfig'),)

#: Where each backend log type's config sits, keyed by its member name.
_BACKEND_LOG_PATHS = {
    'DatabaseLogConfig': (('Backend', 'DatabaseLogConfig'),),
}

#: Appended to each database-log flag's help, shared by both edit commands.
#: Database log delivery is not available in every AWS Region yet; rather
#: than guess which, the commands leave the service to reject an unsupported
#: Region and pass its message through.
DATABASE_LOG_GATE_HELP = (
    'Database log delivery is available only in some AWS Regions; where it '
    'is not available, the service rejects the change and explains why.'
)

#: ``WafLogScope`` value meaning allowed requests are not delivered.
_WAF_BLOCKED_ONLY = 'BLOCKED_ONLY'

#: ``*DeliveryStatus`` value meaning nothing is being delivered at all.
_DELIVERY_DISABLED = 'DISABLED'

#: ``*DeliveryStatus`` value meaning logs are delivered to CloudWatch.
_DELIVERY_ENABLED = 'ENABLED'


def _dig(body, *path):
    """Walk nested members, returning ``{}`` on any absent/odd
    link -- every level of a GetEnvironment response is optional, so a
    plain chain of ``[...]`` would raise on a partially configured
    environment.

    An ``int`` in ``path`` indexes a list, which the WAF config needs:
    it moved from a scalar member to a one-entry list. Without this a
    list step would fail the ``isinstance(body, dict)`` check and read
    as "nothing configured", silently dropping the blocked-only note.
    """
    for key in path:
        if isinstance(key, int):
            if not isinstance(body, list) or len(body) <= key:
                return {}
            body = body[key] or {}
            continue
        if not isinstance(body, dict):
            return {}
        body = body.get(key) or {}
    return body if isinstance(body, dict) else {}


def _dig_any(body, *paths):
    """The first non-empty :func:`_dig` of ``paths``, else ``{}``."""
    for path in paths:
        found = _dig(body, *path)
        if found:
            return found
    return {}


def _environment_body(api, app_name, env):
    """Return the GetEnvironment body."""
    response = api.get_environment(app_name, env) or {}
    return response if isinstance(response, dict) else {}


def database_log_destination(body, destination_key):
    """Return the stored ``DatabaseLogConfig.<destination_key>`` dict from a
    GetEnvironment body, or ``{}``. ``destination_key`` is
    ``'CloudWatchLogsConfig'`` or ``'S3Config'`` (see
    :data:`_BACKEND_LOG_PATHS`).
    """
    return _dig_any(
        body,
        *(
            path + (destination_key,)
            for path in _BACKEND_LOG_PATHS['DatabaseLogConfig']
        ),
    )


def database_log_rate(body, destination_key):
    """Return the database logs' sampling rate for one destination the way
    the rate flag sets it: 0 when delivery is disabled, since the service
    stores no rate for a disabled destination, else the stored rate, or
    ``None`` when there is none. Shared by both edit commands' pickers.
    """
    destination = database_log_destination(body, destination_key)
    if destination.get('Status') == _DELIVERY_DISABLED:
        return 0
    return destination.get('SamplingRate')


def current_cwl_sampling_rate(api, app_name, env_name):
    """Return the environment's CloudWatch access-log sampling rate,
    or ``None`` when unconfigured. Shared with ``logs-config edit``
    and ``logs-config get`` so the read path for
    ``AccessLogConfig.CloudWatchLogsConfig`` lives in one place.
    """
    return _dig_any(
        _environment_body(api, app_name, env_name),
        *_ACCESS_CWL_PATHS,
    ).get('SamplingRate')


def read_environment(api, app_name, env):
    """Return the GetEnvironment body, or ``{}`` when it can't be read.

    Used by ``logs get`` for the firewall log group ARN and the sampling
    note. Both are best-effort, so a throttle or missing permission must
    not fail the logs fetch.
    """
    try:
        return _environment_body(api, app_name, env)
    except AmplifyError:
        return {}


def check_sampling(api, app_name, env, log_type, body=None):
    """Report the environment's sampling posture before logs are fetched.

    Only access and firewall (WAF) logs are sampled; runtime and deployment
    logs have no sampling concept and return without a wire call. The
    rate lives on the environment
    (``AccessLogConfig.CloudWatchLogsConfig.SamplingRate``), not on a
    deployment, so one ``GetEnvironment`` is issued for the two log
    types that can be sampled. A caller that already read the
    environment passes it as ``body`` so it is not read twice.

    A failed read is silent: the note is context, never the point of
    the command, so a throttle or missing permission must not fail a
    logs fetch -- nothing is claimed when the rate can't be read.
    """
    if log_type not in ('access', 'firewall'):
        return
    if body is None:
        body = read_environment(api, app_name, env)

    if log_type == 'access':
        _report_delivery(_dig_any(body, *_ACCESS_CWL_PATHS), env, 'Access')
        return

    config = _dig_any(body, *_WAF_CWL_PATHS)
    # Scope is independent of the rate: a 100%-sampled BLOCKED_ONLY
    # config still omits every allowed request.
    if config.get('Scope') == _WAF_BLOCKED_ONLY:
        sys.stderr.write(
            f"Note: WAF logs in environment {env} deliver blocked requests "
            f"only — allowed requests are not logged.\n"
        )
    _report_delivery(config, env, 'WAF')


def _report_delivery(config, env, label):
    """Warn or note on one CloudWatch delivery config.

    ``DISABLED`` status and a 0% rate both mean nothing new is
    arriving, reported as warnings naming historical data explicitly
    -- an empty result under either is expected, not a fault. A
    partial rate is a note; a fully sampled, enabled config (or one
    we couldn't read) says nothing.
    """
    if not config:
        return

    if config.get('Status') == _DELIVERY_DISABLED:
        sys.stderr.write(
            f"Warning: {label} log delivery to CloudWatch is disabled in "
            f"environment {env}. New logs are not being delivered. You may "
            f"still see historical logs from before it was disabled.\n"
        )
        return

    rate = config.get('SamplingRate')
    if rate is None or rate == '':
        return
    rate = int(rate)

    if rate == 0:
        sys.stderr.write(
            f"Warning: {label} log sampling rate for CloudWatch is 0% "
            f"in environment {env}. New logs are not being delivered "
            f"to CloudWatch. You may still see historical logs from "
            f"before the rate was changed.\n"
        )
        return

    if 0 < rate < 100:
        sys.stderr.write(
            f"Note: {label} logs are sampled at {rate}% "
            f"— results may not reflect all traffic.\n"
        )


#: Backend log type -> (GetEnvironment member, ``logs-config edit`` flag,
#: ``logs-config get`` section title).
_BACKEND_LOG_CONFIGS = {
    'database': (
        'DatabaseLogConfig',
        'database-log-cwl-sampling-rate',
        'Database logs',
    ),
}


def backend_log_status(api, app_name, env, log_type):
    """Return the CloudWatch ``Status`` of a backend log type
    (``'ENABLED'``, ``'DISABLED'``), ``''`` when it was never configured,
    and ``None`` when the setting can't be read.
    """
    try:
        body = _environment_body(api, app_name, env)
    except AmplifyError:
        return None
    member = _BACKEND_LOG_CONFIGS[log_type][0]
    return (
        _dig_any(
            body,
            *(
                path + ('CloudWatchLogsConfig',)
                for path in _BACKEND_LOG_PATHS[member]
            ),
        ).get('Status')
        or ''
    )


def app_has_backend(api, app_name):
    """Return whether the app has a backend (GetApp reports a
    ``Backend.Status``), or ``None`` when GetApp can't be read.

    An app without one has no database, so its database logs are never
    coming, whatever the environment's delivery setting says.
    """
    try:
        app = api.get_app(app_name)
    except AmplifyError:
        return None
    if not isinstance(app, dict):
        return None
    return bool(stored_backend_status(app))


def database_logs_enabled(api, app_name, env):
    """Return ``True`` when the environment delivers its database logs to
    CloudWatch, ``False`` when it does not (turned off, or never turned
    on), and ``None`` when the setting can't be read.
    """
    status = backend_log_status(api, app_name, env, 'database')
    return None if status is None else status == 'ENABLED'


def _turn_on_delivery_step(env, flag):
    """The next step that turns a log type's CloudWatch delivery on."""
    return next_steps_text(
        [
            NextStep(
                'Turn on delivery with a sampling rate from 1 to 100',
                f'aws amplifygen3 logs-config edit -e {env} --{flag} <rate>',
            )
        ]
    )


def no_filter_match_message(subject, user_filter, start_ms, end_ms, note=None):
    """What to say when a read with --filter found nothing.

    The window may hold lines that the filter left out, so this names the
    filter and the window instead of a delivery delay: waiting does not
    help when the filter is what excluded the lines. ``subject`` names
    what was read, e.g. ``"database lines for environment 'prod'"``.
    ``note`` is an optional sentence placed before the advice, such as
    :func:`filter_delivery_note`.
    """
    return (
        f"No {subject} matched the filter '{user_filter}' from "
        f"{format_timestamp(start_ms / 1000)} to "
        f"{format_timestamp(end_ms / 1000)}. "
        + (f'{note} ' if note else '')
        + 'Try a broader filter, or widen the window with --since.\n'
    )


def filter_delivery_note(status, env, log_type):
    """What a backend read with --filter and no match says about delivery.

    ``status`` is a :func:`backend_log_status` that is on (``'ENABLED'``)
    or could not be read (``None``); an off status has its own message.
    It names no delay: the filter, not a delay, is why nothing matched.
    """
    if status is None:
        return (
            f'The delivery setting could not be read; check that {log_type} '
            f"logs are turned on with 'aws amplifygen3 logs-config get "
            f"-e {env}'."
        )
    return 'Delivery is on.'


def no_backend_logs_message(
    api,
    app_name,
    env,
    log_type,
    group_exists,
    status=None,
    user_filter=None,
    start_ms=None,
    end_ms=None,
):
    """What to say when a database read found nothing.

    Tells apart the cases a retry can and cannot fix: delivery turned off
    (or never on) means none will ever arrive, so it names the command
    that turns it on; delivery on means the lines may still be on their
    way. ``group_exists`` is whether the log group was there at all.
    ``status`` is a ``backend_log_status`` the caller already read.
    ``user_filter`` is the caller's --filter, read over ``start_ms`` to
    ``end_ms``: with delivery on, an empty result then says that no
    line matched, not that lines may be late.

    An app with no backend comes first: it has no database to log, so
    neither turning delivery on nor waiting brings any lines.
    """
    if app_has_backend(api, app_name) is False:
        return (
            f"No {log_type} logs for environment '{env}': app "
            f"'{app_name}' has no backend, so there is no database to log.\n"
        )
    if status is None:
        status = backend_log_status(api, app_name, env, log_type)
    _member, flag, title = _BACKEND_LOG_CONFIGS[log_type]
    head = (
        f"No {log_type} lines for environment '{env}' in this time window"
        if group_exists
        else f"No {log_type} logs exist for environment '{env}'"
    )
    if status is not None and status != 'ENABLED':
        shown = (
            'Disabled' if status == _DELIVERY_DISABLED else 'Not configured'
        )
        return (
            f"{head}. Their delivery to "
            f"CloudWatch is off ('{title}' is '{shown}' in 'aws amplifygen3 "
            f"logs-config get -e {env}'), so waiting won't bring any. Only "
            f"lines written after it is turned on are delivered.\n\n"
        ) + _turn_on_delivery_step(env, flag)
    if group_exists and user_filter:
        return no_filter_match_message(
            f"{log_type} lines for environment '{env}'",
            user_filter,
            start_ms,
            end_ms,
            note=filter_delivery_note(status, env, log_type),
        )
    head += '.' if group_exists else ' yet.'
    if status is None:
        return (
            f"{head} Check that they are turned on with 'aws amplifygen3 "
            f"logs-config get -e {env}'. If they are, lines reach CloudWatch "
            f"1 to 3 minutes after the backend writes them.\n"
        )
    return (
        f"{head} Delivery is on; lines reach CloudWatch 1 to 3 minutes "
        f"after the backend writes them, so retry in a few minutes"
        + (', or widen the window with --since.\n' if group_exists else '.\n')
    )


# ---------------------------------------------------------------------------
# Log group resolution
# ---------------------------------------------------------------------------

# Naming conventions are centralized here so backend changes touch one
# place only. Update the constants below when conventions are finalized.

#: Common prefix for every Amplify-managed CloudWatch log group.
LOG_GROUP_PREFIX = '/aws/amplifygen3'

_LOG_GROUP_TEMPLATES = {
    'access': LOG_GROUP_PREFIX + '/{app_name}/{environment}/access-logs',
    'runtime': (
        LOG_GROUP_PREFIX + '/{app_name}/{environment}/runtime-logs.local'
    ),
    'deployment': LOG_GROUP_PREFIX + '/{app_name}/build',
    # WAF (Secured-by-default firewall) request logs. Matches the
    # service's own WafLogConfig log-group name pattern
    # (`^/aws/amplifygen3/.+/.+/waf$`), so the name is fully derivable here.
    'firewall': LOG_GROUP_PREFIX + '/{app_name}/{environment}/waf',
    # The backend's Postgres logs. The service creates this group, so
    # the name must match the one it creates.
    'database': LOG_GROUP_PREFIX + '/{app_name}/{environment}/database-logs',
}

# What to tell the user when a log group does not exist yet. Keyed by the
# same log types as _LOG_GROUP_TEMPLATES above, so an entry belongs here
# whenever one is added there.
#
# CloudWatch creates a log group lazily, on the first write, so a missing
# group means nothing has been logged yet -- not that anything is wrong.
# Each message names the event that ends the wait rather than a delay,
# because we cannot promise how long it takes.
#
# Sampling is deliberately left out: check_sampling already reports the
# configured rate for access and firewall logs, and two messages about
# sampling could disagree. That ordering is load-bearing -- check_sampling
# runs before the fetch, so at 0% the user reads "not being delivered"
# first and the message below does not have to caveat itself.
_NO_LOGS_TEMPLATES = {
    # The service does not say whether a deployment runs server code, so
    # the message covers both kinds of app rather than guessing one.
    'runtime': (
        "No runtime logs exist for environment '{environment}'. Only "
        "server code writes runtime logs: a server-rendered app's first "
        'appear once it handles a request, so send it one and retry. A '
        'static site has no server code, so it has no runtime logs; the '
        'requests it served are in its access logs (--log-type access).\n'
    ),
    'access': (
        "No access logs exist for environment '{environment}' yet. "
        'Access logs appear once the environment serves traffic.\n'
        'Send traffic to the app, then retry.\n'
    ),
    'firewall': (
        "No firewall logs exist for environment '{environment}' yet. "
        'WAF logs appear once the firewall records a request.\n'
        'Send traffic to the app, then retry.\n'
    ),
    'deployment': (
        "No deployment log exists for deployment '{deployment}' yet. "
        'It appears once the deployment starts.\n'
        'Retry in a moment.\n'
    ),
    'database': "No database logs exist for environment '{environment}' yet.\n",
}

# Runtime, access, and firewall logs are retrieved by scanning the whole
# log group over the requested time window; no per-stream filtering is
# performed, except that the retriever drops CloudWatch's own
# delivery-validation event. Deployment logs are the exception: they are
# written to a deployment-scoped stream, so the resolver targets it by
# name (see below).
# Database logs can be narrowed to one branch. The service's log pipeline
# writes every branch's database records to one stream per environment,
# so a branch's lines are picked by BRANCH_RECORD_FIELD.

#: The log pipeline's CloudWatch stream prefix per log type.
_BRANCH_STREAM_PREFIXES = {
    'database': 'amplifygen3_database_logs',
}

#: The database record field that names the branch's database (GetBranch
#: ``Backend.DatabaseConnection.DatabaseName``).
BRANCH_RECORD_FIELD = 'database_name'


def branch_stream_prefix(app_name, environment, log_type):
    """The stream the log pipeline writes an environment's records to.

    It is named after the record's ``resource_arn``, the
    environment ARN plus ``/CWL``, without the ARN's leading type segment:
    ``<prefix>/app/<app>/environment/<env>/CWL``. Every branch's
    records are in it; a branch's are the ones whose
    :data:`BRANCH_RECORD_FIELD` names it.
    """
    return (
        f'{_BRANCH_STREAM_PREFIXES[log_type]}/app/{app_name}'
        f'/environment/{environment}/CWL'
    )


@dataclass
class CloudWatchTarget:
    log_group: str
    log_stream: str = None
    #: Read only the streams starting with this (never with log_stream).
    log_stream_prefix: str = None


class LogGroupResolver:
    """Resolves a (app, environment, deployment, log_type) tuple into
    a CloudWatchTarget containing the log group name.

    Deployment logs additionally carry a ``log_stream`` (the deployment
    ID), since each deployment's log lives in its own stream within
    the shared ``/aws/amplifygen3/{app_name}/build`` group. This lets the
    whole stream be read for a specific deployment even when its
    build failed and never became active.

    Firewall (WAF) logs follow the same convention as access and
    runtime logs, so they need no special handling here: they're
    environment-scoped and carry no stream.
    """

    def resolve(
        self, app_name, environment, deployment_id, log_type, branch_id=None
    ):
        group_template = _LOG_GROUP_TEMPLATES.get(log_type)
        if group_template is None:
            raise ValueError(
                f"Unknown log_type {log_type!r}. "
                f"Expected one of: {', '.join(_LOG_GROUP_TEMPLATES)}"
            )
        log_group = group_template.format(
            app_name=app_name, environment=environment
        )
        log_stream = deployment_id if log_type == 'deployment' else None
        prefix = None
        if branch_id and log_type in _BRANCH_STREAM_PREFIXES:
            prefix = branch_stream_prefix(app_name, environment, log_type)
        return CloudWatchTarget(
            log_group=log_group,
            log_stream=log_stream,
            log_stream_prefix=prefix,
        )


def waf_log_group(body):
    """Return ``(log_group, region)`` from the firewall log group ARN.

    The firewall delivery config carries ``LogGroupArn``, which names the
    log group and the region it lives in. That region is not always the
    caller's, so reading it replaces guessing.

    The ARN is used only when delivery is ``ENABLED``: a ``DISABLED``
    config still returns its ARN, so the ARN alone does not mean logs
    are being delivered. Returns ``None`` otherwise, or when there is
    no usable ARN, and the caller falls back to
    :class:`LogGroupResolver`.
    """
    config = _dig_any(body, *_WAF_CWL_PATHS)
    if config.get('Status') != _DELIVERY_ENABLED:
        return None
    arn = config.get('LogGroupArn')
    if not isinstance(arn, str):
        return None
    # arn:<partition>:logs:<region>:<account>:log-group:<name>[:*]
    parts = arn.split(':', 6)
    if len(parts) != 7 or parts[2] != 'logs' or parts[5] != 'log-group':
        return None
    region, name = parts[3], parts[6]
    if name.endswith(':*'):
        name = name[:-2]
    if not region or not name:
        return None
    return name, region


#: Sampled log type -> (CloudWatch config paths, ``logs-config get`` section
#: title, ``logs-config edit`` flag).
_SAMPLED_LOG_CONFIGS = {
    'access': (
        _ACCESS_CWL_PATHS,
        'Access logs',
        'access-log-cwl-sampling-rate',
    ),
    'firewall': (
        _WAF_CWL_PATHS,
        'Firewall (WAF) logs',
        'firewall-log-cwl-sampling-rate',
    ),
}


def delivery_off_message(body, env, log_type):
    """What to say, in place of "send traffic", when an access or firewall
    log group does not exist because its CloudWatch delivery is off: never
    configured, disabled, or at 0%. None when delivery is on, or when
    ``body`` (a GetEnvironment body) is empty because it could not be read.
    """
    if log_type not in _SAMPLED_LOG_CONFIGS or not body:
        return None
    paths, title, flag = _SAMPLED_LOG_CONFIGS[log_type]
    config = _dig_any(body, *paths)
    status = config.get('Status')
    if not status:
        shown = "CloudWatch is 'Not configured'"
    elif status == _DELIVERY_DISABLED:
        shown = "CloudWatch is 'Disabled'"
    elif config.get('SamplingRate') == 0:
        shown = 'CloudWatch is sampled at 0%'
    else:
        return None
    return (
        f"No {log_type} logs exist for environment '{env}'. Their delivery "
        f"to CloudWatch is off ('{title}': {shown} in 'aws amplifygen3 "
        f"logs-config get -e {env}'), so sending traffic won't bring any. "
        f"Only requests served after it is turned on are logged.\n\n"
    ) + _turn_on_delivery_step(env, flag)


def no_logs_message(app_name, environment, deployment_id, log_type):
    """Return what to tell the user when a log group does not exist yet.

    Same argument order as :meth:`LogGroupResolver.resolve`, so a caller
    that already resolved a target has the values in hand.

    An unknown ``log_type`` falls back to a generic sentence instead of
    raising the way ``resolve`` does -- this runs only after a read has
    already failed, so it must not replace an explanatory message with
    a crash.
    """
    template = _NO_LOGS_TEMPLATES.get(log_type)
    if template is None:
        template = (
            "No {log_type} logs exist for environment '{environment}' yet.\n"
        )
    return template.format(
        app_name=app_name,
        environment=environment,
        deployment=deployment_id,
        log_type=log_type,
    )
