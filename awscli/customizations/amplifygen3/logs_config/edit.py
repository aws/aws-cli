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
"""``aws amplifygen3 logs-config edit`` -- configure log sampling for an
environment.

A focused alias for the log-sampling subset of ``amplifygen3 env edit``.
Only the log-configuration flags are exposed --
``--access-log-cwl-sampling-rate``, ``--access-log-s3-sampling-rate``,
``--firewall-log-cwl-sampling-rate``, ``--firewall-log-s3-sampling-rate``,
``--firewall-log-scope`` -- covering both access logs
(``Web.AccessLogConfig``) and firewall/WAF logs
(``WafLogConfigs[0]``); all other ``env edit`` flags are not supported
here. It also sets the backend's database log rates
(``--database-log-cwl-sampling-rate``, ``--database-log-s3-sampling-rate``
-> ``Backend.DatabaseLogConfig``), where 0 turns delivery off the same
way it does for the access and firewall logs.

The S3 bucket of each log type (``--access-log-s3-bucket``,
``--firewall-log-s3-bucket``, ``--database-log-s3-bucket``, or
``--managed-bucket`` to have one created) is picked by
:mod:`logs.s3_buckets`, which ``env edit`` shares: see there for the
order and the checks. The interactive flow asks for it with a menu.

A no-flag invocation branches on whether a prompt can run, mirroring
``amplifygen3 env edit``:

  * At least one settable flag → the flag-driven path below.
  * No flags AND CI mode (``CI=true``) → raise ``ValidationError``:
    nothing to update and no way to ask what to update.
  * No flags AND not CI → the interactive edit flow
    (``_run_interactive``): fetch the environment, show each of the
    seven settings with its current value, let the user pick which to
    change with an arrow-key menu (``prompts.select``), prompt per
    field (a choice menu for ``--firewall-log-scope``, free text for
    the sampling rates), then
    rejoin the same validate → default-injection →
    ``UpdateEnvironment`` → summary path as the flag-driven case.

Order of operations: collect the non-None sampling-rate flags plus
``firewall_log_scope`` (kept as its friendly word, e.g.
``'blocked-only'``, translated to its wire enum only at the wire
call); if nothing was supplied, go interactive (or raise in CI);
validate/coerce each rate to int in [0, 100]; resolve the app and
env; validate credentials; then default the access-log CloudWatch
rate to 5% only when that flag is absent AND the environment has no
existing value AND an access or firewall flag was supplied (a database
log rate never starts access-log delivery) -- the
firewall rates get no such default, so omitting
either one always leaves the environment's stored value untouched.
Finally, if ``--firewall-log-scope`` was given with no matching rate
flag, carry the environment's current WAF rate forward for each
destination that already has one (``Scope`` can't be sent without a
rate alongside it -- see ``api.update_environment``), raising if the
environment has no WAF log config at all to attach ``Scope`` to.
These two reads share a single ``GetEnvironment`` call, fetched once
and lazily, rather than each issuing its own.
"""

import sys
from collections import OrderedDict

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.env.edit import _validate_sampling_rate
from awscli.customizations.amplifygen3.env.utils import (
    SERVICE_TO_FIREWALL_LOG_SCOPE,
    FIREWALL_LOG_SCOPE_TO_SERVICE,
    PREVIEW_ENV,
    _build_app_config_args,
    _resolve_app_or_exit,
    render_settings_summary,
    settings_document,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
    SelectionCancelled,
    ValidationError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.logs.logs import (
    DEFAULT_CW_SAMPLING_RATE,
    _ACCESS_CWL_PATHS,
    _ACCESS_S3_PATHS,
    _dig_any,
    _environment_body,
    DATABASE_LOG_GATE_HELP,
    database_log_rate,
)
from awscli.customizations.amplifygen3.logs.s3_buckets import (
    S3_BUCKET_KEYS,
    ManagedLogBuckets,
    apply_bucket_kwargs,
    build_s3_bucket_args,
    collect_s3_bucket_flags,
    command_partition,
    normalize_s3_bucket_flags,
    prompt_for_buckets,
)
from awscli.customizations.amplifygen3.app.utils import (
    _is_ci_mode,
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.output import (
    progress_to_stderr,
    wants_structured_output,
)
from awscli.customizations.amplifygen3.prompts import select

__all__ = ['LogsConfigEditCommand']


def _first_waf_log_config(body):
    """Return the environment's ``WafLogConfigs[0]`` dict, or ``{}``.
    Mirrors ``env.get._first_waf_log_config``: ``WafLogConfigs`` is
    bounded to at most one entry today.
    """
    configs = body.get('WafLogConfigs') or []
    return configs[0] or {} if configs else {}


def _cwl_sampling_rate_from_body(body):
    """Return the access-log CloudWatch sampling rate from an already
    fetched ``GetEnvironment`` body, or ``None`` when unconfigured.

    Pure counterpart of ``logs.logs.current_cwl_sampling_rate`` that
    takes the body directly, so a caller that needs this alongside
    other reads from the same response can fetch once and derive both
    rather than issuing a separate ``GetEnvironment`` per reader.
    """
    return _dig_any(body, *_ACCESS_CWL_PATHS).get('SamplingRate')


def _waf_rate_from_body(body, destination_key):
    """Return the environment's WAF sampling rate for one destination
    (``'CloudWatchLogsConfig'`` or ``'S3Config'``) from an already
    fetched ``GetEnvironment`` body, or ``None`` if unconfigured. Used
    only to carry a rate forward when ``--firewall-log-scope`` is
    supplied without a matching rate flag.
    """
    destination = _first_waf_log_config(body).get(destination_key) or {}
    return destination.get('SamplingRate')


def _firewall_log_scope_from_body(body):
    """Return the environment's current ``--firewall-log-scope`` friendly
    word, or ``None`` when no WAF destination has a ``Scope`` set.

    Same read/fallback order as ``env.edit._firewall_log_scope_from_body``:
    CloudWatch is read first, falling back to S3, so the interactive
    display agrees with ``_edit``'s own carry-forward logic on which
    destination wins when the two disagree.
    """
    waf_log = _first_waf_log_config(body)
    for destination_key in ('CloudWatchLogsConfig', 'S3Config'):
        destination = waf_log.get(destination_key) or {}
        scope = destination.get('Scope')
        if scope:
            return SERVICE_TO_FIREWALL_LOG_SCOPE.get(scope, scope)
    return None


def _prompt_text(prompt):
    """Write a prompt and read one line of typed input, stripped.
    Used for the free-text interactive fields (the sampling rates);
    mirrors ``env.edit._prompt_text``.
    """
    sys.stdout.write(f'{prompt}: ')
    sys.stdout.flush()
    return input().strip()


# Field -> display label, for the interactive picker rows and prompts.
# Deliberately local rather than reusing env.utils._SETTING_DISPLAY_KEYS
# wholesale: this command only offers seven fields, so a smaller explicit
# map keeps the picker from silently growing if env edit gains new
# settings later.
_DISPLAY_LABELS = OrderedDict(
    [
        ('access_log_cwl_sampling_rate', 'access-log-cwl-sampling-rate'),
        ('access_log_s3_sampling_rate', 'access-log-s3-sampling-rate'),
        ('firewall_log_cwl_sampling_rate', 'firewall-log-cwl-sampling-rate'),
        ('firewall_log_s3_sampling_rate', 'firewall-log-s3-sampling-rate'),
        ('firewall_log_scope', 'firewall-log-scope'),
        ('database_log_cwl_sampling_rate', 'database-log-cwl-sampling-rate'),
        ('database_log_s3_sampling_rate', 'database-log-s3-sampling-rate'),
    ]
)

# The interactive fields with a fixed choice list; the sampling rates
# are free text (validated afterward by ``_validate_sampling_rate``).
_INTERACTIVE_CHOICES = {
    'firewall_log_scope': list(FIREWALL_LOG_SCOPE_TO_SERVICE),
}


class LogsConfigEditCommand(AmplifyBaseCommand):
    NAME = 'edit'
    # Set per run by _execute: whether --output / --query asked for a
    # document, and the document to write once the run is over.
    _structured = False
    _document = None
    DESCRIPTION = (
        'Change the log sampling settings of an environment: the '
        'percentage of requests recorded in access logs and firewall '
        '(AWS WAF) logs, set separately for CloudWatch Logs and Amazon '
        'S3, and which requests the firewall logs record. It also '
        "sets the sampling rates of the backend's database (Postgres) "
        'logs for CloudWatch Logs and Amazon S3. For every log type, a '
        'rate of 0 turns that delivery off. Settings you '
        'do not pass are kept, except that the CloudWatch access-log '
        'rate is set to 5 if the environment has none yet.\n'
        '\n'
        'Logs delivered to Amazon S3 need a bucket: name your own with '
        '--access-log-s3-bucket, --firewall-log-s3-bucket or '
        '--database-log-s3-bucket, or pass --managed-bucket to use the '
        "app's managed bucket for each log type: the one its other "
        'environments deliver to, or a new one when none has it yet. '
        'Once an environment has a bucket, it is kept until you name '
        'another.\n'
        '\n'
        'With no flags, the command shows the current settings and lets '
        'you pick which to change; in CI (CI=true), where it cannot '
        'prompt, it fails instead. To change other environment settings, '
        'use ``aws amplifygen3 env edit``.'
    )

    _ACCESS_LOG_FLAGS = (
        'access_log_cwl_sampling_rate',
        'access_log_s3_sampling_rate',
    )
    _FIREWALL_LOG_RATE_FLAGS = (
        'firewall_log_cwl_sampling_rate',
        'firewall_log_s3_sampling_rate',
    )
    _FIREWALL_LOG_FLAGS = _FIREWALL_LOG_RATE_FLAGS + ('firewall_log_scope',)
    _SAMPLING_FLAGS = _ACCESS_LOG_FLAGS + _FIREWALL_LOG_RATE_FLAGS
    _DATABASE_LOG_FLAGS = (
        'database_log_cwl_sampling_rate',
        'database_log_s3_sampling_rate',
    )
    # Every flag whose value is a 0-100 sampling rate, validated and
    # coerced to int together.
    _RATE_FLAGS = _SAMPLING_FLAGS + _DATABASE_LOG_FLAGS

    def _build_arg_table(self):
        arg_table = OrderedDict()

        arg_table['env'] = _ShortAliasArgument(
            name='env',
            short_name='-e',
            help_text=(
                'Environment to change. Defaults to preview. Shorthand: -e.'
            ),
            default=PREVIEW_ENV,
            required=False,
        )

        arg_table['access-log-cwl-sampling-rate'] = CustomArgument(
            name='access-log-cwl-sampling-rate',
            help_text=(
                'Percentage of requests (0 to 100) recorded in the '
                'access logs sent to CloudWatch Logs. 0 turns these '
                'logs off. If omitted and the environment has no rate '
                'yet, 5 is used.'
            ),
            default=None,
            required=False,
        )

        arg_table['access-log-s3-sampling-rate'] = CustomArgument(
            name='access-log-s3-sampling-rate',
            help_text=(
                'Percentage of requests (0 to 100) recorded in the '
                'access logs sent to Amazon S3. 0 turns these logs off.'
            ),
            default=None,
            required=False,
        )

        arg_table['firewall-log-cwl-sampling-rate'] = CustomArgument(
            name='firewall-log-cwl-sampling-rate',
            help_text=(
                'Percentage of requests (0 to 100) recorded in the '
                'firewall (AWS WAF) logs sent to CloudWatch Logs. 0 '
                'turns these logs off.'
            ),
            default=None,
            required=False,
        )

        arg_table['firewall-log-s3-sampling-rate'] = CustomArgument(
            name='firewall-log-s3-sampling-rate',
            help_text=(
                'Percentage of requests (0 to 100) recorded in the '
                'firewall (AWS WAF) logs sent to Amazon S3. 0 turns '
                'these logs off.'
            ),
            default=None,
            required=False,
        )

        arg_table['firewall-log-scope'] = CustomArgument(
            name='firewall-log-scope',
            help_text=(
                "Which requests the firewall logs record: "
                "'all-requests' or 'blocked-only'. The environment must "
                'have a firewall log sampling rate, set in this command '
                'or earlier.'
            ),
            choices=list(FIREWALL_LOG_SCOPE_TO_SERVICE),
            default=None,
            required=False,
        )

        arg_table['database-log-cwl-sampling-rate'] = CustomArgument(
            name='database-log-cwl-sampling-rate',
            help_text=(
                "Percentage of the backend's database (Postgres) log "
                'lines (0 to 100) delivered to CloudWatch Logs. 0 turns '
                'these logs off. ' + DATABASE_LOG_GATE_HELP
            ),
            default=None,
            required=False,
        )

        arg_table['database-log-s3-sampling-rate'] = CustomArgument(
            name='database-log-s3-sampling-rate',
            help_text=(
                "Percentage of the backend's database (Postgres) log "
                'lines (0 to 100) delivered to Amazon S3. 0 turns these '
                'logs off. ' + DATABASE_LOG_GATE_HELP
            ),
            default=None,
            required=False,
        )

        arg_table.update(build_s3_bucket_args())
        arg_table.update(_build_app_config_args())
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        # Under --output the menu and prompts go to stderr, and the one
        # document (settings_document) is written after them.
        self._structured = wants_structured_output(parsed_globals)
        self._document = None
        with progress_to_stderr(parsed_globals):
            rc = self._edit(parsed_args, parsed_globals)
        if self._document is not None:
            self._display_structured(self._document, parsed_globals)
        return rc

    def _edit(self, parsed_args, parsed_globals):
        # `supplied` keeps the friendly word (e.g. 'blocked-only')
        # throughout, including in the success summary -- the same
        # convention `env edit` uses for `rollout`. Only the final
        # wire call translates it.
        supplied = {
            flag: getattr(parsed_args, flag)
            for flag in self._SAMPLING_FLAGS
            if getattr(parsed_args, flag) is not None
        }
        firewall_log_scope = getattr(parsed_args, 'firewall_log_scope', None)
        if firewall_log_scope is not None:
            supplied['firewall_log_scope'] = firewall_log_scope
        for flag in self._DATABASE_LOG_FLAGS:
            value = getattr(parsed_args, flag, None)
            if value is not None:
                supplied[flag] = value
        collect_s3_bucket_flags(parsed_args, supplied)

        # No flags: CI has nothing to update and no way to prompt, so
        # reject; otherwise open the interactive edit flow.
        if not supplied:
            if _is_ci_mode():
                raise ValidationError(
                    "'aws amplifygen3 logs-config edit' requires at least "
                    'one of --access-log-cwl-sampling-rate, '
                    '--access-log-s3-sampling-rate, '
                    '--firewall-log-cwl-sampling-rate, '
                    '--firewall-log-s3-sampling-rate, '
                    '--firewall-log-scope, '
                    '--database-log-cwl-sampling-rate, '
                    '--database-log-s3-sampling-rate, '
                    '--access-log-s3-bucket, '
                    '--firewall-log-s3-bucket, '
                    '--database-log-s3-bucket, '
                    '--managed-bucket.'
                )
            return self._run_interactive(parsed_args, parsed_globals)

        for flag in self._RATE_FLAGS:
            if flag in supplied:
                supplied[flag] = _validate_sampling_rate(supplied[flag], flag)
        normalize_s3_bucket_flags(
            supplied,
            command_partition(parsed_globals, self._session),
        )

        app_name = _resolve_app_or_exit(parsed_args)
        env_name = parsed_args.env or PREVIEW_ENV

        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        return self._apply_and_summarize(
            api,
            app_name,
            env_name,
            supplied,
            ManagedLogBuckets(self._session, parsed_globals, app_name, api),
        )

    def _apply_and_summarize(
        self,
        api,
        app_name,
        env_name,
        supplied,
        managed_buckets,
    ):
        """Default-injection, carry-forward, bucket choice, wire call, and
        summary -- shared by the flag-driven and interactive paths so the
        two cannot drift apart.

        ``supplied`` must already hold validated/coerced values (rates
        as ``int``, ``firewall_log_scope`` as its friendly word, bucket
        flags as ARNs). ``managed_buckets`` creates the buckets
        ``--managed-bucket`` asks for.
        """
        # The reads below (access-log default, WAF carry-forward, and the
        # stored S3 buckets) all need the current
        # environment, so a single GetEnvironment call is made once,
        # lazily, and its body reused by every reader -- rather than each
        # fetching its own copy.
        env_body_cache = {}

        def get_env_body():
            if 'body' not in env_body_cache:
                env_body_cache['body'] = _environment_body(
                    api,
                    app_name,
                    env_name,
                )
            return env_body_cache['body']

        # Only an access or firewall flag counts: turning a backend log
        # type on or off, or naming a bucket, never starts access-log
        # delivery.
        needs_access_log_read = (
            'access_log_cwl_sampling_rate' not in supplied
            and any(
                flag in self._ACCESS_LOG_FLAGS + self._FIREWALL_LOG_FLAGS
                for flag in supplied
            )
        )
        supplies_waf_rate = any(
            flag in supplied for flag in self._FIREWALL_LOG_RATE_FLAGS
        )
        needs_waf_read = (
            'firewall_log_scope' in supplied and not supplies_waf_rate
        )
        # A firewall rate sent without Scope makes the service reset
        # Scope to ALL_REQUESTS, so a rate-only edit must read the
        # stored scope and send it back.
        needs_scope_read = (
            supplies_waf_rate and 'firewall_log_scope' not in supplied
        )
        env_body = (
            get_env_body()
            if needs_access_log_read or needs_waf_read or needs_scope_read
            else None
        )

        # Default the CloudWatch access-log sampling rate to 5% only
        # when the flag was omitted AND the environment has no existing
        # CloudWatch rate set AND an access or firewall flag was given.
        # A provided value is always honored; an existing value is
        # always preserved.
        if needs_access_log_read:
            current = _cwl_sampling_rate_from_body(env_body)
            if current is None:
                supplied['access_log_cwl_sampling_rate'] = (
                    DEFAULT_CW_SAMPLING_RATE
                )

        # --firewall-log-scope has nowhere to attach on the wire unless
        # a firewall rate rides along in this same call
        # (api.update_environment only sends Scope on a destination it
        # is also sending Status/SamplingRate for). When neither
        # firewall rate flag was supplied, carry the environment's
        # existing rate forward for each WAF destination that has one,
        # so Scope changes without silently altering a rate the user
        # didn't ask to change. An environment with no WAF config on
        # either destination has nothing for Scope to attach to.
        carried_forward = {}
        if needs_waf_read:
            cwl_rate = _waf_rate_from_body(env_body, 'CloudWatchLogsConfig')
            s3_rate = _waf_rate_from_body(env_body, 'S3Config')
            if cwl_rate is None and s3_rate is None:
                raise ValidationError(
                    "--firewall-log-scope has no firewall log "
                    "destination to apply to: environment "
                    f"'{env_name}' has no existing firewall (WAF) log "
                    'configuration. Supply '
                    '--firewall-log-cwl-sampling-rate and/or '
                    '--firewall-log-s3-sampling-rate alongside it.'
                )
            if cwl_rate is not None:
                carried_forward['firewall_log_cwl_sampling_rate'] = cwl_rate
            if s3_rate is not None:
                carried_forward['firewall_log_s3_sampling_rate'] = s3_rate
        if needs_scope_read:
            stored_scope = _firewall_log_scope_from_body(env_body)
            if stored_scope in FIREWALL_LOG_SCOPE_TO_SERVICE:
                carried_forward['firewall_log_scope'] = stored_scope

        # `supplied` keeps the friendly --firewall-log-scope word for the
        # summary below, so the translated scope and the carried-forward
        # WAF rates are merged in separately here rather than mutated in
        # place.
        wire_kwargs = {
            flag: value
            for flag, value in supplied.items()
            if flag not in S3_BUCKET_KEYS
        }
        wire_kwargs.update(carried_forward)
        # Last, once every rate the call sends is known: the bucket of
        # each log type left delivering to S3 depends on them.
        bucket_rows = apply_bucket_kwargs(
            supplied,
            wire_kwargs,
            get_env_body,
            managed_buckets,
        )
        if 'firewall_log_scope' in wire_kwargs:
            wire_kwargs['firewall_log_scope'] = FIREWALL_LOG_SCOPE_TO_SERVICE[
                wire_kwargs['firewall_log_scope']
            ]
        api.update_environment(app_name, env_name, **wire_kwargs)

        # The summary shows each bucket the user named or had created,
        # as an ARN, in place of the raw bucket flags.
        summary = OrderedDict(
            (flag, value)
            for flag, value in supplied.items()
            if flag not in S3_BUCKET_KEYS
        )
        summary.update(bucket_rows)
        if self._structured:
            self._document = settings_document(env_name, app_name, summary)
            return 0
        sys.stdout.write(render_settings_summary(env_name, app_name, summary))
        return 0

    def _run_interactive(self, parsed_args, parsed_globals):
        """Interactive flow when no settable flags are supplied.

        Mirrors ``env edit``'s ``_run_interactive``: fetch the
        environment, let the user pick which of the seven settings to
        change with an arrow-key multi-select menu
        (``prompts.select``), prompt for each chosen field's new value,
        validate, then rejoin the flag-driven path at
        ``_apply_and_summarize`` so the two cannot diverge.
        """
        env_name = parsed_args.env or PREVIEW_ENV
        app_name = _resolve_app_or_exit(parsed_args)

        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        # Check the raw response for "not found", not its normalized
        # form -- an environment with none of these seven settings
        # configured legitimately normalizes to ``{}`` via
        # ``_environment_body``, which is not the same as the
        # environment not existing at all. One ``get_environment`` call
        # backs both the not-found check and the picker's current-value
        # reads below.
        raw_env = api.get_environment(app_name, env_name)
        if not raw_env:
            raise AmplifyResourceNotFoundError(
                f"App '{app_name}' cannot find an environment with name "
                f'{env_name}'
            )
        env_body = raw_env if isinstance(raw_env, dict) else {}

        sys.stdout.write(f'App: {app_name}    Environment: {env_name}\n')

        # Pick which settings to edit, then map the chosen rows back to
        # flags (preserving _DISPLAY_LABELS order, since select returns
        # an unordered set).
        row_to_flag = self._generate_select_rows(env_body)
        try:
            # Empty selection on enter is accepted (not forced onto the
            # hovered row); cancelling raises SelectionCancelled, caught so
            # both paths land on the same "No changes." result.
            chosen_rows = select(
                'Select settings to edit:',
                list(row_to_flag),
                multi=True,
            )
        except SelectionCancelled:
            chosen_rows = set()
        chosen_flags = [
            flag for row, flag in row_to_flag.items() if row in chosen_rows
        ]
        if not chosen_flags:
            sys.stdout.write('No changes.\n')
            if self._structured:
                self._document = settings_document(env_name, app_name, {})
            return 0

        supplied = {
            flag: self._prompt_new_value(flag) for flag in chosen_flags
        }
        for flag in self._RATE_FLAGS:
            if flag in supplied:
                supplied[flag] = _validate_sampling_rate(supplied[flag], flag)

        # Each log type the chosen values deliver to S3 asks which bucket
        # to use, the menu's answers standing in for the bucket flags.
        managed_buckets = ManagedLogBuckets(
            self._session,
            parsed_globals,
            app_name,
            api,
        )
        prompt_for_buckets(
            supplied,
            env_body,
            managed_buckets,
            select,
            _prompt_text,
        )

        return self._apply_and_summarize(
            api,
            app_name,
            env_name,
            supplied,
            managed_buckets,
        )

    def _generate_select_rows(self, env_body):
        """Build the picker rows and map each back to its flag.

        Returns an ``OrderedDict`` of ``row string -> flag``; each row
        shows a setting and its current value, labels padded to a
        common width. Mirrors
        ``env.edit.EnvEditCommand._generate_select_rows``.
        """
        width = len(max(_DISPLAY_LABELS.values(), key=len)) + 2
        row_to_flag = OrderedDict()
        for flag, label in _DISPLAY_LABELS.items():
            if flag == 'firewall_log_scope':
                value = _firewall_log_scope_from_body(env_body)
            elif flag == 'database_log_cwl_sampling_rate':
                value = database_log_rate(env_body, 'CloudWatchLogsConfig')
            elif flag == 'database_log_s3_sampling_rate':
                value = database_log_rate(env_body, 'S3Config')
            elif flag in self._ACCESS_LOG_FLAGS:
                value = (
                    _cwl_sampling_rate_from_body(env_body)
                    if (flag == 'access_log_cwl_sampling_rate')
                    else _dig_any(
                        env_body,
                        *_ACCESS_S3_PATHS,
                    ).get('SamplingRate')
                )
            else:
                destination_key = (
                    'CloudWatchLogsConfig'
                    if flag == 'firewall_log_cwl_sampling_rate'
                    else 'S3Config'
                )
                value = _waf_rate_from_body(env_body, destination_key)
            if value is None or value == '':
                value = '(not set)'
            row = f'{(label + ":"):<{width}}{value}'
            row_to_flag[row] = flag
        return row_to_flag

    def _prompt_new_value(self, flag):
        """Prompt for a single field's new value: ``firewall_log_scope``
        (see ``_INTERACTIVE_CHOICES``) uses a pick-one menu; the sampling
        rates take free text, coerced and range-checked afterward by
        ``_validate_sampling_rate``.
        """
        label = _DISPLAY_LABELS[flag]
        choices = _INTERACTIVE_CHOICES.get(flag)
        if choices is not None:
            return next(iter(select(f'{label}:', choices)))
        return _prompt_text(f'New value for {label}')
