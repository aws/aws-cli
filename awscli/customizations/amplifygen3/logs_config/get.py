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
"""``aws amplifygen3 logs-config get`` -- show an environment's log
sampling configuration.

There is no dedicated service API for reading log configuration
in isolation. The sampling rates live on the environment resource
itself (``AccessLogConfig`` for access logs on the web config,
``WafLogConfigs`` for firewall/WAF logs, and ``DatabaseLogConfig``
for the backend's database logs), so this command
issues one ``GetEnvironment`` call and renders those substructures
from the response -- the same fields ``amplifygen3 logs-config edit``
writes and ``amplifygen3 env get`` partially surfaces for WAF.
"""

import sys

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.env.utils import (
    _build_env_arg_table,
    _build_app_config_args,
    _resolve_app_or_exit,
    validate_environment_name,
)
from awscli.customizations.amplifygen3.env.utils import (
    SERVICE_TO_FIREWALL_LOG_SCOPE,
)
from awscli.customizations.amplifygen3.logs.logs import (
    _ACCESS_CWL_PATHS,
    _ACCESS_LOG_CONFIG_PATHS,
    _ACCESS_S3_PATHS,
    _BACKEND_LOG_PATHS,
    _dig_any,
)
from awscli.customizations.amplifygen3.output import (
    table_lines,
    wants_structured_output,
)
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)

# Firewall (WAF) log delivery configs, read the same way ``env get``
# reads them (see env/get.py's _first_waf_log_config), so a WafLogConfigs
# list bounded to at most one entry is treated consistently everywhere.
_WAF_CWL_KEY = 'CloudWatchLogsConfig'
_WAF_S3_KEY = 'S3Config'

# Backend log types: a CloudWatch Logs and an S3 destination each,
# both carrying a Status and a sampling rate, and S3 a bucket -- so
# their tables show the same columns as the access/firewall ones (no
# Scope). (section title, logs.logs._BACKEND_LOG_PATHS key)
_BACKEND_LOG_SECTIONS = (('Database logs', 'DatabaseLogConfig'),)


def _first_waf_log_config(body):
    """Return the environment's WAF log configuration dict, or ``{}``.

    Same shape/behavior as ``env.get._first_waf_log_config``: reads
    index 0 of ``WafLogConfigs`` (bounded to at most one entry today).
    """
    configs = body.get('WafLogConfigs') or []
    return configs[0] or {} if configs else {}


#: Wire ``Status`` enum -> the word shown in the table's Status column.
#: A destination with no config at all is a third state -- never
#: configured -- distinct from an explicit ``DISABLED``, so it gets its
#: own word rather than reusing "Disabled".
_STATUS_DISPLAY = {
    'ENABLED': 'Enabled',
    'DISABLED': 'Disabled',
}
_NOT_CONFIGURED = 'Not configured'


def _rate_display(config):
    """Return ``'<rate>%'`` or ``'-'`` when the config or rate is absent."""
    if not config:
        return '-'
    rate = config.get('SamplingRate')
    return f'{rate}%' if rate is not None else '-'


def _status_display(config):
    """Return the delivery ``Status`` for the table's Status column.

    ``'Not configured'`` when the destination has no delivery config at
    all (the environment never set a rate for it) -- distinct from
    ``'Disabled'``, which means a rate was set and then explicitly
    turned off (rate 0 -> Status DISABLED; see ``api._delivery_status``).
    An enum member this map doesn't recognize (a future value) is shown
    verbatim rather than hidden.
    """
    if not config:
        return _NOT_CONFIGURED
    status = config.get('Status')
    if not status:
        return _NOT_CONFIGURED
    return _STATUS_DISPLAY.get(status, status)


def _bucket_display(config):
    """Return the S3 ``BucketArn`` for the table's Bucket column, or ``'-'``
    when the config has none. A CloudWatch destination never has a bucket,
    so it always shows ``'-'``.
    """
    if not config:
        return '-'
    return config.get('BucketArn') or '-'


def _scope_display(config):
    """Return the friendly ``--firewall-log-scope`` word for ``config``'s
    ``Scope``, or ``'-'`` when the config or field is absent. Only WAF
    destinations carry ``Scope``; access logs have no such field. An
    unrecognized enum member renders verbatim (same forward-compatible
    fallback ``env/get.py``'s ``_rollout_display`` uses).
    """
    if not config:
        return '-'
    scope = config.get('Scope')
    if not scope:
        return '-'
    return SERVICE_TO_FIREWALL_LOG_SCOPE.get(scope, scope)


def _print_logs_config(body, env_name, app_name):
    """Render the log sampling configuration to stdout.

    Layout::

        App:         <app>
        Environment: <env_name>

        Access logs
          Destination  Status          Sampling rate
          CloudWatch   Not configured  -
          S3           Not configured  -

        Firewall (WAF) logs
          Destination  Status          Sampling rate  Scope
          CloudWatch   Not configured  -               -
          S3           Not configured  -               -

        Database logs
          Destination  Status          Sampling rate  Bucket
          CloudWatch   Not configured  -              -
          S3           Not configured  -              -

    Access logs have no ``Scope`` concept, so their table omits that
    column entirely rather than padding it with placeholders. Uses
    defensive ``.get(...)`` reads throughout so a partially configured
    environment renders ``'Not configured'``/``'-'`` rather than raising.
    """
    access_cwl = _dig_any(body, *_ACCESS_CWL_PATHS)
    access_s3 = _dig_any(body, *_ACCESS_S3_PATHS)
    waf_log = _first_waf_log_config(body)
    waf_cwl = waf_log.get(_WAF_CWL_KEY) or {}
    waf_s3 = waf_log.get(_WAF_S3_KEY) or {}

    lines = [
        f'App:         {app_name}',
        f'Environment: {env_name}',
        '',
        'Access logs',
    ]
    access_table = table_lines(
        ('DESTINATION', 'STATUS', 'SAMPLING RATE'),
        [
            (
                'CloudWatch',
                _status_display(access_cwl),
                _rate_display(access_cwl),
            ),
            ('S3', _status_display(access_s3), _rate_display(access_s3)),
        ],
    )
    lines.extend(f'  {line}' for line in access_table)

    lines.append('')
    lines.append('Firewall (WAF) logs')
    firewall_table = table_lines(
        ('DESTINATION', 'STATUS', 'SAMPLING RATE', 'SCOPE'),
        [
            (
                'CloudWatch',
                _status_display(waf_cwl),
                _rate_display(waf_cwl),
                _scope_display(waf_cwl),
            ),
            (
                'S3',
                _status_display(waf_s3),
                _rate_display(waf_s3),
                _scope_display(waf_s3),
            ),
        ],
    )
    lines.extend(f'  {line}' for line in firewall_table)

    for title, member in _BACKEND_LOG_SECTIONS:
        paths = _BACKEND_LOG_PATHS[member]
        cwl = _dig_any(
            body, *(path + ('CloudWatchLogsConfig',) for path in paths)
        )
        s3 = _dig_any(body, *(path + ('S3Config',) for path in paths))
        lines.append('')
        lines.append(title)
        table = table_lines(
            ('DESTINATION', 'STATUS', 'SAMPLING RATE', 'BUCKET'),
            [
                (
                    'CloudWatch',
                    _status_display(cwl),
                    _rate_display(cwl),
                    _bucket_display(cwl),
                ),
                (
                    'S3',
                    _status_display(s3),
                    _rate_display(s3),
                    _bucket_display(s3),
                ),
            ],
        )
        lines.extend(f'  {line}' for line in table)

    sys.stdout.write('\n'.join(lines) + '\n')


class LogsConfigGetCommand(AmplifyBaseCommand):
    NAME = 'get'
    DESCRIPTION = (
        'Show the log sampling settings of an environment. For access '
        'logs and firewall (AWS WAF) logs, it shows whether delivery to '
        'CloudWatch Logs and to Amazon S3 is on and the percentage of '
        'requests recorded, for firewall logs, which requests are '
        'recorded, and for database logs, whether delivery to '
        'CloudWatch Logs and to Amazon S3 is on, the percentage '
        'recorded, and the S3 bucket. '
        'Change these settings with '
        '``aws amplifygen3 logs-config edit``.'
    )

    def _build_arg_table(self):
        arg_table = _build_env_arg_table(
            help_text=(
                'Environment to show. Defaults to preview. Shorthand: -e.'
            ),
        )
        arg_table.update(_build_app_config_args())
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        return self._get(parsed_args, parsed_globals)

    def _get(self, parsed_args, parsed_globals):
        env_name = validate_environment_name(
            parsed_args.env, flag_name='--env'
        )
        app_name = _resolve_app_or_exit(parsed_args)

        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )
        response = api.get_environment(app_name, env_name) or {}
        body = response if isinstance(response, dict) else {}

        if wants_structured_output(parsed_globals):
            structured = {
                'App': app_name,
                'EnvironmentName': env_name,
                # Read through the same paths the human renderer uses,
                # so the two output modes cannot disagree about what is
                # configured.
                'AccessLogConfig': _dig_any(
                    body,
                    *_ACCESS_LOG_CONFIG_PATHS,
                )
                or None,
                'WafLogConfig': _first_waf_log_config(body) or None,
                'DatabaseLogConfig': _dig_any(
                    body,
                    *_BACKEND_LOG_PATHS['DatabaseLogConfig'],
                )
                or None,
            }
            self._display_structured(structured, parsed_globals)
            return 0

        _print_logs_config(body, env_name, app_name)
        return 0
