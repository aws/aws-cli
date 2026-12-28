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
"""``aws amplifygen3 templates`` -- scaffold and validate email templates.

Both leaves are local file operations (no service call, no credentials): ``scaffold``
writes the built-in body for each auth email flow to
``email-templates/<flow>.html`` and ``validate`` checks those files against
each flow's variable allowlist (:mod:`amplifygen3.backend_core.email_templates`). The
templates are part of the auth configuration.
"""

from awscli.customizations.amplifygen3.base import AmplifyGroupCommand
from awscli.customizations.amplifygen3.templates.scaffold import (
    TemplatesScaffoldCommand,
)
from awscli.customizations.amplifygen3.templates.validate import (
    TemplatesValidateCommand,
)

__all__ = ['TemplatesCommand']


class TemplatesCommand(AmplifyGroupCommand):
    NAME = 'templates'
    DESCRIPTION = (
        'Scaffold and validate the HTML templates that override the built-in '
        'auth emails, one file per flow at email-templates/<flow>.html. The '
        'service applies them only when backend.auth sets '
        'platform.customEmail.smtp, the app\'s own SMTP server; without it, '
        'the built-in emails are sent. Locally, templates apply only when '
        'backend.auth names a real SMTP server reachable over TLS (STARTTLS, '
        'or implicit TLS on 465); the local Mailpit can\'t serve as that server. '
        'Use ``scaffold`` to write starter templates and ``validate`` to '
        "check them against each flow's allowed variables. Both are local "
        'file operations and need no credentials.'
    )
    SUBCOMMANDS = [
        {
            'name': 'scaffold',
            'command_class': TemplatesScaffoldCommand,
            'summary': 'Write the built-in email templates into '
            'email-templates/.',
        },
        {
            'name': 'validate',
            'command_class': TemplatesValidateCommand,
            'summary': 'Validate email-templates/<flow>.html files.',
        },
    ]
