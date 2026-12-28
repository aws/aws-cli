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
"""``aws amplifygen3 var list`` -- list every variable in the target env.

Reads the target environment's variables via
:meth:`VariableBackend.list_variables` and writes one
``KEY=mask_value(var)`` line to stdout per variable, sorted by
``Key`` for deterministic output.

Sensitive variables (``Type == 'SENSITIVE'``) render through
:func:`mask_value` as the mask token ``'******'``; the masking helper
is single-arg by design so there is no flag, debug mode, or
verbose toggle that bypasses it.

``--output`` (and ``--query``) emit the listing as machine-readable
output instead of the ``KEY=VALUE`` lines. Masking is applied there
too, through the shared
:func:`~awscli.customizations.amplifygen3.var.masking.masked_entry`, so a
sensitive Value cannot reach structured output even if the wire starts
returning one.

Integration-contributed Keys are hidden from the default output to
keep ``amplifygen3 var list`` focused on the variables a developer set
themselves. The wire's ``ListEnvironmentVariables`` returns
integration-contributed Keys alongside user-authored entries on
some envs, so the filter is applied client-side: every Key present
in :meth:`VariableBackend.list_integration_variables` is dropped
from the listing unless ``--all`` is passed.

When ``--all`` is set, integration-contributed Keys are merged
into the listing with the resolved ``Value`` the service
stamped onto the contributing ``IntegrationConfiguration`` (e.g.
the bucket name for an ``aws:s3:bucket`` integration), and each is
attributed to its integration: a ``  # integration: NAME`` comment in
the text view, a ``SourceIntegrationName`` field under ``--output``.
User-set Keys take precedence on conflict, mirroring the merge rule
used by ``amplifygen3 var download``. Without ``--all``, a stderr note
says how many integration variables were left out.

A single ``backend.list_variables`` call covers the entire env:
the API client follows ``ListEnvironmentVariables``'s ``NextToken``
to the last page. ``backend.list_integration_variables`` adds one
(paginated) listing of integration connections plus one
``GetIntegrationConfiguration`` per connection.
"""

import re
import sys

from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.app.utils import (
    resolve_app_name,
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.var.backend import VariableBackend
from awscli.customizations.amplifygen3.var.masking import (
    mask_value,
    masked_entry,
)
from awscli.customizations.amplifygen3.var.utils import (
    env_arg_table_entry,
    app_arg_table_entry,
    resolve_region,
    resolve_target_env,
)

# Key wrapping the variables under ``--output``, matching the wire's
# ``ListEnvironmentVariables`` response field so scripted callers see the
# familiar shape (same convention as ``network list``'s
# ``NetworkConnectors``).
_JSON_KEY = 'Variables'

# Set on rows ``--all`` merges in from a connected integration: the name
# of the integration that contributes the Key. User-set rows carry no
# such field, which is how the two are told apart.
_SOURCE_INTEGRATION = 'SourceIntegrationName'


_LINE_BREAKS_AND_CONTROLS = re.compile('[\x00-\x1f\x7f\u0085\u2028\u2029]+')


def _one_line(comment):
    """``comment`` as one line, or ``''`` when nothing is left of it.

    A comment is free text, and this view is read by tools as one
    ``KEY=VALUE`` per line (``var list > .env``): a line break in it could
    start a line that reads as another variable. ``--output`` carries the
    comment as stored.
    """
    return _LINE_BREAKS_AND_CONTROLS.sub(' ', comment or '').strip()


def _text_line(variable):
    """``KEY=VALUE``, plus ``  (SCOPE)`` for a scope other than ``ALL``,
    then ``  # COMMENT`` when ``var set --comment`` stored one, or a
    trailing comment naming the contributing integration on integration
    rows (always scope ``ALL`` and no comment, so those never combine).

    The comment form (two spaces, ``#``) is the inline-comment syntax
    dotenv parsers accept for unquoted values, so the line still reads
    as ``KEY=VALUE`` to a tool that consumes it.
    """
    line = f"{variable['Key']}={mask_value(variable)}"
    scope = variable.get('Scope')
    if scope not in (None, 'ALL'):
        line += f'  ({scope})'
    comment = _one_line(variable.get('Comment'))
    if comment:
        line += f'  # {comment}'
    source = variable.get(_SOURCE_INTEGRATION)
    if source:
        line += f"  # integration: {source}"
    return line + '\n'


def _structured_entry(variable):
    """:func:`masked_entry`, plus ``SourceIntegrationName`` on rows an
    integration contributes."""
    entry = masked_entry(variable)
    source = variable.get(_SOURCE_INTEGRATION)
    if source:
        entry[_SOURCE_INTEGRATION] = source
    return entry


class VarListCommand(AmplifyBaseCommand):
    NAME = 'list'
    DESCRIPTION = (
        'List the environment variables of an environment, sorted by '
        'name. Secrets are shown as ``******``; their values cannot be '
        'revealed, including with --output. A variable scoped to the '
        'build, the runtime or the backend shows its scope after the '
        'value, and a comment set with ``var set --comment`` follows it '
        'after ``#``. Variables provided by integrations are left out '
        'unless you pass --all, which also names the integration each one '
        'comes from.'
    )
    # ``--all`` toggles the integration-merge path. The shared
    # ``--app`` / ``-a`` and ``--env`` / ``-e`` bindings are
    # spliced in by ``_build_arg_table`` so both option strings of
    # each are aliased to the same dest -- ``--env`` with the
    # documented preview-environment fallback, and ``--app`` with
    # the standard app-resolution fallback.
    ARG_TABLE = [
        {
            'name': 'all',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'Also list the variables provided by integrations '
                'connected to the environment. If one has the same name '
                'as a variable you set, your variable is shown.'
            ),
        },
    ]

    def _build_arg_table(self):
        arg_table = super()._build_arg_table()
        name, app_arg = app_arg_table_entry()
        arg_table[name] = app_arg
        name, env_arg = env_arg_table_entry(
            help_text=(
                'Environment to list the variables of. Defaults to '
                'preview. Shorthand: -e.'
            ),
        )
        arg_table[name] = env_arg
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        env = resolve_target_env(parsed_args)
        include_all = parsed_args.all
        backend = self._make_backend(parsed_globals, parsed_args)
        variables = backend.list_variables(env)
        # ``list_integration_variables`` is consulted on both
        # paths: as a filter set on the default path (drop any Key
        # the wire returned that is contributed by an attached
        # integration) and as the merge source on ``--all``. The
        # wire's ``ListEnvironmentVariables`` returns integration
        # Keys alongside user Keys on some envs, so the
        # client-side filter is what enforces the documented
        # default of "user-set Keys only".
        integration_vars = backend.list_integration_variables(env)
        hidden_count = 0
        if not include_all:
            visible = [
                v for v in variables if v['Key'] not in integration_vars
            ]
            hidden_count = len(integration_vars)
            variables = visible
        else:
            # Merge integration-contributed Keys into the listing
            # for any Key not already present in ``variables``
            # (whether the wire surfaced the entry from
            # ``list_variables`` or only from
            # ``list_integration_variables``). User-set entries on
            # the env-variables wire take precedence on conflict
            # so a hand-set override survives the merge -- same
            # rule used by ``amplifygen3 var download``.
            existing_keys = {v['Key'] for v in variables}
            for key, entry in integration_vars.items():
                if key in existing_keys:
                    continue
                variables.append(
                    {
                        'Key': key,
                        'Value': entry.get('Value'),
                        'Type': entry.get('Type') or 'PLAINTEXT',
                        'Comment': None,
                        # An integration binding is delivered wherever the
                        # app runs, so it reads as the default scope.
                        'Scope': 'ALL',
                        _SOURCE_INTEGRATION: entry.get('IntegrationName'),
                    }
                )
        # Sort by Key for deterministic output. Display path is
        # single-render: ``mask_value`` substitutes the mask token
        # for SENSITIVE entries. Integration entries are PLAINTEXT
        # so their resolved Value is shown verbatim.
        ordered = sorted(variables, key=lambda v: v['Key'])

        # ``--output`` / ``--query`` take the structured path. Emitted
        # even when empty so scripted callers get a stable shape instead
        # of having to parse human text, matching ``network list``.
        if wants_structured_output(parsed_globals):
            self._display_structured(
                {_JSON_KEY: [_structured_entry(v) for v in ordered]},
                parsed_globals,
            )
            return 0

        for variable in ordered:
            sys.stdout.write(_text_line(variable))
        if not ordered:
            # Said on stderr, like the note below, so stdout stays
            # KEY=VALUE lines only (an empty file when redirected).
            sys.stderr.write(
                f"No variables set for environment '{env}'.\n"
                "Set one with 'aws amplifygen3 var set NAME VALUE'.\n"
            )
        if hidden_count:
            # The default view would otherwise give no sign that the
            # environment has more variables at deploy time. stderr, so
            # stdout stays KEY=VALUE lines only.
            noun = 'variable' if hidden_count == 1 else 'variables'
            sys.stderr.write(
                f"{hidden_count} {noun} provided by connected "
                f"integrations not shown. Pass --all to list them.\n"
            )
        return 0

    def _make_backend(self, parsed_globals, parsed_args=None):
        # ``list`` always consults ``list_integration_variables``
        # (as a filter set on the default path, as the merge
        # source on ``--all``), so the backend always needs
        # region + account_id to build the ``EnvironmentArn``.
        # Mirrors the resolve logic in :class:`VarDownloadCommand`.
        # ``parsed_globals.region`` only carries an explicit
        # ``--region`` flag value; fall back to the session's
        # resolved region (covers ``~/.aws/config`` and AWS_REGION
        # / AWS_DEFAULT_REGION) so users with a default region
        # configured don't have to pass ``--region`` to every
        # call.
        #
        # An explicit ``--app`` wins over amplify.jsonc /
        # package.json / cwd resolution; omitting it falls back to
        # them, so ``resolve_app_name`` stays the
        # single resolution site.
        app_name = resolve_app_name(
            name_arg=getattr(parsed_args, 'app', None),
            config_path='amplify.jsonc',
        )
        account_id = validate_aws_credentials(self._session, parsed_globals)
        # resolve_region returns the explicit --region flag or the
        # configured region, so the SigV4 signing region and the
        # region in the EnvironmentArn are the same one.
        region = resolve_region(self._session, parsed_globals)
        api = AmplifyApiClient(
            self._session,
            region_name=region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )
        return VariableBackend(
            api,
            app_name,
            region=region,
            account_id=account_id,
        )
