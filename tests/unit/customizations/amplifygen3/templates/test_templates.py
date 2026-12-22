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
"""Unit tests for ``aws amplifygen3 templates scaffold`` / ``validate``."""

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.amplify_command import AmplifyCommand
from awscli.customizations.amplifygen3.email_templates import TEMPLATE_FLOWS
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)
from awscli.customizations.amplifygen3.templates.command import (
    TemplatesCommand,
)
from awscli.customizations.amplifygen3.templates.scaffold import (
    TemplatesScaffoldCommand,
)
from awscli.customizations.amplifygen3.templates.validate import (
    TemplatesValidateCommand,
)


def _args(**kwargs):
    args = MagicMock()
    args.flow = kwargs.get('flow')
    args.force = kwargs.get('force', False)
    return args


def _globals(output=None):
    pg = MagicMock()
    pg.output = output
    pg.cli_error_format = output
    pg.query = None
    return pg


class _Case(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        self.dir = Path('email-templates')
        p = patch('awscli.customizations.amplifygen3.base.TelemetryRecorder')
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def _run(self, cmd_cls, args=None, output=None):
        session = MagicMock()
        session.get_config_variable.return_value = None
        out, err = io.StringIO(), io.StringIO()
        with patch('sys.stdout', out), patch('sys.stderr', err):
            rc = cmd_cls(session)._run_main(args or _args(), _globals(output))
        return rc, out.getvalue(), err.getvalue()


class TestWiring(unittest.TestCase):
    def test_group_registered(self):
        entries = {
            e['name']: e['command_class'] for e in AmplifyCommand.SUBCOMMANDS
        }
        self.assertIs(entries['templates'], TemplatesCommand)
        self.assertEqual(
            {e['name'] for e in TemplatesCommand.SUBCOMMANDS},
            {'scaffold', 'validate'},
        )

    def test_group_help_says_templates_need_custom_smtp(self):
        # Without the app's own SMTP server the service sends its built-in emails and the
        # templates do nothing; every help page that describes them says so.
        for command in (
            TemplatesCommand,
            TemplatesScaffoldCommand,
            TemplatesValidateCommand,
        ):
            self.assertIn(
                'platform.customEmail.smtp', command.DESCRIPTION, command.NAME
            )


class TestScaffold(_Case):
    def test_writes_all_flows(self):
        rc, out, _ = self._run(TemplatesScaffoldCommand, output='json')
        self.assertEqual(rc, 0)
        self.assertEqual(
            sorted(p.stem for p in self.dir.glob('*.html')),
            sorted(TEMPLATE_FLOWS),
        )
        result = json.loads(out)
        self.assertEqual(len(result['Written']), 6)
        self.assertEqual(result['Skipped'], [])

    def test_skips_existing_without_force(self):
        self.dir.mkdir()
        (self.dir / 'verification.html').write_text('MINE')
        rc, out, _ = self._run(TemplatesScaffoldCommand)
        self.assertEqual(rc, 0)
        self.assertEqual((self.dir / 'verification.html').read_text(), 'MINE')
        # A note under the written paths, so it does not read as one.
        self.assertIn(
            '  email-templates/deleteUser.html\n'
            '  Note: Left 1 existing file(s) untouched '
            '(--force to overwrite).\n',
            out,
        )

    def test_force_overwrites(self):
        self.dir.mkdir()
        (self.dir / 'verification.html').write_text('MINE')
        self._run(TemplatesScaffoldCommand, _args(force=True))
        self.assertIn(
            '{{confirmationUrl}}', (self.dir / 'verification.html').read_text()
        )

    def test_single_flow(self):
        rc, _, _ = self._run(TemplatesScaffoldCommand, _args(flow='magicLink'))
        self.assertEqual(rc, 0)
        self.assertEqual(
            [p.name for p in self.dir.glob('*.html')], ['magicLink.html']
        )

    def test_all_existing_writes_nothing(self):
        self._run(TemplatesScaffoldCommand)
        rc, out, _ = self._run(TemplatesScaffoldCommand)
        self.assertEqual(rc, 0)
        self.assertIn('nothing written', out)

    def test_unknown_flow_names_valid_flows_and_writes_nothing(self):
        rc, _, err = self._run(
            TemplatesScaffoldCommand,
            _args(flow='nope'),
            output='json',
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        error = json.loads(err)
        self.assertEqual(error['Code'], 'UNKNOWN_FLOW')
        self.assertIn('resetPassword', error['Hint'])
        self.assertFalse(self.dir.exists())

    def test_templates_path_is_a_file_is_structured(self):
        self.dir.write_text('not a dir')
        rc, _, err = self._run(TemplatesScaffoldCommand, output='json')
        self.assertEqual(rc, GENERAL_ERROR_RC)
        error = json.loads(err)
        self.assertEqual(error['Code'], 'WRITE_FAILED')
        self.assertIn('email-templates', error['Hint'])

    def test_unwritable_file_is_structured(self):
        # The templates are written through the file-system layer.
        with patch(
            'awscli.customizations.amplifygen3._localfs.write_text',
            side_effect=PermissionError(13, 'Permission denied'),
        ):
            rc, _, err = self._run(TemplatesScaffoldCommand, output='json')
        self.assertEqual(rc, GENERAL_ERROR_RC)
        error = json.loads(err)
        self.assertEqual(error['Code'], 'WRITE_FAILED')
        self.assertIn('Permission denied', error['Message'])


class TestValidate(_Case):
    def test_valid_scaffold_passes(self):
        self._run(TemplatesScaffoldCommand)
        rc, out, _ = self._run(TemplatesValidateCommand, output='json')
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)['Validated'], sorted(TEMPLATE_FLOWS))

    def test_templates_without_custom_smtp_pass_with_a_warning(self):
        self._run(TemplatesScaffoldCommand)
        for config in (
            None,
            '{"backend": {"auth": {}}}',
            '{"backend": {"auth": {"platform": {}}}}',
        ):
            if config is None:
                Path('amplify.jsonc').unlink(missing_ok=True)
            else:
                Path('amplify.jsonc').write_text(config)
            rc, out, err = self._run(TemplatesValidateCommand, output='json')
            self.assertEqual(rc, 0, config)
            self.assertFalse(json.loads(out)['UsedByService'], config)
            self.assertIn('are not used', err, config)
            self.assertIn(
                'backend.auth.platform.customEmail.smtp', err, config
            )

    def test_an_unreadable_config_warns_rather_than_fails(self):
        self._run(TemplatesScaffoldCommand)
        for raw in (b'{not json', b'\xff\xfe not utf-8'):
            Path('amplify.jsonc').write_bytes(raw)
            rc, out, err = self._run(TemplatesValidateCommand, output='json')
            self.assertEqual(rc, 0, raw)
            self.assertFalse(json.loads(out)['UsedByService'], raw)
            self.assertIn('are not used', err, raw)

    def test_templates_with_custom_smtp_pass_without_a_warning(self):
        self._run(TemplatesScaffoldCommand)
        Path('amplify.jsonc').write_text(
            '// the project\n{"backend": {"auth": {"platform": {"customEmail": '
            '{"smtp": {"host": "smtp.example.com", "port": 587}}}}}}'
        )
        rc, out, err = self._run(TemplatesValidateCommand, output='json')
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out)['UsedByService'])
        self.assertEqual(err, '')

    def test_bad_template_fails_with_every_problem(self):
        self.dir.mkdir()
        (self.dir / 'resetPassword.html').write_text('{{reset_url}}')
        rc, _, err = self._run(TemplatesValidateCommand, output='json')
        self.assertEqual(rc, GENERAL_ERROR_RC)
        error = json.loads(err)
        self.assertEqual(error['Code'], 'INVALID_TEMPLATE')
        self.assertIn(
            'missing the required variable {{resetUrl}}', error['Message']
        )
        self.assertIn('unknown variable {{reset_url}}', error['Message'])

    def test_locale_templates_are_validated_and_named_by_their_file(self):
        self.dir.mkdir()
        (self.dir / 'verification.html').write_text('{{confirmationUrl}}')
        (self.dir / 'verification.FR.html').write_text('{{confirmationUrl}}')
        rc, out, _ = self._run(TemplatesValidateCommand, output='json')
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(out)['Validated'], ['verification', 'verification.FR']
        )
        (self.dir / 'resetPassword.de.html').write_text('<p>no link</p>')
        rc, _, err = self._run(TemplatesValidateCommand, output='json')
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn(
            'email-templates/resetPassword.de.html: template "resetPassword" is missing',
            json.loads(err)['Message'],
        )

    def test_a_misnamed_file_fails_validation(self):
        self.dir.mkdir()
        (self.dir / 'verification.html').write_text('{{confirmationUrl}}')
        (self.dir / 'verification.xx.html').write_text('{{confirmationUrl}}')
        rc, _, err = self._run(TemplatesValidateCommand, output='json')
        self.assertEqual(rc, GENERAL_ERROR_RC)
        error = json.loads(err)
        self.assertEqual(error['Code'], 'INVALID_TEMPLATE')
        self.assertIn(
            'verification.xx.html is not an email template', error['Message']
        )

    def test_only_misnamed_files_are_named(self):
        self.dir.mkdir()
        (self.dir / 'verification.xx.html').write_text('{{confirmationUrl}}')
        rc, _, err = self._run(TemplatesValidateCommand, output='json')
        self.assertEqual(rc, GENERAL_ERROR_RC)
        error = json.loads(err)
        self.assertEqual(error['Code'], 'INVALID_TEMPLATE')
        self.assertIn(
            'verification.xx.html is not an email template', error['Message']
        )

    def test_non_utf8_template_is_structured(self):
        self.dir.mkdir()
        (self.dir / 'verification.html').write_bytes(b'\xff\xfe bad')
        rc, _, err = self._run(TemplatesValidateCommand, output='json')
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(json.loads(err)['Code'], 'READ_FAILED')

    def test_no_directory(self):
        rc, _, err = self._run(TemplatesValidateCommand, output='json')
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertEqual(json.loads(err)['Code'], 'NO_TEMPLATES')

    def test_directory_without_flow_files(self):
        # An empty folder: nothing to name, so the hint says how to start.
        self.dir.mkdir()
        (self.dir / 'notes.txt').write_text('x')
        rc, _, err = self._run(TemplatesValidateCommand, output='json')
        self.assertEqual(rc, GENERAL_ERROR_RC)
        error = json.loads(err)
        self.assertEqual(error['Code'], 'NO_TEMPLATES')
        self.assertIn('verification.html', error['Hint'])
        # A misnamed .html is named, as deploy names it.
        (self.dir / 'other.html').write_text('x')
        rc, _, err = self._run(TemplatesValidateCommand, output='json')
        error = json.loads(err)
        self.assertEqual(error['Code'], 'INVALID_TEMPLATE')
        self.assertIn(
            'email-templates/other.html is not an email template',
            error['Message'],
        )


class TestValidatePerEnvironment(_Case):
    """``validate`` reads each environment's own ``backend.auth``, not only the root's."""

    _SMTP = '{"platform": {"customEmail": {"smtp": {"host": "smtp.example.com", "port": 587}}}}'

    def _validate(self, config):
        self._run(TemplatesScaffoldCommand)
        Path('amplify.jsonc').write_text(config)
        rc, out, err = self._run(TemplatesValidateCommand, output='json')
        self.assertEqual(rc, 0, config)
        return json.loads(out), err

    def test_smtp_in_only_some_environments_names_the_others(self):
        out, err = self._validate(
            '{"env": {"preview": {"backend": {"auth": %s}}, "production": {}}}'
            % self._SMTP
        )
        self.assertTrue(out['UsedByService'])
        self.assertEqual(out['UnusedInEnvironments'], ['production'])
        self.assertIn('not used in the production environment', err)
        self.assertNotIn('preview', err)

    def test_smtp_in_every_environment_warns_about_none(self):
        out, err = self._validate(
            '{"env": {"preview": {"backend": {"auth": %s}}, "production": {"backend": {"auth": %s}}}}'
            % (self._SMTP, self._SMTP)
        )
        self.assertTrue(out['UsedByService'])
        self.assertEqual(out['UnusedInEnvironments'], [])
        self.assertEqual(err, '')

    def test_smtp_at_the_root_warns_about_none_whatever_env_holds(self):
        out, err = self._validate(
            '{"backend": {"auth": %s}, "env": {"preview": {}, "production": {}}}'
            % self._SMTP
        )
        self.assertTrue(out['UsedByService'])
        self.assertEqual(out['UnusedInEnvironments'], [])
        self.assertEqual(err, '')

    def test_smtp_in_no_environment_gives_the_same_warning_as_before(self):
        out, err = self._validate('{"env": {"preview": {}, "production": {}}}')
        self.assertFalse(out['UsedByService'])
        self.assertEqual(
            out['UnusedInEnvironments'], ['preview', 'production']
        )
        self.assertIn('are not used:', err)
        self.assertNotIn('environment', err)

    def test_the_text_output_says_which_environments(self):
        self._run(TemplatesScaffoldCommand)
        Path('amplify.jsonc').write_text(
            '{"env": {"preview": {"backend": {"auth": %s}}, "production": {}}}'
            % self._SMTP
        )
        rc, out, err = self._run(TemplatesValidateCommand)
        self.assertEqual(rc, 0)
        self.assertIn('not used in the production environment', err)
        self.assertIn('valid', out)
