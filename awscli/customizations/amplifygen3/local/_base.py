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
"""Base class for the ``aws amplifygen3 local`` leaf commands.

A local leaf reports through :class:`~amplifygen3.local._output.Output`, which
prints its own errors and raises :class:`~amplifygen3.local._output.LocalCommandExit`.
:class:`LocalBaseCommand` builds that ``Output``, runs the leaf's :meth:`_run`,
and hands an error to :class:`~amplifygen3.base.AmplifyBaseCommand` as a
``ReportedFailure`` named ``Local/<kind>``, with the exit code its kind
carries (:func:`amplifygen3.error_kinds.exit_code_for_kind`). Telemetry records
the command once, as it does for every other Amplify leaf.
"""

from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)
from awscli.customizations.amplifygen3.local._runtime import require_runtime


class LocalBaseCommand(AmplifyBaseCommand):
    """A ``local`` leaf command with telemetry.

    Subclasses implement :meth:`_run` and may set:

    * ``OUTPUT_OPTIONS`` -- keyword arguments for :class:`Output`
      (``defer_warnings``, ``grouped``, ``colorize``);
    * ``REQUIRES_RUNTIME`` -- check for a working container runtime
      (:func:`require_runtime`) before :meth:`_run`.
    """

    OUTPUT_OPTIONS = {}
    REQUIRES_RUNTIME = False

    def _execute(self, parsed_args, parsed_globals):
        out = Output(
            parsed_globals=parsed_globals,
            session=self._session,
            **self.OUTPUT_OPTIONS,
        )
        try:
            if self.REQUIRES_RUNTIME:
                require_runtime(out)
            code = self._run(parsed_args, parsed_globals, out)
        except LocalCommandExit as e:
            # The output already explained the exit; telemetry learns why.
            raise e.reported() from None
        return code or 0

    def _run(self, parsed_args, parsed_globals, out):
        """Run the command, writing to ``out``; return ``0`` or ``None``.

        A failure goes through ``out.error`` (or ``out.confirm_destructive``
        where it cannot ask), which raises. A command that ran a child process whose exit code becomes
        its own raises ``ReportedFailure`` for a non-zero one.
        """
        raise NotImplementedError("_run")
