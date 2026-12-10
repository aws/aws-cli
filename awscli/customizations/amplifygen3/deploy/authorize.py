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
"""``aws amplifygen3 deployment authorize`` — allow a fork PR preview to
build.

GitHub and GitLab let anyone who can fork a repository open a pull
request against it. Building those pull requests automatically would run
untrusted code, so AmplifyGen3 does not: the fork-PR webhook parks as a
pending event and no deployment is created. This command is the
maintainer's approval, recording via ``AcceptForkPullRequestDeployment``
that one specific commit may be deployed to one environment. When the pull
request's event is already waiting, the service replays it, which is what
creates the deployment; otherwise the deployment is created when the event
arrives. Every call replays a waiting event, whether or not the commit was
already authorized, and the response says only whether the authorization was
newly recorded (``Outcome``), so this command cannot say whether a build
started.

Nothing is parked unless the environment has the fork-PR trigger enabled
(``amplifygen3 env edit --deploy-on-fork-pull-request enable``), which is
a different trigger from ``--deploy-on-pull-request`` (same-repo pull
requests).

Because the deployment does not exist until after this call, a fork PR
awaiting authorization is not visible in ``aws amplifygen3 deployment
list`` -- ``DeploymentState`` has no pending-authorization value, and
``PendingForkPREvent`` has no read API. The commit hash has to come from
the pull request itself or from the authorization link in the
pull-request comment.

Authorization is per-commit, not per-pull-request. That is the security
property worth having — the maintainer reviews each commit — and the
practical consequence is that every subsequent push to the same pull
request needs authorizing again.
"""

import re
import sys

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.exceptions import ValidationError
from awscli.customizations.amplifygen3.integration.utils import (
    _ShortAliasArgument,
)
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK
from awscli.customizations.amplifygen3.output import (
    NextStep,
    next_steps_text,
    strip_response_metadata,
    wants_structured_output,
)
from awscli.customizations.amplifygen3.app.utils import (
    resolve_app_name,
    validate_aws_credentials,
)

#: Name of the positional commit argument, and therefore also the
#: attribute argparse sets on ``parsed_args``. argparse derives a
#: positional's ``dest`` from its name verbatim -- passing ``dest``
#: alongside a positional raises ``ValueError: dest supplied twice`` --
#: so a dashed name is only reachable through ``getattr``. The dash is
#: kept because this string is the user-facing surface (``<commit-hash>``
#: in help and docs), and the lookup is confined to this constant.
COMMIT_ARG_NAME = 'commit-hash'

#: Smithy ``CommitSha`` shape: ``@length(min: 40, max: 40)`` with
#: ``@pattern("[0-9a-f]{40}")`` -- a full SHA-1, lowercase. Uppercase is
#: accepted here and folded to lowercase before the call (``git`` prints
#: lowercase, but hashes copied out of a browser are often not), while an
#: abbreviated hash is rejected locally: the service matches the
#: pending event on the exact SHA, so a 7-character prefix can never
#: authorize anything and deserves an attributable error rather than a
#: ``BadRequestException`` after a round trip.
_COMMIT_SHA_PATTERN = re.compile(r'\A[0-9a-fA-F]{40}\Z')

#: ``Outcome`` values from the ``AcceptForkPullRequestDeploymentOutcome``
#: enum. The service models this as an enum rather than
#: a boolean so further outcomes (refreshed after expiry, superseded by
#: a newer commit) can be added compatibly -- hence the fallback branch
#: in :meth:`DeploymentAuthorizeCommand._render`, which reports an
#: unknown value instead of asserting one of these two happened.
_OUTCOME_AUTHORIZED = 'ACCEPTED'
_OUTCOME_ALREADY_AUTHORIZED = 'ALREADY_ACCEPTED'


def _validate_commit_sha(value):
    """Return ``value`` as a lowercase 40-character SHA, or raise.

    Raises :class:`ValidationError` rather than letting the wire reject
    the request, so the message can name what a valid hash looks like
    and, for the common mistake, that an abbreviated hash will not do.
    """
    commit = (value or '').strip()
    if not _COMMIT_SHA_PATTERN.match(commit):
        raise ValidationError(
            f"'{commit}' is not a valid commit hash. Pass the full "
            f'40-character hexadecimal Git commit hash; abbreviated '
            f'hashes cannot be matched to a pending authorization.',
            hint=(
                "Get it with 'gh pr view PR-NUMBER --json headRefOid "
                "--jq .headRefOid'."
            ),
        )
    return commit.lower()


class DeploymentAuthorizeCommand(AmplifyBaseCommand):
    NAME = 'authorize'
    # Angle brackets are deliberately avoided in every help string below.
    # The docs renderer treats ``<number>`` as markup in the OPTIONS block
    # and silently drops it, which would leave the example reading
    # ``gh pr view --json headRefOid`` -- a command that does not work.
    DESCRIPTION = (
        'Authorize a pull request from a forked repository so its '
        'preview deployment can build. Amplify does not build fork pull '
        'requests on its own, because they contain code from outside '
        'your repository: the build is held and no deployment is '
        'created until you authorize the commit with this command. The '
        'deployment then builds and appears in '
        '``aws amplifygen3 deployment list``.\n'
        '\n'
        'Authorization covers one commit, so each new push to the pull '
        'request must be authorized again. Authorizing the same commit '
        'twice is safe: a waiting event is sent once. Fork pull-request '
        'previews must be turned on for the environment with '
        '``aws amplifygen3 env edit --deploy-on-fork-pull-request '
        'enable``.'
    )
    ARG_TABLE = [
        {
            # A required positional: argparse rejects ``required=True``
            # for positionals (one without ``nargs`` is implicitly
            # required), so ``required`` is omitted rather than set.
            # ``cli_type_name`` keeps the generated docs consistent with
            # the other positional-taking amplifygen3 commands.
            'name': COMMIT_ARG_NAME,
            'positional_arg': True,
            'cli_type_name': 'string',
            'help_text': (
                'Full 40-character hash of the pull request\'s latest '
                'commit (not a merge commit). Get it from the '
                'authorization link in the pull-request comment, or with '
                '``gh pr view PR-NUMBER --json headRefOid --jq '
                '.headRefOid``.'
            ),
        },
        {
            'name': 'env',
            'cli_type_name': 'string',
            'default': 'preview',
            'required': False,
            'help_text': (
                'Environment to deploy the pull request to. Defaults to '
                'preview. Shorthand: -e.'
            ),
        },
        {
            'name': 'app',
            'cli_type_name': 'string',
            'default': None,
            'required': False,
            'help_text': (
                'App name. If omitted, the name is read from the config '
                'file (amplify.jsonc by default, see --config), then '
                'package.json in the current directory, then the '
                'current directory name. Shorthand: -a.'
            ),
        },
        {
            'name': 'config',
            'cli_type_name': 'string',
            'default': 'amplify.jsonc',
            'required': False,
            'help_text': (
                'Path to the configuration file to read the app name '
                'from when --app is not passed. Defaults to '
                'amplify.jsonc in the current directory. Shorthand: -c.'
            ),
        },
    ]

    # Flags that also accept a short form. ARG_TABLE stays the single
    # source of help text and defaults; _build_arg_table re-binds these
    # entries in place so argparse accepts both forms.
    _SHORT_ALIASES = {'env': '-e', 'app': '-a', 'config': '-c'}

    def _build_arg_table(self):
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
        # The commit hash is required, but argparse rejects ``required``
        # on a positional, so ``required`` stays unset. Flag it for the
        # docs instead, so the help shows ``[required]`` like the
        # ``--id`` of ``deployment promote`` / ``deployment disable``.
        arg_table[COMMIT_ARG_NAME]._DOCUMENT_AS_REQUIRED = True
        return arg_table

    def _execute(self, parsed_args, parsed_globals):
        # Validate the hash before resolving the app or touching
        # credentials: a malformed hash is knowable locally, and failing
        # on it first keeps a typo from being reported as an app
        # resolution or credential problem.
        commit_sha = _validate_commit_sha(
            getattr(parsed_args, COMMIT_ARG_NAME, None)
        )
        app_name = resolve_app_name(
            parsed_args.app,
            parsed_args.config,
        )
        environment = parsed_args.env

        validate_aws_credentials(self._session, parsed_globals)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )
        response = api.authorize_fork_pr_deployment(
            app_name,
            environment,
            commit_sha,
        )

        if wants_structured_output(parsed_globals):
            self._display_structured(
                strip_response_metadata(response), parsed_globals
            )
        else:
            self._render(response, commit_sha, environment)
        return 0

    def _render(self, response, commit_sha, environment):
        """Write the human-readable result of the authorization."""
        outcome = (response or {}).get('Outcome')
        short_sha = commit_sha[:7]
        track = '\n' + next_steps_text(
            [
                NextStep(
                    'Track the deployment',
                    f'aws amplifygen3 deployment list -e {environment}',
                )
            ]
        )
        if outcome == _OUTCOME_AUTHORIZED:
            sys.stdout.write(
                f"{CHECK_MARK} Authorized commit {short_sha} for "
                f"deployment to environment '{environment}'. If its "
                'pull-request event was already waiting, the build starts '
                'now; otherwise it starts when the event arrives.\n'
            )
            sys.stdout.write(
                '  Note: This covers this commit only. A new push '
                'to the pull request needs authorizing again.\n'
            )
            sys.stdout.write(track)
        elif outcome == _OUTCOME_ALREADY_AUTHORIZED:
            sys.stdout.write(
                f'{CHECK_MARK} Commit {short_sha} was already authorized '
                f"for environment '{environment}'. If its pull-request "
                'event was waiting, it was sent now and the build starts.\n'
            )
            sys.stdout.write(track)
        else:
            # Forward compatibility: the service may add outcomes. Report
            # the value rather than mis-describing it as one of the two
            # this version knows.
            sys.stdout.write(
                f'Authorization recorded for commit {short_sha} in '
                f"environment '{environment}' with outcome "
                f'{outcome!r}.\n'
            )
            sys.stdout.write(track)
