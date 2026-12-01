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
"""Shared repeatable ``-e``/``--env`` plumbing for the ``aws amplifygen3``
commands.

Commands that apply one operation to several environments in a single
invocation (``access-control disable`` / ``edit`` / ``enable``,
``var set`` / ``unset`` / ``upload``, ``integration connect``) share
two concerns:

* a repeatable ``-e`` / ``--env`` argument
  (:func:`build_repeatable_env_argument`), and
* a per-environment runner with continue-on-failure semantics, one
  result line per environment, and an aggregate return code
  (:func:`run_multi_env`).

Both live here rather than in any one command group's ``utils`` so a
new group can adopt the convention without importing a sibling group.
``access_control.utils`` re-exports them under the names its call sites
use.

:class:`_ShortAliasArgument` lives here for the same reason: it is
group-agnostic argument plumbing used by nearly every command group,
and ``build_repeatable_env_argument`` builds on it.
``integration.utils`` re-exports it.
"""

import sys
from dataclasses import dataclass

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ReportedFailure,
)
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    IN_PROGRESS_RC,
)
from awscli.customizations.amplifygen3.waiter import WaitTimeout

#: Result-line markers shared by every command that reports a
#: per-environment (or otherwise per-item) outcome: a completed
#: success, a hard failure, and a bounded wait that gave up before a
#: terminal state. Centralized here -- rather than re-typing the
#: escape each time -- so every command's "it worked" marker is
#: visually identical and a font/terminal-rendering change (e.g.
#: switching to a heavier check mark) is a one-line edit.
CHECK_MARK = '\u2713'
CROSS_MARK = '\u2717'
PENDING_MARK = '\u2026'

#: Marker for a line that reports an operation still in flight --
#: accepted by the service (or just kicked off locally) but not yet
#: at a terminal state, e.g. "Creating network connector 'x'" while
#: the resource is still CREATING, or "Uploading files" while a
#: source upload is in progress. Distinct from :data:`CHECK_MARK`,
#: which is reserved for a step that has actually completed, and
#: from :data:`PENDING_MARK` (a bounded wait that gave up before
#: reaching a terminal state) -- this marks a step the command
#: KNOWS is not done yet, as opposed to one it stopped watching.
IN_PROGRESS_MARK = '\u2192'


class _ShortAliasArgument(CustomArgument):
    """A CustomArgument that also registers a short-form alias (e.g. -n).

    The built-in ``CustomArgument.add_to_parser`` calls
    ``parser.add_argument(cli_name, **kwargs)`` with a single cli_name
    (the ``--long`` form). argparse itself supports multiple option
    strings on a single ``add_argument`` call — this subclass just
    threads a short form through to the same call so the user can
    supply either ``--name VALUE`` or ``-n VALUE``.
    """

    def __init__(self, short_name, **kwargs):
        super().__init__(**kwargs)
        self._short_name = short_name

    def add_to_parser(self, parser):
        # Mirror CustomArgument.add_to_parser but pass both the long
        # (self.cli_name) and short (self._short_name) forms so argparse
        # treats them as aliases for the same dest.
        cli_name = self.cli_name
        kwargs = {}
        if self._dest is not None:
            kwargs['dest'] = self._dest
        if self._action is not None:
            kwargs['action'] = self._action
        if self._default is not None:
            kwargs['default'] = self._default
        if self._choices:
            kwargs['choices'] = self._choices
        if self._required is not None:
            kwargs['required'] = self._required
        if self._nargs is not None:
            kwargs['nargs'] = self._nargs
        if self._const is not None:
            kwargs['const'] = self._const
        parser.add_argument(cli_name, self._short_name, **kwargs)


def build_repeatable_env_argument(help_text=None, required=True):
    """Return a repeatable ``-e`` / ``--env`` argument (append semantics).

    Mirrors the integration wiring commands' short-alias wiring while
    using ``action='append'`` so ``--env`` can be supplied more than once
    to target several environments in one call.
    Each occurrence appends to a list, so a single ``--env`` is just the
    one-element case.

    ``action='append'`` makes argparse produce a ``list`` value. A
    ``CustomArgument`` without ``nargs`` builds a scalar-string
    ``argument_model``, and ``BasicCommand.__call__`` would then validate
    the list against that scalar shape and fail with a botocore
    ``ParamValidationError`` ("Invalid type for parameter input ... type:
    list, valid types: str") before ``_run_main`` ever runs. Clearing
    ``argument_model`` skips that unpack/validation step (the same thing
    the framework does for ``nargs`` args), so the list passes through to
    ``parsed_args.env`` untouched.

    No ``default`` is set: argparse's append action copies the existing
    value before appending, so a scalar string default (e.g. ``'preview'``)
    would raise ``AttributeError: 'str' object has no attribute 'append'``
    on the first occurrence. Callers default an omitted ``--env``
    themselves (see ``var.utils.resolve_target_envs``).
    """
    arg = _ShortAliasArgument(
        name='env',
        short_name='-e',
        help_text=help_text
        or (
            'Environment name. Repeat -e/--env to target several '
            'environments in one call.'
        ),
        required=required,
        action='append',
    )
    arg.argument_model = None
    return arg


def build_yes_flag_argument(resource_label):
    """Return the shared ``--yes``/``-y`` argument for a ``delete`` command.

    Every ``delete`` command confirms destructive action the same way
    (see :func:`~awscli.customizations.amplifygen3.prompts.confirm_deletion`):
    ``--yes``/``-y`` skips the confirmation prompt entirely and is
    REQUIRED in a headless (CI) session, where there is no ``y/N`` to
    answer. ``resource_label`` names what is being deleted (e.g.
    ``'environment'``, ``'network connector'``) so the help text reads
    naturally for each command without four near-duplicate strings.
    """
    return _ShortAliasArgument(
        name='yes',
        short_name='-y',
        help_text=(
            f'Skip the confirmation prompt and delete the {resource_label} '
            f'immediately. Required in a headless CI (CI=true) session, where '
            f'there is no prompt to answer.'
        ),
        action='store_true',
        default=False,
        required=False,
    )


def run_multi_env(envs, op):
    """Run ``op`` for each env, reporting per-env results and aggregate RC.

    Iterates ``envs`` in order, invoking ``op(env)`` for each. On an
    :class:`AmplifyError` the failure is recorded and the remaining envs are
    still attempted (continue-on-failure). Collects ``(env, ok, message)``
    tuples, renders exactly one line per env via
    :func:`render_multi_env_results`, and returns RC ``0`` only when every
    env succeeded. A :class:`WaitTimeout` (a bounded confirm giving up
    before a terminal state) is neither success nor failure: it is recorded
    as in-progress and, absent any hard failure, makes the call return
    :data:`IN_PROGRESS_RC`.

    The failure code comes from :func:`_aggregate_exit_code` rather than
    being chosen here, so a single-env call reports the same code the
    equivalent single-env command would. Any failure raises
    :class:`ReportedFailure` once every env has been rendered (see
    :meth:`MultiEnvOutcome.finish`).
    """
    outcome = collect_multi_env(envs, op)
    render_multi_env_results(outcome.results)
    return outcome.finish()


@dataclass(frozen=True)
class MultiEnvOutcome:
    """What :func:`collect_multi_env` saw across the envs.

    * ``results`` -- the ordered ``(env, ok, message)`` tuples.
    * ``failures`` -- the ``AmplifyError`` each failed env raised.
    * ``pending`` -- the envs whose bounded confirm gave up while the
      change was still provisioning.
    """

    results: tuple
    failures: tuple
    pending: tuple

    def finish(self):
        """End the command on this outcome, once the results are shown.

        Returns ``0``, or :data:`IN_PROGRESS_RC` when an env is still
        provisioning. Raises :class:`ReportedFailure` when any env failed,
        carrying the per-env errors so telemetry attributes the failure:
        the results already said what went wrong, and a returned code
        would carry no cause.
        """
        if self.failures:
            raise ReportedFailure(
                _aggregate_exit_code(self.failures),
                errors=self.failures,
            )
        if self.pending:
            return IN_PROGRESS_RC
        return 0


def collect_multi_env(envs, op):
    """:func:`run_multi_env` without the rendering or the exit.

    Returns a :class:`MultiEnvOutcome`. For a caller that reports the
    results itself, e.g. as a structured document via
    :func:`multi_env_results_payload`, and then calls
    :meth:`MultiEnvOutcome.finish`.
    """
    results = []
    failures = []
    pending = []
    for env in envs:
        try:
            op(env)
            results.append((env, True, None))
        except WaitTimeout as e:
            # A bounded confirm gave up before the async op reached a
            # terminal state. This is neither success nor failure: the
            # change was accepted and is still provisioning. Report it as
            # in-progress (a distinct, non-zero outcome) so it never reads
            # as a completed success. Checked before AmplifyError because
            # WaitTimeout is a subclass of it.
            results.append((env, None, str(e)))
            pending.append(env)
        except AmplifyError as e:
            results.append((env, False, str(e)))
            failures.append(e)
    return MultiEnvOutcome(tuple(results), tuple(failures), tuple(pending))


def multi_env_results_payload(results):
    """The structured form of ``(env, ok, message)`` results.

    One entry per env, in order: ``EnvironmentName``, ``Status``
    (``SUCCEEDED``, ``FAILED`` or ``IN_PROGRESS``) and, unless it
    succeeded, ``Error`` -- the message the text rendering shows.
    """
    entries = []
    for env, ok, message in results:
        if ok is True:
            entries.append({'EnvironmentName': env, 'Status': 'SUCCEEDED'})
            continue
        entries.append(
            {
                'EnvironmentName': env,
                'Status': 'FAILED' if ok is False else 'IN_PROGRESS',
                'Error': message,
            }
        )
    return entries


def _aggregate_exit_code(failures):
    """Return the one exit code that describes ``failures``, else 255.

    Re-raising one of the errors is not an option here: continue-on-failure
    means several can be live at once and only one code can be returned.
    So the code is derived instead.

    When every env failed the same way, that code is reported. This is
    what makes ``--env prod`` alone report ``249`` for a missing app
    like every other command, instead of a generic code that only exists
    because the command *can* take more than one env.

    When the codes differ there is no true answer -- half the envs were
    not found and half were throttled is not any one of those -- so it
    falls back to ``GENERAL_ERROR_RC``, which the contract defines as
    "unclassified". Callers that need the per-env detail read the
    rendered lines or ``--output json``, which carry all of it; the exit
    code was never able to.
    """
    codes = {e.exit_code for e in failures}
    if len(codes) == 1:
        return codes.pop()
    return GENERAL_ERROR_RC


def render_multi_env_results(results, stream=None):
    """Print exactly one line per env from ``run_multi_env`` results.

    ``results`` is an ordered list of ``(env, ok, message)`` tuples. A
    success renders a check mark; a failure renders a cross with the
    error message.
    """
    out = stream or sys.stdout
    for env, ok, message in results:
        if ok is True:
            out.write(f'{CHECK_MARK} {env}\n')
        elif ok is False:
            out.write(f'{CROSS_MARK} {env}: {message}\n')
        else:
            # ok is None: accepted but not confirmed within the bounded wait.
            out.write(f'{PENDING_MARK} {env}: {message}\n')
