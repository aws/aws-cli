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
"""``aws amplifygen3 backend resume`` -- resume a paused backend.

Maps to ``ResumeBackend``. There is deliberately no ``pause``
counterpart: the service removed that operation, so pausing is
service-initiated -- an idle backend, or a database that reached its
storage limit -- and resume is the only action a customer takes.

The call is asynchronous. It reports the status the service returned
(``RESUMING``, or ``PAUSING`` when a pause is still finishing and the
resume is queued behind it) and points at ``app get`` for the backend to
reach ``READY``, rather than claiming the backend is back.
"""

import sys

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.app.utils import (
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.env.utils import (
    _build_app_config_args,
    _resolve_app_or_exit,
)
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    IN_PROGRESS_MARK,
)
from awscli.customizations.amplifygen3.output import (
    NextStep,
    next_steps_text,
    strip_response_metadata,
    wants_structured_output,
)

#: The status that means the resume is under way. ``PAUSING`` means the
#: service accepted the resume but a pause is still finishing first.
_RESUMING = 'RESUMING'


class BackendResumeCommand(AmplifyBaseCommand):
    NAME = 'resume'
    DESCRIPTION = (
        "Resume the app's paused backend. The service pauses a backend "
        'on its own -- when it goes idle, or when its database reaches '
        'its storage limit -- so this is the only lifecycle action you '
        'take; there is no pause command.\n'
        '\n'
        'Only a paused backend can be resumed. Resuming one that is '
        'already running, or already resuming, is an error rather than a '
        'no-op.\n'
        '\n'
        'A backend paused because its database hit the storage limit can '
        "be resumed on a paid plan, while the database is under that plan's "
        'storage limit. On the Basic plan, or when the plan cannot be '
        'confirmed, a database over the Basic storage limit stays paused '
        'and the resume fails with ``STORAGE_LIMIT_EXCEEDED``.\n'
        '\n'
        'The resume runs in the background. Check '
        '``aws amplifygen3 app get`` for the backend to reach READY.'
    )

    def _build_arg_table(self):
        return _build_app_config_args()

    def _execute(self, parsed_args, parsed_globals):
        app_name = _resolve_app_or_exit(parsed_args)

        validate_aws_credentials(self._session)

        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
        )
        response = strip_response_metadata(api.resume_backend(app_name))

        if wants_structured_output(parsed_globals):
            self._display_structured(response, parsed_globals)
            return 0

        status = response.get('Status') or _RESUMING
        mark = CHECK_MARK if status == _RESUMING else IN_PROGRESS_MARK
        sys.stdout.write(
            f"{mark} Resuming the backend of app '{app_name}' "
            f'(status: {status})\n'
        )
        if status != _RESUMING:
            # PAUSING: the service took the resume but is still finishing
            # the pause, so the resume starts after it. Say so rather
            # than leaving a status that reads like the wrong direction.
            sys.stdout.write(
                '  A pause is still finishing; the resume starts once it '
                'completes.\n'
            )
        sys.stdout.write(
            '\n'
            + next_steps_text(
                [
                    NextStep(
                        'Check that the backend reaches READY',
                        f'aws amplifygen3 app get --app {app_name}',
                    )
                ]
            )
        )
        return 0
