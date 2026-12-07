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
"""``aws amplifygen3 access-control edit`` — configure the app-level
identity provider (app scope) or modify per-environment gating (env
scope).
The command is a single ``BasicCommand`` that routes on its flags:
* **App scope** (an identity provider flag -- ``--type``, ``--clear``,
  or an OIDC / Identity Center flag -- and no ``--env``): select or clear
  the OIDC/team identity provider. First-time configuration is
  synchronous; replacing an existing provider is asynchronous
  (``--watch`` blocks to a terminal state).
* **Env scope** (anything else): PATCH the ``scope``/``rule``/
  ``rule-conditions`` on each targeted (already-enabled) environment,
  with multi-env chaining and per-env results. ``--env`` defaults to
  ``preview``.
"""

import sys
from collections import OrderedDict

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.access_control import idp_config
from awscli.customizations.amplifygen3.access_control.utils import (
    EDIT_ASYNC_NOTE,
    access_control_converged,
    build_env_argument,
    confirm_access_control,
    map_rule,
    map_scope,
    parse_rule_conditions,
    read_access_control_or_none,
    render_access_control_change,
    render_identity_provider_detail,
    resolve_client_secret,
    resolve_app_or_raise,
    run_multi_env,
    target_envs,
    scrub_secrets,
    validate_rule_and_conditions,
)
from awscli.customizations.amplifygen3.api import (
    AmplifyApiClient,
    build_access_control_rule,
)
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.ci_wait import (
    bounded_watch,
    build_timeout_argument,
    explicit_timeout_seconds,
    watch_budget,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import IN_PROGRESS_RC
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK
from awscli.customizations.amplifygen3.output import wants_structured_output
from awscli.customizations.amplifygen3.app.utils import (
    APP_ARG_HELP_TEXT,
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.var.prompts import secret_prompt
from awscli.customizations.amplifygen3.waiter import (
    DEFAULT_TIMEOUT_SECONDS,
    wait_for_access_control,
    wait_for_identity_provider,
)

# (dest, CLI spelling) for each flag, grouped by the scope it belongs to.
# Used to reject a flag supplied in the wrong scope with an attributable
# error that names the offending flag and its scope.
_OIDC_ONLY_FLAGS = (
    ('issuer', '--issuer'),
    ('client_id', '--client-id'),
    ('client_secret', '--client-secret'),
    ('client_secret_arn', '--client-secret-arn'),
    ('token_type', '--token-type'),
    ('token_validation', '--token-validation'),
    ('authorization_endpoint', '--authorization-endpoint'),
    ('token_endpoint', '--token-endpoint'),
    ('grant_type', '--grant-type'),
    ('refresh_token_strategy', '--refresh-token-strategy'),
    ('authorize_request_param', '--authorize-request-param'),
    ('token_request_param', '--token-request-param'),
)
_IDC_ONLY_FLAGS = (
    ('instance_arn', '--instance-arn'),
    ('group_id', '--group-id'),
)
_TYPE_CONFIG_FLAGS = (('type', '--type'),) + _OIDC_ONLY_FLAGS + _IDC_ONLY_FLAGS

_APP_FLAGS = (('clear', '--clear'),) + _TYPE_CONFIG_FLAGS
_ENV_FLAGS = (
    ('scope', '--scope'),
    ('rule', '--rule'),
    ('rule_conditions', '--rule-conditions'),
    ('client_token', '--client-token'),
)


def _is_set(parsed_args, dest):
    """Return True when the user supplied a value for ``dest``.

    Unset string/append options are ``None``; an unset ``store_true`` flag
    is ``False``. Both count as not-supplied.
    """
    value = getattr(parsed_args, dest, None)
    return value not in (None, False)


class EditCommand(AmplifyBaseCommand):
    NAME = 'edit'
    DESCRIPTION = (
        "Set up the app's identity provider, or change who can open an "
        'environment.\n'
        '\n'
        'With --scope, --rule, or --rule-conditions, the command changes '
        'who can open an environment that already has access control on '
        '(turn it on with ``aws amplifygen3 access-control enable``): the '
        'preview environment, or the ones you name with -e. It waits '
        'briefly to confirm the change; pass --watch to keep waiting '
        'until it is applied. Repeat -e for several environments.\n'
        '\n'
        'With --type, the command configures the identity provider that '
        'all environments sign in with: --type team uses IAM Identity '
        'Center, and --type oidc uses an OpenID Connect provider and '
        'needs --issuer, --client-id, and either --client-secret or '
        '--client-secret-arn. The OIDC and Identity Center flags imply '
        'their --type (team when none is given). Running it again '
        'replaces the provider; the replacement takes a moment, and '
        '--watch waits for it. --clear removes the provider, which works '
        'only once no environment has access control on. These flags '
        'cannot be combined with -e.'
    )

    def _build_arg_table(self):
        arg_table = OrderedDict()
        arg_table['app'] = _ShortAliasArgument(
            name='app',
            short_name='-a',
            help_text=APP_ARG_HELP_TEXT,
            required=False,
        )
        arg_table['env'] = build_env_argument(
            help_text=(
                'Environment to change. Defaults to preview. Repeat the '
                'flag for several environments. Not used with the '
                'identity provider flags (--type, --clear, and the OIDC '
                'and Identity Center flags). Shorthand: -e.'
            ),
            required=False,
        )
        arg_table['watch'] = CustomArgument(
            name='watch',
            help_text=(
                'Wait until the identity provider, or with -e the access '
                'control of each environment, has finished updating or '
                'fails. In CI or when run by an agent, the wait stops '
                'after 60 seconds unless you pass --timeout; the command '
                'then exits non-zero and reports that the change is still '
                'in progress.'
            ),
            action='store_true',
            default=False,
            required=False,
        )
        arg_table['timeout'] = build_timeout_argument(default_label='10m')

        # --- App scope: identity provider selection ---------------
        arg_table['type'] = CustomArgument(
            name='type',
            help_text=(
                "Identity provider to use: 'team' (the default) for IAM "
                "Identity Center, or 'oidc' for an OpenID Connect "
                'provider. The OIDC flags, such as --issuer, work only '
                'with --type oidc, and --instance-arn and --group-id '
                'only with --type team.'
            ),
            choices=['oidc', 'team'],
            required=False,
        )
        arg_table['clear'] = CustomArgument(
            name='clear',
            help_text=(
                "Remove the app's identity provider. This fails while any "
                'environment still has access control on; turn it off '
                'first with ``aws amplifygen3 access-control disable``.'
            ),
            action='store_true',
            default=False,
            required=False,
        )
        arg_table['issuer'] = CustomArgument(
            name='issuer',
            help_text=(
                'Issuer URL of the OIDC provider, starting with https://. '
                'Required with --type oidc.'
            ),
            required=False,
        )
        arg_table['client-id'] = CustomArgument(
            name='client-id',
            help_text=(
                'Client ID of the app you registered with the OIDC '
                'provider. Required with --type oidc.'
            ),
            required=False,
        )
        arg_table['client-secret'] = CustomArgument(
            name='client-secret',
            help_text=(
                'Prompt for the OIDC client secret without showing it, or '
                'read it from stdin when piped, so it never appears on '
                'the command line. Use this or --client-secret-arn.'
            ),
            action='store_true',
            default=False,
            required=False,
        )
        arg_table['client-secret-arn'] = CustomArgument(
            name='client-secret-arn',
            help_text=(
                'ARN of a Secrets Manager secret that holds the OIDC '
                'client secret. The CLI reads the secret with your '
                'credentials, so you need secretsmanager:GetSecretValue '
                'on it. Use this or --client-secret.'
            ),
            required=False,
        )
        arg_table['token-type'] = CustomArgument(
            name='token-type',
            help_text=(
                "Which token from the provider to check: 'id' (the "
                "default) for the ID token, or 'access' for the access "
                'token.'
            ),
            choices=['id', 'access'],
            required=False,
        )
        # ``--token-validation`` is repeatable via ``action='append'``, so
        # argparse collects its value into a list. A ``CustomArgument``
        # without ``nargs`` builds a scalar-string ``argument_model``, and
        # ``BasicCommand.__call__`` would then validate the appended list
        # against that scalar shape and fail with a botocore
        # ``ParamValidationError`` ("Invalid type for parameter input ...
        # type: list, valid types: str") before ``_run_main`` ever runs.
        # Clearing ``argument_model`` skips that unpack/validation step
        # (mirroring ``--env``/``--tag``/``--subnet`` elsewhere in the
        # amplifygen3 customizations), so the list passes through to
        # ``parsed_args`` untouched.
        token_validation_arg = CustomArgument(
            name='token-validation',
            help_text=(
                'Audience (aud) value the token must carry to be '
                'accepted. Repeat the flag for several values, up to 10.'
            ),
            action='append',
            required=False,
        )
        token_validation_arg.argument_model = None
        arg_table['token-validation'] = token_validation_arg
        arg_table['authorization-endpoint'] = CustomArgument(
            name='authorization-endpoint',
            help_text=(
                "URL of the provider's sign-in (authorization) endpoint, "
                'starting with https://. Set it only to use a different '
                "endpoint than the one in the provider's discovery "
                'document.'
            ),
            required=False,
        )
        arg_table['token-endpoint'] = CustomArgument(
            name='token-endpoint',
            help_text=(
                "URL of the provider's token endpoint, starting with "
                'https://. Set it only to use a different endpoint than '
                "the one in the provider's discovery document."
            ),
            required=False,
        )
        arg_table['grant-type'] = CustomArgument(
            name='grant-type',
            help_text=(
                "OAuth grant used at sign-in: 'code-with-pkce' (the "
                "default) or 'code'. Use 'code' only if the provider "
                'does not support PKCE.'
            ),
            choices=['code', 'code-with-pkce'],
            required=False,
        )
        arg_table['refresh-token-strategy'] = CustomArgument(
            name='refresh-token-strategy',
            help_text=(
                'How sign-in asks the provider for a refresh token, which '
                "keeps users signed in: 'no-scope' (the default) does not "
                "request the ``offline_access`` scope, and "
                "'offline-access-scope' does. Pass 'offline-access-scope' "
                'for providers that only issue refresh tokens for that '
                'scope (for example Okta, Auth0 or Entra), otherwise users '
                'are signed out when the ID token expires.'
            ),
            choices=['offline-access-scope', 'no-scope'],
            required=False,
        )
        # ``--authorize-request-param`` / ``--token-request-param`` are
        # repeatable via ``action='append'``, so argparse collects each
        # into a list. As above, clearing ``argument_model`` skips the
        # scalar-shape validation that would otherwise reject the
        # appended list, so it passes through to ``parsed_args``
        # untouched and ``_parse_kv`` in ``idp_config.py`` turns it into
        # the wire's ``RequestParamsMap``.
        authorize_request_param_arg = CustomArgument(
            name='authorize-request-param',
            help_text=(
                'Extra parameter to add to the sign-in request sent to '
                'the provider, as key=value, for example '
                'prompt=select_account. Repeat the flag for several, up '
                'to 20.'
            ),
            action='append',
            required=False,
        )
        authorize_request_param_arg.argument_model = None
        arg_table['authorize-request-param'] = authorize_request_param_arg
        token_request_param_arg = CustomArgument(
            name='token-request-param',
            help_text=(
                'Extra parameter to send when exchanging the sign-in code '
                'for tokens, as key=value. Repeat the flag for several, '
                'up to 20.'
            ),
            action='append',
            required=False,
        )
        token_request_param_arg.argument_model = None
        arg_table['token-request-param'] = token_request_param_arg
        arg_table['instance-arn'] = CustomArgument(
            name='instance-arn',
            help_text=(
                'ARN of the IAM Identity Center instance to use with '
                "--type team. Defaults to the account's instance."
            ),
            required=False,
        )
        arg_table['group-id'] = CustomArgument(
            name='group-id',
            help_text=(
                'ID of an IAM Identity Center group whose members are '
                'allowed in. Use with --type team.'
            ),
            required=False,
        )

        # --- Environment scope: per-env gating ------------------------
        arg_table['scope'] = CustomArgument(
            name='scope',
            help_text=(
                "Which deployments require sign-in: 'all' for every "
                "deployment, or 'non-active' for every deployment except "
                'the active deployment, the one the environment URL '
                'serves, which stays public. Use with -e.'
            ),
            choices=['all', 'non-active'],
            required=False,
        )
        arg_table['rule'] = CustomArgument(
            name='rule',
            help_text=(
                "Who is allowed in after signing in: "
                "'any-authenticated-user' for anyone who signs in, or "
                "'user-claims' for only users whose token claims match "
                '--rule-conditions, which is then required. Use with -e.'
            ),
            choices=['any-authenticated-user', 'user-claims'],
            required=False,
        )
        arg_table['rule-conditions'] = CustomArgument(
            name='rule-conditions',
            help_text=(
                'New conditions for the user-claims rule, as a JSON array '
                'of objects with key, operator, and value, for example '
                '``[{"key": "email", "operator": "ends-with", '
                '"value": "@example.com"}]``. The operator is equals, '
                'contains, begins-with, or ends-with. A caller matching '
                'any one condition is admitted; conditions are OR-combined, '
                'not AND, so adding one widens access. Up to 25 '
                "conditions. Replaces the environment's current "
                'conditions. Use with -e.'
            ),
            required=False,
        )
        arg_table['client-token'] = CustomArgument(
            name='client-token',
            help_text=(
                'A unique string that makes retries safe: running the '
                'command again with the same token does not repeat the '
                'change. Use with -e.'
            ),
            required=False,
        )
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        # An identity provider flag without -e is app scope; everything
        # else edits environments, preview when -e is omitted.
        app_scope = any(_is_set(parsed_args, dest) for dest, _ in _APP_FLAGS)
        if app_scope and not parsed_args.env:
            return self._edit_app(parsed_args, parsed_globals)
        return self._edit_env(parsed_args, parsed_globals)

    # ------------------------------------------------------------------
    # Shared helpers
    # ------------------------------------------------------------------

    def _make_api(self, parsed_globals):
        return AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

    def _reject_cross_scope(self, parsed_args, in_env_scope):
        """Reject a flag supplied in the wrong scope."""
        if in_env_scope:
            offending = [
                flag for dest, flag in _APP_FLAGS if _is_set(parsed_args, dest)
            ]
            if offending:
                raise ValidationError(
                    f"{', '.join(offending)} belong to app scope and "
                    f"cannot be combined with --env. Configure the identity "
                    f"provider by running 'aws amplifygen3 access-control "
                    f"edit --type <oidc|team> ...' without --env."
                )
        else:
            offending = [
                flag for dest, flag in _ENV_FLAGS if _is_set(parsed_args, dest)
            ]
            if offending:
                raise ValidationError(
                    f"{', '.join(offending)} belong to environment scope "
                    f"and cannot be combined with the identity provider "
                    f"flags. Run 'aws amplifygen3 access-control edit' "
                    f"once for the identity provider and once for the "
                    f"environment."
                )

    # ------------------------------------------------------------------
    # App scope
    # ------------------------------------------------------------------

    def _edit_app(self, parsed_args, parsed_globals):
        app_name = resolve_app_or_raise(parsed_args.app)
        self._reject_cross_scope(parsed_args, in_env_scope=False)

        if parsed_args.clear:
            return self._clear_identity_provider(
                parsed_args, parsed_globals, app_name
            )

        idp_type = parsed_args.type or 'team'
        validate_aws_credentials(self._session, parsed_globals)

        if idp_type == 'oidc':
            self._reject_type_mismatch(parsed_args, 'oidc')
            self._require_oidc_flags(parsed_args)
            if _is_set(parsed_args, 'client_secret'):
                client_secret = self._collect_client_secret()
            else:
                client_secret = resolve_client_secret(
                    self._session,
                    parsed_args.client_secret_arn,
                    region_name=parsed_globals.region,
                    parsed_globals=parsed_globals,
                )
            config = idp_config.build_oidc(parsed_args, client_secret)
            wire_type = 'oidc'
        else:
            self._reject_type_mismatch(parsed_args, 'team')
            config = idp_config.build_idc(parsed_args)
            wire_type = 'idc'

        api = self._make_api(parsed_globals)
        put_response = api.put_identity_provider_config(
            app_name,
            idp_config.IDENTITY_PROVIDER_NAME,
            wire_type,
            config,
        )

        capped_out = False
        response = None
        if parsed_args.watch:
            watched = bounded_watch(
                lambda t: wait_for_identity_provider(
                    api,
                    app_name,
                    timeout=t,
                ),
                explicit=explicit_timeout_seconds(parsed_args),
                default=DEFAULT_TIMEOUT_SECONDS,
                label='The identity provider config',
            )
            if watched is not None:
                response = watched
            else:
                capped_out = True
        if response is None:
            # PutIdentityProviderConfig only returns { Status,
            # StatusReason }, so its response cannot drive the detail
            # view -- rendering it would report "no identity provider is
            # configured" immediately after configuring one. Read the
            # record back instead; this covers both the no-watch path and
            # a capped watch, since the put response can't stand in for
            # either.
            #
            # Best-effort: the put already succeeded, so a failed
            # read-back (eventual-consistency 404, a transient throttle)
            # must not turn a configured provider into a failed command.
            # Fall back to the put response and say on stderr why the
            # view is thin, keeping stdout a clean payload under --output
            # json.
            try:
                response = api.get_identity_provider_config(app_name)
            except AmplifyError as e:
                sys.stderr.write(
                    f'Identity provider configured for app '
                    f"'{app_name}', but reading the record back "
                    f'failed: {e}\n'
                    "Run 'aws amplifygen3 access-control get' to see the "
                    'stored configuration.\n'
                )
                response = put_response or {}

        self._render_identity_provider(response, parsed_globals)
        # A capped watch rendered a pre-terminal record, so the config
        # is still settling: report the state rather than success.
        return IN_PROGRESS_RC if capped_out else 0

    def _clear_identity_provider(self, parsed_args, parsed_globals, app_name):
        conflicting = [
            flag
            for dest, flag in _TYPE_CONFIG_FLAGS
            if _is_set(parsed_args, dest)
        ]
        if conflicting:
            raise ValidationError(
                f"--clear removes the identity provider and cannot be "
                f"combined with {', '.join(conflicting)}."
            )

        validate_aws_credentials(self._session, parsed_globals)
        api = self._make_api(parsed_globals)
        # A ResourceConflictException ("envs still enabled") is mapped by
        # the API client to an AmplifyError directing the user to disable
        # those environments first.
        api.delete_identity_provider_config(app_name)
        sys.stdout.write(
            f"{CHECK_MARK} Identity provider config cleared for app "
            f"'{app_name}'.\n"
        )
        return 0

    def _reject_type_mismatch(self, parsed_args, idp_type):
        if idp_type == 'oidc':
            wrong = [
                flag
                for dest, flag in _IDC_ONLY_FLAGS
                if _is_set(parsed_args, dest)
            ]
            other = 'team'
        else:
            wrong = [
                flag
                for dest, flag in _OIDC_ONLY_FLAGS
                if _is_set(parsed_args, dest)
            ]
            other = 'oidc'
        if wrong:
            raise ValidationError(
                f"{', '.join(wrong)} {'is' if len(wrong) == 1 else 'are'} "
                f"only valid with --type {other}, not --type {idp_type}."
            )

    def _collect_client_secret(self):
        """Read the OIDC client secret from a hidden prompt or stdin.

        Mirrors ``amplifygen3 var set --secret``: a no-echo TTY prompt
        when interactive, or piped stdin when headless, so the value
        never lands on the command line, in shell history, or in CI
        logs.
        """
        try:
            value = secret_prompt(
                'OIDC client secret',
                pipe_command='aws amplifygen3 access-control edit ... '
                '--client-secret',
            )
        except (KeyboardInterrupt, EOFError):
            raise ValidationError('Aborted; no client secret provided.')
        if not value:
            raise ValidationError(
                'An OIDC client secret is required. Provide it at the '
                'prompt / via stdin, or use --client-secret-arn.'
            )
        return value

    def _require_oidc_flags(self, parsed_args):
        required = (
            ('issuer', '--issuer'),
            ('client_id', '--client-id'),
        )
        missing = [
            flag for dest, flag in required if not _is_set(parsed_args, dest)
        ]
        has_secret = _is_set(parsed_args, 'client_secret')
        has_secret_arn = _is_set(parsed_args, 'client_secret_arn')
        if has_secret and has_secret_arn:
            raise ValidationError(
                '--client-secret and --client-secret-arn are mutually '
                'exclusive; supply exactly one.'
            )
        if not has_secret and not has_secret_arn:
            missing.append('--client-secret (or --client-secret-arn)')
        if missing:
            raise ValidationError(
                f"--type oidc requires {', '.join(missing)}."
            )

    def _render_identity_provider(self, response, parsed_globals):
        if wants_structured_output(parsed_globals):
            payload = scrub_secrets(response)
            payload.pop('ResponseMetadata', None)
            self._display_structured(payload, parsed_globals)
        else:
            render_identity_provider_detail(response)

    # ------------------------------------------------------------------
    # Environment scope
    # ------------------------------------------------------------------

    def _edit_env(self, parsed_args, parsed_globals):
        app_name = resolve_app_or_raise(parsed_args.app)
        self._reject_cross_scope(parsed_args, in_env_scope=True)
        defaulted = not parsed_args.env
        # An omitted -e is preview; every use below reads parsed_args.env.
        parsed_args.env = target_envs(parsed_args)
        conditions = None
        if parsed_args.rule_conditions is not None:
            conditions = parse_rule_conditions(parsed_args.rule_conditions)

        scope_wire = (
            map_scope(parsed_args.scope)
            if parsed_args.scope is not None
            else None
        )
        rule_wire = (
            map_rule(parsed_args.rule)
            if parsed_args.rule is not None
            else None
        )

        # ``not conditions`` rather than ``is None``: an empty
        # ``--rule-conditions '[]'`` with no --rule selects no rule
        # variant (build_access_control_rule returns None for it), so on
        # its own it changes nothing either.
        if scope_wire is None and rule_wire is None and not conditions:
            raise ValidationError(
                'Nothing to update. Pass at least one of --scope, --rule, '
                'or --rule-conditions.'
                + (
                    " To set up the app's identity provider, pass --type "
                    'team or --type oidc.'
                    if defaulted
                    else ''
                )
            )

        # Cross-field check only when --rule is explicit; otherwise the
        # effective rule depends on existing state, and the service
        # validates the implicit case.
        if parsed_args.rule is not None:
            validate_rule_and_conditions(rule_wire, conditions)

        validate_aws_credentials(self._session, parsed_globals)
        api = self._make_api(parsed_globals)

        # Explain the change before applying it; ``run_multi_env`` only
        # reports a check mark per environment, not what changed.
        # Suppressed for machine-readable output.
        if not wants_structured_output(parsed_globals):
            render_access_control_change(
                app_name,
                parsed_args.env,
                action='Updating',
                scope=parsed_args.scope,
                rule=parsed_args.rule,
                conditions=conditions,
                notes=(EDIT_ASYNC_NOTE,),
            )

        # One deadline for the whole command. --env repeats, so resolving a
        # fresh cap per environment would multiply it.
        watch = (
            watch_budget(
                explicit=explicit_timeout_seconds(parsed_args),
                default=DEFAULT_TIMEOUT_SECONDS,
            )
            if parsed_args.watch
            else None
        )

        # The environment is already ENABLED before the update, so a terminal
        # status does not on its own separate this update's outcome from the
        # record as it stood beforehand. Confirm against the values submitted.
        expected = {}
        if scope_wire is not None:
            expected['Scope'] = scope_wire
        rule_union = build_access_control_rule(rule_wire, conditions)
        if rule_union is not None:
            expected['Rule'] = rule_union

        def op(env):
            # Read the record before submitting. Its only job is to attribute a
            # failure verdict: the service accepts an update while an
            # earlier UPDATE_FAILED is still on the record, and the hosting
            # service overlays that status onto every read until the worker
            # replaces it -- so without a "before" the confirm below would
            # report a previous attempt's failure as this edit's.
            before = read_access_control_or_none(api, app_name, env)
            try:
                api.update_access_control(
                    app_name,
                    env,
                    scope=scope_wire,
                    rule=rule_wire,
                    rule_conditions=conditions,
                    client_token=parsed_args.client_token,
                )
            except AmplifyResourceNotFoundError as e:
                raise e.with_message(
                    f"Access control is not enabled on environment "
                    f"'{env}'. Run 'aws amplifygen3 access-control enable "
                    f"--env {env}' first."
                )

            # Update is asynchronous: a 2xx is an accept, not proof the change
            # took effect. Confirm the record carries the submitted values so
            # neither a failed rollout nor a read of the pre-update record
            # becomes a check mark.
            def converged(response):
                return access_control_converged(response, expected)

            if parsed_args.watch:
                watch(
                    lambda t: wait_for_access_control(
                        api,
                        app_name,
                        env,
                        timeout=t,
                        success_predicate=converged,
                        prior=before,
                    ),
                    label=f"Access control on '{env}'",
                )
            else:
                confirm_access_control(
                    api,
                    app_name,
                    env,
                    expected=expected,
                    prior=before,
                )

        rc = run_multi_env(parsed_args.env, op)
        # A per-env failure has already raised out of run_multi_env, so rc
        # is 0 here unless a confirm gave up. A capped watch is neither
        # success nor failure: every environment was accepted, but at least
        # one is still transitioning, so report the in-progress state.
        if rc == 0 and watch is not None and watch.capped_out:
            return IN_PROGRESS_RC
        return rc
