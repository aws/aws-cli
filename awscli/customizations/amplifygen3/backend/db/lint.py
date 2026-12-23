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
"""``aws amplifygen3 db lint`` -- cloud ``db lint``.

Runs the shared ``db lint`` flow (:mod:`amplifygen3.backend_core.db_commands_core`) over
the cloud edges in :mod:`amplifygen3.backend.db._leaf`; only the description
is leaf-specific.
"""

import os

from awscli.customizations.amplifygen3.api import configured_region
from awscli.customizations.amplifygen3.backend import _db, psql_signin
from awscli.customizations.amplifygen3.backend.db._leaf import (
    PSQL_NOTE,
    TARGET_NOTE,
    AmplifyOutput,
    BackendDbLeaf,
)
from awscli.customizations.amplifygen3.backend.utils import (
    deployment_branch_arn,
)
from awscli.customizations.amplifygen3.backend_core import (
    db_commands_core,
    dbexec_core,
)
from awscli.customizations.amplifygen3.base import safe_stderr_write
from awscli.customizations.amplifygen3.exceptions import ConfigError

__all__ = ['BackendDbLintCommand', 'warn_security_findings']

#: Set to 1, true, yes or on to let a deploy pull the backend image for its
#: lint when this machine has no verified one. Unset, the lint is skipped.
LINT_PULL_ENV_VAR = 'AWS_AMPLIFY_LINT_PULL'
_ON_VALUES = frozenset({'1', 'true', 'yes', 'on'})


def warn_security_findings(
    api, session, parsed_globals, app_name, environment, deployment_id
):
    """Warn on stderr with the security lint ``db lint`` runs, after a deploy applied migrations.

    The deploy has already applied its migrations, so a finding, or a lint
    that cannot run (no psql and no container runtime, an image that will
    not pull, no backend branch, a lapsed AWS sign-in), is a warning and
    never fails the deploy.
    It runs the host psql ``$AWS_AMPLIFY_PSQL_BIN`` names, else psql in the
    local backend image (``$AWS_AMPLIFY_PSQL_IMAGE``'s, else the one this
    machine verified). With none, ``$AWS_AMPLIFY_LINT_PULL`` set to ``1``
    pulls and verifies the image as ``db lint`` does; the pull's runtime
    output is captured, so the deploy's stdout stays its own.
    It logs in through the relay as the ``db`` leaves do
    (:func:`_db.open_login`), with a token minted in the region the deploy
    ran in (``--region``, else the session's), but never offers an AWS
    sign-in: a deploy does not stop to ask for one for a warning.
    A lint the relay refused names who signed in and the grant it checks
    (:func:`db_commands_core.target_hint`), as ``db lint`` does.
    """
    # relay imports app.utils, which imports deploy and then this module, so
    # it loads here rather than at import time.
    from awscli.customizations.amplifygen3.backend.db.relay import caller_arn

    target = None
    try:
        # The branch this deployment ran against, not the
        # environment's: the lint reports on the schema the deploy just
        # migrated, and an environment can hold more than one branch.
        arn = deployment_branch_arn(api, app_name, environment, deployment_id)
        psql = _lint_psql(session)
        region = configured_region(session, parsed_globals)
        conn = _db.open_login(
            api,
            arn,
            lambda: psql_signin.mint_access_token(session, region=region),
        )
        target = _db.CloudDbTarget(
            conn,
            psql=psql,
            caller_arn=lambda: caller_arn(session),
        )
        warnings = db_commands_core.security_lint_warnings(target)
    except Exception as e:  # noqa: BLE001 -- any failure only skips the lint
        # psql's error says only "IAM authentication failed" when the relay
        # refused the login: name who, which grant and which branch.
        hint = None
        if target is not None and dbexec_core.ran_no_session(str(e)):
            hint = db_commands_core.target_hint(target, str(e))
        message = db_commands_core.security_lint_skipped(
            e,
            f'aws amplifygen3 db lint --env {environment}',
            hint=hint,
        )
        safe_stderr_write(f'Warning: {message}\n')
        return
    for warning in warnings:
        safe_stderr_write(f'Warning: {warning}\n')


def _pull_is_on():
    value = os.environ.get(LINT_PULL_ENV_VAR, '')
    return value.strip().lower() in _ON_VALUES


def _lint_psql(session):
    """The psql the post-deploy lint runs (:func:`warn_security_findings`).

    Raises when there is none: a named psql that will not do, no verified
    image and the pull not asked for (:data:`LINT_PULL_ENV_VAR`), no
    container runtime, or an image that will not pull or verify.
    """
    psql = _db.resolve_psql(pull=False, has_flag=False)
    if psql is not None:
        return psql
    if not _pull_is_on():
        raise ConfigError(
            'The lint runs psql in the local backend image, and this machine '
            'has no verified one.',
            hint=(
                f'Set {LINT_PULL_ENV_VAR}=1 to let a deploy pull it, or set '
                f'{_db.PSQL_ENV_VAR} to a psql '
                f'{_db.MINIMUM_PSQL_VERSION}+ on this machine'
            ),
        )
    safe_stderr_write(
        'Pulling the local backend image to run the security lint...\n'
    )
    pull_out = AmplifyOutput(None, lambda _data: None)
    # Captures the runtime's pull progress, which would otherwise interleave
    # with the deploy's own output on stdout.
    pull_out.json_mode = True
    return _db.resolve_psql(session=session, out=pull_out, has_flag=False)


class BackendDbLintCommand(BackendDbLeaf):
    NAME = 'lint'
    DESCRIPTION = (
        "Type-check the backend database's schema. Uses the plpgsql_check "
        'extension when installed to lint every plpgsql function; otherwise '
        'falls back to catalog smell checks (tables with no primary key, '
        'foreign keys with no covering index). Always runs row level '
        'security checks: RLS disabled on a table, policies on a table with '
        'RLS off, RLS on with no policy, tables and views anon and '
        'authenticated have no grant on, views that bypass RLS, '
        'functions with a mutable '
        'search_path, always-true write policies, and slow policy patterns. '
        'Use --level to set the '
        'minimum severity reported and --fail-on to exit non-zero when a '
        'finding at that severity is present (useful in CI). '
        + TARGET_NOTE
        + PSQL_NOTE
    )
    ARGS = db_commands_core.LINT_ARGS

    def _run(self, parsed_args, out, connect):
        db_commands_core.run_lint(parsed_args, out, connect)
