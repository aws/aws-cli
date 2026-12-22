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
"""``aws amplifygen3 templates scaffold`` -- write starter email templates."""

from awscli.customizations.amplifygen3 import _localfs
from awscli.customizations.amplifygen3 import email_templates
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK
from awscli.customizations.amplifygen3.output import (
    NextStep,
    format_next_steps,
    wants_structured_output,
)

__all__ = ['TemplatesScaffoldCommand']

_DIR = email_templates.TEMPLATES_DIRNAME


def _write_error(target, error):
    return AmplifyError(
        f'Could not write {target}: {error.strerror or error}',
        hint=(
            f'Check that {_DIR} is a directory (not a file) in the current '
            'directory and that it is writable.'
        ),
        code='WRITE_FAILED',
    )


class TemplatesScaffoldCommand(AmplifyBaseCommand):
    NAME = 'scaffold'
    DESCRIPTION = (
        'Write the built-in auth email for each flow to '
        f'{_DIR}/<flow>.html in the current directory: the English email the '
        'service sends when the app has no template for that flow (the '
        "one-time-code email in one wording for every purpose), so you edit the "
        'email your users get today. Flows: '
        + ', '.join(email_templates.TEMPLATE_FLOWS)
        + '. Each file starts '
        'with a {{!subject: ...}} line that sets the email subject. Templates '
        'apply only when backend.auth sets platform.customEmail.smtp; without '
        'it, the built-in emails are sent. Keep only the files you change: a '
        'flow with no file keeps its built-in email. To send a flow in '
        f'another language, copy its file to {_DIR}/<flow>.<locale>.html (for '
        'example verification.fr.html) and translate it, subject line '
        'included; locale is one of '
        + ', '.join(email_templates.TEMPLATE_LOCALES)
        + '. An email uses the '
        "template in the request's first language (a Traditional Chinese "
        "request does not use the zh file), else the flow's "
        '<flow>.html, else the built-in email (in that language when the '
        'service has one, else English). Existing '
        'files are left untouched unless --force is given.'
    )
    ARG_TABLE = [
        {
            'name': 'flow',
            'required': False,
            # No argparse ``choices``: its "invalid choice" error hides the
            # valid values, so _execute raises a structured error naming them.
            'help_text': (
                'Scaffold only this flow: '
                + ', '.join(email_templates.TEMPLATE_FLOWS)
                + '. Default: all six flows.'
            ),
        },
        {
            'name': 'force',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': 'Overwrite existing template files.',
        },
    ]

    def _execute(self, parsed_args, parsed_globals):
        only = getattr(parsed_args, 'flow', None)
        force = bool(getattr(parsed_args, 'force', False))
        # Checked before the directory is created, so a bad --flow writes
        # nothing.
        if only and only not in email_templates.TEMPLATE_FLOWS:
            raise ValidationError(
                f'"{only}" is not a known template flow.',
                hint='Choose one of: '
                + ', '.join(email_templates.TEMPLATE_FLOWS),
                code='UNKNOWN_FLOW',
            )

        directory = email_templates.templates_dir()
        fs = _localfs.localfs()
        # Map filesystem failures (permission denied, read-only disk, or
        # email-templates existing as a file) to a structured error rather
        # than a raw OSError traceback.
        try:
            fs.makedirs(directory)
        except OSError as e:
            raise _write_error(f'{_DIR}/', e) from e
        builtins = email_templates.builtin_templates()
        flows = [only] if only else list(email_templates.TEMPLATE_FLOWS)

        written, skipped = [], []
        for flow in flows:
            path = directory / f'{flow}.html'
            rel = f'{_DIR}/{flow}.html'
            if fs.exists(path) and not force:
                skipped.append(rel)
                continue
            try:
                _localfs.write_text(
                    fs, path, builtins[flow], encoding='utf-8', atomic=False
                )
            except OSError as e:
                raise _write_error(rel, e) from e
            written.append(rel)

        if wants_structured_output(parsed_globals):
            self._display_structured(
                {'Written': written, 'Skipped': skipped},
                parsed_globals,
            )
            return 0

        if not written:
            print(
                f'All templates already exist in {_DIR}/; nothing written. '
                'Re-run with --force to overwrite.'
            )
            return 0
        lines = [
            f'{CHECK_MARK} Scaffolded {len(written)} email template(s) '
            f'into {_DIR}/.'
        ]
        lines += [f'  {rel}' for rel in written]
        if skipped:
            lines.append(
                f'  Note: Left {len(skipped)} existing file(s) untouched '
                '(--force to overwrite).'
            )
        lines += [''] + format_next_steps(
            [
                NextStep(
                    f'Edit {_DIR}/<flow>.html, then validate the templates',
                    'aws amplifygen3 templates validate',
                )
            ]
        )
        print('\n'.join(lines))
        return 0
