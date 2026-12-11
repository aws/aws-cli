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
"""The framework-adapter helpers behind the ``create``/``deploy`` offer.

Nuxt, Astro and SvelteKit need an adapter package installed and named in
their framework config before the build writes ``.amplify``. These cover
the pieces that decide what to run, what state the app is in, and what is
left for the user to do.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest

from awscli.customizations.amplifygen3.framework import (
    _SVELTEKIT_CONFIG_FILES,
    CONFIGURED_ADAPTERS,
    _sveltekit_configured_in_vite,
    adapter_config_file_names,
    adapter_config_step,
    adapter_install_command,
    adapter_is_declared,
    adapter_is_wired,
    adapter_setup_steps,
    install_adapter_package,
    resolve_adapter,
)

_LOCK_FILE_FOR = {
    'npm': 'package-lock.json',
    'yarn': 'yarn.lock',
    'pnpm': 'pnpm-lock.yaml',
    'bun': 'bun.lock',
}


class _TempApp(unittest.TestCase):
    """A throwaway app directory, with helpers to put it in a given state."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write(self, name, text):
        path = os.path.join(self._tmpdir, name)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(text)
        return path

    def _write_package_json(self, data):
        self._write('package.json', json.dumps(data))

    def _use_package_manager(self, manager):
        self._write(_LOCK_FILE_FOR[manager], '{}')


class TestAdapterInstallCommand(_TempApp):
    def test_follows_the_detected_package_manager(self):
        expected = {
            'npm': 'npm install -D @aws-amplifygen3/adapter-nuxt',
            'yarn': 'yarn add -D @aws-amplifygen3/adapter-nuxt',
            'pnpm': 'pnpm add -D @aws-amplifygen3/adapter-nuxt',
            'bun': 'bun add -D @aws-amplifygen3/adapter-nuxt',
        }
        for manager, command in expected.items():
            with self.subTest(manager=manager):
                directory = tempfile.mkdtemp(dir=self._tmpdir)
                lock = _LOCK_FILE_FOR[manager]
                with open(os.path.join(directory, lock), 'w') as f:
                    f.write('{}')
                self.assertEqual(
                    adapter_install_command('nuxtjs', directory), command
                )

    def test_dev_flag_only_for_a_dev_dependency(self):
        # Nuxt and SvelteKit install as devDependencies, Astro does not.
        self.assertIn(' -D ', adapter_install_command('nuxtjs', self._tmpdir))
        self.assertIn(
            ' -D ', adapter_install_command('sveltekit', self._tmpdir)
        )
        self.assertNotIn(
            ' -D ', adapter_install_command('astro', self._tmpdir)
        )

    def test_none_for_a_framework_with_no_adapter_package(self):
        self.assertIsNone(adapter_install_command('vite', self._tmpdir))
        self.assertIsNone(adapter_install_command(None, self._tmpdir))

    def test_nextjs_is_offered_with_nothing_to_wire(self):
        # Like the Node.js adapter: a devDependency the build command runs,
        # named in no config file.
        self.assertEqual(
            adapter_install_command('nextjs', self._tmpdir),
            'npm install -D @aws-amplifygen3/adapter-nextjs',
        )
        self.assertTrue(adapter_is_wired('nextjs', self._tmpdir))


class TestAdapterIsDeclared(_TempApp):
    def test_true_for_a_dependency(self):
        self._write_package_json(
            {'dependencies': {'@aws-amplifygen3/adapter-astro': '^0.1.10'}}
        )
        self.assertTrue(adapter_is_declared('astro', self._tmpdir))

    def test_true_for_a_dev_dependency(self):
        self._write_package_json(
            {'devDependencies': {'@aws-amplifygen3/adapter-nuxt': '^0.1.5'}}
        )
        self.assertTrue(adapter_is_declared('nuxtjs', self._tmpdir))

    def test_false_when_the_adapter_is_absent(self):
        self._write_package_json({'dependencies': {'astro': '^5.0.0'}})
        self.assertFalse(adapter_is_declared('astro', self._tmpdir))

    def test_reads_package_json_not_node_modules(self):
        # A fresh checkout that has not run an install yet still counts as
        # declared, so the offer stays quiet for an app that is set up.
        self._write_package_json(
            {'dependencies': {'@aws-amplifygen3/adapter-astro': '^0.1.10'}}
        )
        self.assertFalse(
            os.path.exists(os.path.join(self._tmpdir, 'node_modules'))
        )
        self.assertTrue(adapter_is_declared('astro', self._tmpdir))

    def test_false_without_a_readable_package_json(self):
        # The offer is made and the package manager explains any problem.
        self.assertFalse(adapter_is_declared('astro', self._tmpdir))
        self._write('package.json', 'not json at all')
        self.assertFalse(adapter_is_declared('astro', self._tmpdir))
        self._write('package.json', '"a string, not an object"')
        self.assertFalse(adapter_is_declared('astro', self._tmpdir))

    def test_false_for_a_framework_with_no_adapter_package(self):
        self._write_package_json({'dependencies': {'vite': '^7.0.0'}})
        self.assertFalse(adapter_is_declared('vite', self._tmpdir))

    def test_reads_a_utf8_package_json_regardless_of_platform_default(self):
        # package.json is UTF-8 by spec, so a non-ASCII description must not
        # make a declared adapter look absent and trigger a pointless offer.
        path = os.path.join(self._tmpdir, 'package.json')
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(
                {
                    'description': 'naïve – café ✓',
                    'dependencies': {
                        '@aws-amplifygen3/adapter-astro': '^0.1.10'
                    },
                },
                f,
                ensure_ascii=False,
            )
        self.assertTrue(adapter_is_declared('astro', self._tmpdir))

    def test_undecodable_package_json_declines_instead_of_raising(self):
        with open(os.path.join(self._tmpdir, 'package.json'), 'wb') as f:
            f.write(b'{"dependencies": {"\xff\xfe": "1"}}')
        self.assertFalse(adapter_is_declared('astro', self._tmpdir))


class TestAdapterIsWired(_TempApp):
    def test_true_when_the_config_names_the_adapter(self):
        self._write(
            'astro.config.mjs',
            "import amplify from '@aws-amplifygen3/adapter-astro';\n"
            'export default defineConfig({ adapter: amplify() });\n',
        )
        self.assertTrue(adapter_is_wired('astro', self._tmpdir))

    def test_false_when_the_config_does_not_name_it(self):
        self._write(
            'astro.config.mjs',
            "import { defineConfig } from 'astro/config';\n"
            'export default defineConfig({});\n',
        )
        self.assertFalse(adapter_is_wired('astro', self._tmpdir))

    def test_false_without_a_config_file(self):
        self.assertFalse(adapter_is_wired('astro', self._tmpdir))

    def test_finds_the_adapter_in_any_of_the_config_file_names(self):
        # The first name is the scaffold default; a project may use another.
        names = CONFIGURED_ADAPTERS['astro']['config_files']
        self.assertGreater(len(names), 1)
        self._write(names[-1], "'@aws-amplifygen3/adapter-astro'\n")
        self.assertTrue(adapter_is_wired('astro', self._tmpdir))

    def test_false_for_a_framework_with_no_adapter_package(self):
        self.assertFalse(adapter_is_wired('vite', self._tmpdir))

    def test_undecodable_config_declines_instead_of_raising(self):
        # UnicodeDecodeError is a ValueError, not an OSError, so a config
        # file that does not decode must still be caught, or it would take
        # the whole adapter offer down with it.
        path = os.path.join(self._tmpdir, 'astro.config.mjs')
        with open(path, 'wb') as f:
            f.write(b"// \xff\xfe not valid utf-8\nexport default {}\n")
        self.assertFalse(adapter_is_wired('astro', self._tmpdir))

    def test_a_later_config_file_is_still_read_after_an_undecodable_one(self):
        names = CONFIGURED_ADAPTERS['astro']['config_files']
        with open(os.path.join(self._tmpdir, names[0]), 'wb') as f:
            f.write(b'\xff\xfe\xff\xfe')
        self._write(names[1], "'@aws-amplifygen3/adapter-astro'\n")
        self.assertTrue(adapter_is_wired('astro', self._tmpdir))

    def test_reads_a_utf8_config_regardless_of_platform_default(self):
        # Explicit encoding, so a UTF-8 config is read the same way on a
        # machine whose default locale encoding is not UTF-8.
        path = os.path.join(self._tmpdir, 'astro.config.mjs')
        with open(path, 'w', encoding='utf-8') as f:
            f.write(
                "// réglages – naïve ✓\n"
                "import amplify from '@aws-amplifygen3/adapter-astro';\n"
            )
        self.assertTrue(adapter_is_wired('astro', self._tmpdir))


class TestAdapterConfigStep(_TempApp):
    def test_names_the_config_file_and_the_lines_to_add(self):
        self._write('nuxt.config.ts', 'export default defineNuxtConfig({})\n')
        step = adapter_config_step('nuxtjs', app_dir=self._tmpdir)
        self.assertIn('nuxt.config.ts', step)
        self.assertIn('set the Nitro preset', step)
        for line in CONFIGURED_ADAPTERS['nuxtjs']['config_lines']:
            self.assertIn(line, step)

    def test_does_not_repeat_the_install_step(self):
        # The package is installed by then: only the config edit is left.
        step = adapter_config_step('astro', app_dir=self._tmpdir)
        self.assertNotIn('install', step.lower())

    def test_fences_the_code_so_it_reads_as_code(self):
        # A bare indented JS fragment reads as prose next to the sentence
        # above it, so the lines to paste are delimited.
        step = adapter_config_step('astro', app_dir=self._tmpdir)
        lines = step.splitlines()
        fences = [i for i, line in enumerate(lines) if line.strip() == '```']
        self.assertEqual(len(fences), 2)
        opened, closed = fences
        between = [line.strip() for line in lines[opened + 1 : closed]]
        code = [line for line in between if line != '...']
        self.assertEqual(
            code, list(CONFIGURED_ADAPTERS['astro']['config_lines'])
        )
        # The fences line up with the code they wrap.
        indent = len(lines[opened]) - len(lines[opened].lstrip())
        for line in lines[opened : closed + 1]:
            self.assertTrue(line.startswith(' ' * indent))

    def test_elides_between_lines_that_do_not_go_next_to_each_other(self):
        # Astro's block is an import for the top of the file plus an entry
        # inside defineConfig: pasted adjacent, it would not work.
        step = adapter_config_step('astro', app_dir=self._tmpdir)
        lines = [line.strip() for line in step.splitlines()]
        opened, closed = [i for i, line in enumerate(lines) if line == '```']
        self.assertEqual(
            lines[opened + 1 : closed],
            [
                "import amplify from '@aws-amplifygen3/adapter-astro';",
                '...',
                'adapter: amplify(),',
            ],
        )

    def test_no_elision_for_a_single_line_block(self):
        # Nuxt sets one key and has nothing to separate.
        step = adapter_config_step('nuxtjs', app_dir=self._tmpdir)
        self.assertEqual(len(CONFIGURED_ADAPTERS['nuxtjs']['config_lines']), 1)
        self.assertNotIn('...', step)

    def test_every_multi_line_adapter_is_elided(self):
        # A file the user creates whole is printed as it is, and an adapter
        # with nothing to set has no step.
        for name, adapter in CONFIGURED_ADAPTERS.items():
            if adapter.get('creates_file') or not adapter['config_files']:
                continue
            with self.subTest(framework=name):
                step = adapter_config_step(name, app_dir=self._tmpdir)
                expected = len(adapter['config_lines']) - 1
                self.assertEqual(
                    sum(
                        1
                        for line in step.splitlines()
                        if line.strip() == '...'
                    ),
                    expected,
                )

    def test_none_for_a_framework_with_no_adapter_package(self):
        self.assertIsNone(adapter_config_step('vite', app_dir=self._tmpdir))


class TestAdapterSetupSteps(_TempApp):
    """The both-steps fallback, printed whenever the install does not happen."""

    def test_lists_the_install_and_the_config_step(self):
        self._write('astro.config.mjs', 'export default {}\n')
        steps = adapter_setup_steps(
            'astro', app_dir=self._tmpdir, lockfile_root=self._tmpdir
        )
        self.assertIn('  1. Install it', steps)
        self.assertIn('npm install @aws-amplifygen3/adapter-astro', steps)
        self.assertIn('  2. In ', steps)
        self.assertIn('astro.config.mjs', steps)

    def test_follows_the_detected_package_manager(self):
        self._use_package_manager('pnpm')
        steps = adapter_setup_steps(
            'astro', app_dir=self._tmpdir, lockfile_root=self._tmpdir
        )
        self.assertIn('pnpm add @aws-amplifygen3/adapter-astro', steps)

    def test_fences_the_config_code_but_not_the_install_command(self):
        # The install line is plainly a shell command; the config lines are
        # a JS fragment, which is the part that needed delimiting.
        steps = adapter_setup_steps(
            'astro', app_dir=self._tmpdir, lockfile_root=self._tmpdir
        )
        lines = steps.splitlines()
        fences = [i for i, line in enumerate(lines) if line.strip() == '```']
        self.assertEqual(len(fences), 2)
        install_line = next(
            i for i, line in enumerate(lines) if 'npm install' in line
        )
        self.assertLess(install_line, fences[0])

    def test_none_for_a_framework_with_no_adapter_package(self):
        self.assertIsNone(adapter_setup_steps('vite'))


class _FakeCompleted:
    def __init__(self, returncode=0, stdout='', stderr=''):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class TestInstallAdapterPackage(_TempApp):
    def test_runs_the_add_command_in_the_app_directory(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return _FakeCompleted()

        self.assertTrue(
            install_adapter_package(
                'nuxtjs',
                app_dir=self._tmpdir,
                lockfile_root=self._tmpdir,
                _run=fake_run,
            )
        )
        argv, kwargs = calls[0]
        self.assertEqual(
            argv,
            ['npm', 'install', '-D', '@aws-amplifygen3/adapter-nuxt'],
        )
        self.assertEqual(kwargs['cwd'], self._tmpdir)

    def test_false_when_the_package_manager_fails(self):
        def fake_run(argv, **kwargs):
            return _FakeCompleted(returncode=1, stderr='npm error EACCES\n')

        self.assertFalse(
            install_adapter_package(
                'astro', app_dir=self._tmpdir, _run=fake_run
            )
        )

    def test_false_when_the_package_manager_is_missing(self):
        def fake_run(argv, **kwargs):
            raise OSError('No such file or directory')

        self.assertFalse(
            install_adapter_package(
                'astro', app_dir=self._tmpdir, _run=fake_run
            )
        )

    def test_false_when_the_install_times_out(self):
        def fake_run(argv, **kwargs):
            raise subprocess.TimeoutExpired(cmd='npm install', timeout=180)

        self.assertFalse(
            install_adapter_package(
                'astro', app_dir=self._tmpdir, _run=fake_run
            )
        )

    def test_false_without_running_anything_when_there_is_no_adapter(self):
        def fake_run(argv, **kwargs):  # pragma: no cover - must not run
            raise AssertionError('should not shell out for Vite')

        self.assertFalse(
            install_adapter_package(
                'vite', app_dir=self._tmpdir, _run=fake_run
            )
        )


class TestSvelteKitVersionGating(_TempApp):
    """SvelteKit moved where the adapter goes in its 3.0 release.

    Up to kit 2 it went in svelte.config.js under ``kit``; from kit 3 it
    goes to the ``sveltekit()`` plugin in the Vite config. Printing the kit
    2 instructions to a kit 3 user is not just unhelpful: kit 3 refuses to
    start at all when a svelte.config.js or .ts exists, so following them
    breaks the app.

    The version is not the only thing that decides. From 2.62 kit 2 also
    reads plugin options, in preference to svelte.config.js, so an app
    already passing them belongs in the Vite config on either major. In
    every case the code in the step has to match the file it names.
    """

    _KIT2_FILE = 'svelte.config.js'
    _KIT3_FILE = 'vite.config.ts'
    _VITE_PLAIN = (
        "import { sveltekit } from '@sveltejs/kit/vite';\n"
        'export default defineConfig({ plugins: [sveltekit()] });\n'
    )
    _VITE_CONFIGURED = (
        "import { sveltekit } from '@sveltejs/kit/vite';\n"
        'export default defineConfig({\n'
        "  plugins: [sveltekit({ alias: { $lib: './src/lib' } })],\n"
        '});\n'
    )

    def _assert_names(self, steps, config_file):
        """*steps* names *config_file*, with the code that file takes."""
        kit3 = config_file.startswith('vite.config')
        self.assertIn(config_file, steps)
        self.assertIn(
            'plugins: [sveltekit({ adapter: adapter() })],'
            if kit3
            else 'kit: { adapter: adapter() },',
            steps,
        )
        # The wrong file and the wrong code travel together, so checking
        # both is what makes this a paired assertion rather than two.
        self.assertNotIn('svelte.config' if kit3 else 'vite.config', steps)
        self.assertNotIn(
            'kit: { adapter' if kit3 else 'plugins: [sveltekit(', steps
        )

    def test_kit_3_is_pointed_at_the_vite_config(self):
        self._write(self._KIT3_FILE, 'export default defineConfig({});\n')
        steps = adapter_setup_steps(
            'sveltekit', app_dir=self._tmpdir, version=(3, 4, 0)
        )
        self.assertIn(self._KIT3_FILE, steps)
        self.assertIn('plugins: [sveltekit({ adapter: adapter() })],', steps)

    def test_kit_3_is_never_told_to_make_a_svelte_config(self):
        # The file kit 3 hard-errors on. Its absence from the output is the
        # whole point of the gating, so assert it directly.
        self._write(self._KIT3_FILE, 'export default defineConfig({});\n')
        for steps in (
            adapter_setup_steps(
                'sveltekit', app_dir=self._tmpdir, version=(3, 4, 0)
            ),
            adapter_config_step('sveltekit', self._tmpdir, (3, 4, 0)),
        ):
            self.assertNotIn('svelte.config', steps)
            self.assertNotIn('kit: { adapter', steps)

    def test_kit_2_keeps_the_svelte_config_instructions(self):
        self._write(self._KIT2_FILE, 'export default {};\n')
        steps = adapter_setup_steps(
            'sveltekit', app_dir=self._tmpdir, version=(2, 70, 4)
        )
        self.assertIn(self._KIT2_FILE, steps)
        self.assertIn('kit: { adapter: adapter() },', steps)
        self.assertNotIn('vite.config', steps)

    def test_an_unreadable_version_follows_the_config_file_present(self):
        # _parse_version gives (0,) for 'workspace:*', a git URL or a
        # catalog reference. The file the app has is then the better
        # evidence: kit 3 would not run with a svelte.config.js at all.
        self._write(self._KIT2_FILE, 'export default {};\n')
        self.assertIn(
            self._KIT2_FILE,
            adapter_config_step('sveltekit', self._tmpdir, (0,)),
        )

    def test_an_unreadable_version_defaults_to_the_current_major(self):
        self._write(self._KIT3_FILE, 'export default defineConfig({});\n')
        self.assertIn(
            self._KIT3_FILE,
            adapter_config_step('sveltekit', self._tmpdir, (0,)),
        )

    def test_no_version_at_all_still_produces_steps(self):
        # Every caller used to pass no version; none may start crashing.
        self.assertIsNotNone(
            adapter_setup_steps('sveltekit', app_dir=self._tmpdir)
        )
        self.assertIsNotNone(adapter_config_step('sveltekit', self._tmpdir))

    def test_a_wired_app_is_recognised_on_either_major(self):
        # Searching only the detected major's config file left a correctly
        # set-up kit 3 app told "one step left" on every create and deploy.
        wiring = "import adapter from '@aws-amplifygen3/adapter-sveltekit';\n"
        for name in (self._KIT2_FILE, self._KIT3_FILE):
            with self.subTest(config_file=name):
                directory = tempfile.mkdtemp(dir=self._tmpdir)
                with open(os.path.join(directory, name), 'w') as f:
                    f.write(wiring)
                self.assertTrue(adapter_is_wired('sveltekit', directory))

    def test_an_unwired_app_is_still_unwired_on_either_major(self):
        for name in (self._KIT2_FILE, self._KIT3_FILE):
            with self.subTest(config_file=name):
                directory = tempfile.mkdtemp(dir=self._tmpdir)
                with open(os.path.join(directory, name), 'w') as f:
                    f.write('export default {};\n')
                self.assertFalse(adapter_is_wired('sveltekit', directory))

    def test_the_version_changes_nothing_for_a_framework_with_one_shape(self):
        # Only SvelteKit has moved its adapter. Nuxt and Astro must resolve
        # the same entry whatever version is detected.
        for framework in ('nuxtjs', 'astro'):
            with self.subTest(framework=framework):
                for version in (None, (0,), (1,), (4, 6, 4), (99,)):
                    self.assertEqual(
                        resolve_adapter(framework, version, self._tmpdir),
                        CONFIGURED_ADAPTERS[framework],
                    )

    def test_the_config_file_union_lists_the_current_major_first(self):
        names = adapter_config_file_names('sveltekit')
        self.assertEqual(names[0], self._KIT3_FILE)
        self.assertIn(self._KIT2_FILE, names)
        self.assertEqual(len(names), len(set(names)))

    def test_the_union_is_the_entry_itself_without_a_legacy_shape(self):
        self.assertEqual(
            adapter_config_file_names('astro'),
            CONFIGURED_ADAPTERS['astro']['config_files'],
        )
        self.assertEqual(adapter_config_file_names('nextjs'), ())

    def test_static_output_detection_still_reads_both_majors(self):
        # _SVELTEKIT_CONFIG_FILES is derived from the entry this change
        # rewrote, and feeds a separate question: where a static SvelteKit
        # build sets its output folder. Losing svelte.config.js there would
        # read a kit 2 app's output directory as unset.
        for name in (self._KIT2_FILE, self._KIT3_FILE, 'vite.config.cjs'):
            with self.subTest(config_file=name):
                self.assertIn(name, _SVELTEKIT_CONFIG_FILES)

    def test_kit_2_passing_plugin_options_is_sent_to_the_vite_config(self):
        # The case the version alone gets wrong. Kit 2 warns that
        # "svelte.config.js is ignored when options are passed via your
        # Vite config", so a step naming it would have the user edit a
        # file SvelteKit does not read, and the build would never write
        # .amplify.
        self._write(self._KIT3_FILE, self._VITE_CONFIGURED)
        self._write(self._KIT2_FILE, 'export default { kit: {} };\n')
        self._assert_names(
            adapter_config_step('sveltekit', self._tmpdir, (2, 70, 4)),
            self._KIT3_FILE,
        )

    def test_kit_2_calling_the_plugin_bare_keeps_the_svelte_config(self):
        # A plain sveltekit() passes nothing, so kit 2 still reads
        # svelte.config.js. Only an argument moves the config.
        self._write(self._KIT3_FILE, self._VITE_PLAIN)
        self._write(self._KIT2_FILE, 'export default { kit: {} };\n')
        self._assert_names(
            adapter_config_step('sveltekit', self._tmpdir, (2, 70, 4)),
            self._KIT2_FILE,
        )

    def test_plugin_options_are_found_in_any_vite_config_extension(self):
        for name in ('vite.config.js', 'vite.config.mts', 'vite.config.cjs'):
            with self.subTest(config_file=name):
                directory = tempfile.mkdtemp(dir=self._tmpdir)
                with open(os.path.join(directory, name), 'w') as f:
                    f.write(self._VITE_CONFIGURED)
                self.assertTrue(_sveltekit_configured_in_vite(directory))

    def test_a_commented_out_plugin_call_does_not_count(self):
        # _mask_js blanks comments and string bodies, so neither can be
        # mistaken for the real call.
        self._write(
            self._KIT3_FILE,
            "import { sveltekit } from '@sveltejs/kit/vite';\n"
            '// plugins: [sveltekit({ alias: {} })],\n'
            "const hint = 'sveltekit({ adapter })';\n"
            'export default defineConfig({ plugins: [sveltekit()] });\n',
        )
        self.assertFalse(_sveltekit_configured_in_vite(self._tmpdir))

    def test_options_passed_as_a_variable_still_count(self):
        # Unreadable options are still options: kit reads them and ignores
        # svelte.config.js either way.
        self._write(
            self._KIT3_FILE,
            "import { sveltekit } from '@sveltejs/kit/vite';\n"
            'export default defineConfig({ plugins: [sveltekit(opts)] });\n',
        )
        self.assertTrue(_sveltekit_configured_in_vite(self._tmpdir))

    def test_a_similarly_named_call_is_not_the_plugin(self):
        self._write(
            self._KIT3_FILE,
            'export default defineConfig({\n'
            '  plugins: [mysveltekit({ a: 1 })],\n'
            '});\n',
        )
        self.assertFalse(_sveltekit_configured_in_vite(self._tmpdir))

    def test_no_vite_config_is_not_configured_in_vite(self):
        self.assertFalse(_sveltekit_configured_in_vite(self._tmpdir))

    def test_kit_2_never_names_a_svelte_config_mjs(self):
        # kit 2's load_svelte_config() globs svelte.config.js and .ts only,
        # so an adapter set in a .mjs is never read.
        self._write('svelte.config.mjs', 'export default { kit: {} };\n')
        steps = adapter_config_step('sveltekit', self._tmpdir, (2, 70, 4))
        self.assertNotIn('svelte.config.mjs', steps)
        self.assertNotIn(
            'svelte.config.mjs', adapter_config_file_names('sveltekit')
        )
