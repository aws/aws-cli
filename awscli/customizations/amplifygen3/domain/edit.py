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
"""``aws amplifygen3 domain edit`` -- update a custom domain's routing.

Updates an existing DomainAssociation via ``UpdateDomainAssociation``
(PATCH semantics). The domain name itself is never editable; ``edit``
only changes where the domain routes:

  * ``-e/--env``      -> move to a different environment (alias routing)
  * ``--redirect-to`` -> set/change a redirect. An existing redirect's
    status code is kept unless ``--status-code`` overrides it; a domain
    that was serving an environment becomes a 301
  * ``--status-code`` -> change the code of the redirect the domain
    already has, keeping its target
  * ``--no-redirect`` -> convert a redirect back to serving (requires -e)

With no routing flag supplied, an interactive menu opens instead (see
``_run_interactive``), unless the session is headless (``CI`` set), in
which case it's a usage error. The menu is a *single*-select of outcomes,
not the multi-select field picker ``env edit``/``network edit`` use: the
four flags express one mutually exclusive routing decision, not
independent fields.
"""

import sys

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.app.utils import (
    _is_ci_mode,
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.domain.utils import (
    REDIRECT_STATUS_CODE_CHOICES,
    _build_domain_arg,
    _build_app_config_args,
    _build_status_code_arg,
    _resolve_app_or_exit,
    build_routing,
    current_redirect,
    current_redirect_status_code,
    format_status_code_suffix,
    parse_env_from_alias_arn,
    render_dns_records,
    strip_protocol,
    validate_domain_name,
    validate_redirect_target,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyResourceConflictError,
    ValidationError,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK
from awscli.customizations.amplifygen3.output import (
    progress_to_stderr,
    wants_structured_output,
)
from awscli.customizations.amplifygen3.prompts import select


class DomainEditCommand(AmplifyBaseCommand):
    NAME = 'edit'
    DESCRIPTION = (
        'Change where a custom domain points. Use -e to make it serve '
        'an environment (this also ends a redirect), --redirect-to to '
        'redirect it to another domain, or --status-code to change the '
        'status code of its redirect. The domain name cannot be '
        'changed.\n'
        '\n'
        'With none of these flags, the command shows the current '
        'setting and lets you pick a change; in CI (CI=true), where it '
        'cannot prompt, it fails instead.'
    )

    def _build_arg_table(self):
        arg_table = _build_domain_arg(
            help_text='Domain to change, for example www.example.com.'
        )
        arg_table['env'] = _ShortAliasArgument(
            name='env',
            short_name='-e',
            help_text=(
                'Environment the domain should serve. If the domain '
                'redirects, the redirect is removed. Shorthand: -e.'
            ),
            required=False,
        )
        arg_table['redirect-to'] = CustomArgument(
            name='redirect-to',
            help_text=(
                'Redirect the domain to this domain. The target must be '
                'an active domain of the same app. A redirect that '
                'already exists keeps its status code; a domain that was '
                'serving an environment gets status code 301.'
            ),
            required=False,
        )
        arg_table['no-redirect'] = CustomArgument(
            name='no-redirect',
            help_text=(
                'Stop redirecting, and serve the environment given with '
                '-e instead. Cannot be combined with --redirect-to.'
            ),
            action='store_true',
            default=False,
            required=False,
        )
        arg_table.update(
            _build_status_code_arg(
                'With --redirect-to, sets that redirect\'s status code. On '
                'its own, changes the status code of the domain\'s current '
                'redirect and keeps its target. Cannot be combined with -e '
                'or --no-redirect.'
            )
        )
        arg_table.update(_build_app_config_args())
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        # Under --output the menu and prompts go to stderr, and the one
        # document is written after them.
        self._document = None
        with progress_to_stderr(parsed_globals):
            rc = self._edit(parsed_args, parsed_globals)
        if self._document is not None:
            self._display_structured(self._document, parsed_globals)
        return rc

    def _edit(self, parsed_args, parsed_globals):
        env = parsed_args.env
        redirect_to = parsed_args.redirect_to
        no_redirect = parsed_args.no_redirect
        status_code = parsed_args.status_code

        # No routing flag: headless (CI) is a usage error (no prompt to
        # fall back to); otherwise open the interactive menu, which
        # resolves its own env/redirect_to/no_redirect/status_code and
        # calls _continue_edit directly (not a re-entrant _execute call).
        if not (env or redirect_to or no_redirect or status_code):
            if _is_ci_mode():
                raise ValidationError(
                    "'aws amplifygen3 domain edit' requires at least one of "
                    '-e/--env, --redirect-to, --no-redirect, '
                    '--status-code.'
                )
            return self._run_interactive(parsed_args, parsed_globals)

        return self._continue_edit(
            parsed_args,
            parsed_globals,
            env=env,
            redirect_to=redirect_to,
            no_redirect=no_redirect,
            status_code=status_code,
        )

    def _run_interactive(self, parsed_args, parsed_globals):
        """Interactive flow when no routing flag is supplied.

        Reads the domain's current routing so the menu offers only
        outcomes that make sense from it, then rejoins
        :meth:`_continue_edit` with the resolved env/redirect_to/
        no_redirect/status_code, same as a flag combination would.
        """
        domain = validate_domain_name(parsed_args.domain)
        app_name = _resolve_app_or_exit(parsed_args)
        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        association = api.get_domain_association(app_name, domain)
        routing = (association or {}).get('Routing') or {}
        redirect = routing.get('redirect') or {}
        current_env = parse_env_from_alias_arn(
            (routing.get('alias') or {}).get('AliasArn')
        )

        action = next(
            iter(
                select(
                    f"Domain '{domain}':",
                    self._build_action_choices(current_env, redirect),
                )
            )
        )

        env = redirect_to = None
        no_redirect = False
        status_code = None
        if action.startswith('Serve'):
            env = self._prompt_text(
                'Environment to serve this domain',
                default=current_env,
            )
        elif action.startswith('Redirect'):
            redirect_to = self._prompt_text(
                'Redirect target domain',
                default=redirect.get('TargetUrl'),
            )
            status_code = next(
                iter(
                    select(
                        'Status code:',
                        list(REDIRECT_STATUS_CODE_CHOICES),
                    )
                )
            )
        else:
            # "Stop redirecting" -- only offered when a redirect exists
            # today, so an environment to fall back to must be named.
            no_redirect = True
            env = self._prompt_text('Environment to serve this domain')

        return self._continue_edit(
            parsed_args,
            parsed_globals,
            env=env,
            redirect_to=redirect_to,
            no_redirect=no_redirect,
            status_code=status_code,
        )

    def _build_action_choices(self, current_env, redirect):
        """Return the routing actions to offer, mirroring the
        mutual-exclusion rules in ``_continue_edit``. Each label states
        the current value, so the menu doubles as a status display.
        """
        if redirect:
            target = redirect.get('TargetUrl')
            current = (
                f'{strip_protocol(target)}'
                f'{format_status_code_suffix(redirect.get("StatusCode"))}'
                if target
                else '(unknown)'
            )
            return [
                f'Redirect to another domain (currently: {current})',
                'Stop redirecting and serve an environment',
            ]
        current = current_env or '(not set)'
        return [
            f'Serve an environment (currently: {current})',
            'Redirect to another domain (currently: not redirecting)',
        ]

    def _prompt_text(self, label, default=None):
        """Write a prompt and read one line of typed input, stripped.

        Shows ``default`` (the domain's current value) so the user can
        press enter-then-retype rather than having to already know it.
        """
        hint = f' [{default}]' if default else ''
        sys.stdout.write(f'{label}{hint}: ')
        sys.stdout.flush()
        typed = input().strip()
        return typed or default

    def _continue_edit(
        self,
        parsed_args,
        parsed_globals,
        *,
        env,
        redirect_to,
        no_redirect,
        status_code,
    ):
        # --redirect-to and --no-redirect are mutually exclusive.
        if redirect_to and no_redirect:
            raise ValidationError(
                '--redirect-to and --no-redirect are mutually exclusive.'
            )
        # --redirect-to and --env are mutually exclusive (a redirect
        # domain has no environment).
        if redirect_to and env:
            raise ValidationError(
                '--redirect-to and -e/--env are mutually exclusive (a '
                'redirect domain has no environment).'
            )
        # --status-code needs a redirect to describe.
        if status_code and no_redirect:
            raise ValidationError(
                '--status-code and --no-redirect are mutually exclusive '
                '(--no-redirect removes the redirect the status code '
                'would apply to).'
            )
        if status_code and env:
            raise ValidationError(
                '--status-code and -e/--env are mutually exclusive (a '
                'domain serving an environment does not redirect, so it '
                'has no status code).'
            )
        if no_redirect and not env:
            raise ValidationError(
                '--no-redirect requires -e/--env (a serving domain '
                'must be mapped to an environment).'
            )
        domain = validate_domain_name(parsed_args.domain)
        if redirect_to:
            redirect_to = validate_domain_name(redirect_to)
        app_name = _resolve_app_or_exit(parsed_args)

        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )

        # Resolve the redirect's target and code: the wire's ``redirect``
        # member requires both together, so naming only one means the
        # other has to be read back and re-asserted.
        redirect_target = redirect_to
        if redirect_to:
            # Must already be an active domain in this app.
            validate_redirect_target(api, app_name, redirect_to)
            if status_code is None:
                # Carry the existing code forward so an existing
                # 302/307/308 isn't silently rewritten to a 301.
                status_code = current_redirect_status_code(
                    api, app_name, domain
                )
        elif status_code:
            # --status-code on its own: keep the target, change the code.
            # Read immediately before the write (no ETag/If-Match on this
            # operation, so an earlier read only widens the race window).
            # Deliberately skips validate_redirect_target: the target is
            # already in place, and re-validating would needlessly refuse
            # a pure code change on a target that has since left ACTIVE.
            existing = current_redirect(api, app_name, domain)
            if not existing:
                raise AmplifyResourceConflictError(
                    f"Domain '{domain}' does not redirect, so it has no "
                    f'status code to change. No settings were changed.',
                    hint=(
                        'Set the target in the same command, e.g., '
                        f"'aws amplifygen3 domain edit {domain} "
                        f"--redirect-to <target> --status-code "
                        f"{status_code}'."
                    ),
                )
            redirect_target = existing.get('TargetUrl')
            if not redirect_target:
                # TargetUrl is required on RedirectRouting, so the service
                # cannot legitimately report a redirect without one.
                raise AmplifyResourceConflictError(
                    f"Domain '{domain}' redirects but reported no target, "
                    f'so its status code cannot be changed on its own. '
                    f'No settings were changed.',
                    hint=('Set the target explicitly with --redirect-to.'),
                )
        routing = build_routing(
            api, app_name, env, redirect_target, status_code=status_code
        )
        response = (
            api.update_domain_association(
                app_name,
                domain,
                routing=routing,
            )
            or {}
        )

        if wants_structured_output(parsed_globals):
            self._document = _edit_document(
                domain,
                app_name,
                routing,
                response,
                _read_back(api, app_name, domain),
            )
            return 0

        # Read the summary values back off the sent payload rather than
        # the flags, so it reports what was actually sent (the default
        # applied inside build_routing, and the target with its scheme).
        sent = routing.get('redirect') or {}
        _print_edit_summary(
            domain,
            app_name,
            env,
            sent.get('TargetUrl'),
            no_redirect,
            status_code=sent.get('StatusCode'),
        )
        records = render_dns_records(_read_back(api, app_name, domain))
        if records:
            sys.stdout.write('\n' + records + '\n')
        return 0


def _read_back(api, app_name, domain):
    """The domain association after the edit, for its DNS records.

    UpdateDomainAssociation returns only DomainStatus, so the records have
    to be read back. Best-effort: the update already succeeded, so a
    failed read here must not fail the command; it reads as ``{}``.
    """
    try:
        return api.get_domain_association(app_name, domain) or {}
    except AmplifyError:
        return {}


def _edit_document(domain, app_name, routing, response, association):
    """The ``--output`` / ``--query`` form of the edit's result.

    ``Routing`` is what was sent, in the shape ``domain get`` returns it;
    ``DomainStatus`` is the update's answer. ``DnsRecords`` comes from the
    read-back and is left out when that read failed or had none, as a
    service response leaves out an absent member.
    """
    document = {
        'DomainName': domain,
        'AppName': app_name,
        'Routing': routing,
    }
    if response.get('DomainStatus'):
        document['DomainStatus'] = response['DomainStatus']
    if association.get('DnsRecords'):
        document['DnsRecords'] = association['DnsRecords']
    return document


def _print_edit_summary(
    domain, app_name, env, redirect_to, no_redirect, status_code=None
):
    """Write the success summary: domain + one bullet per change.

    Names the status code on a redirect bullet -- omitting it is what
    let a silent 301 promotion look like a successful no-op.
    """
    changes = []
    if redirect_to:
        changes.append(
            f'redirect -> {strip_protocol(redirect_to)}'
            f'{format_status_code_suffix(status_code)}'
        )
    elif no_redirect:
        changes.append('redirect removed')
        changes.append(f'environment: {env}')
    elif env:
        changes.append(f'environment: {env}')

    lines = [f"{CHECK_MARK} Updated {domain} in app '{app_name}'"]
    for change in changes:
        lines.append(f'  \u2022 {change}')
    sys.stdout.write('\n'.join(lines) + '\n')
