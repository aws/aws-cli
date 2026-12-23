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
import json
import os
import shutil
import tempfile
import unittest
from io import StringIO
from unittest.mock import patch

from awscli.botocore.loaders import create_loader
from awscli.botocore.model import ServiceModel
from awscli.botocore.validate import validate_parameters
from awscli.customizations.amplifygen3.config import (
    AMPLIFY_BUILD_OUTPUT_GITIGNORE_ENTRY,
    AmplifyConfigWriter,
    backend_request,
    builds_to_amplify_directory,
    default_env_config,
    ensure_gitignored,
    resolve_backend_config,
    validate_deploy_block,
)
from awscli.customizations.amplifygen3.exceptions import (
    ConfigError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import CONFIGURATION_ERROR_RC


class TestAmplifyConfigWriter(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._config_path = os.path.join(self._tmpdir, 'amplify.jsonc')

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _writer(self):
        return AmplifyConfigWriter(self._config_path)

    def _write_raw(self, content):
        with open(self._config_path, 'w', encoding='utf-8') as f:
            f.write(content)

    def _read_raw(self):
        with open(self._config_path, encoding='utf-8') as f:
            return f.read()

    # ------------------------------------------------------------------
    # write()
    # ------------------------------------------------------------------

    def test_write_creates_file_with_correct_content(self):
        data = {'name': 'my-app', 'build': {'install': 'npm ci'}}
        self._writer().write(data)
        written = json.loads(self._read_raw())
        self.assertEqual(written, data)

    def test_write_uses_two_space_indent(self):
        self._writer().write({'name': 'proj'})
        raw = self._read_raw()
        self.assertIn('  "name"', raw)

    def test_write_creates_parent_directories(self):
        nested_path = os.path.join(self._tmpdir, 'a', 'b', 'amplify.jsonc')
        AmplifyConfigWriter(nested_path).write({'name': 'proj'})
        self.assertTrue(os.path.exists(nested_path))

    # ------------------------------------------------------------------
    # read()
    # ------------------------------------------------------------------

    def test_read_returns_correct_dict(self):
        self._write_raw('{"name": "proj", "build": {"install": "npm ci"}}')
        result = self._writer().read()
        self.assertEqual(
            result, {'name': 'proj', 'build': {'install': 'npm ci'}}
        )

    def test_read_absent_file_returns_empty_dict(self):
        result = self._writer().read()
        self.assertEqual(result, {})

    def test_read_invalid_json_raises_amplify_error(self):
        self._write_raw('{ not valid json }')
        from awscli.customizations.amplifygen3.exceptions import AmplifyError

        with self.assertRaises(AmplifyError) as ctx:
            self._writer().read()
        self.assertIn('invalid JSON', str(ctx.exception))

    def test_update_name_invalid_json_raises_amplify_error(self):
        self._write_raw('{ not valid json }')
        from awscli.customizations.amplifygen3.exceptions import AmplifyError

        with self.assertRaises(AmplifyError) as ctx:
            self._writer().update_name('new-name')
        self.assertIn('invalid JSON', str(ctx.exception))

    def test_update_build_invalid_json_raises_amplify_error(self):
        self._write_raw('{ not valid json }')
        from awscli.customizations.amplifygen3.exceptions import AmplifyError

        with self.assertRaises(AmplifyError) as ctx:
            self._writer().update_build({'install': 'npm ci'})
        self.assertIn('invalid JSON', str(ctx.exception))

    def test_read_strips_single_line_comments(self):
        self._write_raw('{\n  "name": "proj" // this is a comment\n}')
        result = self._writer().read()
        self.assertEqual(result, {'name': 'proj'})

    def test_read_strips_multi_line_comments(self):
        self._write_raw('{\n  /* a comment */\n  "name": "proj"\n}')
        result = self._writer().read()
        self.assertEqual(result, {'name': 'proj'})

    def test_read_preserves_url_string_containing_double_slash(self):
        self._write_raw('{"homepage": "https://example.com"}')
        result = self._writer().read()
        self.assertEqual(result['homepage'], 'https://example.com')

    def test_read_preserves_string_containing_block_comment_syntax(self):
        self._write_raw('{"pattern": "/* not a comment */"}')
        result = self._writer().read()
        self.assertEqual(result['pattern'], '/* not a comment */')

    def test_read_preserves_url_alongside_real_comment(self):
        content = (
            '{\n'
            '  "homepage": "https://example.com", // real comment\n'
            '  "name": "proj"\n'
            '}'
        )
        self._write_raw(content)
        result = self._writer().read()
        self.assertEqual(result['homepage'], 'https://example.com')
        self.assertEqual(result['name'], 'proj')

    def test_read_handles_escaped_quote_inside_string(self):
        self._write_raw('{"msg": "say \\"hello\\""}')
        result = self._writer().read()
        self.assertEqual(result['msg'], 'say "hello"')

    # ------------------------------------------------------------------
    # read() — trailing commas (JSONC)
    # ------------------------------------------------------------------

    def test_read_accepts_trailing_comma_in_object(self):
        self._write_raw('{"name": "proj",}')
        result = self._writer().read()
        self.assertEqual(result, {'name': 'proj'})

    def test_read_accepts_trailing_comma_in_array(self):
        self._write_raw('{"items": ["a", "b",]}')
        result = self._writer().read()
        self.assertEqual(result['items'], ['a', 'b'])

    def test_read_accepts_trailing_comma_before_newline_and_close(self):
        self._write_raw('{\n  "name": "proj",\n}\n')
        result = self._writer().read()
        self.assertEqual(result, {'name': 'proj'})

    def test_read_accepts_formatter_style_config_with_trailing_commas(self):
        # oxfmt adds trailing commas to .jsonc files by default.
        content = (
            '{\n'
            '  "name": "internal-hosting-guide",\n'
            '  "env": {\n'
            '    "production": {},\n'
            '    "preview": {},\n'
            '  },\n'
            '  "deploy": {\n'
            '    "install": "npm i",\n'
            '    "build": "npm run build",\n'
            '    "output_directory": "dist",\n'
            '  },\n'
            '}\n'
        )
        self._write_raw(content)
        result = self._writer().read()
        self.assertEqual(result['name'], 'internal-hosting-guide')
        self.assertEqual(result['env'], {'production': {}, 'preview': {}})
        self.assertEqual(result['deploy']['output_directory'], 'dist')

    def test_read_accepts_trailing_comma_followed_by_comment(self):
        self._write_raw('{\n  "name": "proj", // last field\n}')
        result = self._writer().read()
        self.assertEqual(result, {'name': 'proj'})

    def test_read_preserves_comma_inside_string(self):
        self._write_raw('{"msg": "a,}"}')
        result = self._writer().read()
        self.assertEqual(result['msg'], 'a,}')

    def test_read_still_rejects_double_comma(self):
        self._write_raw('{"a": 1,,}')
        from awscli.customizations.amplifygen3.exceptions import AmplifyError

        with self.assertRaises(AmplifyError):
            self._writer().read()

    def test_read_still_rejects_comma_between_missing_value(self):
        self._write_raw('{"a": 1, "b": ,}')
        from awscli.customizations.amplifygen3.exceptions import AmplifyError

        with self.assertRaises(AmplifyError):
            self._writer().read()

    def test_trailing_comma_alone_does_not_trigger_comment_warning(self):
        self._write_raw('{"name": "old",}')
        with patch('sys.stdout', new_callable=StringIO) as mock_out:
            self._writer().update_name('new')
            output = mock_out.getvalue()
        self.assertEqual(output, '')

    # ------------------------------------------------------------------
    # write() then read() round-trip
    # ------------------------------------------------------------------

    def test_write_then_read_round_trips(self):
        data = {
            'name': 'proj',
            'build': {'install': 'npm ci', 'build': 'npm run build'},
        }
        writer = self._writer()
        writer.write(data)
        self.assertEqual(writer.read(), data)

    # ------------------------------------------------------------------
    # update_name()
    # ------------------------------------------------------------------

    def test_update_name_changes_only_name_field(self):
        self._write_raw('{"name": "old", "build": {"install": "npm ci"}}')
        self._writer().update_name('new')
        result = self._writer().read()
        self.assertEqual(result['name'], 'new')
        self.assertEqual(result['build'], {'install': 'npm ci'})

    def test_update_name_preserves_comments_in_place(self):
        # The reported bug: `create` rewriting an existing file must not
        # delete the user's comments. update_name now edits only the name
        # value in the raw text, leaving comments intact.
        self._write_raw(
            '{\n'
            '  "name": "old", // the app name\n'
            '  /* frontend disabled for now\n'
            '  "deploy": { "build": "npm run build" }\n'
            '  */\n'
            '  "backend": {}\n'
            '}\n'
        )
        self._writer().update_name('new')
        raw = self._read_raw()
        self.assertIn('// the app name', raw)
        self.assertIn('frontend disabled for now', raw)
        self.assertIn('"deploy": { "build": "npm run build" }', raw)
        self.assertEqual(self._writer().read()['name'], 'new')

    def test_update_name_in_place_does_not_touch_nested_name(self):
        # A `name` nested inside another object must be left alone; only the
        # top-level name is the app name.
        self._write_raw(
            '{\n  "name": "old",\n  "deploy": { "name": "keep-me" }\n}\n'
        )
        self._writer().update_name('new')
        result = self._writer().read()
        self.assertEqual(result['name'], 'new')
        self.assertEqual(result['deploy']['name'], 'keep-me')

    def test_update_name_in_place_preserves_trailing_comma_layout(self):
        self._write_raw('{\n  "name": "old",\n  "backend": {},\n}\n')
        self._writer().update_name('new')
        raw = self._read_raw()
        # The trailing comma (JSONC layout) survives an in-place edit.
        self.assertIn('"backend": {},', raw)
        self.assertEqual(self._writer().read()['name'], 'new')

    def test_update_name_in_place_no_warning_when_comments_present(self):
        # Because comments are preserved, no comment-loss warning is emitted.
        self._write_raw('{\n  "name": "old" // comment\n}')
        with patch('sys.stdout', new_callable=StringIO) as mock_out:
            self._writer().update_name('new')
            output = mock_out.getvalue()
        self.assertEqual(output, '')

    def test_update_name_escapes_special_characters_in_value(self):
        self._write_raw('{\n  "name": "old" // c\n}')
        self._writer().update_name('a "quoted" \\ name')
        self.assertEqual(self._writer().read()['name'], 'a "quoted" \\ name')
        # Comment still preserved alongside the escaped value.
        self.assertIn('// c', self._read_raw())

    def test_update_name_falls_back_when_no_name_key(self):
        # No top-level name to edit in place -> full rewrite adds it, and
        # (since the source had a comment) warns about comment loss.
        self._write_raw('{\n  "backend": {} // note\n}')
        with patch('sys.stdout', new_callable=StringIO) as mock_out:
            self._writer().update_name('new')
            output = mock_out.getvalue()
        self.assertIn('contains comments', output)
        result = self._writer().read()
        self.assertEqual(result['name'], 'new')
        self.assertEqual(result['backend'], {})

    def test_update_name_no_warning_when_no_comments(self):
        self._write_raw('{"name": "old"}')
        with patch('sys.stdout', new_callable=StringIO) as mock_out:
            self._writer().update_name('new')
            output = mock_out.getvalue()
        self.assertEqual(output, '')

    def test_update_name_creates_file_when_absent(self):
        self._writer().update_name('fresh')
        self.assertEqual(self._writer().read(), {'name': 'fresh'})

    # ------------------------------------------------------------------
    # update_build()
    # ------------------------------------------------------------------

    def test_update_build_adds_build_section_when_absent(self):
        self._write_raw('{"name": "proj"}')
        build = {'install': 'npm ci', 'build': 'npm run build'}
        self._writer().update_build(build)
        result = self._writer().read()
        self.assertEqual(result['deploy'], build)
        self.assertEqual(result['name'], 'proj')

    def test_update_build_leaves_file_unchanged_when_build_exists(self):
        original = {'name': 'proj', 'deploy': {'install': 'yarn'}}
        self._write_raw(json.dumps(original))
        self._writer().update_build({'install': 'npm ci'})
        result = self._writer().read()
        self.assertEqual(result['deploy'], {'install': 'yarn'})

    def test_update_build_on_file_with_comments_prints_warning(self):
        self._write_raw('{\n  "name": "proj" /* comment */\n}')
        with patch('sys.stdout', new_callable=StringIO) as mock_out:
            self._writer().update_build({'install': 'npm ci'})
            output = mock_out.getvalue()
        self.assertIn('contains comments', output)

    def test_update_build_on_file_with_comments_strips_comments_from_output(
        self,
    ):
        self._write_raw('{\n  "name": "proj" /* comment */\n}')
        with patch('sys.stdout', new_callable=StringIO):
            self._writer().update_build({'install': 'npm ci'})
        raw = self._read_raw()
        self.assertNotIn('/*', raw)

    def test_update_build_no_warning_when_no_comments(self):
        self._write_raw('{"name": "proj"}')
        with patch('sys.stdout', new_callable=StringIO) as mock_out:
            self._writer().update_build({'install': 'npm ci'})
            output = mock_out.getvalue()
        self.assertEqual(output, '')

    # ------------------------------------------------------------------
    # update_env()
    # ------------------------------------------------------------------

    def test_update_env_adds_env_section_when_absent(self):
        self._write_raw('{"name": "proj"}')
        env = default_env_config()
        self._writer().update_env(env)
        result = self._writer().read()
        self.assertEqual(result['env'], env)
        self.assertEqual(result['name'], 'proj')

    def test_update_env_leaves_file_unchanged_when_env_exists(self):
        original = {
            'name': 'proj',
            'env': {'staging': {'integrations': ['cache']}},
        }
        self._write_raw(json.dumps(original))
        self._writer().update_env(default_env_config())
        result = self._writer().read()
        self.assertEqual(
            result['env'],
            {'staging': {'integrations': ['cache']}},
        )

    def test_update_env_creates_file_when_absent(self):
        env = default_env_config()
        self._writer().update_env(env)
        result = self._writer().read()
        self.assertEqual(result['env'], env)

    def test_update_env_on_file_with_comments_prints_warning(self):
        self._write_raw('{\n  "name": "proj" /* comment */\n}')
        with patch('sys.stdout', new_callable=StringIO) as mock_out:
            self._writer().update_env(default_env_config())
            output = mock_out.getvalue()
        self.assertIn('contains comments', output)

    def test_update_env_no_warning_when_no_comments(self):
        self._write_raw('{"name": "proj"}')
        with patch('sys.stdout', new_callable=StringIO) as mock_out:
            self._writer().update_env(default_env_config())
            output = mock_out.getvalue()
        self.assertEqual(output, '')


class TestResolveBackendConfig(unittest.TestCase):
    """``resolve_backend_config`` decides whether an app is created WITH a
    backend: ``{}`` when an existing amplify.jsonc carries a ``backend``
    section, or None (frontend-only) when there is no file or no such
    section. Only the section's presence travels; its contents do not."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._tmpdir, ignore_errors=True)
        self._path = os.path.join(self._tmpdir, 'amplify.jsonc')

    def _write(self, text):
        with open(self._path, 'w', encoding='utf-8') as f:
            f.write(text)

    def test_missing_file_returns_none(self):
        # No amplify.jsonc at all -> frontend-only, no BackendConfig sent.
        self.assertIsNone(resolve_backend_config(self._path))

    def test_file_without_backend_key_returns_none(self):
        self._write(json.dumps({'name': 'demo', 'deploy': {}}))
        self.assertIsNone(resolve_backend_config(self._path))

    def test_empty_backend_section_returns_empty_dict(self):
        # Presence of the key is what counts: an empty backend still means
        # "create with a backend" and must not collapse to None. This is what
        # ``init`` writes for an active backend today.
        self._write(json.dumps({'name': 'demo', 'backend': {}}))
        self.assertEqual(resolve_backend_config(self._path), {})

    def test_per_environment_settings_are_not_forwarded(self):
        """The section's contents stay in the file.

        ``auth`` and ``database`` are per-environment settings that the
        service reads out of the deployed amplify.jsonc. The app-level
        request shape has no member for either, so forwarding them would fail
        client-side parameter validation; only "this app wants a backend"
        travels from here.
        """
        backend = {
            'auth': {'emailAndPassword': {'enabled': True}},
            'database': {
                'maxBackendCapacityUnits': 16,
                'backupRetentionDays': 3,
            },
        }
        self._write(json.dumps({'name': 'demo', 'backend': backend}))
        self.assertEqual(resolve_backend_config(self._path), {})

    def test_commented_out_backend_is_not_present(self):
        # The reader strips JSONC comments before parsing, so a commented-out
        # backend block (what frontend-only ``init`` writes) does not count as
        # a backend.
        self._write(
            '{\n  "name": "demo",\n  // "backend": {}\n  "deploy": {}\n}\n'
        )
        self.assertIsNone(resolve_backend_config(self._path))


class TestBackendRequest(unittest.TestCase):
    """``backend_request`` is what ``deploy`` and ``app create`` send as the
    app-level ``Backend`` for an amplify.jsonc ``backend`` section."""

    def test_no_section_is_no_backend(self):
        self.assertIsNone(backend_request(None))

    def test_section_contents_are_not_sent(self):
        section = {
            'auth': {'trustedOrigins': ['https://example.com']},
            'database': {'maxBackendCapacityUnits': 16},
        }
        self.assertEqual(backend_request(section), {})

    def test_request_passes_parameter_validation(self):
        # Forwarding the section as is failed here with
        # Unknown parameter in Backend: "auth".
        service_model = ServiceModel(
            create_loader().load_service_model(
                'amplifygen3', 'service-2', '2025-09-18'
            ),
            'amplifygen3',
        )
        section = {'auth': {'trustedOrigins': ['https://example.com']}}
        for operation in ('CreateApp', 'UpdateApp'):
            shape = service_model.operation_model(
                operation
            ).input_shape.members['Backend']
            validate_parameters(backend_request(section), shape)


class TestDefaultEnvConfig(unittest.TestCase):
    def test_contains_production_and_preview(self):
        env = default_env_config()
        self.assertIn('production', env)
        self.assertIn('preview', env)

    def test_each_env_is_empty_object(self):
        env = default_env_config()
        self.assertEqual(env['production'], {})
        self.assertEqual(env['preview'], {})

    def test_returns_new_dict_each_call(self):
        """Callers should be able to mutate without affecting future calls."""
        a = default_env_config()
        a['production']['integrations'] = ['foo']
        b = default_env_config()
        self.assertNotIn('integrations', b['production'])


class TestInvalidJsonIsAConfigFailure(unittest.TestCase):
    """A malformed ``amplify.jsonc`` is a configuration failure (253).

    All four entry points read the same file through the same
    ``json.loads`` and report the same message, so all four report the
    same code -- the reader cannot be the odd one out.
    """

    def setUp(self):
        self._dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._dir)
        self._path = os.path.join(self._dir, 'amplify.jsonc')
        with open(self._path, 'w', encoding='utf-8') as handle:
            handle.write('{ not valid json }')

    def _writer(self):
        return AmplifyConfigWriter(self._path)

    def test_every_entry_point_reports_the_configuration_code(self):
        entry_points = {
            'read': lambda w: w.read(),
            'update_name': lambda w: w.update_name('new-name'),
            'update_build': lambda w: w.update_build({'install': 'npm ci'}),
            'update_env': lambda w: w.update_env({'production': {}}),
        }
        for name, call in entry_points.items():
            with self.subTest(entry_point=name):
                with self.assertRaises(ConfigError) as ctx:
                    call(self._writer())
                self.assertIn('invalid JSON', str(ctx.exception))
                self.assertEqual(
                    ctx.exception.exit_code, CONFIGURATION_ERROR_RC
                )

    def test_valid_json_that_is_not_an_object_is_a_config_failure(self):
        # Every caller reads the result as a dict, so a top-level array,
        # string or number would otherwise escape as an AttributeError,
        # which telemetry counts as a CLI defect.
        entry_points = {
            'read': lambda w: w.read(),
            'update_name': lambda w: w.update_name('new-name'),
            'update_build': lambda w: w.update_build({'install': 'npm ci'}),
            'update_env': lambda w: w.update_env({'production': {}}),
        }
        for content, kind in (
            ('[{"name": "app"}]', 'an array'),
            ('"app"', 'a string'),
            ('2024', 'a number'),
            ('null', 'null'),
        ):
            with open(self._path, 'w', encoding='utf-8') as handle:
                handle.write(content)
            for name, call in entry_points.items():
                with self.subTest(content=content, entry_point=name):
                    with self.assertRaises(ConfigError) as ctx:
                        call(self._writer())
                    self.assertIn(
                        f'must contain a JSON object, got {kind}.',
                        str(ctx.exception),
                    )
                    self.assertEqual(
                        ctx.exception.exit_code, CONFIGURATION_ERROR_RC
                    )
                    # Nothing was written over the customer's file.
                    with open(self._path, encoding='utf-8') as handle:
                        self.assertEqual(handle.read(), content)


class TestBuildsToAmplifyDirectory(unittest.TestCase):
    """Which deploy blocks build into the adapters' .amplify folder."""

    def test_names_of_the_folder(self):
        for output_directory in ('.amplify', '.amplify/', './.amplify'):
            with self.subTest(output_directory=output_directory):
                self.assertTrue(
                    builds_to_amplify_directory(
                        {'output_directory': output_directory}
                    )
                )

    def test_other_folders(self):
        for output_directory in (
            'dist',
            'build',
            '.amplify/static',
            'web/.amplify',
            '/.amplify',
            '../.amplify',
            '.amplifyx',
            '',
        ):
            with self.subTest(output_directory=output_directory):
                self.assertFalse(
                    builds_to_amplify_directory(
                        {'output_directory': output_directory}
                    )
                )

    def test_missing_or_malformed_block(self):
        for block in (
            None,
            {},
            'deploy',
            {'output_directory': None},
            {'output_directory': ['.amplify']},
        ):
            with self.subTest(block=block):
                self.assertFalse(builds_to_amplify_directory(block))


class TestValidateDeployBlock(unittest.TestCase):
    """The deploy block is forwarded into CreateApp as it is, so a wrong
    type must be the customer's ValidationError, not a botocore type error
    that telemetry would count as a CLI defect."""

    def test_accepts_no_block_and_string_values(self):
        for block in (
            None,
            {},
            {
                'install': 'npm ci',
                'build': 'npm run build',
                'output_directory': 'dist',
                'root_directory': 'web',
            },
            # Unknown keys are not forwarded, so they are not checked.
            {'build': 'npm run build', 'extra': 1},
        ):
            with self.subTest(block=block):
                validate_deploy_block(block, 'amplify.jsonc')

    def test_rejects_a_non_object_block(self):
        with self.assertRaises(ValidationError) as ctx:
            validate_deploy_block(['npm run build'], 'amplify.jsonc')
        self.assertIn(
            "'deploy' in amplify.jsonc must be an object", str(ctx.exception)
        )

    def test_rejects_a_non_string_value(self):
        cases = (
            ({'install': None}, "'deploy.install'", 'null'),
            (
                {'build': ['npm run a', 'npm run b']},
                "'deploy.build'",
                'an array',
            ),
            ({'output_directory': 1}, "'deploy.output_directory'", 'a number'),
            (
                {'root_directory': False},
                "'deploy.root_directory'",
                'a boolean',
            ),
        )
        for block, key, kind in cases:
            with self.subTest(block=block):
                with self.assertRaises(ValidationError) as ctx:
                    validate_deploy_block(block, 'amplify.jsonc')
                message = str(ctx.exception)
                self.assertIn(
                    f'{key} in amplify.jsonc must be a string', message
                )
                self.assertIn(f'got {kind}.', message)

    def test_a_list_of_commands_gets_a_join_hint(self):
        with self.assertRaises(ValidationError) as ctx:
            validate_deploy_block(
                {'build': ['npm run a', 'npm run b']},
                'amplify.jsonc',
            )
        self.assertIn('&&', ctx.exception.hint)


class TestEnsureGitignored(unittest.TestCase):
    """ensure_gitignored: add a folder line to a .gitignore at most once,
    and never against a project's own handling of the folder."""

    ENTRY = AMPLIFY_BUILD_OUTPUT_GITIGNORE_ENTRY

    def setUp(self):
        self._dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._dir)
        self._path = os.path.join(self._dir, '.gitignore')

    def _write(self, data):
        with open(self._path, 'wb') as f:
            f.write(data)

    def _read(self):
        with open(self._path, 'rb') as f:
            return f.read()

    def _assert_left_alone(self, existing):
        self._write(existing)
        self.assertFalse(ensure_gitignored(self._dir, self.ENTRY))
        self.assertEqual(self._read(), existing)

    def _assert_appended(self, existing, appended=b'/.amplify/\n'):
        self._write(existing)
        self.assertTrue(ensure_gitignored(self._dir, self.ENTRY))
        self.assertEqual(self._read(), existing + appended)

    def test_entry_is_the_anchored_amplify_folder(self):
        # Anchored: only the folder next to the .gitignore, not every
        # folder called .amplify below it.
        self.assertEqual(self.ENTRY, '/.amplify/')

    def test_creates_the_file_when_missing(self):
        self.assertTrue(ensure_gitignored(self._dir, self.ENTRY))
        self.assertEqual(self._read(), b'/.amplify/\n')

    def test_appends_to_an_existing_file(self):
        self._assert_appended(b'/node_modules\n/.next/\n')

    def test_adds_a_missing_final_newline_first(self):
        self._assert_appended(b'/node_modules', b'\n/.amplify/\n')

    def test_follows_crlf_line_endings(self):
        self._assert_appended(b'/node_modules\r\n', b'/.amplify/\r\n')
        self._assert_appended(b'/node_modules\r\n/out', b'\r\n/.amplify/\r\n')

    def test_second_call_changes_nothing(self):
        self.assertTrue(ensure_gitignored(self._dir, self.ENTRY))
        self.assertFalse(ensure_gitignored(self._dir, self.ENTRY))
        self.assertEqual(self._read(), b'/.amplify/\n')

    def test_lines_that_ignore_the_folder_or_its_contents_count(self):
        for line in (
            b'.amplify',
            b'.amplify/',
            b'/.amplify',
            b'/.amplify/',
            b'.amplify/*',
            b'.amplify/**',
            b'/.amplify/*',
            b'/.amplify/**',
            b'**/.amplify',
            b'**/.amplify/',
            b'.amplify/   ',
        ):
            with self.subTest(line=line):
                self._assert_left_alone(b'/node_modules\n' + line + b'\n')

    def test_leading_whitespace_does_not_count(self):
        # git keeps leading whitespace in a pattern, so these lines do not
        # ignore ./.amplify and the entry is still needed.
        for line in (b'  .amplify/', b'\t/.amplify/'):
            with self.subTest(line=line):
                self._assert_appended(line + b'\n')

    def test_a_negation_of_the_folder_or_inside_it_is_respected(self):
        # The project manages the folder itself; a rule appended after the
        # negation would override it (git cannot re-include a file in an
        # excluded folder).
        for existing in (
            b'!.amplify/\n',
            b'!/.amplify\n',
            b'.amplify/*\n!.amplify/keep\n',
            b'!**/.amplify/manifest.json\n',
        ):
            with self.subTest(existing=existing):
                self._assert_left_alone(existing)

    def test_lines_that_only_mention_the_folder_do_not_count(self):
        self._assert_appended(
            b'# .amplify/\napps/.amplify/\n.amplify-cache/\n!apps/.amplify/x\n'
        )

    def test_a_utf8_bom_does_not_hide_the_first_line(self):
        self._assert_left_alone(b'\xef\xbb\xbf/.amplify/\n')

    def test_non_utf8_content_is_kept_byte_for_byte(self):
        self._assert_appended(b'caf\xe9/\n')

    def test_empty_directory_means_the_current_one(self):
        orig = os.getcwd()
        os.chdir(self._dir)
        self.addCleanup(os.chdir, orig)
        self.assertTrue(ensure_gitignored('', self.ENTRY))
        self.assertEqual(self._read(), b'/.amplify/\n')

    def test_missing_directory_raises_oserror(self):
        with self.assertRaises(OSError):
            ensure_gitignored(os.path.join(self._dir, 'nope'), self.ENTRY)


if __name__ == '__main__':
    unittest.main()
