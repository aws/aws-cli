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
"""``aws amplifygen3 templates validate`` -- check email templates."""

import sys
from pathlib import Path

from awscli.customizations.amplifygen3 import _localfs
from awscli.customizations.amplifygen3 import email_templates
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.config import AmplifyConfigWriter
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK
from awscli.customizations.amplifygen3.output import wants_structured_output

__all__ = ['TemplatesValidateCommand']

_DIR = email_templates.TEMPLATES_DIRNAME
_SCAFFOLD_HINT = "Run 'aws amplifygen3 templates scaffold' to create them."


class TemplatesValidateCommand(AmplifyBaseCommand):
    NAME = 'validate'
    DESCRIPTION = (
        f'Validate every {_DIR}/<flow>.html and {_DIR}/<flow>.<locale>.html in '
        "the current directory against its flow's variable allowlist: each "
        "template must reference the flow's required variables (for example "
        '{{resetUrl}}) and no unknown {{placeholder}}, in the body or the '
        '{{!subject: ...}} line. Every .html file in the folder must be named '
        'after a flow, with an optional locale ('
        + ', '.join(email_templates.TEMPLATE_LOCALES)
        + '). These are the '
        'same rules the service applies. Exits non-zero on any problem. '
        'Warns when amplify.jsonc does not set '
        + email_templates.SMTP_MEMBER
        + ' at the root, which covers every '
        'environment, or in an environment\'s own env.<name> block: the '
        'service uses the templates only then. If only some environments set '
        'it, the warning names the others.'
    )
    ARG_TABLE = []

    def _execute(self, parsed_args, parsed_globals):
        directory = email_templates.templates_dir()
        if not _localfs.localfs().is_dir(directory):
            raise AmplifyError(
                f'No {_DIR}/ directory found.',
                hint=_SCAFFOLD_HINT,
                code='NO_TEMPLATES',
            )
        try:
            templates = email_templates.load_email_templates()
        except (OSError, UnicodeDecodeError) as e:
            raise AmplifyError(
                f'Could not read a template in {_DIR}/: {e}',
                hint='Check the files are readable and saved as UTF-8.',
                code='READ_FAILED',
            ) from e
        problems = email_templates.deploy_problems(directory)
        if not templates and not problems:
            raise AmplifyError(
                f'No <flow>.html or <flow>.<locale>.html files found in {_DIR}/.',
                hint=(
                    f'Name each file after its flow, e.g., {_DIR}/'
                    'verification.html. Known flows: '
                    + ', '.join(email_templates.TEMPLATE_FLOWS)
                    + '. '
                    + _SCAFFOLD_HINT
                ),
                code='NO_TEMPLATES',
            )

        for name, body in templates.items():
            parsed = email_templates.template_name(f'{name}.html')
            for problem in email_templates.validate_template(
                parsed.flow, body
            ):
                # A flow's message names the flow; a language's file needs its own name.
                problems.append(
                    f'{_DIR}/{name}.html: {problem}'
                    if parsed.locale
                    else problem
                )
        if problems:
            raise AmplifyError(
                'Email template validation failed:\n  '
                + '\n  '.join(problems),
                hint=(
                    'Fix the templates above, then re-run '
                    "'aws amplifygen3 templates validate'."
                ),
                code='INVALID_TEMPLATE',
            )

        validated = sorted(templates)
        config = _read_config()
        used, unused_in = email_templates.smtp_coverage(config)
        sys.stderr.write(email_templates.templates_warning(_DIR, config))
        if wants_structured_output(parsed_globals):
            self._display_structured(
                {
                    'Validated': validated,
                    'UsedByService': used,
                    'UnusedInEnvironments': unused_in,
                },
                parsed_globals,
            )
        else:
            print(
                f'{CHECK_MARK} All {len(validated)} email template(s) are '
                f'valid: {", ".join(validated)}'
            )
        return 0


def _read_config():
    """The parsed amplify.jsonc beside the templates folder, or None when there is none to read."""
    path = Path.cwd() / 'amplify.jsonc'
    if not _localfs.localfs().is_file(path):
        return None
    try:
        return AmplifyConfigWriter(str(path)).read()
    except (OSError, ValueError, AmplifyError):
        # An unreadable config (bad JSONC, not UTF-8) is the deploy's to report; here it only means
        # no SMTP was found.
        return None
