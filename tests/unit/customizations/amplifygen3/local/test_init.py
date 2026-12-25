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
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from awscli.botocore.loaders import create_loader
from awscli.botocore.model import ServiceModel
from awscli.botocore.validate import validate_parameters
from awscli.customizations.amplifygen3 import _progress
from awscli.customizations.amplifygen3 import framework as framework_mod
from awscli.customizations.amplifygen3.api import SERVICE_NAME
from awscli.customizations.amplifygen3.local import init as init_mod
from awscli.customizations.amplifygen3.local import run as run_mod
from awscli.customizations.amplifygen3.config import (
    AmplifyConfigWriter,
    _strip_jsonc_comments,
    backend_request,
    builds_with_adapter,
)
from awscli.customizations.amplifygen3.framework import (
    adapter_install_commands,
    detect_framework,
    get_build_config,
    pnpm_allow_builds_step,
)
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)
from awscli.customizations.amplifygen3.local import _shared as shared_mod
from awscli.customizations.amplifygen3.local._auth_config import (
    APP_NAME_NOT_SET,
    auth_config_problems,
    auth_config_warnings,
    default_auth_config,
    parse_auth_config_text,
)

# The backend block init writes for a new app named "demo".
_NEW_BACKEND_BLOCK = {
    'auth': {'appName': 'demo', 'emailAndPassword': {'enabled': True}}
}


def _session():
    """A botocore session double for running a leaf through ``_run_main``,
    which registers telemetry handlers and reads config off it."""
    session = MagicMock()
    session.get_config_variable.return_value = None
    return session


class Args:
    def __init__(self, **kwargs):
        self.app = kwargs.get('app')
        self.type = kwargs.get('type')
        self.config = kwargs.get('config', 'amplify.jsonc')
        self.force = kwargs.get('force', False)
        # Default to skipping the SDK install so tests that write a
        # package.json never shell out to a real package manager;
        # TestInstallBackendClient exercises the install path with mocks.
        self.skip_install = kwargs.get('skip_install', True)


class TestInit(unittest.TestCase):
    def setUp(self):
        # JSON mode keeps output deterministic and off the TTY path.
        self.out = Output(json_mode=True)

    def _in_tmp_dir(self):
        """chdir into a fresh temp dir, cleaned up in the right order.

        addCleanup is LIFO: register dir removal first (runs last) and the cwd
        restore second (runs first), so cwd is restored BEFORE the dir is
        removed -- never leaving the process inside a deleted directory (which
        fails on Windows) and not leaking the temp dir.
        """
        cwd = os.getcwd()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, cwd)
        os.chdir(tmp.name)
        return tmp.name

    def _run_in_tmp(self, **kwargs):
        tmpdir = self._in_tmp_dir()
        init_mod.cmd_init(Args(**kwargs), self.out)
        return tmpdir

    def _in_app_dir(self):
        """A fresh temp dir with an app in it (a package.json with no known
        framework), so init writes the npm ``deploy`` block. An empty folder gets
        none: see TestInitWithoutAnApp."""
        tmpdir = self._in_tmp_dir()
        Path('package.json').write_text('{"name": "demo"}')
        return tmpdir

    def _run_in_app_dir(self, **kwargs):
        tmpdir = self._in_app_dir()
        init_mod.cmd_init(Args(**kwargs), self.out)
        return tmpdir

    def _read_config(self, tmpdir):
        # AmplifyConfigWriter.read strips JSONC comments, so this returns only
        # the ACTIVE (uncommented) blocks and proves the file parses.
        return AmplifyConfigWriter(
            os.path.join(tmpdir, 'amplify.jsonc')
        ).read()

    def _raw(self, tmpdir):
        return open(os.path.join(tmpdir, 'amplify.jsonc')).read()

    # --- the frontend port `local run` recorded for this directory ------------

    def _with_recorded_port(self, port):
        """Record `port` as the dev-server port in a fresh temp dir's
        amplify.local.json, as an earlier project's `local run` there would have;
        return the dir and that file."""
        tmpdir = self._in_tmp_dir()
        local_json = Path(tmpdir) / 'amplify.local.json'
        local_json.write_text(json.dumps({'local': {'frontend_port': port}}))
        return tmpdir, local_json

    def test_a_new_project_drops_the_port_recorded_for_its_directory(self):
        # A directory reused for a new project must not hand it the old
        # project's dev-server port (3003 where a fresh project gets 3001).
        _, local_json = self._with_recorded_port(3003)
        init_mod.cmd_init(Args(app='demo', type='fullstack'), self.out)
        self.assertNotIn(
            'frontend_port',
            json.loads(local_json.read_text()).get('local', {}),
        )

    def test_a_rerun_keeps_the_recorded_port(self):
        tmpdir, local_json = self._with_recorded_port(3001)
        Path(tmpdir, 'amplify.jsonc').write_text('{"name": "demo"}')
        init_mod.cmd_init(Args(app='demo', type='fullstack'), self.out)
        self.assertEqual(
            json.loads(local_json.read_text())['local']['frontend_port'], 3001
        )

    def test_a_fullstack_init_gitignores_amplify_local_json(self):
        tmpdir = self._run_in_tmp(app='demo', type='fullstack')
        lines = Path(tmpdir, '.gitignore').read_text().splitlines()
        self.assertIn('/amplify.local.json', lines)
        self.assertIn('.secrets/', lines)

    # --- comment mask: active blocks per --type --------------------------

    def test_default_type_is_frontend_only(self):
        tmpdir = self._run_in_app_dir(app='demo')
        cfg = self._read_config(tmpdir)
        self.assertEqual(cfg['name'], 'demo')
        self.assertIn('deploy', cfg)  # frontend active
        self.assertNotIn('backend', cfg)  # backend commented out
        self.assertIn('production', cfg['env'])

    def test_frontend_only_comments_out_backend(self):
        tmpdir = self._run_in_tmp(app='demo', type='frontend-only')
        raw = self._raw(tmpdir)
        # The full config is always present: backend is there, commented.
        self.assertIn('// "backend": {', raw)
        self.assertNotIn('backend', self._read_config(tmpdir))
        self.assertEqual(
            init_mod._recover_commented_blocks(raw)['backend'],
            _NEW_BACKEND_BLOCK,
        )

    def test_new_backend_block_names_the_app(self):
        """The scaffolded block sets only backend.auth: the default auth
        settings with appName set to the app's name, so users do not see
        "App". See TestDefaultBackendBlockScaffoldsNoSettings for why it sets
        nothing else."""
        tmpdir = self._run_in_tmp(app='demo', type='fullstack')
        self.assertEqual(
            self._read_config(tmpdir)['backend'], _NEW_BACKEND_BLOCK
        )

    def test_new_backend_block_is_the_default_with_the_app_named(self):
        default = parse_auth_config_text(default_auth_config())
        self.assertEqual(
            init_mod._new_backend_block('demo')['auth'],
            {**default, 'appName': 'demo'},
        )

    def test_new_backend_block_is_a_valid_auth_config_that_warns_of_nothing(
        self,
    ):
        tmpdir = self._run_in_tmp(app='demo', type='fullstack')
        auth = self._read_config(tmpdir)['backend']['auth']
        self.assertEqual(auth_config_problems(auth), [])
        self.assertEqual(auth_config_warnings(auth), [])

    def test_new_backend_block_still_asks_create_app_for_a_default_backend(
        self,
    ):
        # backend.auth is per-environment: CreateApp gets only "a backend".
        self.assertEqual(backend_request(_NEW_BACKEND_BLOCK), {})

    def test_a_name_too_short_for_app_name_is_left_out(self):
        # appName takes 3 to 64 characters; an app name may be shorter.
        tmpdir = self._run_in_tmp(app='ab', type='fullstack')
        auth = self._read_config(tmpdir)['backend']['auth']
        self.assertEqual(auth, {'emailAndPassword': {'enabled': True}})
        self.assertEqual(auth_config_warnings(auth), [APP_NAME_NOT_SET])

    def test_an_existing_backend_block_is_kept_as_written(self):
        # An empty block written by an earlier init, active or commented, is
        # the user's config: a re-run does not add backend.auth to it.
        for commented in (False, True):
            with self.subTest(commented=commented):
                self._in_tmp_dir()
                block = '// "backend": {}' if commented else '"backend": {}'
                separator = '' if commented else ','
                with open('amplify.jsonc', 'w', encoding='utf-8') as f:
                    f.write(
                        '{\n  "name": "demo"'
                        + separator
                        + '\n  '
                        + block
                        + '\n}\n'
                    )
                init_mod.cmd_init(Args(type='fullstack'), self.out)
                self.assertEqual(
                    AmplifyConfigWriter('amplify.jsonc').read()['backend'], {}
                )

    def test_edited_commented_backend_block_is_restored_on_rerun(self):
        # A nested block survives the commented-out round trip, including a
        # user's edit made while it was commented. The settings here are the
        # per-environment ones the service reads from the deployed
        # file, which is what a customer actually edits in this block.
        self._in_tmp_dir()
        init_mod.cmd_init(Args(type='frontend-only'), self.out)
        with open('amplify.jsonc', encoding='utf-8') as f:
            raw = f.read()
        edited, count = re.subn(
            r'// "backend": \{.*?\n  // \}',
            '// "backend": {\n'
            '  //   "database": {\n'
            '  //     "maxBackendCapacityUnits": 512\n'
            '  //   }\n'
            '  // }',
            raw,
            flags=re.S,
        )
        self.assertEqual(count, 1)
        with open('amplify.jsonc', 'w', encoding='utf-8') as f:
            f.write(edited)
        init_mod.cmd_init(Args(type='fullstack'), self.out)
        self.assertEqual(
            AmplifyConfigWriter('amplify.jsonc').read()['backend'],
            {'database': {'maxBackendCapacityUnits': 512}},
        )

    def test_fullstack_has_both_active_and_no_commented_blocks(self):
        tmpdir = self._run_in_app_dir(app='demo', type='fullstack')
        cfg = self._read_config(tmpdir)
        self.assertIn('deploy', cfg)
        self.assertIn('backend', cfg)
        # Nothing is commented out for fullstack except the backend's
        # not-yet-supported placeholders.
        raw = self._raw(tmpdir)
        self.assertNotIn('// "deploy"', raw)
        self.assertNotIn('// "backend"', raw)

    def test_a_fullstack_file_is_plain_json_a_tool_can_set_backend_auth_in(
        self,
    ):
        # Tools and test harnesses edit amplify.jsonc as JSON: they parse it, set
        # backend.auth, and write it back. A comment or a commented-out backend
        # in a fullstack file would break every one of them.
        tmpdir = self._run_in_app_dir(app='demo', type='fullstack')
        document = json.loads(self._raw(tmpdir))
        self.assertIsInstance(document['backend'], dict)
        document['backend']['auth'] = {
            'appName': 'Acme Notes',
            'emailAndPassword': {'enabled': True},
        }
        Path(tmpdir, 'amplify.jsonc').write_text(json.dumps(document))
        self.assertEqual(
            self._read_config(tmpdir)['backend']['auth']['appName'],
            'Acme Notes',
        )

    def test_app_name_defaults_to_directory(self):
        tmpdir = self._run_in_tmp()
        cfg = self._read_config(tmpdir)
        self.assertEqual(cfg['name'], os.path.basename(tmpdir))

    # --- switching --type re-applies the mask ----------------------------

    def test_rerun_fullstack_uncomments_backend(self):
        """frontend-only then --type fullstack leaves both blocks active."""
        tmpdir = self._in_app_dir()
        init_mod.cmd_init(Args(type='frontend-only'), self.out)
        self.assertNotIn(
            'backend', AmplifyConfigWriter('amplify.jsonc').read()
        )
        init_mod.cmd_init(Args(type='fullstack'), self.out)
        cfg = AmplifyConfigWriter('amplify.jsonc').read()
        self.assertIn('backend', cfg)
        self.assertIn('deploy', cfg)
        self.assertTrue(os.path.isdir(os.path.join(tmpdir, 'migrations')))

    # --- local backend scaffold ------------------------------------------

    def test_fullstack_scaffolds_local_backend(self):
        tmpdir = self._run_in_tmp(app='demo', type='fullstack')
        for name in ('migrations', '.secrets'):
            self.assertTrue(
                os.path.isdir(os.path.join(tmpdir, name)), f'{name} missing'
            )
        # amplify.jsonc is the project's one config file.
        self.assertEqual(
            sorted(
                f
                for f in os.listdir(tmpdir)
                if f.endswith(('.jsonc', '.yaml'))
            ),
            ['amplify.jsonc'],
        )
        self.assertTrue(
            os.path.isfile(os.path.join(tmpdir, 'amplify.local.json'))
        )
        self.assertTrue(
            os.path.isfile(os.path.join(tmpdir, '.secrets', 'db_password'))
        )

    def test_backend_next_step_points_at_migrations(self):
        # 'local run' / 'local reset' replay migrations/; nothing reads schema/.
        self._in_tmp_dir()
        with patch.object(self.out, 'success') as success:
            init_mod.cmd_init(Args(app='demo', type='fullstack'), self.out)
        next_steps = success.call_args.kwargs['next_steps']
        self.assertIn('Add SQL files to migrations/', next_steps)
        self.assertNotIn('Add SQL files to schema/', next_steps)

    def test_scaffold_creates_no_directory_nothing_reads(self):
        # No command, local or cloud, reads schema/ or snapshots/: an empty
        # schema/ only invites SQL that never runs.
        tmpdir = self._run_in_tmp(app='demo', type='fullstack')
        for name in ('schema', 'snapshots'):
            self.assertFalse(
                os.path.exists(os.path.join(tmpdir, name)),
                f'{name}/ was scaffolded',
            )

    def test_rerun_keeps_an_existing_schema_directory(self):
        # Dropping the dirs from the scaffold never deletes a user's files.
        tmpdir = self._in_tmp_dir()
        os.makedirs('schema')
        with open(os.path.join('schema', 'notes.sql'), 'w') as f:
            f.write('-- mine\n')
        init_mod.cmd_init(Args(app='demo', type='fullstack'), self.out)
        self.assertTrue(
            os.path.isfile(os.path.join(tmpdir, 'schema', 'notes.sql'))
        )

    def test_description_names_only_the_scaffolded_directories(self):
        description = init_mod.LocalInitCommand.DESCRIPTION
        self.assertIn('migrations/', description)
        self.assertNotIn('schema/', description)
        self.assertNotIn('snapshots/', description)

    def test_frontend_only_does_not_scaffold_backend(self):
        tmpdir = self._run_in_tmp(app='demo', type='frontend-only')
        self.assertFalse(os.path.exists(os.path.join(tmpdir, 'migrations')))
        self.assertFalse(
            os.path.exists(os.path.join(tmpdir, 'amplify.local.json'))
        )

    # --- existing-file handling ------------------------------------------

    def test_existing_name_preserved_when_app_omitted(self):
        self._in_app_dir()
        with open('amplify.jsonc', 'w') as f:
            f.write('{"name": "preexisting"}\n')
        init_mod.cmd_init(Args(type='frontend-only'), self.out)
        cfg = AmplifyConfigWriter('amplify.jsonc').read()
        self.assertEqual(cfg['name'], 'preexisting')
        self.assertIn('deploy', cfg)

    def test_explicit_app_overrides_existing_name(self):
        self._in_tmp_dir()
        with open('amplify.jsonc', 'w') as f:
            f.write('{"name": "preexisting"}\n')
        init_mod.cmd_init(Args(app='demo', type='frontend-only'), self.out)
        self.assertEqual(
            AmplifyConfigWriter('amplify.jsonc').read()['name'], 'demo'
        )

    def test_active_block_edits_survive_rerun(self):
        """A user edit to an ACTIVE block is preserved across a re-run."""
        tmpdir = self._run_in_app_dir(app='demo', type='frontend-only')
        writer = AmplifyConfigWriter(os.path.join(tmpdir, 'amplify.jsonc'))
        cfg = writer.read()
        cfg['deploy']['build'] = 'custom build'
        writer.write(cfg)
        init_mod.cmd_init(Args(app='demo', type='fullstack'), self.out)
        self.assertEqual(
            self._read_config(tmpdir)['deploy']['build'], 'custom build'
        )

    def test_nested_config_scaffolds_alongside_config(self):
        """--config subdir/amplify.jsonc keeps the config and its backend
        scaffold in the same directory."""
        tmpdir = self._in_tmp_dir()
        init_mod.cmd_init(
            Args(app='demo', type='fullstack', config='subdir/amplify.jsonc'),
            self.out,
        )
        sub = os.path.join(tmpdir, 'subdir')
        self.assertTrue(os.path.isfile(os.path.join(sub, 'amplify.jsonc')))
        self.assertTrue(os.path.isdir(os.path.join(sub, 'migrations')))
        self.assertTrue(
            os.path.isfile(os.path.join(sub, 'amplify.local.json'))
        )
        # The backend scaffold must NOT land in the cwd.
        self.assertFalse(os.path.exists(os.path.join(tmpdir, 'migrations')))

    def test_rerun_with_new_app_name_keeps_the_stack_name(self):
        """A re-run with a different --app rewrites amplify.jsonc's name and keeps
        amplify.local.json as it is: another stack name would leave the stack and
        its database behind."""
        tmpdir = self._run_in_tmp(app='demo', type='fullstack')
        local_config = os.path.join(tmpdir, 'amplify.local.json')
        with open(local_config, 'w') as f:
            f.write('{"project": {"name": "demo"}, "note": "keep me"}\n')

        init_mod.cmd_init(Args(app='renamed', type='fullstack'), self.out)
        self.assertEqual(self._read_config(tmpdir)['name'], 'renamed')
        data = json.load(open(local_config))
        self.assertEqual(data['project']['name'], 'demo')
        self.assertEqual(data['note'], 'keep me')

    def test_malformed_existing_config_reports_clean_error(self):
        """A malformed pre-existing amplify.jsonc yields a clean error (exit 1),
        not a traceback; --force recovers by rewriting it."""
        tmpdir = self._in_tmp_dir()
        Path('package.json').write_text('{"name": "demo"}')
        with open('amplify.jsonc', 'w') as f:
            f.write('{ this is not json ')
        rc = init_mod.LocalInitCommand(_session())._run_main(
            Args(type='frontend-only'), None
        )
        self.assertEqual(rc, 253)
        # --force overwrites the malformed file instead of failing.
        init_mod.cmd_init(Args(type='frontend-only', force=True), self.out)
        self.assertIn('deploy', self._read_config(tmpdir))

    def _capture_warnings(self):
        warnings = []
        self.out.warn = warnings.append
        return warnings

    def test_bare_rerun_warns_when_backend_commented_out(self):
        self._run_in_tmp(app='demo', type='fullstack')
        warnings = self._capture_warnings()
        init_mod.cmd_init(Args(), self.out)
        self.assertTrue(
            any('--type fullstack' in w for w in warnings), warnings
        )

    def test_force_without_type_warns_when_backend_commented_out(self):
        """--force discards the existing file, but must still warn that it
        is commenting out an active backend."""
        tmpdir = self._run_in_tmp(app='demo', type='fullstack')
        warnings = self._capture_warnings()
        init_mod.cmd_init(Args(force=True), self.out)
        self.assertNotIn('backend', self._read_config(tmpdir))
        self.assertTrue(
            any('--force --type fullstack' in w for w in warnings), warnings
        )

    def test_force_with_type_does_not_warn(self):
        self._run_in_tmp(app='demo', type='fullstack')
        warnings = self._capture_warnings()
        init_mod.cmd_init(Args(type='frontend-only', force=True), self.out)
        self.assertFalse(any('backend block' in w for w in warnings), warnings)

    def test_force_without_type_on_frontend_only_does_not_warn(self):
        self._run_in_tmp(app='demo', type='frontend-only')
        warnings = self._capture_warnings()
        init_mod.cmd_init(Args(force=True), self.out)
        self.assertFalse(any('backend block' in w for w in warnings), warnings)

    def test_force_on_malformed_config_without_type_does_not_fail(self):
        tmpdir = self._in_app_dir()
        with open('amplify.jsonc', 'w') as f:
            f.write('{ "backend": {} ')
        warnings = self._capture_warnings()
        init_mod.cmd_init(Args(force=True), self.out)
        self.assertIn('deploy', self._read_config(tmpdir))
        self.assertFalse(any('backend block' in w for w in warnings), warnings)

    def test_invalid_type_reports_structured_error_naming_valid_types(self):
        """A bad --type is rejected in cmd_init (not via argparse choices) with a
        structured error whose resolution names all valid types, so an agent can
        self-correct without reading help. Exit 1, no config written."""
        tmpdir = self._in_tmp_dir()
        captured = {}
        out = Output(json_mode=True)
        out.error = (  # capture the structured error instead of printing it
            lambda kind, message, resolution=None: (
                captured.update(
                    kind=kind, message=message, resolution=resolution
                )
                or (_ for _ in ()).throw(LocalCommandExit(1))
            )
        )
        rc = init_mod.LocalInitCommand(_session())._run_main(
            Args(type='nope'), None
        )
        # _run_main uses its own Output, so assert the observable outcome (rc)
        # here and the payload via the injected out below.
        self.assertEqual(rc, 252)
        with self.assertRaises(LocalCommandExit):
            init_mod.cmd_init(Args(type='nope'), out)
        self.assertEqual(captured['kind'], 'invalid_type')
        for t in init_mod.PROJECT_TYPES:
            self.assertIn(t, captured['resolution'])
        # No amplify.jsonc written on rejection.
        self.assertFalse(os.path.exists(os.path.join(tmpdir, 'amplify.jsonc')))

    def test_force_overwrites_scaffold_files(self):
        """--force rewrites amplify.local.json from defaults, under the stack name it
        records: another name would leave the stack and its database behind."""
        tmpdir = self._run_in_tmp(app='demo', type='fullstack')
        local_config = os.path.join(tmpdir, 'amplify.local.json')
        with open(local_config, 'w') as f:
            f.write(
                '{"project": {"name": "EDITED"}, "local": {"port": 3005}}\n'
            )

        init_mod.cmd_init(
            Args(app='demo', type='fullstack', force=True), self.out
        )
        self.assertEqual(
            json.load(open(local_config)), {'project': {'name': 'EDITED'}}
        )

    def test_force_discards_amplify_jsonc_edits(self):
        """Without --force, a re-run keeps the name and a backend.auth
        setting. With --force both are lost, and the name becomes the
        folder's. The --force help says so."""
        tmpdir = self._run_in_app_dir(app='custom-name', type='fullstack')
        writer = AmplifyConfigWriter(os.path.join(tmpdir, 'amplify.jsonc'))
        cfg = writer.read()
        cfg['backend']['auth'] = {'emailAndPassword': {'enabled': True}}
        writer.write(cfg)

        init_mod.cmd_init(Args(type='fullstack'), self.out)
        kept = self._read_config(tmpdir)
        self.assertEqual(kept['name'], 'custom-name')
        self.assertIn('auth', kept['backend'])

        init_mod.cmd_init(Args(type='fullstack', force=True), self.out)
        forced = self._read_config(tmpdir)
        self.assertEqual(
            forced['name'], os.path.basename(os.path.realpath(tmpdir))
        )
        # The edited auth is gone: the block is a new app's again.
        self.assertEqual(
            forced['backend']['auth'],
            {'appName': forced['name'], 'emailAndPassword': {'enabled': True}},
        )

    def test_stack_name_is_docker_sanitized(self):
        """amplify.local.json project.name is sanitized to Docker's charset (matching
        `local run`), even though amplify.jsonc keeps the raw app name."""
        tmpdir = self._run_in_tmp(app='My App', type='fullstack')
        self.assertEqual(self._read_config(tmpdir)['name'], 'My App')
        local_config = json.load(
            open(os.path.join(tmpdir, 'amplify.local.json'))
        )
        self.assertRegex(
            local_config['project']['name'], r'^My-App-[0-9a-f]{6}$'
        )

    def test_stack_name_keeps_accented_letters_base_letter(self):
        """An accented app name keeps its base letters in the Docker-safe name,
        as migration file slugs do."""
        tmpdir = self._run_in_tmp(app='Café crème', type='fullstack')
        local_config = json.load(
            open(os.path.join(tmpdir, 'amplify.local.json'))
        )
        self.assertRegex(
            local_config['project']['name'], r'^Cafe-creme-[0-9a-f]{6}$'
        )

    def test_malformed_local_json_left_unchanged_with_warning(self):
        """A malformed existing amplify.local.json is left untouched (not silently
        clobbered) on a non-force re-run."""
        tmpdir = self._run_in_tmp(app='demo', type='fullstack')
        local_config = os.path.join(tmpdir, 'amplify.local.json')
        with open(local_config, 'w') as f:
            f.write('{ not valid json ')
        before = open(local_config).read()
        init_mod.cmd_init(Args(app='demo', type='fullstack'), self.out)
        self.assertEqual(open(local_config).read(), before)

    # --- deploy re-detection: placeholder vs. hand edit --------------------

    def test_rerun_regenerates_placeholder_when_framework_added(self):
        """Init in a no-framework dir writes the default npm placeholder; once
        a framework appears, a re-run re-detects and regenerates the deploy
        block (with a warning) instead of pinning the stale placeholder."""
        tmpdir = self._in_app_dir()

        # An app with no known framework: the default npm placeholder.
        init_mod.cmd_init(Args(app='demo', type='frontend-only'), self.out)
        self.assertEqual(
            self._read_config(tmpdir)['deploy'],
            {
                'install': 'npm install',
                'build': 'npm run build',
                'output_directory': 'dist',
            },
        )

        # Frontend code shows up after the fact.
        with open('package.json', 'w') as f:
            f.write('{"name": "web", "dependencies": {"next": "14.0.0"}}')

        warnings = []
        out = type(
            'O',
            (),
            {
                'warn': lambda self, m: warnings.append(m),
                'success': lambda self, *a, **k: None,
                'error': lambda self, *a, **k: (_ for _ in ()).throw(
                    AssertionError(f'unexpected error: {a} {k}')
                ),
            },
        )()
        init_mod.cmd_init(Args(app='demo', type='frontend-only'), out)

        # The Next.js/OpenNext build commands replace the placeholder.
        self.assertEqual(
            self._read_config(tmpdir)['deploy'],
            {
                'install': 'npm install',
                'build': 'npx @aws-amplifygen3/adapter-nextjs',
                'output_directory': '.amplify',
            },
        )
        self.assertTrue(any('deploy' in w for w in warnings), warnings)

    def test_rerun_preserves_hand_edited_deploy(self):
        """A deploy block the user hand-edited (matching none of init's
        generatable shapes) is preserved even when a framework is detectable,
        and no regeneration warning is emitted."""
        tmpdir = self._in_tmp_dir()

        custom = {
            'install': 'pnpm install',
            'build': 'pnpm build',
            'output_directory': 'out',
        }
        with open('amplify.jsonc', 'w') as f:
            json.dump({'name': 'demo', 'deploy': custom}, f)
        # A detectable framework is present, but the block was hand-edited.
        with open('package.json', 'w') as f:
            f.write('{"name": "web", "dependencies": {"next": "14.0.0"}}')

        warnings = []
        out = type(
            'O',
            (),
            {
                'warn': lambda self, m: warnings.append(m),
                'success': lambda self, *a, **k: None,
                'error': lambda self, *a, **k: (_ for _ in ()).throw(
                    AssertionError(f'unexpected error: {a} {k}')
                ),
            },
        )()
        init_mod.cmd_init(Args(app='demo', type='frontend-only'), out)

        self.assertEqual(self._read_config(tmpdir)['deploy'], custom)
        self.assertFalse(warnings, warnings)

    def test_generatable_deploys_covers_defaults_and_frameworks(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tmpdir = tmp.name
        # Signatures ignore the install command (see _deploy_signature): the
        # empty-dir default and the Next.js/OpenNext config are both present.
        blocks = init_mod._generatable_deploys(tmpdir)
        self.assertIn(
            {'build': 'npm run build', 'output_directory': 'dist'}, blocks
        )
        self.assertIn(
            {
                'build': 'npx @aws-amplifygen3/adapter-nextjs',
                'output_directory': '.amplify',
            },
            blocks,
        )
        # install is not part of a signature.
        self.assertFalse(any('install' in b for b in blocks), blocks)

    def test_generatable_deploys_covers_static_framework_builds(self):
        # A static Next.js or Nuxt block an earlier init wrote is regenerated
        # once the app needs a server, not kept as a hand edit.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        blocks = init_mod._generatable_deploys(tmp.name)
        self.assertIn(
            {'build': 'npm run build', 'output_directory': 'out'}, blocks
        )
        self.assertIn(
            {
                'build': 'npm run generate',
                'output_directory': '.output/public',
            },
            blocks,
        )

    def test_a_static_block_in_a_custom_folder_is_regenerated(self):
        # init wrote dist's replacement, site, for a static Astro app. Once
        # the app gets an adapter, the block is init's own and goes stale,
        # so a re-run regenerates it rather than keeping it as a hand edit.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = os.path.join(tmp.name, 'astro.config.mjs')
        with open(os.path.join(tmp.name, 'package.json'), 'w') as f:
            json.dump({'dependencies': {'astro': '^5.0.0'}}, f)
        with open(config, 'w') as f:
            f.write("export default defineConfig({ outDir: 'site' });\n")
        static_block = init_mod._resolve_frontend_deploy(tmp.name)
        self.assertEqual(static_block['output_directory'], 'site')
        with open(config, 'w') as f:
            f.write(
                "import node from '@astrojs/node';\n"
                "export default defineConfig({ outDir: 'site', "
                "adapter: node() });\n"
            )
        warnings = []
        out = type('O', (), {'warn': lambda self, m: warnings.append(m)})()
        resolved = init_mod._resolve_deploy_block(
            {'deploy': static_block}, {}, tmp.name, out
        )
        self.assertEqual(resolved['output_directory'], '.amplify')
        self.assertTrue(
            any('Regenerating' in warning for warning in warnings), warnings
        )

    def test_a_static_next_app_gets_its_own_build(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with open(os.path.join(tmp.name, 'package.json'), 'w') as f:
            json.dump({'dependencies': {'next': '^16.0.0'}}, f)
        with open(os.path.join(tmp.name, 'next.config.js'), 'w') as f:
            f.write("module.exports = { output: 'export' }\n")
        self.assertEqual(
            init_mod._resolve_frontend_deploy(tmp.name),
            {
                'install': 'npm install',
                'build': 'npm run build',
                'output_directory': 'out',
            },
        )

    def test_resolve_deploy_block_prefers_prior_user_edit(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tmpdir = tmp.name
        custom = {
            'install': 'pnpm install',
            'build': 'pnpm build',
            'output_directory': 'out',
        }
        out = type('O', (), {'warn': lambda self, m: None})()
        self.assertEqual(
            init_mod._resolve_deploy_block(
                {'deploy': custom}, {}, tmpdir, out
            ),
            custom,
        )

    def test_resolve_deploy_block_regenerates_placeholder_despite_install(
        self,
    ):
        """A placeholder whose install differs from what init would produce now
        (a lockfile appeared/vanished between runs) is still recognized as
        init-generated by signature and regenerated when a framework is
        detected."""
        self._in_tmp_dir()
        # Framework present + a lockfile -> init would now resolve 'npm ci'.
        with open('package.json', 'w') as f:
            f.write('{"name": "web", "dependencies": {"next": "14.0.0"}}')
        with open('package-lock.json', 'w') as f:
            f.write('{}')
        # Prior placeholder used 'npm install' (no lockfile at the time).
        prior = {
            'install': 'npm install',
            'build': 'npm run build',
            'output_directory': 'dist',
        }
        out = type('O', (), {'warn': lambda self, m: None})()
        self.assertEqual(
            init_mod._resolve_deploy_block({'deploy': prior}, {}, '.', out),
            {
                'install': 'npm ci',
                'build': 'npx @aws-amplifygen3/adapter-nextjs',
                'output_directory': '.amplify',
            },
        )


class TestInitHelpText(unittest.TestCase):
    """The --app and --force help say what cmd_init does with an existing
    amplify.jsonc (TestInit: test_existing_name_preserved_when_app_omitted,
    test_nested_config_scaffolds_alongside_config,
    test_force_discards_amplify_jsonc_edits)."""

    def _help(self, name):
        entry = next(
            e for e in init_mod.LocalInitCommand.ARG_TABLE if e['name'] == name
        )
        return ' '.join(entry['help_text'].split())

    def test_app_help_names_the_name_amplify_jsonc_already_has(self):
        text = self._help('app')
        self.assertNotIn(
            'default: the current directory name',
            text,
            '--app help says the name defaults to the folder name, but a '
            're-run keeps the name already in amplify.jsonc',
        )
        self.assertIn('name already in amplify.jsonc', text)
        self.assertIn('folder that holds the config file', text)

    def test_force_help_says_amplify_jsonc_edits_are_lost(self):
        text = self._help('force')
        self.assertNotIn(
            'always rewritten to reflect the selected --type',
            text,
            '--force help says only the --type mask changes, but --force '
            'rewrites amplify.jsonc and drops its edits',
        )
        self.assertIn('amplify.jsonc', text)
        self.assertIn('backend.auth', text)
        self.assertIn('amplify.local.json', text)


class TestInitWithoutAnApp(unittest.TestCase):
    """An empty folder (no package.json, no index.html) has nothing for the npm build
    to run on, so init writes no ``deploy`` block and warns that deploy fails."""

    WARNING = (
        "This folder has no app (no package.json or index.html), so "
        "'aws amplifygen3 deploy' will fail until you add one and run "
        "'aws amplifygen3 local init' again."
    )

    def _init(self, files=(), config=None, **kwargs):
        cwd = os.getcwd()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, cwd)
        os.chdir(tmp.name)
        for name in files:
            Path(name).write_text(
                '{"name": "demo"}' if name == 'package.json' else 'x'
            )
        if config is not None:
            Path('amplify.jsonc').write_text(json.dumps(config))
        stdout, stderr = io.StringIO(), io.StringIO()
        out = Output(json_mode=True)
        warnings = []
        out.warn = warnings.append
        with redirect_stdout(stdout), redirect_stderr(stderr):
            init_mod.cmd_init(Args(app='demo', **kwargs), out)
        result = json.loads(stdout.getvalue().splitlines()[-1])
        return (
            result,
            Path('amplify.jsonc').read_text(),
            AmplifyConfigWriter('amplify.jsonc').read(),
            warnings,
        )

    def test_an_empty_folder_gets_no_deploy_block_and_one_warning(self):
        for app_type in ('frontend-only', 'fullstack'):
            with self.subTest(type=app_type):
                _, raw, config, warnings = self._init(type=app_type)
                self.assertNotIn('deploy', config)
                self.assertNotIn('"deploy"', raw)  # not even commented out
                self.assertEqual(warnings, [self.WARNING])

    def test_next_steps_do_not_suggest_a_deploy_that_would_fail(self):
        result, _, _, _ = self._init(type='fullstack')
        self.assertEqual(
            result['next_steps'],
            ['Add SQL files to migrations/', 'aws amplifygen3 local run'],
        )

    def test_a_folder_with_an_app_or_a_site_is_not_warned_about(self):
        for files in (('package.json',), ('index.html',)):
            with self.subTest(files=files):
                _, _, _, warnings = self._init(files=files)
                self.assertEqual(warnings, [])

    def test_adding_an_app_and_running_init_again_writes_the_block(self):
        self._init(type='fullstack')
        Path('package.json').write_text('{"name": "demo"}')
        out = Output(json_mode=True)
        warnings = []
        out.warn = warnings.append
        with redirect_stdout(io.StringIO()):
            init_mod.cmd_init(Args(app='demo', type='fullstack'), out)
        self.assertEqual(
            AmplifyConfigWriter('amplify.jsonc').read()['deploy'],
            {
                'install': 'npm install',
                'build': 'npm run build',
                'output_directory': 'dist',
            },
        )
        self.assertEqual(warnings, [])

    def test_a_block_an_earlier_init_wrote_is_removed_with_the_warning(self):
        prior = {
            'name': 'demo',
            'deploy': {
                'install': 'npm install',
                'build': 'npm run build',
                'output_directory': 'dist',
            },
        }
        _, _, config, warnings = self._init(config=prior)
        self.assertNotIn('deploy', config)
        self.assertEqual(len(warnings), 2, warnings)
        self.assertIn('this folder has no app', warnings[0])
        self.assertNotIn('static site', warnings[0])
        self.assertEqual(warnings[1], self.WARNING)

    def test_a_hand_written_block_is_kept_without_the_warning(self):
        custom = {
            'install': 'pnpm install',
            'build': 'pnpm build',
            'output_directory': 'out',
        }
        _, _, config, warnings = self._init(
            config={'name': 'demo', 'deploy': custom}
        )
        self.assertEqual(config['deploy'], custom)
        self.assertEqual(warnings, [])


class TestInitStaticSite(unittest.TestCase):
    """An index.html and no package.json is a static site: nothing to build.
    Without a backend init writes no deploy block and its next steps deploy
    public/ with --prebuilt; with one (a --prebuilt upload carries no migrations)
    it writes a no-op build of public/ for a source deploy."""

    def _init(self, files=(), config=None, **kwargs):
        cwd = os.getcwd()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, cwd)
        os.chdir(tmp.name)
        for name in ('index.html',) + tuple(files):
            Path(name).write_text('x')
        if config is not None:
            Path('amplify.jsonc').write_text(json.dumps(config))
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            init_mod.cmd_init(
                Args(app='site', **kwargs), Output(json_mode=True)
            )
        result = json.loads(stdout.getvalue().splitlines()[-1])
        raw = Path('amplify.jsonc').read_text()
        return (
            result,
            raw,
            AmplifyConfigWriter('amplify.jsonc').read(),
            stdout.getvalue(),
        )

    def test_a_frontend_static_site_gets_no_deploy_block_and_a_prebuilt_step(
        self,
    ):
        result, raw, config, _ = self._init()
        self.assertNotIn('deploy', config)
        self.assertNotIn('"deploy"', raw)  # not even commented out
        self.assertEqual(
            result['next_steps'][-1],
            'aws amplifygen3 deploy --prebuilt public',
        )

    def test_a_fullstack_static_site_gets_a_no_op_build_of_public(self):
        # A --prebuilt upload carries no migrations, so a backend app deploys
        # from source: nothing to install or build, and only public/ published.
        result, _, config, _ = self._init(type='fullstack')
        self.assertEqual(
            config['deploy'],
            {'install': 'true', 'build': 'true', 'output_directory': 'public'},
        )
        self.assertIn('backend', config)
        self.assertEqual(result['next_steps'][-1], 'aws amplifygen3 deploy')
        self.assertIn(
            'Put the files the site serves in public/ (only that folder is published)',
            result['next_steps'],
        )

    def test_a_site_moved_into_public_is_still_a_static_site(self):
        cwd = os.getcwd()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, cwd)
        os.chdir(tmp.name)
        os.mkdir('public')
        Path('public/index.html').write_text('x')
        stdout = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
            init_mod.cmd_init(Args(app='site'), Output(json_mode=True))
        self.assertNotIn('deploy', AmplifyConfigWriter('amplify.jsonc').read())
        result = json.loads(stdout.getvalue().splitlines()[-1])
        self.assertEqual(
            result['next_steps'][-1],
            'aws amplifygen3 deploy --prebuilt public',
        )

    def test_a_config_in_a_subdirectory_is_deployed_from_there(self):
        cwd = os.getcwd()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, cwd)
        os.chdir(tmp.name)
        os.mkdir('site')
        Path('site/index.html').write_text('x')
        for kind, last in (
            (None, 'cd site && aws amplifygen3 deploy --prebuilt public'),
            ('fullstack', 'cd site && aws amplifygen3 deploy'),
        ):
            stdout = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
                init_mod.cmd_init(
                    Args(
                        app='site',
                        type=kind,
                        config='site/amplify.jsonc',
                        force=True,
                    ),
                    Output(json_mode=True),
                )
            steps = json.loads(stdout.getvalue().splitlines()[-1])[
                'next_steps'
            ]
            self.assertEqual(steps[-1], last)
            if kind == 'fullstack':
                self.assertIn('cd site && aws amplifygen3 local run', steps)

    def test_a_rerun_removes_the_npm_block_an_earlier_init_wrote(self):
        prior = {
            'name': 'site',
            'deploy': {
                'install': 'npm install',
                'build': 'npm run build',
                'output_directory': 'dist',
            },
        }
        _, _, config, stdout = self._init(config=prior)
        self.assertNotIn('deploy', config)
        self.assertIn('Removing the', stdout)

    def test_a_hand_edited_install_on_the_no_op_build_is_kept(self):
        prior = {
            'name': 'site',
            'backend': {},
            'deploy': {
                'install': 'pip install x',
                'build': 'true',
                'output_directory': 'public',
            },
        }
        _, _, config, _ = self._init(config=prior, type='fullstack')
        self.assertEqual(config['deploy']['install'], 'pip install x')

    def test_turning_off_the_backend_drops_the_no_op_build(self):
        prior = {
            'name': 'site',
            'backend': {},
            'deploy': {
                'install': 'true',
                'build': 'true',
                'output_directory': 'public',
            },
        }
        result, _, config, stdout = self._init(
            config=prior, type='frontend-only'
        )
        self.assertNotIn('deploy', config)
        self.assertIn('Removing the', stdout)
        self.assertEqual(
            result['next_steps'][-1],
            'aws amplifygen3 deploy --prebuilt public',
        )

    def test_a_hand_written_deploy_block_is_kept(self):
        prior = {
            'name': 'site',
            'deploy': {
                'install': 'true',
                'build': 'true',
                'output_directory': 'site',
            },
        }
        result, _, config, _ = self._init(config=prior)
        self.assertEqual(config['deploy']['output_directory'], 'site')
        self.assertEqual(result['next_steps'][-1], 'aws amplifygen3 deploy')

    def test_an_index_html_beside_a_package_json_keeps_its_build(self):
        _, _, config, _ = self._init(files=('package.json',))
        self.assertIn('deploy', config)


class TestInitNamesTheAgentSkill(unittest.TestCase):
    """init sets an app up, so a terminal names the agent skill after the
    next steps, in a block of its own; JSON stays as it was."""

    def _init(self, json_mode, **kwargs):
        cwd = os.getcwd()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, cwd)
        os.chdir(tmp.name)
        Path('index.html').write_text('x')
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            init_mod.cmd_init(
                Args(app='site', **kwargs), Output(json_mode=json_mode)
            )
        self.stderr = stderr.getvalue()
        return stdout.getvalue()

    def test_a_terminal_ends_with_the_agent_skill(self):
        for app_type in (None, 'fullstack'):
            with self.subTest(type=app_type):
                stdout = self._init(json_mode=False, type=app_type)
                self.assertTrue(
                    stdout.endswith(
                        '\n\nUsing an AI coding agent? Install the Amplify '
                        'Gen 3 skill so the agent knows the Gen 3 commands '
                        'and config:\n'
                        '  aws agent-toolkit add-skill '
                        '--skill-name aws-amplify\n'
                    ),
                    stdout,
                )

    def test_json_leaves_it_out_and_an_agent_reads_it_on_stderr(self):
        # An agent reads init off a pipe, so it gets JSON: the document is
        # what it was, and the tip is on stderr.
        for app_type in (None, 'fullstack'):
            with self.subTest(type=app_type):
                result = json.loads(self._init(json_mode=True, type=app_type))
                self.assertFalse(
                    any(
                        'agent-toolkit' in step
                        for step in result['next_steps']
                    )
                )
                self.assertTrue(
                    self.stderr.endswith(
                        '  aws agent-toolkit add-skill '
                        '--skill-name aws-amplify\n'
                    ),
                    self.stderr,
                )


class TestInstallBackendClient(unittest.TestCase):
    """``init`` installs the backend client SDK into a backend npm project."""

    def setUp(self):
        self.out = Output(json_mode=True, defer_warnings=True)
        cwd = os.getcwd()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, cwd)
        os.chdir(tmp.name)
        self.tmpdir = tmp.name
        which = patch.object(
            init_mod.shutil, 'which', side_effect=lambda c: f'/bin/{c}'
        )
        self.which = which.start()
        self.addCleanup(which.stop)
        # Patched at ``_run_install`` rather than at ``subprocess``: these
        # tests are about WHICH command init installs with, and the argv is
        # still its first argument. How that command is run, and the
        # progress shown while it runs, is ``TestRunInstall``'s subject.
        run = patch.object(init_mod, '_run_install')
        self.run = run.start()
        self.addCleanup(run.stop)
        self.run.return_value.returncode = 0
        # The registry probe has its own tests (TestUnreachableRegistry).
        probe = patch.object(
            init_mod, '_unreachable_registry', return_value=None
        )
        self.probe = probe.start()
        self.addCleanup(probe.stop)
        # So has the npm fetch probe (TestNpmFetchError).
        fetch_probe = patch.object(
            init_mod, '_npm_fetch_error', return_value=None
        )
        self.fetch_probe = fetch_probe.start()
        self.addCleanup(fetch_probe.stop)

    def _package_json(self, deps=None):
        with open('package.json', 'w') as f:
            json.dump({'name': 'web', 'dependencies': deps or {}}, f)

    def _fresh_project(self):
        """Move to a new empty project with a new Output and fresh mocks,
        for a test that runs init once per case."""
        os.chdir(tempfile.mkdtemp(dir=self.tmpdir))
        self.out = Output(json_mode=True, defer_warnings=True)
        self.run.reset_mock()
        self.fetch_probe.reset_mock()

    def _all_but_db_js(self):
        return {
            p: '^1.0.0'
            for p in init_mod.BACKEND_CLIENT_PACKAGES
            if p != '@aws-amplifygen3/db-js'
        }

    def _init(self, **kwargs):
        """Run init; return its JSON success payload."""
        kwargs.setdefault('skip_install', False)
        with patch('builtins.print') as printed:
            init_mod.cmd_init(Args(app='demo', **kwargs), self.out)
        return json.loads(printed.call_args[0][0])

    def test_fullstack_installs_both_packages_in_one_command(self):
        self._package_json()
        self._init(type='fullstack')
        self.run.assert_called_once()
        argv = self.run.call_args[0][0]
        self.assertEqual(
            argv,
            ['/bin/npm', 'install', *init_mod.BACKEND_CLIENT_PACKAGES],
        )
        self.assertEqual(self.run.call_args[1]['cwd'], '.')

    def test_installs_every_sdk_package_app_code_imports(self):
        # auth-js and postgrest-js are imported directly (auth-js/server,
        # PostgrestClient), so they must be declared, not left transitive.
        self.assertEqual(
            set(init_mod.BACKEND_CLIENT_PACKAGES),
            {
                '@aws-amplifygen3/backend-client-js',
                '@aws-amplifygen3/auth-js',
                '@aws-amplifygen3/postgrest-js',
                '@aws-amplifygen3/db-js',
            },
        )

    def test_frontend_only_does_not_install(self):
        self._package_json()
        self._init(type='frontend-only')
        self.run.assert_not_called()

    def test_skip_install_does_not_install(self):
        self._package_json()
        self._init(type='fullstack', skip_install=True)
        self.run.assert_not_called()

    def test_no_package_json_does_not_install(self):
        self._init(type='fullstack')
        self.run.assert_not_called()

    def test_only_missing_packages_are_installed(self):
        self._package_json(self._all_but_db_js())
        payload = self._init(type='fullstack')
        argv = self.run.call_args[0][0]
        self.assertEqual(
            argv, ['/bin/npm', 'install', '@aws-amplifygen3/db-js']
        )
        self.assertEqual(
            payload['data']['client_sdk'],
            'installed @aws-amplifygen3/db-js',
        )

    def test_all_present_does_not_install(self):
        self._package_json(
            {p: '^1.0.0' for p in init_mod.BACKEND_CLIENT_PACKAGES}
        )
        self._init(type='fullstack')
        self.run.assert_not_called()

    def test_uses_lock_file_package_manager(self):
        self._package_json()
        open('pnpm-lock.yaml', 'w').close()
        self._init(type='fullstack')
        self.assertEqual(self.run.call_args[0][0][:2], ['/bin/pnpm', 'add'])

    def test_install_failure_is_a_warning_with_manual_command(self):
        self._package_json()
        self.run.return_value.returncode = 1
        self.run.return_value.stderr = (
            'npm ERR! code E404\nnpm ERR! 404 Not Found - GET x\n'
            'npm ERR! A complete log of this run can be found in: y.log\n'
        )
        self.run.return_value.stdout = ''
        payload = self._init(type='fullstack')
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['data']['client_sdk'], 'not installed')
        self.assertIn(
            '(code E404; 404 Not Found - GET x)', payload['warnings'][0]
        )
        manual = 'npm install ' + ' '.join(init_mod.BACKEND_CLIENT_PACKAGES)
        self.assertIn(manual, payload['next_steps'])
        # The config and scaffold are still written.
        self.assertTrue(os.path.exists('amplify.jsonc'))
        self.assertTrue(os.path.exists('migrations'))

    def test_partial_failure_next_step_names_only_missing_package(self):
        self._package_json(self._all_but_db_js())
        self.run.return_value.returncode = 1
        self.run.return_value.stderr = ''
        self.run.return_value.stdout = ''
        payload = self._init(type='fullstack')
        manual = 'npm install @aws-amplifygen3/db-js'
        self.assertIn(manual, payload['next_steps'])
        self.assertIn(manual, payload['warnings'][0])
        self.assertFalse(
            any(
                '@aws-amplifygen3/backend-client-js' in step
                for step in payload['next_steps']
            )
        )

    def test_json_mode_install_progress_goes_to_stderr(self):
        self._package_json()
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            init_mod.cmd_init(
                Args(app='demo', type='fullstack', skip_install=False),
                self.out,
            )
        self.assertIn('Installing @aws-amplifygen3/', stderr.getvalue())
        # stdout stays the one JSON document.
        self.assertTrue(json.loads(stdout.getvalue())['ok'])

    def test_terminal_install_progress_and_its_spinner_share_column_0(self):
        # The "Installing ..." line starts at column 0, so the
        # spinner that ticks under it does too.
        self._package_json()
        stdout = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
            init_mod.cmd_init(
                Args(app='demo', type='fullstack', skip_install=False),
                Output(json_mode=False),
            )
        self.assertIn(
            'Installing @aws-amplifygen3/', stdout.getvalue().splitlines()[0]
        )
        self.assertEqual(self.run.call_args[1]['ticker'].indent, '')

    def test_timeout_is_a_warning(self):
        self._package_json()
        self.run.side_effect = init_mod.subprocess.TimeoutExpired('npm', 1)
        payload = self._init(type='fullstack')
        self.assertIn('Failed to install', payload['warnings'][0])

    def test_unreachable_registry_skips_install_with_warning(self):
        self._package_json()
        self.probe.return_value = 'https://registry.example/'
        payload = self._init(type='fullstack')
        self.run.assert_not_called()
        self.assertEqual(payload['data']['client_sdk'], 'not installed')
        self.assertIn(
            'Could not reach https://registry.example/', payload['warnings'][0]
        )
        manual = 'npm install ' + ' '.join(init_mod.BACKEND_CLIENT_PACKAGES)
        self.assertIn(manual, payload['next_steps'])
        self.assertTrue(os.path.exists('amplify.jsonc'))

    def test_npm_install_probes_the_first_missing_package(self):
        self._package_json({'@aws-amplifygen3/backend-client-js': '^1.0.0'})
        self._init(type='fullstack')
        self.fetch_probe.assert_called_once_with(
            '/bin/npm', '@aws-amplifygen3/auth-js', '.'
        )
        self.run.assert_called_once()

    # The fix step the warning names for each fetch probe code, then the
    # command to run. Listed code by code, so a code dropped from its group
    # falls through to another group's fix and fails the test.
    FETCH_ERROR_FIXES = (
        (
            (
                'SELF_SIGNED_CERT_IN_CHAIN',
                'DEPTH_ZERO_SELF_SIGNED_CERT',
                'UNABLE_TO_GET_ISSUER_CERT',
                'UNABLE_TO_GET_ISSUER_CERT_LOCALLY',
                'UNABLE_TO_VERIFY_LEAF_SIGNATURE',
                'CERT_UNTRUSTED',
            ),
            # npm's cafile setting would replace the CAs npm trusts, breaking
            # every host the proxy does not re-sign; NODE_EXTRA_CA_CERTS adds.
            'add its CA certificate for Node.js '
            '(NODE_EXTRA_CA_CERTS=<path-to-ca.pem>)',
        ),
        (
            ('CERT_HAS_EXPIRED', 'CERT_NOT_YET_VALID'),
            "Check this computer's date and time",
        ),
        (
            ('ERR_TLS_CERT_ALTNAME_INVALID',),
            "Check npm's registry and proxy settings",
        ),
        (
            ('ECONNREFUSED', 'ECONNRESET', 'EPROTO', 'ENOTFOUND', 'EAI_AGAIN'),
            "Check the network connection and npm's proxy settings",
        ),
    )

    def test_fetch_error_skips_install_and_names_its_fix(self):
        manual = 'npm install ' + ' '.join(init_mod.BACKEND_CLIENT_PACKAGES)
        for codes, fix in self.FETCH_ERROR_FIXES:
            for code in codes:
                with self.subTest(code=code):
                    self._fresh_project()
                    self._package_json()
                    self.fetch_probe.return_value = code
                    payload = self._init(type='fullstack')
                    self.run.assert_not_called()
                    self.assertTrue(payload['ok'])
                    self.assertEqual(
                        payload['data']['client_sdk'], 'not installed'
                    )
                    warning = payload['warnings'][0]
                    self.assertIn(f'({code})', warning)
                    self.assertIn('backend client SDK', warning)
                    self.assertIn(f'{fix}, then run: {manual}', warning)
                    self.assertNotIn('cafile', warning)
                    self.assertIn(manual, payload['next_steps'])
                    self.assertTrue(os.path.exists('amplify.jsonc'))

    def test_other_package_managers_are_not_fetch_probed(self):
        for lock_file, manager in (
            ('pnpm-lock.yaml', 'pnpm'),
            ('yarn.lock', 'yarn'),
            ('bun.lock', 'bun'),
            ('bun.lockb', 'bun'),
        ):
            with self.subTest(lock_file=lock_file):
                self._fresh_project()
                self._package_json()
                open(lock_file, 'w').close()
                self._init(type='fullstack')
                self.fetch_probe.assert_not_called()
                self.run.assert_called_once()
                self.assertEqual(
                    self.run.call_args[0][0][:2], [f'/bin/{manager}', 'add']
                )

    def test_unreachable_registry_skips_fetch_probe(self):
        self._package_json()
        self.probe.return_value = 'https://registry.example/'
        self._init(type='fullstack')
        self.fetch_probe.assert_not_called()

    def test_missing_package_manager_is_a_warning(self):
        self._package_json()
        self.which.side_effect = lambda c: None
        payload = self._init(type='fullstack')
        self.run.assert_not_called()
        self.assertIn('npm not found', payload['warnings'][0])


class TestInstallNextjsAdapter(unittest.TestCase):
    """``init`` adds the Next.js adapter to a Next.js app's package.json as
    a devDependency, with the command ``create`` offers and the install
    ``create`` and ``deploy`` run (``framework.adapter_install_commands``,
    ``framework.install_adapter_package``), so the app's lock file pins its
    version. It does so only for a deploy block it generates this run: the
    one it resolves for the app now, whatever build command that is."""

    ADAPTER = '@aws-amplifygen3/adapter-nextjs'
    # What a package manager records for a plain -D add: a caret range.
    SPEC = '^1.1.0'
    LOCKS = {
        'npm': ('package-lock.json', '{}'),
        'pnpm': ('pnpm-lock.yaml', ''),
        'yarn': ('yarn.lock', '# yarn lockfile v1\n'),
        'yarn-berry': ('yarn.lock', '__metadata:\n  version: 8\n'),
        'bun': ('bun.lock', '{}'),
    }

    def setUp(self):
        cwd = os.getcwd()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, cwd)
        os.chdir(tmp.name)
        which = patch.object(
            init_mod.shutil, 'which', side_effect=lambda c: f'/bin/{c}'
        )
        self.which = which.start()
        self.addCleanup(which.stop)
        # Every install argv, in the order they ran: the client SDK's as
        # init's own _run_install gets it (TestInstallBackendClient), the
        # adapter's as framework's _run_resolved does.
        self.installs = []
        sdk = patch.object(init_mod, '_run_install', side_effect=self._sdk)
        sdk.start()
        self.addCleanup(sdk.stop)
        # The adapter goes through the real install_adapter_package, down to
        # the subprocess seam it runs each command through.
        run = patch.object(
            framework_mod, '_run_resolved', side_effect=self._add
        )
        self.run = run.start()
        self.addCleanup(run.stop)
        self.returncode = 0
        self.manager_stderr = ''
        probe = patch.object(
            init_mod, '_unreachable_registry', return_value=None
        )
        self.probe = probe.start()
        self.addCleanup(probe.stop)

    def _sdk(self, argv, **kwargs):
        self.installs.append(argv)
        return subprocess.CompletedProcess(argv, 0, '', '')

    def _add(self, argv, cwd, **kwargs):
        """framework._run_resolved, as the package manager would answer it:
        on success the adapter is in devDependencies at a caret range."""
        if init_mod.shutil.which(argv[0]) is None:
            # _run_resolved leaves a program it cannot find on PATH as it is,
            # which subprocess.run then cannot start.
            raise FileNotFoundError(2, 'No such file or directory', argv[0])
        self.installs.append(argv)
        if self.returncode == 0:
            self._declare(cwd)
        return subprocess.CompletedProcess(
            argv, self.returncode, '', self.manager_stderr
        )

    def _declare(self, app_dir='.'):
        path = os.path.join(app_dir, 'package.json')
        with open(path) as f:
            package = json.load(f)
        package.setdefault('devDependencies', {})[self.ADAPTER] = self.SPEC
        with open(path, 'w') as f:
            json.dump(package, f)

    def _next_app(self, manager='npm', adapter=None, field='devDependencies'):
        package = {'name': 'web', 'dependencies': {'next': '16.5.1'}}
        if adapter:
            package.setdefault(field, {})[self.ADAPTER] = adapter
        with open('package.json', 'w') as f:
            json.dump(package, f)
        if manager is not None:
            name, text = self.LOCKS[manager]
            with open(name, 'w') as f:
                f.write(text)

    def _empty_cwd(self):
        for name in os.listdir('.'):
            os.remove(name)
        self.run.reset_mock()
        self.installs.clear()

    def _write_deploy(self, deploy):
        with open('amplify.jsonc', 'w') as f:
            json.dump({'name': 'demo', 'deploy': deploy}, f)

    def _init(self, **kwargs):
        """Run init; return its JSON success payload. What it wrote to
        stderr is in ``self.stderr``."""
        kwargs.setdefault('skip_install', False)
        kwargs.setdefault('type', 'frontend-only')
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            init_mod.cmd_init(
                Args(app='demo', **kwargs),
                Output(json_mode=True, defer_warnings=True),
            )
        self.stderr = stderr.getvalue()
        return json.loads(stdout.getvalue())

    def _init_in_a_terminal(self, **kwargs):
        """Run init in human mode; return what it printed."""
        kwargs.setdefault('skip_install', False)
        stdout = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
            init_mod.cmd_init(
                Args(app='demo', type='frontend-only', **kwargs),
                Output(json_mode=False),
            )
        return stdout.getvalue()

    def _deploy(self):
        return AmplifyConfigWriter('amplify.jsonc').read()['deploy']

    def _resolved_deploy(self):
        """The deploy block ``framework.get_build_config`` resolves for the
        app as it is now, whatever build command that is."""
        framework, version = detect_framework('.')
        return get_build_config(framework, version, '.', app_dir='.')

    def _offered(self):
        """The commands ``create`` offers for the app as it is now, as argvs."""
        return [
            shlex.split(command)
            for command in adapter_install_commands('nextjs', '.', app_dir='.')
        ]

    def _dev_dependency(self):
        with open('package.json') as f:
            return json.load(f).get('devDependencies', {}).get(self.ADAPTER)

    def _argvs(self):
        """The adapter installs init ran."""
        return [c[0][0] for c in self.run.call_args_list]

    def _adapter_steps(self, payload):
        return [s for s in payload.get('next_steps', []) if self.ADAPTER in s]

    def _allow_builds(self):
        """The pnpm step ``create`` prints, as init's JSON next step."""
        return pnpm_allow_builds_step('nextjs', '.').rstrip('\n')

    def test_each_package_manager_runs_the_command_create_offers(self):
        expected = {
            'npm': ['npm', 'install', '-D'],
            'pnpm': ['pnpm', 'add', '-D'],
            'yarn': ['yarn', 'add', '-D'],
            'yarn-berry': ['yarn', 'add', '-D'],
            'bun': ['bun', 'add', '-D'],
            # No lock file: npm, as for the client SDK.
            None: ['npm', 'install', '-D'],
        }
        for manager, add in expected.items():
            with self.subTest(manager=manager):
                self._empty_cwd()
                self._next_app(manager)
                deploy = self._resolved_deploy()
                offered = self._offered()
                payload = self._init()
                self.assertEqual(self._argvs(), [add + [self.ADAPTER]])
                self.assertEqual(self._argvs(), offered)
                self.assertEqual(self.run.call_args[1]['cwd'], '.')
                self.assertEqual(
                    payload['data']['adapter'],
                    f'installed {self.ADAPTER}@{self.SPEC}',
                )
                self.assertEqual(self._dev_dependency(), self.SPEC)
                self.assertEqual(self._deploy(), deploy)

    def test_the_progress_line_names_the_package(self):
        # On stderr in JSON mode, whose stdout is the one JSON document, and
        # on stdout in a terminal, as the client SDK's.
        self._next_app('npm')
        self._init()
        self.assertIn(f'Installing {self.ADAPTER}...\n', self.stderr)
        self._empty_cwd()
        self._next_app('npm')
        printed = self._init_in_a_terminal()
        self.assertIn(f'Installing {self.ADAPTER}...\n', printed)

    def test_fullstack_installs_the_client_sdk_then_the_adapter(self):
        self._next_app('pnpm')
        payload = self._init(type='fullstack')
        self.assertEqual(
            self.installs,
            [
                ['/bin/pnpm', 'add', *init_mod.BACKEND_CLIENT_PACKAGES],
                ['pnpm', 'add', '-D', self.ADAPTER],
            ],
        )
        self.assertTrue(payload['data']['client_sdk'].startswith('installed'))
        self.assertEqual(
            payload['data']['adapter'],
            f'installed {self.ADAPTER}@{self.SPEC}',
        )

    def test_the_files_are_written_before_the_install_runs(self):
        self._next_app('pnpm')
        deploy = self._resolved_deploy()
        seen = []

        def add(argv, cwd, **kwargs):
            seen.append(self._deploy())
            return self._add(argv, cwd, **kwargs)

        self.run.side_effect = add
        self._init()
        self.assertEqual(seen, [deploy])

    def test_a_rerun_on_the_block_init_generated_installs(self):
        self._next_app('npm')
        deploy = self._resolved_deploy()
        self._write_deploy(deploy)
        payload = self._init()
        self.assertEqual(self._deploy(), deploy)
        self.assertEqual(
            self._argvs(), [['npm', 'install', '-D', self.ADAPTER]]
        )
        self.assertEqual(
            payload['data']['adapter'], f'installed {self.ADAPTER}@{self.SPEC}'
        )

    def test_skip_install_prints_the_step_and_leaves_package_json_alone(self):
        self._next_app('npm')
        with open('package.json', 'rb') as f:
            before = f.read()
        deploy = self._resolved_deploy()
        payload = self._init(skip_install=True)
        self.run.assert_not_called()
        with open('package.json', 'rb') as f:
            self.assertEqual(f.read(), before)
        self.assertNotIn('adapter', payload['data'])
        self.assertEqual(
            self._adapter_steps(payload), [f'npm install -D {self.ADAPTER}']
        )
        self.assertEqual(self._deploy(), deploy)
        printed = self._init_in_a_terminal(skip_install=True)
        self.assertIn(
            f'  Install the Next.js adapter:\n'
            f'    npm install -D {self.ADAPTER}\n',
            printed,
        )

    def test_skip_install_prints_nothing_for_a_declared_adapter(self):
        self._next_app('npm', adapter=self.SPEC)
        payload = self._init(skip_install=True)
        self.run.assert_not_called()
        self.assertNotIn('adapter', payload['data'])
        self.assertEqual(self._adapter_steps(payload), [])

    def test_a_declared_adapter_is_not_installed_again(self):
        for field in ('dependencies', 'devDependencies'):
            with self.subTest(field=field):
                self._empty_cwd()
                self._next_app('pnpm', adapter='1.0.2', field=field)
                with open('package.json', 'rb') as f:
                    before = f.read()
                payload = self._init()
                self.run.assert_not_called()
                self.assertEqual(
                    payload['data']['adapter'], 'already installed'
                )
                self.assertEqual(self._adapter_steps(payload), [])
                with open('package.json', 'rb') as f:
                    self.assertEqual(f.read(), before)

    def test_an_install_whose_version_cannot_be_read_names_the_package(self):
        # The package manager succeeded, but package.json does not show a
        # version for the adapter afterwards: the status names the package
        # alone rather than a version it cannot vouch for.
        self._next_app('npm')
        self.run.side_effect = lambda argv, **kwargs: (
            subprocess.CompletedProcess(argv, 0, '', '')
        )
        payload = self._init()
        self.assertEqual(
            payload['data']['adapter'], f'installed {self.ADAPTER}'
        )

    def test_a_failed_install_names_the_command(self):
        self._next_app('npm')
        deploy = self._resolved_deploy()
        self.returncode = 1
        self.manager_stderr = 'npm error code E404\n'
        payload = self._init()
        manual = f'npm install -D {self.ADAPTER}'
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['data']['adapter'], 'not installed')
        self.assertEqual(
            payload['warnings'],
            [
                'Failed to install the Next.js adapter; run it yourself: '
                f'{manual}'
            ],
        )
        # The package manager's own last line, which the framework passes on.
        self.assertIn('npm error code E404\n', self.stderr)
        self.assertEqual(self._adapter_steps(payload), [manual])
        self.assertIsNone(self._dev_dependency())
        self.assertEqual(self._deploy(), deploy)

    def test_an_unreachable_registry_skips_the_install_with_the_command(self):
        self._next_app('pnpm')
        self.probe.return_value = 'https://registry.example/'
        payload = self._init()
        manual = f'pnpm add -D {self.ADAPTER}'
        self.run.assert_not_called()
        self.assertEqual(payload['data']['adapter'], 'not installed')
        self.assertEqual(
            payload['warnings'],
            [
                'Could not reach https://registry.example/ (offline?), so the '
                f'Next.js adapter was not installed; run it yourself: {manual}'
            ],
        )
        self.assertEqual(self._adapter_steps(payload), [manual])

    def test_a_missing_package_manager_is_a_warning(self):
        self._next_app('pnpm')
        self.which.side_effect = lambda c: None
        payload = self._init()
        manual = f'pnpm add -D {self.ADAPTER}'
        self.assertEqual(self.installs, [])
        self.assertEqual(payload['data']['adapter'], 'not installed')
        self.assertIn(f'Could not run {manual}', self.stderr)
        self.assertEqual(
            payload['warnings'],
            [
                'Failed to install the Next.js adapter; run it yourself: '
                f'{manual}'
            ],
        )
        self.assertEqual(self._adapter_steps(payload), [manual])

    def test_an_app_that_is_not_nextjs_gets_no_adapter(self):
        with open('package.json', 'w') as f:
            json.dump({'dependencies': {'vite': '^8.0.0'}}, f)
        open('pnpm-lock.yaml', 'w').close()
        payload = self._init()
        self.run.assert_not_called()
        self.assertNotIn('adapter', payload['data'])
        self.assertNotIn(self._allow_builds(), payload['next_steps'])

    def test_a_static_next_export_gets_no_adapter(self):
        # Its build writes the framework's own folder, not .amplify.
        self._next_app('npm')
        with open('next.config.js', 'w') as f:
            f.write("module.exports = { output: 'export' }\n")
        payload = self._init()
        self.assertFalse(builds_with_adapter(self._deploy()))
        self.run.assert_not_called()
        self.assertNotIn('adapter', payload['data'])

    def _assert_kept_with_no_adapter(self, kept):
        for skip_install in (False, True):
            with self.subTest(skip_install=skip_install):
                self.run.reset_mock()
                payload = self._init(skip_install=skip_install)
                self.assertEqual(self._deploy(), kept)
                self.run.assert_not_called()
                self.assertNotIn('adapter', payload['data'])
                self.assertEqual(self._adapter_steps(payload), [])
                self.assertNotIn(self._allow_builds(), payload['next_steps'])
                self.assertIsNone(self._dev_dependency())

    def test_a_hand_edited_block_gets_no_adapter_and_no_step(self):
        # The block is the user's, and is kept as it is. It still builds
        # the adapter's .amplify folder, but init set none of it up this
        # run, so it changes nothing for the app.
        self._next_app('pnpm')
        custom = {
            'install': 'pnpm install --frozen-lockfile',
            'build': 'pnpm run build:amplify',
            'output_directory': '.amplify',
        }
        self._write_deploy(custom)
        self._assert_kept_with_no_adapter(custom)

    def test_a_kept_block_an_older_init_wrote_gets_no_adapter_and_no_step(
        self,
    ):
        # An older init wrote the block framework.py resolved then. Here
        # framework.py resolves another build since (a stand-in for a
        # change to the Next.js build command), so the older block is not
        # one this init generates: it is kept, as a hand edit is, and
        # nothing changes for the app.
        self._next_app('pnpm')
        older = self._resolved_deploy()
        self._write_deploy(older)
        now = dict(older, build=f"{older['build']} --changed")
        with patch.object(init_mod, 'get_build_config', return_value=now):
            self._assert_kept_with_no_adapter(older)

    def test_pnpm_apps_get_the_allow_builds_step_and_others_do_not(self):
        for manager in self.LOCKS:
            with self.subTest(manager=manager):
                self._empty_cwd()
                self._next_app(manager)
                steps = self._init()['next_steps']
                self.assertEqual(
                    [s for s in steps if 'allowBuilds' in s],
                    [self._allow_builds()] if manager == 'pnpm' else [],
                )

    def test_a_pnpm_app_gets_the_allow_builds_step_whatever_the_install(self):
        cases = {
            'installed': {},
            'failed': {'returncode': 1},
            'skipped': {'skip_install': True},
            'already declared': {'adapter': self.SPEC},
        }
        for case, how in cases.items():
            with self.subTest(case=case):
                self._empty_cwd()
                self._next_app('pnpm', adapter=how.get('adapter'))
                self.returncode = how.get('returncode', 0)
                payload = self._init(
                    skip_install=how.get('skip_install', False)
                )
                self.assertEqual(
                    payload['next_steps'][0], self._allow_builds()
                )

    def test_a_failed_pnpm_install_names_allow_builds_first(self):
        # pnpm fails the install again until the build scripts are allowed,
        # so that step comes before the command to run by hand.
        self._next_app('pnpm')
        self.returncode = 1
        manual = f'pnpm add -D {self.ADAPTER}'
        steps = self._init()['next_steps']
        self.assertLess(steps.index(self._allow_builds()), steps.index(manual))
        printed = self._init_in_a_terminal()
        self.assertIn(pnpm_allow_builds_step('nextjs', '.'), printed)
        self.assertLess(
            printed.index('allowBuilds'),
            printed.index('Failed to install the Next.js adapter'),
        )
        self.assertLess(printed.index('allowBuilds'), printed.index(manual))

    def test_a_failed_install_that_wrote_package_json_says_so(self):
        # pnpm 11+ adds the package to package.json, then fails the install
        # on a blocked build script: the status says package.json lists it,
        # and the command stays the step after the allowBuilds one.
        self._next_app('pnpm')

        def writes_then_fails(argv, cwd, **kwargs):
            self._declare(cwd)
            return subprocess.CompletedProcess(
                argv, 1, '', 'ERR_PNPM_IGNORED_BUILDS esbuild@0.25.4'
            )

        self.run.side_effect = writes_then_fails
        payload = self._init()
        manual = f'pnpm add -D {self.ADAPTER}'
        self.assertEqual(
            payload['data']['adapter'], 'not installed (package.json lists it)'
        )
        self.assertEqual(self._dev_dependency(), self.SPEC)
        self.assertIn('ERR_PNPM_IGNORED_BUILDS esbuild@0.25.4', self.stderr)
        steps = payload['next_steps']
        self.assertLess(steps.index(self._allow_builds()), steps.index(manual))

    def test_help_says_what_init_does_with_the_adapter(self):
        description = ' '.join(init_mod.LocalInitCommand.DESCRIPTION.split())
        self.assertIn(self.ADAPTER, description)
        self.assertIn('as a devDependency', description)
        skip = next(
            e['help_text']
            for e in init_mod.LocalInitCommand.ARG_TABLE
            if e['name'] == 'skip-install'
        )
        self.assertIn('Next.js adapter', ' '.join(skip.split()))
        for text in (description, skip):
            self.assertNotIn('exact', text)


class TestUnreachableRegistry(unittest.TestCase):
    """``_unreachable_registry`` names the registry only when a connection
    to it fails, and stays out of the way whenever it cannot judge."""

    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for var in ('HTTPS_PROXY', 'https_proxy', 'HTTP_PROXY', 'http_proxy'):
            os.environ.pop(var, None)
        which = patch.object(init_mod.shutil, 'which', return_value='/bin/npm')
        self.which = which.start()
        self.addCleanup(which.stop)
        run = patch.object(init_mod.subprocess, 'run')
        self.run = run.start()
        self.addCleanup(run.stop)
        self.run.return_value.returncode = 0
        connect = patch.object(init_mod.socket, 'create_connection')
        self.connect = connect.start()
        self.addCleanup(connect.stop)

    def _config(
        self,
        scope='undefined',
        registry='https://registry.npmjs.org/',
        https_proxy='null',
        proxy='null',
    ):
        self.run.return_value.stdout = (
            f'@aws-amplifygen3:registry={scope}\n'
            f'registry={registry}\n'
            f'https-proxy={https_proxy}\n'
            f'proxy={proxy}\n'
        )

    def test_reachable_registry_is_none(self):
        self._config()
        self.assertIsNone(init_mod._unreachable_registry('.'))
        self.connect.assert_called_once_with(
            ('registry.npmjs.org', 443),
            timeout=init_mod.REGISTRY_PROBE_TIMEOUT_SECONDS,
        )

    def test_failed_connection_names_the_registry(self):
        self._config()
        self.connect.side_effect = OSError('Name or service not known')
        self.assertEqual(
            init_mod._unreachable_registry('.'), 'https://registry.npmjs.org/'
        )

    def test_scope_registry_wins_over_default(self):
        self._config(scope='http://preview.example:8080/npm/')
        init_mod._unreachable_registry('.')
        self.connect.assert_called_once_with(
            ('preview.example', 8080),
            timeout=init_mod.REGISTRY_PROBE_TIMEOUT_SECONDS,
        )

    def test_malformed_port_skips_probe(self):
        self._config(registry='http://registry.example:abc/')
        self.assertIsNone(init_mod._unreachable_registry('.'))
        self.connect.assert_not_called()

    def test_npm_proxy_skips_probe(self):
        self._config(https_proxy='http://proxy.example:3128')
        self.assertIsNone(init_mod._unreachable_registry('.'))
        self.connect.assert_not_called()

    def test_env_proxy_skips_probe(self):
        os.environ['HTTPS_PROXY'] = 'http://proxy:3128'
        self.assertIsNone(init_mod._unreachable_registry('.'))
        self.run.assert_not_called()

    def test_no_npm_skips_probe(self):
        self.which.return_value = None
        self.assertIsNone(init_mod._unreachable_registry('.'))
        self.run.assert_not_called()

    def test_npm_config_failure_skips_probe(self):
        self.run.side_effect = init_mod.subprocess.TimeoutExpired('npm', 30)
        self.assertIsNone(init_mod._unreachable_registry('.'))
        self.connect.assert_not_called()


class TestNpmFetchError(unittest.TestCase):
    """``_npm_fetch_error`` names npm's error code for any fetch error npm
    would retry, and stays out of the way for anything else."""

    PACKAGE = '@aws-amplifygen3/backend-client-js'

    def setUp(self):
        # Patched at ``_run_install``: how a command is run (output to
        # files, the timeout, decoding) is TestRunInstall's subject.
        run = patch.object(init_mod, '_run_install')
        self.run = run.start()
        self.addCleanup(run.stop)
        self.run.return_value.returncode = 0
        self.run.return_value.stdout = '"1.0.0"\n'
        self.run.return_value.stderr = ''

    def _fail(self, stdout, returncode=1):
        self.run.return_value.returncode = returncode
        self.run.return_value.stdout = stdout

    def _fail_with(self, code):
        # What npm prints on stdout for a failed ``npm view --json``.
        self._fail(
            json.dumps(
                {
                    'error': {
                        'code': code,
                        'summary': 'request to https://registry.example/x '
                        'failed',
                        'detail': '',
                    }
                }
            )
        )

    def _probe(self):
        return init_mod._npm_fetch_error('/bin/npm', self.PACKAGE, '.')

    def _watch_cache(self, error=None):
        """Make the fake npm record the ``--cache`` directory it is given
        and what that holds when npm starts, write to it as npm would, then
        answer as set up or raise ``error``. Returns the record."""
        seen = {}
        answer = self.run.return_value

        def fake_npm(argv, **kwargs):
            (flag,) = (a for a in argv if a.startswith('--cache='))
            cache = flag[len('--cache=') :]
            seen['cache'] = cache
            seen['contents'] = (
                os.listdir(cache) if os.path.isdir(cache) else None
            )
            os.makedirs(os.path.join(cache, '_logs'), exist_ok=True)
            Path(cache, '_logs', 'debug-0.log').write_text('log')
            if error is not None:
                raise error
            return answer

        self.run.side_effect = fake_npm
        return seen

    def test_fetch_that_works_is_none(self):
        self.assertIsNone(self._probe())
        self.run.assert_called_once()
        args, kwargs = self.run.call_args
        self.assertEqual(
            args[0][:-1],
            [
                '/bin/npm',
                'view',
                self.PACKAGE,
                'version',
                '--json',
                '--fetch-retries=0',
            ],
        )
        self.assertTrue(args[0][-1].startswith('--cache='))
        self.assertEqual(kwargs['cwd'], '.')
        self.assertEqual(
            kwargs['timeout'], init_mod.REGISTRY_FETCH_PROBE_TIMEOUT_SECONDS
        )
        # The probe is part of the install step; it draws no progress of
        # its own.
        self.assertFalse(kwargs['ticker'].enabled)

    def test_fetch_runs_in_an_empty_cache_that_is_removed_after(self):
        # npm answers ``view`` from its cache without contacting the
        # registry: through the default cache, a machine that fetched the
        # package before would pass the probe however broken the network.
        seen = self._watch_cache()
        self.assertIsNone(self._probe())
        self.assertTrue(
            os.path.basename(seen['cache']).startswith(
                'amplifygen3-npm-probe-'
            )
        )
        self.assertEqual(seen['contents'], [])
        self.assertFalse(os.path.exists(seen['cache']))

    def test_cache_is_removed_when_npm_is_slow_or_cannot_start(self):
        for error in (
            init_mod.subprocess.TimeoutExpired(
                'npm', init_mod.REGISTRY_FETCH_PROBE_TIMEOUT_SECONDS
            ),
            OSError('No such file or directory'),
        ):
            with self.subTest(error=type(error).__name__):
                seen = self._watch_cache(error)
                self.assertIsNone(self._probe())
                self.assertEqual(seen['contents'], [])
                self.assertFalse(os.path.exists(seen['cache']))

    def test_no_directory_for_the_cache_is_none(self):
        with patch.object(
            init_mod.tempfile, 'mkdtemp', side_effect=OSError('No space')
        ):
            self.assertIsNone(self._probe())
        self.run.assert_not_called()

    def test_errors_npm_would_retry_are_named(self):
        # npm retries every fetch error that is not an HTTP status, so each
        # of these would hold the install for minutes: the certificate
        # codes, a refused or unreachable proxy or host, a proxy that resets
        # the connection (ECONNRESET), an https:// proxy URL for a plain-HTTP
        # proxy (EPROTO), and codes no list names (EAI_AGAIN, ETIMEDOUT).
        for code in (
            'CERT_HAS_EXPIRED',
            'CERT_NOT_YET_VALID',
            'CERT_UNTRUSTED',
            'DEPTH_ZERO_SELF_SIGNED_CERT',
            'ERR_TLS_CERT_ALTNAME_INVALID',
            'SELF_SIGNED_CERT_IN_CHAIN',
            'UNABLE_TO_GET_ISSUER_CERT',
            'UNABLE_TO_GET_ISSUER_CERT_LOCALLY',
            'UNABLE_TO_VERIFY_LEAF_SIGNATURE',
            'ECONNREFUSED',
            'EHOSTUNREACH',
            'ENETUNREACH',
            'ENOTFOUND',
            'ECONNRESET',
            'EPROTO',
            'EAI_AGAIN',
            'ETIMEDOUT',
        ):
            with self.subTest(code=code):
                self._fail_with(code)
                self.assertEqual(self._probe(), code)

    def test_http_status_errors_are_none(self):
        # The registry or proxy answered: npm fails these within a second
        # and the install reports them itself.
        for code in ('E404', 'E403', 'E407', 'E401'):
            with self.subTest(code=code):
                self._fail_with(code)
                self.assertIsNone(self._probe())

    def test_offline_cache_miss_is_none(self):
        # With offline=true, npm fails the probe's empty cache without
        # retrying; the install reads the real cache and may succeed.
        self._fail_with('ENOTCACHED')
        self.assertIsNone(self._probe())

    def test_exit_0_is_none_whatever_stdout_says(self):
        self._fail_with('ECONNREFUSED')
        self.run.return_value.returncode = 0
        self.assertIsNone(self._probe())

    def test_output_that_is_not_npm_error_json_is_none(self):
        for stdout in (
            '',
            'npm ERR! code ECONNREFUSED\n',
            '"1.0.0"',
            '{"error": "ECONNREFUSED"}',
            '{"error": {"summary": "no code"}}',
            '{"error": {"code": ["ECONNREFUSED"]}}',
        ):
            with self.subTest(stdout=stdout):
                self._fail(stdout)
                self.assertIsNone(self._probe())

    def test_slow_answer_is_none(self):
        self.run.side_effect = init_mod.subprocess.TimeoutExpired(
            'npm', init_mod.REGISTRY_FETCH_PROBE_TIMEOUT_SECONDS
        )
        self.assertIsNone(self._probe())

    def test_npm_that_cannot_start_is_none(self):
        self.run.side_effect = OSError('No such file or directory')
        self.assertIsNone(self._probe())


class TestRenderAmplifyJsonc(unittest.TestCase):
    ENV = {'production': {}, 'preview': {}}
    DEPLOY = {
        'install': 'npm ci',
        'build': 'b',
        'output_directory': '.amplify',
    }
    BACKEND = {}

    def _parse_active(self, text):
        # Use the production reader path: strip comments AND the resulting
        # trailing comma, exactly as AmplifyConfigWriter.read does.
        stripped, _ = _strip_jsonc_comments(text)
        return json.loads(stripped)

    def test_fullstack_both_active_round_trips(self):
        text = init_mod._render_amplify_jsonc(
            'x', self.ENV, self.DEPLOY, self.BACKEND, True, True
        )
        self.assertNotIn('//', text)
        self.assertEqual(
            json.loads(text),
            {
                'name': 'x',
                'env': self.ENV,
                'deploy': self.DEPLOY,
                'backend': self.BACKEND,
            },
        )

    def test_frontend_only_comments_backend(self):
        text = init_mod._render_amplify_jsonc(
            'x', self.ENV, self.DEPLOY, self.BACKEND, True, False
        )
        self.assertIn('// "backend"', text)
        # Active parse: deploy present, backend absent.
        self.assertEqual(
            self._parse_active(text),
            {
                'name': 'x',
                'env': self.ENV,
                'deploy': self.DEPLOY,
            },
        )

    def test_backend_settings_render_as_plain_json(self):
        """A hand-edited backend block round-trips verbatim.

        The per-environment settings customers write here are read out of the
        deployed file by the service, so init must neither reshape them
        nor annotate them.
        """
        backend = {
            'auth': {'emailAndPassword': {'enabled': True}},
            'database': {
                'maxBackendCapacityUnits': 32,
                'backupRetentionDays': 7,
            },
        }
        text = init_mod._render_amplify_jsonc(
            'x', self.ENV, self.DEPLOY, backend, True, True
        )
        self.assertNotIn('//', text)
        self.assertEqual(self._parse_active(text)['backend'], backend)

    def test_recovers_commented_backend_with_settings(self):
        backend = {
            'database': {
                'maxBackendCapacityUnits': 64,
                'backupRetentionDays': 7,
            }
        }
        text = init_mod._render_amplify_jsonc(
            'x', self.ENV, self.DEPLOY, backend, True, False
        )
        self.assertEqual(
            init_mod._recover_commented_blocks(text).get('backend'), backend
        )

    def test_block_order_is_stable_regardless_of_active_state(self):
        """deploy always precedes backend in the file, whether a block is
        active or commented out -- so a block does not jump position when it
        flips between active and commented on a re-run."""
        for deploy_active, backend_active in [
            (True, True),
            (True, False),
            (False, True),
        ]:
            text = init_mod._render_amplify_jsonc(
                'x',
                self.ENV,
                self.DEPLOY,
                self.BACKEND,
                deploy_active,
                backend_active,
            )
            # Compare on the deploy/backend KEY position (an active entry uses
            # `"deploy":`, a commented one `// "deploy":`); either way the key
            # for deploy must appear before the key for backend.
            self.assertLess(
                text.index('"deploy"'),
                text.index('"backend"'),
                'deploy must precede backend (deploy_active=%s, '
                'backend_active=%s)' % (deploy_active, backend_active),
            )


class RecoverCommentedBlocksTests(unittest.TestCase):
    ENV = {'production': {}, 'preview': {}}
    DEPLOY = {
        'install': 'npm ci',
        'build': 'custom build',
        'output_directory': 'x',
    }
    BACKEND = {}

    def test_ignores_active_blocks(self):
        # fullstack has no commented blocks -> nothing to recover.
        text = init_mod._render_amplify_jsonc(
            'x', self.ENV, self.DEPLOY, self.BACKEND, True, True
        )
        self.assertEqual(init_mod._recover_commented_blocks(text), {})

    def test_prose_hint_is_not_mistaken_for_a_block(self):
        # The prose hint comment above the block must not break parsing.
        text = init_mod._render_amplify_jsonc(
            'x', self.ENV, self.DEPLOY, self.BACKEND, True, False
        )
        self.assertEqual(
            init_mod._recover_commented_blocks(text).get('backend'),
            self.BACKEND,
        )

    def test_brace_delta_ignores_braces_in_strings(self):
        self.assertEqual(init_mod._brace_delta('"a{b}c":'), 0)
        self.assertEqual(init_mod._brace_delta('{ "k": "v" '), 1)

    def test_recovers_jsonc_edited_block_with_trailing_commas(self):
        # A user edits the commented block in JSONC style (trailing commas).
        # The reader tolerates them, so recovery must too.
        raw = '\n'.join(
            [
                '{',
                '  "name": "x",',
                '  // Frontend config (disabled...):',
                '  // "deploy": {',
                '  //   "install": "npm ci",',
                '  // },',
                '  "backend": {}',
                '}',
            ]
        )
        self.assertEqual(
            init_mod._recover_commented_blocks(raw).get('deploy'),
            {'install': 'npm ci'},
        )

    def test_warns_and_skips_when_commented_block_unparseable(self):
        raw = '\n'.join(
            [
                '{',
                '  "name": "x",',
                '  // "deploy": {',
                '  //   not valid json here',
                '  "backend": {}',
                '}',
            ]
        )
        warnings = []
        out = type('O', (), {'warn': lambda self, m: warnings.append(m)})()
        result = init_mod._recover_commented_blocks(raw, out)
        self.assertNotIn('deploy', result)
        self.assertTrue(any('deploy' in w for w in warnings), warnings)

    def test_malformed_block_does_not_swallow_following_block(self):
        # deploy lost its closing line; it must NOT consume the intact backend
        # block that follows -- backend stays preserved, only deploy is warned.
        raw = '\n'.join(
            [
                '{',
                '  "name": "x",',
                '  // "deploy": {',
                '  //   "install": "npm ci"',
                '  // "backend": {"k": 1}',
                '}',
            ]
        )
        warnings = []
        out = type('O', (), {'warn': lambda self, m: warnings.append(m)})()
        result = init_mod._recover_commented_blocks(raw, out)
        self.assertEqual(result.get('backend'), {'k': 1})
        self.assertNotIn('deploy', result)
        self.assertTrue(any('deploy' in w for w in warnings), warnings)

    def test_inline_comment_with_brace_does_not_break_capture(self):
        # A '}' inside an inline // comment must not throw off brace tracking.
        raw = '\n'.join(
            [
                '{',
                '  "name": "x",',
                '  // "deploy": {',
                '  //   "install": "npm ci", // fix later }',
                '  // }',
                '  "backend": {}',
                '}',
            ]
        )
        self.assertEqual(
            init_mod._recover_commented_blocks(raw).get('deploy'),
            {'install': 'npm ci'},
        )

    def test_brace_delta_ignores_braces_in_inline_comments(self):
        self.assertEqual(init_mod._brace_delta('"k": "v", // note }'), 0)
        self.assertEqual(init_mod._brace_delta('{ /* } */ "k": 1'), 1)


class TestDefaultBackendBlockScaffoldsNoSettings(unittest.TestCase):
    """The scaffolded ``backend`` block is empty: its presence asks for a
    backend, and it sets nothing.

    The service reads ``backend.database`` out of the deployed file per
    deployment, so writing a minimum would cap every new project's
    database. An absent setting
    leaves the plan's default in place.
    """

    @classmethod
    def setUpClass(cls):
        model = ServiceModel(
            create_loader().load_service_model(SERVICE_NAME, 'service-2'),
            SERVICE_NAME,
        )
        cls.backend = model.operation_model('CreateApp').input_shape.members[
            'Backend'
        ]

    def test_default_block_sets_nothing(self):
        self.assertEqual(init_mod.BACKEND_BLOCK, {})

    def test_default_block_validates_as_create_app_backend_config(self):
        # Raises ParamValidationError on an unmodelled or out-of-range field.
        validate_parameters(init_mod.BACKEND_BLOCK, self.backend)

    def test_database_settings_have_no_app_level_member(self):
        """Why the block cannot carry them even if it wanted to: they are
        per-environment, so the app-level shape has no member for them."""
        self.assertNotIn('Database', self.backend.members)
        self.assertNotIn('DatabaseConfig', self.backend.members)


class TestInitGitignoresBuildOutput(unittest.TestCase):
    """init adds /.amplify/ to the .gitignore beside amplify.jsonc when the
    active deploy block builds there."""

    NEXT_PACKAGE = {'name': 'web', 'dependencies': {'next': '16.0.1'}}

    def setUp(self):
        cwd = os.getcwd()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, cwd)
        os.chdir(tmp.name)
        self.dir = tmp.name

    def _next_app(self, gitignore=None):
        with open('package.json', 'w') as f:
            json.dump(self.NEXT_PACKAGE, f)
        if gitignore is not None:
            with open('.gitignore', 'wb') as f:
                f.write(gitignore)

    def _init(self, **kwargs):
        """Run init; return its JSON success payload (and any warnings)."""
        buf = io.StringIO()
        with redirect_stdout(buf):
            init_mod.cmd_init(
                Args(app='demo', **kwargs), Output(json_mode=True)
            )
        lines = [
            json.loads(line)
            for line in buf.getvalue().splitlines()
            if line.startswith('{')
        ]
        return lines

    def _success(self, lines):
        return next(
            line for line in lines if 'data' in line and 'type' in line['data']
        )

    def _gitignore(self):
        with open('.gitignore', 'rb') as f:
            return f.read()

    def test_frontend_only_next_app_gets_the_folder_ignored(self):
        self._next_app(gitignore=b'/node_modules\n/.next/\n')
        lines = self._init(type='frontend-only')
        self.assertEqual(self._read_output_directory(), '.amplify')
        self.assertEqual(
            self._gitignore(), b'/node_modules\n/.next/\n/.amplify/\n'
        )
        self.assertEqual(
            self._success(lines)['data']['gitignore'],
            '.gitignore (added /.amplify/)',
        )

    def test_default_type_is_frontend_only_and_ignores_too(self):
        self._next_app()
        self._init()
        self.assertEqual(self._gitignore(), b'/.amplify/\n')

    def test_fullstack_next_app_gets_both_entries(self):
        self._next_app()
        self._init(type='fullstack')
        lines = self._gitignore().decode().split()
        self.assertIn('/.amplify/', lines)
        self.assertIn('.secrets/', lines)

    def test_a_rerun_adds_nothing_and_does_not_report_it(self):
        self._next_app()
        self._init(type='frontend-only')
        lines = self._init(type='frontend-only')
        self.assertEqual(self._gitignore(), b'/.amplify/\n')
        self.assertNotIn('gitignore', self._success(lines)['data'])

    def test_an_app_without_an_adapter_framework_gets_nothing(self):
        # No package.json: the deploy block builds into dist/.
        self._init(type='frontend-only')
        self.assertFalse(os.path.exists('.gitignore'))

    def test_a_gitignore_that_cannot_be_written_is_a_warning(self):
        self._next_app()
        os.makedirs('.gitignore')
        lines = self._init(type='frontend-only')
        warnings = [line.get('warning', '') for line in lines]
        self.assertTrue(
            any('Could not add /.amplify/' in w for w in warnings), lines
        )
        self.assertNotIn('gitignore', self._success(lines)['data'])

    def _read_output_directory(self):
        return AmplifyConfigWriter('amplify.jsonc').read()['deploy'][
            'output_directory'
        ]

    def test_config_in_a_subfolder_gets_the_gitignore_beside_it(self):
        os.makedirs('web')
        with open(os.path.join('web', 'package.json'), 'w') as f:
            json.dump(self.NEXT_PACKAGE, f)
        lines = self._init(
            type='frontend-only', config=os.path.join('web', 'amplify.jsonc')
        )
        with open(os.path.join('web', '.gitignore'), 'rb') as f:
            self.assertEqual(f.read(), b'/.amplify/\n')
        self.assertFalse(os.path.exists('.gitignore'))
        self.assertEqual(
            self._success(lines)['data']['gitignore'],
            os.path.join('web', '.gitignore') + ' (added /.amplify/)',
        )


if __name__ == '__main__':
    unittest.main()


class TestRunInstall(unittest.TestCase):
    """``_run_install`` runs the package manager while showing progress.

    It replaced a ``subprocess.run``, so these cover the two things that
    swap made load-bearing: it still reports exactly what ``run`` reported,
    and it collects output without a pipe it is not draining.
    """

    def _ticker(self, enabled=False):
        return _progress.Ticker(io.StringIO(), enabled=enabled)

    def _run(self, code, ticker=None, timeout=60):
        return init_mod._run_install(
            [sys.executable, '-c', code],
            cwd=None,
            ticker=ticker or self._ticker(),
            label='npm',
            timeout=timeout,
        )

    def test_returns_the_exit_code_and_both_streams(self):
        result = self._run(
            'import sys; sys.stdout.write("out"); '
            'sys.stderr.write("err"); sys.exit(3)'
        )
        self.assertEqual(result.returncode, 3)
        self.assertEqual(result.stdout, 'out')
        self.assertEqual(result.stderr, 'err')

    def test_output_far_larger_than_a_pipe_buffer_does_not_deadlock(self):
        # The reason output goes to a temporary file. A pipe nobody drains
        # blocks the child as soon as it fills (64 KiB on Linux), and a
        # package manager's output passes that easily -- so this would hang
        # forever rather than fail.
        result = self._run('import sys; sys.stdout.write("x" * 500_000)')
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(result.stdout), 500_000)

    def test_undecodable_output_is_replaced_not_raised(self):
        # A package manager can emit a stray byte in another encoding; that
        # must not turn a successful install into a crash.
        result = self._run(
            'import sys; sys.stdout.buffer.write(b"\\xff\\xfe")'
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn('�', result.stdout)

    def test_a_timeout_kills_the_child_and_raises_as_run_would(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            self._run('import time; time.sleep(30)', timeout=0.05)

    def test_a_missing_executable_raises_oserror_as_run_would(self):
        with self.assertRaises(OSError):
            init_mod._run_install(
                ['/nonexistent/package-manager'],
                cwd=None,
                ticker=self._ticker(),
                label='npm',
                timeout=60,
            )

    def test_an_interruption_while_waiting_kills_the_child(self):
        # Ctrl-C must not leave the package manager running against the
        # project after the CLI has gone.
        ticker = self._ticker()
        started = []
        real_popen = init_mod.subprocess.Popen

        def spy(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            started.append(child)
            return child

        with (
            patch.object(
                ticker,
                'wait',
                side_effect=KeyboardInterrupt,
            ),
            patch.object(init_mod.subprocess, 'Popen', side_effect=spy),
        ):
            with self.assertRaises(KeyboardInterrupt):
                self._run('import time; time.sleep(30)', ticker=ticker)
        self.assertEqual(len(started), 1)
        # Reaped, not just signalled: a returncode means it is gone.
        self.assertIsNotNone(started[0].returncode)

    def test_the_ticker_animates_while_the_child_runs(self):
        stream = io.StringIO()
        ticker = _progress.Ticker(stream, enabled=True)
        result = self._run('import time; time.sleep(0.4)', ticker=ticker)
        self.assertEqual(result.returncode, 0)
        self.assertIn('npm...', stream.getvalue())
        # And the line is erased, so init's next line starts clean.
        self.assertTrue(stream.getvalue().endswith('\r'))


class _StopAtTheRuntime(Exception):
    """Raised in place of the container runtime check, so `local run` stops
    once it has named the stack and before any container work."""


class TestRunAndInitNameTheStackAlike(unittest.TestCase):
    """amplify.local.json is gitignored, so a fresh clone or worktree has none, and
    its project.name names the local stack's container, volume and network. The
    checkout's first `local run` or `local init` writes it. Both must write the same
    name, or the command run first decides which stack the checkout uses, and each
    checkout must get a stack of its own: its database password and recorded ports
    are its own, so two checkouts on one stack break each other's `local db`."""

    def setUp(self):
        cwd = os.getcwd()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, cwd)
        self.root = Path(tmp.name)

    def _checkout(self, path, amplify_jsonc):
        """A checkout at `path` holding only the committed amplify.jsonc."""
        path = self.root / path
        path.mkdir(parents=True)
        (path / 'amplify.jsonc').write_text(amplify_jsonc)
        return path

    def _clone(self, origin, path):
        """A clone of `origin`: its amplify.jsonc, not its amplify.local.json."""
        return self._checkout(path, (origin / 'amplify.jsonc').read_text())

    def _stack_name(self, path):
        return json.loads((path / 'amplify.local.json').read_text())[
            'project'
        ]['name']

    def _local_run(self, path):
        os.chdir(path)
        with (
            patch.object(run_mod, 'check_auth_config'),
            patch.object(run_mod, 'warn_undeployable_app_name'),
            patch.object(run_mod, 'check_client_secrets', return_value=False),
            patch.object(
                run_mod,
                'require_runtime_answers',
                side_effect=_StopAtTheRuntime,
            ),
        ):
            with self.assertRaises(_StopAtTheRuntime):
                run_mod._boot_backend(Args(), Output(json_mode=True))
        return self._stack_name(path)

    def _local_init(self, path, **kwargs):
        os.chdir(path)
        init_mod.cmd_init(
            Args(type='fullstack', **kwargs), Output(json_mode=True)
        )
        return self._stack_name(path)

    def _original(self, app, path='p1'):
        origin = self.root / path
        origin.mkdir(parents=True)
        self._local_init(origin, app=app)
        return origin

    def _forget_local_state(self, path):
        """Back to a fresh checkout: no amplify.local.json, no DB password."""
        (path / 'amplify.local.json').unlink()
        shutil.rmtree(path / '.secrets')

    def test_a_checkout_names_its_stack_the_same_whichever_command_comes_first(
        self,
    ):
        clone = self._clone(self._original('Shop App'), 'p1-clone')
        named_by_run = self._local_run(clone)
        self._forget_local_state(clone)
        named_by_init = self._local_init(clone)
        self.assertEqual(
            named_by_run,
            named_by_init,
            "a fresh checkout's local run and local init must give its stack one name",
        )
        self.assertRegex(named_by_run, r'^Shop-App-[0-9a-f]{6}$')

    def test_each_checkout_of_an_app_gets_a_stack_of_its_own(self):
        # Two checkouts whose folders share a name (a worktree tool that keeps the
        # repo's folder name) as well as a plain clone.
        origin = self._original('shopapp', 'src/shop')
        names = {
            'original': self._stack_name(origin),
            'clone, run first': self._local_run(
                self._clone(origin, 'shop-clone')
            ),
            'worktree, run first': self._local_run(
                self._clone(origin, 'worktrees/feat/shop')
            ),
            'worktree, init first': self._local_init(
                self._clone(origin, 'worktrees/fix/shop')
            ),
        }
        self.assertEqual(
            len(set(names.values())),
            len(names),
            f'every checkout of an app must get a stack of its own: {names}',
        )
        for checkout, name in names.items():
            with self.subTest(checkout=checkout):
                self.assertRegex(name, r'^shopapp-[0-9a-f]{6}$')

    def test_init_keeps_the_stack_an_earlier_command_named(self):
        # Another name would leave that stack and its database behind.
        clone = self._clone(self._original('shopapp'), 'p1-clone')
        (clone / 'amplify.local.json').write_text(
            '{"project": {"name": "p1-clone"}}\n'
        )
        for kwargs in ({}, {'app': 'renamed'}, {'force': True}):
            with self.subTest(**kwargs):
                self.assertEqual(
                    self._local_init(clone, **kwargs),
                    'p1-clone',
                    'local init must keep the stack name amplify.local.json records',
                )
        self.assertEqual(self._local_run(clone), 'p1-clone')

    def test_an_amplify_jsonc_with_no_name_names_the_stack_after_the_directory(
        self,
    ):
        for command, run in (
            ('run', self._local_run),
            ('init', self._local_init),
        ):
            with self.subTest(command=command):
                path = self._checkout(
                    f'My Site {command}', '{"backend": {}}\n'
                )
                self.assertRegex(
                    run(path), rf'^My-Site-{command}-[0-9a-f]{{6}}$'
                )

    def test_a_recorded_name_no_stack_can_have_is_replaced_alike(self):
        # A hand edit: not Docker-safe, not a string, or empty.
        origin = self._original('shopapp')
        for i, recorded in enumerate(('My App', 123, '')):
            with self.subTest(recorded=recorded):
                names = []
                for command, run in (
                    ('run', self._local_run),
                    ('init', self._local_init),
                ):
                    clone = self._clone(origin, f'clone-{i}-{command}/shop')
                    (clone / 'amplify.local.json').write_text(
                        json.dumps({'project': {'name': recorded}})
                    )
                    names.append(run(clone))
                for name in names:
                    self.assertRegex(name, r'^shopapp-[0-9a-f]{6}$')

    def test_a_blank_app_name_names_the_stack_after_the_directory(self):
        for command, run in (
            ('run', self._local_run),
            ('init', self._local_init),
        ):
            with self.subTest(command=command):
                path = self._checkout(
                    f'site-{command}', '{"name": "  ", "backend": {}}\n'
                )
                self.assertRegex(run(path), rf'^site-{command}-[0-9a-f]{{6}}$')

    def test_a_recorded_name_a_stack_can_have_is_kept(self):
        # Hand-set, but Docker takes it: a stack may be running under it.
        origin = self._original('shopapp')
        for i, recorded in enumerate(('myapp_', '-x', 'a.b')):
            for command, run in (
                ('run', self._local_run),
                ('init', self._local_init),
            ):
                with self.subTest(recorded=recorded, command=command):
                    clone = self._clone(origin, f'kept-{i}-{command}/shop')
                    (clone / 'amplify.local.json').write_text(
                        json.dumps({'project': {'name': recorded}})
                    )
                    self.assertEqual(run(clone), recorded)

    def _console_app_name(self, path):
        stack = self._local_run(path)
        argv = run_mod._stack_config_args(
            stack, f'amplify_{stack}', False, 'tag', None, ()
        )
        envs = [argv[i + 1] for i, a in enumerate(argv) if a == '-e']
        return next(
            e.split('=', 1)[1]
            for e in envs
            if e.startswith('AWS_AMPLIFY_APP_NAME=')
        )

    def test_the_console_shows_the_apps_name_not_the_stacks(self):
        # The name `deploy` gives the app: amplify.jsonc's, then package.json's, then the folder's.
        clone = self._clone(self._original('Shop App'), 'p1-clone')
        self.assertEqual(self._console_app_name(clone), 'Shop App')
        nameless = self._checkout('shop', '{"backend": {}}\n')
        self.assertEqual(self._console_app_name(nameless), 'shop')
        packaged = self._checkout('web-dir', '{"backend": {}}\n')
        (packaged / 'package.json').write_text('{"name": "@acme/web"}')
        self.assertEqual(self._console_app_name(packaged), 'web')


class TestLocalStackName(unittest.TestCase):
    """`_shared.py` `local_stack_name`: the app's name, Docker-safe, then a hash of
    the checkout's path."""

    def test_the_name_is_the_apps_then_a_hash_of_the_checkout_path(self):
        name = shared_mod.local_stack_name('Café crème', '/work/shop')
        self.assertRegex(name, r'^Cafe-creme-[0-9a-f]{6}$')
        self.assertEqual(
            name, shared_mod.local_stack_name('Café crème', '/work/shop')
        )
        self.assertNotEqual(
            name, shared_mod.local_stack_name('Café crème', '/work/shop2')
        )

    def test_a_checkout_reached_through_a_link_keeps_its_name(self):
        # `local run` names it from the working directory, which the OS gives resolved;
        # `local init --config` may name it through the link.
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp, 'real', 'shop')
            real.mkdir(parents=True)
            link = Path(tmp, 'link')
            link.symlink_to(real.parent, target_is_directory=True)
            self.assertEqual(
                shared_mod.local_stack_name('shop', link / 'shop'),
                shared_mod.local_stack_name('shop', real),
            )

    def test_no_app_name_falls_back_to_the_directory(self):
        for app_name in (None, '', '   ', 42):
            with self.subTest(app_name=app_name):
                self.assertRegex(
                    shared_mod.local_stack_name(app_name, '/work/My Site'),
                    r'^My-Site-[0-9a-f]{6}$',
                )

    def test_a_long_name_still_reaches_mailpit_by_dns(self):
        # The backend resolves Mailpit by container name: one DNS label, 63 at most.
        keep = (
            shared_mod.STACK_NAME_MAX_CHARS
            - shared_mod.STACK_PATH_HASH_CHARS
            - 1
        )
        # The last case puts a run of separators right at the cut.
        for app_name in (
            'a' * 200,
            '-' * 50,
            'a' * (keep - 1) + '-' * 10 + 'b',
        ):
            with self.subTest(app_name=app_name[:12]):
                name = shared_mod.local_stack_name(app_name, '/work/shop')
                self.assertLessEqual(
                    len(name), shared_mod.STACK_NAME_MAX_CHARS
                )
                self.assertLessEqual(
                    len(shared_mod.mailpit_container_name(name)), 63
                )
                self.assertRegex(
                    name,
                    r'^[a-zA-Z0-9]([a-zA-Z0-9_.-]*[a-zA-Z0-9])?-[0-9a-f]{6}$',
                )
