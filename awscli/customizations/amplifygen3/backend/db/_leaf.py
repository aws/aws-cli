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
"""Shared base for the ``aws amplifygen3 db`` leaves.

Each cloud leaf runs the same target-agnostic flow as its ``local db``
counterpart (:mod:`amplifygen3.backend_core.db_commands_core`, including the argument
table), with the two edges swapped:

* the target -- a ``connect`` factory yielding a
  :class:`amplifygen3.backend._db.CloudDbTarget`. It resolves the branch ARN
  (:func:`amplifygen3.backend.utils.resolve_target_arn`, shared with
  ``seed``) and the branch's relay connection
  (:func:`amplifygen3.backend._db.relay_target`), then the client (psql or
  pg_dump, in the local backend image unless a host one is named:
  :func:`amplifygen3.backend._db.resolve_psql`), and logs in through the
  relay with an AWS Sign-In token minted last
  (:func:`amplifygen3.backend._db.attach_token`);
* the output sink -- :class:`AmplifyOutput`, so every failure (no container
  runtime, no backend branch, a SQL error, a lint threshold) raises
  :class:`AmplifyError` and renders like any other Amplify command, and
  structured results follow ``--output`` / ``--query`` rather than whether
  stdout is a terminal.
"""

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.backend import _db
from awscli.customizations.amplifygen3.backend.utils import (
    build_target_arg_table,
    resolve_target_arn,
)
from awscli.customizations.amplifygen3.backend_core import (
    db_commands_core,
    dbexec_core,
)
from awscli.customizations.amplifygen3.backend_core.error_kinds import (
    category_for_kind,
    exit_code_for_kind,
)
from awscli.customizations.amplifygen3.backend_core.pg_container import (
    RuntimeHelpMixin,
)
from awscli.customizations.amplifygen3.base import (
    AmplifyBaseCommand,
    safe_stderr_write,
)
from awscli.customizations.amplifygen3.error_category import (
    CLI_ERROR,
    SERVICE_ERROR,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ConfigError,
    InternalCLIError,
    UnexpectedResponseError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK
from awscli.customizations.amplifygen3.output import (
    data_lines,
    format_next_steps,
    wants_structured_output,
)
from awscli.customizations.amplifygen3.var.utils import resolve_target_env

__all__ = [
    'BackendDbLeaf',
    'AmplifyOutput',
    'aws_signin_argument',
    'PG_DUMP_NOTE',
    'PSQL_ARG_HELP',
    'PSQL_NOTE',
    'TARGET_NOTE',
]

# Help-text tails shared by the leaf descriptions.
TARGET_NOTE = (
    'Targets the branch of --env (preview by default), --deployment-id or '
    '--branch-arn. Connects through the branch\'s Postgres relay with an AWS '
    'Sign-In token as the password.'
)


def aws_signin_argument():
    """``--aws-signin``: still accepted, but every connection signs in this
    way already, so help leaves it out (the renderer skips ``_UNDOCUMENTED``)."""
    argument = CustomArgument(
        name='aws-signin', action='store_true', required=False
    )
    argument._UNDOCUMENTED = True
    return argument


PSQL_NOTE = (
    ' Runs psql in a container from the local backend image, as the '
    '``aws amplifygen3 local db`` commands do, so it needs {runtime} '
    'running and no PostgreSQL client on this machine.'
)
PG_DUMP_NOTE = (
    ' Runs pg_dump in a container from the local backend image, as '
    '``aws amplifygen3 local db dump`` does, so it needs {runtime} '
    'running and no PostgreSQL client on this machine.'
)
PSQL_ARG_HELP = (
    f'Run this psql {_db.MINIMUM_PSQL_VERSION}+ on this machine instead of '
    f'the one in the local backend image (also {_db.PSQL_ENV_VAR}).'
)

_CLIENT_ARGS = {
    'psql': ('psql', PSQL_ARG_HELP),
    'pg_dump': (
        'pg-dump',
        f'Run this pg_dump {_db.MINIMUM_PG_DUMP_VERSION}+ on this machine '
        f'instead of the one in the local backend image (also '
        f'{_db.PG_DUMP_ENV_VAR}).',
    ),
}


#: The error class for a flow error kind's exit code
#: (:func:`amplifygen3.backend_core.error_kinds.exit_code_for_kind`): an invocation error
#: exits with the parameter-validation code, an unusable environment with the
#: configuration code.
_EXIT_CODE_ERROR_CLASSES = {
    PARAM_VALIDATION_ERROR_RC: ValidationError,
    CONFIGURATION_ERROR_RC: ConfigError,
}


#: The error class for a flow error kind's category; the customer's default
#: to ``AmplifyError``, whose telemetry category is the customer's.
_CATEGORY_ERROR_CLASSES = {
    CLI_ERROR: InternalCLIError,
    SERVICE_ERROR: UnexpectedResponseError,
}


def _error_class(kind, category, exit_code=None):
    """The :class:`AmplifyError` class ``AmplifyOutput.error`` raises for
    ``kind``, from :mod:`amplifygen3.backend_core.error_kinds`: the class of its exit code
    (``ValidationError``, 252; ``ConfigError``, 253), else the class that
    carries ``category``, which exits 255. ``exit_code`` overrides the kind's,
    as for a local leaf, which exits with the same code for the same kind."""
    cls = _EXIT_CODE_ERROR_CLASSES.get(exit_code or exit_code_for_kind(kind))
    if cls is not None:
        return cls
    return _CATEGORY_ERROR_CLASSES.get(category, AmplifyError)


class AmplifyOutput:
    """The ``out`` sink :mod:`amplifygen3.backend_core.db_commands_core` writes to.

    ``error`` raises :class:`AmplifyError` (code = the flow's error kind,
    hint = its resolution) for :class:`AmplifyBaseCommand` to render.
    ``json_mode`` is :func:`wants_structured_output`; in it, results and
    rows go through ``display`` (the command's ``_display_structured``) and
    success banners are suppressed. Warnings always go to stderr so they
    never corrupt a result on stdout.
    """

    def __init__(self, parsed_globals, display):
        self.json_mode = wants_structured_output(parsed_globals)
        self._display = display

    def success(self, message, data=None, next_steps=None):
        if self.json_mode:
            self._display(data or {})
            return
        lines = [f'{CHECK_MARK} {message}']
        # Labels for people and values in one column, as the local
        # commands print their block.
        lines += data_lines(data or {}, '  ')
        steps = format_next_steps(next_steps or [])
        if steps:
            lines += [''] + steps
        print('\n'.join(lines))

    def info(self, message, data=None):
        if not self.json_mode:
            # Column 0, as the local commands' progress lines: there is
            # nothing above it to indent under.
            print(message)

    def warn(self, message):
        safe_stderr_write(f'Warning: {message}\n')

    def error(
        self, kind, message, resolution=None, *, category=None, exit_code=None
    ):
        cls = _error_class(
            kind, category or category_for_kind(kind), exit_code
        )
        raise cls(message, hint=resolution, code=kind.upper())

    def render_rows(self, rows, fmt):
        if self.json_mode and fmt == 'json':
            self._display(rows)
        else:
            dbexec_core.render_rows(rows, fmt)


class BackendDbLeaf(RuntimeHelpMixin, AmplifyBaseCommand):
    """A ``backend db`` leaf: a shared ``db`` flow over the cloud edges.

    Subclasses set ``ARGS`` (the flow's argument table from
    :mod:`amplifygen3.backend_core.db_commands_core`), ``CLIENT`` (``'psql'``,
    ``'pg_dump'``, or None when no client runs) and implement :meth:`_run`.
    """

    ARGS = ()
    CLIENT = 'psql'

    def _build_arg_table(self):
        arg_table = build_target_arg_table(
            'Environment whose backend database to use. Defaults to '
            'preview. Shorthand: -e.'
        )
        if self.CLIENT:
            name, help_text = _CLIENT_ARGS[self.CLIENT]
            arg_table[name] = CustomArgument(
                name=name,
                required=False,
                help_text=help_text,
            )
        arg_table['aws-signin'] = aws_signin_argument()
        for arg_data in self.ARGS:
            arg_table[arg_data['name']] = CustomArgument(**arg_data)
        return db_commands_core.allow_repeatable_args(arg_table)

    def _connector(self, parsed_args, parsed_globals):
        """Return the ``connect(out)`` factory the shared leaf logic calls,
        logging in through the relay of the branch the arguments name."""

        def connect(out):
            # The target and its relay connection first: resolving the client
            # can pull the local backend image (minutes on a cold machine) and
            # fails with Docker down, and neither should hide a target that
            # does not exist or cannot be reached. The token is minted last,
            # so an image pull ends before the token's lifetime starts.
            api = AmplifyApiClient(
                self._session,
                region_name=parsed_globals.region,
                endpoint_url=parsed_globals.endpoint_url,
            )
            arn = resolve_target_arn(
                api,
                parsed_args,
                resolve_target_env(parsed_args),
            )[0]
            relay = _db.relay_target(api, arn)
            clients = {}
            if self.CLIENT == 'psql':
                clients['psql'] = _db.resolve_psql(
                    parsed_args.psql,
                    session=self._session,
                    out=out,
                )
            elif self.CLIENT == 'pg_dump':
                clients['pg_dump'] = _db.resolve_pg_dump(
                    parsed_args.pg_dump,
                    session=self._session,
                    out=out,
                )
            # relay imports app.utils, which imports deploy and then this
            # module, so it loads here rather than at import time.
            from awscli.customizations.amplifygen3.backend.db.relay import (
                caller_arn,
                ensure_signed_in,
            )

            conn = _db.attach_token(
                relay,
                arn,
                lambda: ensure_signed_in(self._session, False, parsed_globals),
            )
            return _db.CloudDbTarget(
                conn,
                caller_arn=lambda: caller_arn(self._session, parsed_globals),
                **clients,
            )

        return connect

    def _execute(self, parsed_args, parsed_globals):
        out = AmplifyOutput(
            parsed_globals,
            lambda data: self._display_structured(data, parsed_globals),
        )
        connect = self._connector(parsed_args, parsed_globals)
        return self._run(parsed_args, out, connect) or 0

    def _run(self, parsed_args, out, connect):
        raise NotImplementedError('_run')
