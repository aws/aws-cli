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
"""``aws amplifygen3 app delete`` — remove an app from the Amplify
service in a single command, after explicit confirmation.

Confirmation is the shared ``--yes``/``-y`` gate every ``delete``
command uses (see
:func:`~awscli.customizations.amplifygen3.prompts.confirm_deletion`):

- **Interactive** — no ``--yes``/``-y``, not headless. The command
  prints a destructive-action notice naming the resolved app name
  and asks a plain ``y/N`` question. Any reply other than ``y``/``yes``
  (case-insensitive), including a blank line or EOF, cancels the run
  with RC 0 and nothing deleted.
- **Headless (``--yes``/``-y``, or a CI session)** — ``--yes``/``-y``
  skips the prompt and proceeds immediately. A headless session
  without ``--yes``/``-y`` has no prompt to fall back to, so it exits
  with RC 252 (``ValidationError``) naming the flag, before anything is
  deleted.

Between that refusal and the prompt, the command validates AWS
credentials and reads the app with ``GetApp``. An app that does not exist gets the idempotent "nothing
to do" result (RC 0) at once: no prompt, no IAM cleanup and no warning
about environments that cannot be listed.

Once confirmation succeeds, the command cleans up the app's client-side IAM resources and then
issues the server-side delete. Deletion of the app record itself is
atomic and server-side: the service's ``DeleteApp`` operation
removes the app record and writes a tombstone audit record in a
single transaction, and it cascades removal of the app's
environments and deployments server-side — the command never calls
``list_deployments``, ``delete_deployment``, or ``delete_environment``
on any code path, and the service rejects any attempt to delete
the reserved ``preview`` and ``production`` environments with a
``BadRequestException``, so a client-side environment teardown would
be guaranteed to fail on a normal app.

IAM roles, however, are NOT service resources: they are created
client-side (one each for ``preview`` and ``production``, plus one for
any custom environment that opted into an Amplify-managed role) and
``DeleteApp`` has no visibility into them at all. Before issuing
``DeleteApp``, the command therefore calls
``AmplifyApiClient.list_environments(app_name)`` and, for each
environment, ``AmplifyApiClient.get_environment(app_name,
env_name)`` to read its ``EnvironmentRoleArn``, then deletes the
Amplify-managed role (if any) via ``delete_iam_role_for_env`` — the
same pattern ``aws amplifygen3 env delete`` already uses for a single
environment. This enumeration must happen before ``DeleteApp``: once
the app record is gone, so are its environment records and their role
ARNs. IAM cleanup is best-effort (see the inline comment on
``_cleanup_environment_iam_roles`` in this module for the reasoning):
a failure to list environments or clean up any one role is written to
stderr as a warning and does not block the ``DeleteApp`` call that
follows.

The ``delete_app`` call maps outcomes as follows: a clean
return (the wrapper returns ``None`` on a successful ``DELETE``) is a
success (RC 0, "app deleted"); a raised
``AmplifyResourceNotFoundError`` is the idempotent "not found" signal
(RC 0, "nothing to do"); any other ``AmplifyError`` is re-raised with
the ``Failed to delete app …`` prefix so the base envelope maps it
to RC 255. The command is idempotent: a re-run against an app that no
longer exists returns a 404 that the wrapper surfaces as
``AmplifyResourceNotFoundError``, so the command exits with RC 0 and a
"nothing to do" message naming the resolved app name.

App name resolution mirrors ``aws amplifygen3 app create`` exactly —
the four-source chain is delegated to
``awscli.customizations.amplifygen3.app.utils.resolve_app_name`` so
behavioral parity with the rest of the ``amplifygen3 app`` family holds
by construction. The CLI never modifies, deletes, moves, or renames
``amplify.jsonc`` or ``package.json``. Integration resources are
managed separately by ``aws amplifygen3 integration delete`` and are
not touched by this command.
"""

import sys
from collections import OrderedDict

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.iam import (
    delete_iam_role_for_env,
    get_amplify_role_name_for_env,
)
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    CROSS_MARK,
    IN_PROGRESS_MARK,
    build_yes_flag_argument,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.logs.logs import LOG_GROUP_PREFIX
from awscli.customizations.amplifygen3.output import (
    wants_structured_output,
    write_structured,
)
from awscli.customizations.amplifygen3.app.utils import (
    app_arg_table_entry,
    resolve_app_name,
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.prompts import (
    confirm_deletion,
    reject_prompt_in_ci,
)


def _resolve_app_or_usage_error(parsed_args):
    """Resolve the app name or raise ``ValidationError`` (RC 252).

    Pure wrapper around
    ``awscli.customizations.amplifygen3.app.utils.resolve_app_name``.
    Reusing the resolver directly (rather than reimplementing the
    four-source chain) keeps resolution in sync with ``aws amplifygen3
    app create`` and ``aws amplifygen3 app edit``.

    The four sources, in priority order, are:

      1. ``parsed_args.app`` — the ``--app`` / ``-a`` flag.
      2. The ``name`` field of the file at ``parsed_args.config``
         (default ``amplify.jsonc``); JSONC comments are stripped by
         ``AmplifyConfigWriter.read()``.
      3. The ``name`` field of ``package.json`` in the current
         working directory, with any leading ``@scope/`` stripped.
      4. ``os.path.basename(os.getcwd())``.

    The first source that produces a non-empty string wins; later
    sources are not consulted.

    Behavior on the failure paths:

    * Empty resolution (every source produced an empty / missing
      value) → raise ``ValidationError``. The outer envelope in
      ``DeleteCommand._run_main`` maps this to RC 252 *before* any
      service call.
    * Resolver-internal failures (e.g. malformed JSONC at source 2)
      propagate unchanged: a malformed ``amplify.jsonc`` is an
      ``AmplifyError`` (RC 255), not a usage error (RC 252) — a
      malformed config is a stronger signal of user intent than a
      missing one.
    """
    app_name = resolve_app_name(
        parsed_args.app,
        parsed_args.config,
    )
    if not app_name:
        raise ValidationError(
            'Could not resolve an app name. Pass --app, or run '
            'from a directory whose basename is non-empty.'
        )
    return app_name


def _cleanup_environment_iam_roles(
    api, session, app_name, region_name, parsed_globals=None
):
    """Delete the Amplify-managed IAM role for every environment of
    ``app_name``, before the app itself is deleted.

    This must run BEFORE ``api.delete_app(app_name)``: environment
    records (and the ``EnvironmentRoleArn`` on each of them) only exist
    as long as the app does. Once ``DeleteApp``
    succeeds there is nothing left to enumerate or query, so any role
    cleanup attempted afterward would have no role ARNs to work from.

    Failure to list the app's environments, to fetch one environment's
    role ARN, or to delete one environment's role is written to stderr
    as a warning and otherwise ignored; it never raises and never prevents
    the remaining environments from being attempted.

    This also covers an app with zero environments, or one that is
    already partially deleted (``list_environments`` /
    ``get_environment`` raising ``AmplifyResourceNotFoundError`` or
    similar): those are treated the same as any other per-environment
    failure -- warn and continue to ``delete_app``.
    """
    try:
        environments = api.list_environments(app_name)
    except Exception as e:
        sys.stderr.write(
            f"{CROSS_MARK} Warning: could not list environments for app "
            f"'{app_name}' to clean up their IAM roles: {e}\n"
        )
        return

    for env in environments:
        env_name = env.get('EnvironmentName')
        if not env_name:
            continue
        try:
            env_response = api.get_environment(app_name, env_name)
            role_arn = (env_response or {}).get('EnvironmentRoleArn')
            role_name = get_amplify_role_name_for_env(
                role_arn,
                app_name,
                env_name,
            )
            if role_name is not None:
                delete_iam_role_for_env(
                    session,
                    role_name,
                    region_name=region_name,
                    parsed_globals=parsed_globals,
                )
        except Exception as e:
            sys.stderr.write(
                f"{CROSS_MARK} Warning: could not clean up the IAM role "
                f"for environment '{env_name}' of app '{app_name}': "
                f"{e}\n"
            )


def _render_success(app_name, parsed_globals, session):
    """Emit the success-path output block.

    ``session`` is the caller's ``self._session``, forwarded so the
    ``output`` config variable participates in format resolution.

    Two output shapes, selected by
    :func:`~awscli.customizations.amplifygen3.output.wants_structured_output`:

    * **Human path** (no ``--output json`` and no ``--query``):

      - stdout receives the success line naming ``app_name`` with
        no deployment / environment counts::

          App '<name>' deleted.

      - stderr receives a note that every environment's backend
        database is deleted and one naming the log groups that are
        kept, then the integration carve-out hint, worded
        conditionally ("if any integrations were attached … they were
        not deleted") because the CLI does not check whether the app
        actually had integrations. The hint is gated on the success
        message and is NOT written by ``_render_idempotent``.

    * **Structured path** (``--output json`` or ``--query``):

      - stdout receives exactly one JSON document with the two
        documented fields ``AppName`` and ``deleted`` (``True``),
        emitted through
        :func:`~awscli.customizations.amplifygen3.output.write_structured`
        so ``--query`` and ``--output`` are honored the same way they
        are for every other amplifygen3 command.

      - The integration hint, the destructive-action notice, and the
        optional progress line are suppressed. Suppression of the
        destructive-action notice and the progress line is the
        responsibility of the call sites in
        :func:`~awscli.customizations.amplifygen3.prompts.confirm_deletion`
        and ``_delete``; this renderer simply does not write them on
        the JSON path.
    """
    if wants_structured_output(parsed_globals):
        document = {
            'AppName': app_name,
            'deleted': True,
        }
        write_structured(document, parsed_globals, session=session)
        return

    sys.stdout.write(f"{CHECK_MARK} App '{app_name}' deleted.\n")
    sys.stderr.write(
        "\n"
        "Note: every environment's backend database, if the app had a "
        "backend, is deleted with it, including all tables, rows and auth "
        "users. No final snapshot is taken, and the data cannot be "
        "recovered. Deletion finishes in the background and can take a "
        "few minutes.\n"
        f"Note: log groups under {LOG_GROUP_PREFIX}/{app_name}/ are kept; "
        "delete them in CloudWatch Logs when you no longer need them.\n"
    )
    sys.stderr.write(
        "Note: if any integrations were attached to this app, "
        "they were not deleted. Run 'aws amplifygen3 integration delete' "
        "to remove them separately.\n"
    )


def _render_declined(app_name, parsed_globals, session):
    """Emit the declined-confirmation ("not deleted") output block.

    Reached when :func:`confirm_deletion` returns ``False`` -- the user
    was asked and said no (or gave no answer). Mirrors
    :func:`_render_idempotent`'s two output shapes so a structured
    caller (``--output json`` / ``--query``) still gets exactly one
    JSON document on stdout instead of the plain-text notice, which
    would otherwise break the JSON-only stdout contract.
    """
    message = f"App '{app_name}' was not deleted."
    if wants_structured_output(parsed_globals):
        document = {
            'AppName': app_name,
            'deleted': False,
            'message': message,
        }
        write_structured(document, parsed_globals, session=session)
        return

    sys.stdout.write(message + '\n')


def _render_idempotent(app_name, parsed_globals, session):
    """Emit the idempotent ("nothing to do") output block.

    Two output shapes, selected by
    :func:`~awscli.customizations.amplifygen3.output.wants_structured_output`:

    * **Human path** (no ``--output json`` and no ``--query``):

      - stdout receives the "nothing to do" line, naming
        ``app_name`` and stating the app did not exist on the
        service (no counts)::

          App '<name>' does not exist. Nothing was deleted.

      - The integration carve-out hint is intentionally NOT written:
        the hint is gated on the success message, and the idempotent
        path is not a success in the destructive-action sense (no
        service mutation occurred), so the hint would be
        misleading.

    * **Structured path** (``--output json`` or ``--query``):

      - stdout receives exactly one JSON document with the three
        documented fields ``AppName``, ``deleted`` (``False``), and
        ``message`` (a human-readable string naming the app and
        stating nothing was deleted because it did not exist).
    """
    message = f"App '{app_name}' does not exist. Nothing was deleted."
    if wants_structured_output(parsed_globals):
        document = {
            'AppName': app_name,
            'deleted': False,
            'message': message,
        }
        write_structured(document, parsed_globals, session=session)
        return

    sys.stdout.write(f'{CROSS_MARK} {message}\n')


class DeleteCommand(AmplifyBaseCommand):
    NAME = 'delete'
    DESCRIPTION = (
        'Delete an Amplify app after asking for confirmation. The '
        'app name is resolved the same way as '
        '``aws amplifygen3 app create``: --app, then amplify.jsonc, '
        'then package.json, then '
        'the current directory name. The first non-empty source '
        'wins.\n'
        '\n'
        'The command asks y/N before deleting. Pass --yes to skip '
        'the prompt; it is required in a headless session such as '
        'CI (CI=true), where there is no prompt to answer.\n'
        '\n'
        'Amplify deletes the app\'s environments and deployments '
        'server-side along with the app, and every environment\'s backend '
        'database, including all of its tables, rows and auth users. No '
        'final snapshot is taken, and the data cannot be recovered. The '
        'databases are deleted in the background, which can take a few '
        'minutes after the command returns. Before that, the command '
        'removes the IAM roles created for each environment. Role '
        'cleanup is best-effort: a failure is reported as a warning '
        'and does not stop the app from being deleted. Running the '
        'command again for an app that no longer exists exits 0 '
        'with a "nothing was deleted" message.\n'
        '\n'
        'Integrations are not deleted; remove them with '
        '``aws amplifygen3 integration delete``. The app\'s log groups, '
        'under /aws/amplifygen3/<app>/ in CloudWatch Logs, are kept. '
        'Local files such as amplify.jsonc and package.json are '
        'preserved.'
    )
    # ``--app`` is not declared here: it carries a ``-a`` short
    # alias, which needs two option strings bound to one argparse dest,
    # so it is spliced in by _build_arg_table() below.
    ARG_TABLE = [
        {
            'name': 'config',
            'help_text': (
                'Path to the configuration file to read the app name '
                'from when --app is not passed. Defaults to '
                'amplify.jsonc in the current directory.'
            ),
            'default': 'amplify.jsonc',
            'required': False,
        },
    ]

    def _build_arg_table(self):
        # ``--app`` / ``-a`` replaces the former ``--name``. It is
        # ordered ahead of the declarative args so it is listed first
        # in the rendered help and the generated synopsis.
        arg_table = super()._build_arg_table()
        name, app_arg = app_arg_table_entry(
            help_text=(
                'App name. If omitted, the name is read from the '
                'config file (amplify.jsonc by default, see '
                '--config), then package.json in the current '
                'directory, then the current directory name. '
                'Shorthand: -a.'
            )
        )
        ordered = OrderedDict()
        ordered[name] = app_arg
        ordered.update(arg_table)
        ordered['yes'] = build_yes_flag_argument('app')
        return ordered

    def _execute(self, parsed_args, parsed_globals):
        return self._delete(parsed_args, parsed_globals)

    def _delete(self, parsed_args, parsed_globals):
        app_name = _resolve_app_or_usage_error(parsed_args)
        if not parsed_args.yes:
            # A headless run has no prompt to answer, so without --yes it
            # is a usage error, refused before credentials or any call.
            reject_prompt_in_ci(
                'Cannot prompt for confirmation in CI mode.',
                hint='Pass --yes/-y to confirm without prompting.',
            )
        validate_aws_credentials(self._session, parsed_globals)
        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )
        # An app that does not exist has nothing to delete: say so before
        # asking to delete it, and before the IAM cleanup below, which
        # would warn that its environments cannot be listed.
        if api.get_app(app_name) is None:
            _render_idempotent(app_name, parsed_globals, self._session)
            return 0
        # Confirm before any change. Declining is a clean no-op, not an
        # error -- the user asked not to delete anything.
        if not confirm_deletion(
            f"Delete app '{app_name}'? This will permanently delete "
            f"the app and every environment and deployment that belongs "
            f"to it, and every environment's backend database, including "
            f"all of its tables, rows and auth users. No final snapshot "
            f"is taken, and the data cannot be recovered. Log groups "
            f"under {LOG_GROUP_PREFIX}/{app_name}/ are kept. This action "
            f"cannot be undone.",
            skip=parsed_args.yes,
        ):
            _render_declined(app_name, parsed_globals, self._session)
            return 0

        if not wants_structured_output(parsed_globals):
            sys.stderr.write(
                f"{IN_PROGRESS_MARK} Deleting app '{app_name}'...\n"
            )

        # Must run before api.delete_app(app_name): the app's
        # environment records (and their EnvironmentRoleArn) stop
        # existing once the app itself is deleted.
        _cleanup_environment_iam_roles(
            api,
            self._session,
            app_name,
            parsed_globals.region,
            parsed_globals=parsed_globals,
        )

        try:
            api.delete_app(app_name)
        except AmplifyResourceNotFoundError:
            # Deleted by something else since the GetApp above.
            app_deleted = False
        except AmplifyError as e:
            raise e.with_message(f"Failed to delete app {app_name}: {e}")
        else:
            app_deleted = True

        if app_deleted:
            _render_success(app_name, parsed_globals, self._session)
        else:
            _render_idempotent(app_name, parsed_globals, self._session)
        return 0
