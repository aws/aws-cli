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
"""The frameworks the Node.js adapter packages (``NODE_SERVER_BUILDS``).

Remix, TanStack Start, SolidStart and Analog have no Amplify Gen 3 adapter
of their own. Their server build is packaged by
``@aws-amplifygen3/adapter-nodejs``: Remix's through a server.mjs the user
creates, the others' from the Nitro server their build writes. These cover
the build config each one gets, when an app keeps a static build instead,
and the setup ``create`` and ``deploy`` offer.
"""

import io
import json
import os
import posixpath
import shutil
import tempfile
import unittest
from unittest import mock

from awscli.customizations.amplifygen3.app.create import CreateCommand
from awscli.customizations.amplifygen3.config import builds_with_adapter
from awscli.customizations.amplifygen3.deploy.command import DeployCommand
from awscli.customizations.amplifygen3.framework import (
    CONFIGURED_ADAPTERS,
    NODE_SERVER_BUILDS,
    NODEJS_ADAPTER_PACKAGE,
    OUTPUT_DIRECTORIES,
    adapter_config_step,
    adapter_install_commands,
    adapter_install_offer,
    adapter_is_wired,
    adapter_setup_steps,
    get_build_config,
    install_adapter_package,
    install_commands_text,
    node_server_build,
    resolve_build_command,
)

_LOCK_FILE_FOR = {
    'npm': 'package-lock.json',
    'yarn': 'yarn.lock',
    'pnpm': 'pnpm-lock.yaml',
    'bun': 'bun.lock',
}


class _TempApp(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write(self, name, text):
        path = os.path.join(self._tmpdir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(text)

    def _lock(self, package_manager):
        self._write(_LOCK_FILE_FOR[package_manager], '')


class TestTheTables(unittest.TestCase):
    def test_each_output_directory_is_the_adapters_output_in_its_root(self):
        for framework, build in NODE_SERVER_BUILDS.items():
            with self.subTest(framework=framework):
                self.assertEqual(
                    OUTPUT_DIRECTORIES[framework],
                    posixpath.normpath(
                        posixpath.join(build['root'], '.amplify')
                    ),
                )

    def test_each_one_installs_the_nodejs_adapter(self):
        for framework in NODE_SERVER_BUILDS:
            with self.subTest(framework=framework):
                self.assertEqual(
                    CONFIGURED_ADAPTERS[framework]['package'],
                    NODEJS_ADAPTER_PACKAGE,
                )

    def test_react_router_is_not_packaged_yet(self):
        # The adapter fails its trace of react-router 8; see the table.
        self.assertIsNone(node_server_build('reactrouter'))
        self.assertNotIn('reactrouter', CONFIGURED_ADAPTERS)


class TestBuildConfig(_TempApp):
    def test_remix_runs_the_adapter_on_its_server_file(self):
        self.assertEqual(
            get_build_config('remix', (2, 16, 8), self._tmpdir),
            {
                'install': 'npm install',
                'build': 'npx @aws-amplifygen3/adapter-nodejs build '
                '--entrypoint server.mjs',
                'output_directory': '.amplify',
            },
        )

    def test_a_nitro_server_is_built_then_packaged_whole(self):
        expected = {
            'tanstackstart': ('.output', '.output/.amplify'),
            'solidstart': ('.output', '.output/.amplify'),
            'analog': ('dist/analog', 'dist/analog/.amplify'),
        }
        for framework, (root, output) in expected.items():
            with self.subTest(framework=framework):
                config = get_build_config(framework, (1,), self._tmpdir)
                self.assertEqual(
                    config['build'],
                    'npm run build && npx @aws-amplifygen3/adapter-nodejs '
                    f'build {root} --entrypoint server/index.mjs --no-trace',
                )
                self.assertEqual(config['output_directory'], output)

    def test_the_adapter_runs_from_the_apps_own_install(self):
        expected = {
            'npm': 'npx @aws-amplifygen3/adapter-nodejs',
            'yarn': 'yarn adapter-nodejs',
            'pnpm': 'pnpm exec adapter-nodejs',
            'bun': 'bunx @aws-amplifygen3/adapter-nodejs',
            None: 'npx @aws-amplifygen3/adapter-nodejs',
        }
        for package_manager, adapter in expected.items():
            with self.subTest(package_manager=package_manager):
                self.assertEqual(
                    resolve_build_command('remix', package_manager),
                    f'{adapter} build --entrypoint server.mjs',
                )

    def test_a_nitro_build_runs_the_managers_build_script_first(self):
        self.assertEqual(
            resolve_build_command('solidstart', 'pnpm'),
            'pnpm build && pnpm exec adapter-nodejs build .output '
            '--entrypoint server/index.mjs --no-trace',
        )
        self.assertEqual(
            resolve_build_command('analog', 'bun'),
            'bun run build && bunx @aws-amplifygen3/adapter-nodejs build '
            'dist/analog --entrypoint server/index.mjs --no-trace',
        )

    def test_the_lock_file_picks_the_manager(self):
        self._lock('yarn')
        config = get_build_config('tanstackstart', (1,), self._tmpdir)
        self.assertEqual(config['install'], 'yarn install --frozen-lockfile')
        self.assertTrue(config['build'].startswith('yarn build && yarn '))

    def test_remix_1_keeps_its_classic_compiler_build(self):
        self.assertIsNone(node_server_build('remix', (1, 19)))
        self.assertEqual(
            get_build_config('remix', (1,), self._tmpdir),
            {
                'install': 'npm install',
                'build': 'npm run build',
                'output_directory': 'public',
            },
        )

    def test_an_unreadable_version_is_the_current_one(self):
        for version in (None, (0,), ()):
            with self.subTest(version=version):
                self.assertIsNotNone(node_server_build('remix', version))

    def test_react_router_deploys_its_client_build(self):
        config = get_build_config('reactrouter', (7,), self._tmpdir)
        self.assertEqual(config['build'], 'npm run build')
        self.assertEqual(config['output_directory'], 'build/client')


class TestStaticApps(_TempApp):
    """A Remix single-page app and a static Analog site keep the folder
    their framework writes, with no adapter."""

    def _config(self, framework):
        return get_build_config(
            framework, (2,), self._tmpdir, app_dir=self._tmpdir
        )

    def test_remix_with_ssr_off_is_a_single_page_app(self):
        self._write(
            'vite.config.ts',
            'import { vitePlugin as remix } from "@remix-run/dev";\n'
            'export default defineConfig({\n'
            '  plugins: [remix({ ssr: false }), tsconfigPaths()],\n'
            '});\n',
        )
        self.assertEqual(
            self._config('remix'),
            {
                'install': 'npm install',
                'build': 'npm run build',
                'output_directory': 'build/client',
            },
        )

    def test_remix_rendering_on_the_server_keeps_the_adapter(self):
        self._write(
            'vite.config.ts',
            'export default defineConfig({\n'
            '  plugins: [remix({ future: { v3_singleFetch: true } })],\n'
            '});\n',
        )
        self.assertEqual(self._config('remix')['output_directory'], '.amplify')

    def test_vites_own_ssr_setting_is_not_the_plugins(self):
        self._write(
            'vite.config.ts',
            'export default defineConfig({\n'
            '  ssr: false,\n'
            '  plugins: [remix()],\n'
            '});\n',
        )
        self.assertEqual(self._config('remix')['output_directory'], '.amplify')

    def test_options_the_reader_cannot_see_keep_the_adapter(self):
        self._write(
            'vite.config.ts',
            'const options = { ssr: false };\n'
            'export default defineConfig({ plugins: [remix(options)] });\n',
        )
        self.assertEqual(self._config('remix')['output_directory'], '.amplify')

    def test_a_static_analog_site(self):
        self._write(
            'vite.config.ts',
            'export default defineConfig(() => ({\n'
            '  plugins: [analog({ ssr: false, static: true })],\n'
            '}));\n',
        )
        self.assertEqual(
            self._config('analog')['output_directory'], 'dist/analog/public'
        )
        self.assertEqual(self._config('analog')['build'], 'npm run build')

    def _tanstack(self, options, nitro=False):
        lines = [
            "import { tanstackStart } from '@tanstack/react-start/plugin/vite'"
        ]
        plugins = f'tanstackStart({options})'
        if nitro:
            lines.append("import { nitro } from 'nitro/vite'")
            plugins += ', nitro()'
        lines.append(
            f'export default defineConfig({{ plugins: [{plugins}] }})'
        )
        self._write('vite.config.ts', '\n'.join(lines) + '\n')
        return self._config('tanstackstart')['output_directory']

    def test_a_prerendered_tanstack_start_site(self):
        self.assertEqual(
            self._tanstack(
                '{ prerender: { enabled: true, crawlLinks: true } }'
            ),
            'dist/client',
        )
        self.assertEqual(
            self._config('tanstackstart')['build'], 'npm run build'
        )

    def test_a_tanstack_start_spa_whose_shell_is_index_html(self):
        self.assertEqual(
            self._tanstack("{ spa: { prerender: { outputPath: '/index' } } }"),
            'dist/client',
        )

    def test_tanstack_start_that_needs_a_server(self):
        for label, options, nitro in (
            ('no options', '', False),
            ('prerender off', '{ prerender: { enabled: false } }', False),
            # The default shell is _shell.html, which nothing serves for /.
            ('the default spa shell', '{ spa: { enabled: true } }', False),
            (
                'spa turned off',
                "{ spa: { enabled: false, prerender: { outputPath: '/index' } } }",
                False,
            ),
            ('options from code', 'options', False),
            # Nitro serves the prerendered pages from its server.
            ('prerender with nitro', '{ prerender: { enabled: true } }', True),
        ):
            with self.subTest(case=label):
                self.assertEqual(
                    self._tanstack(options, nitro), '.output/.amplify'
                )

    def test_an_analog_app_with_a_server(self):
        self._write(
            'vite.config.ts',
            'export default defineConfig(() => ({ plugins: [analog()] }));\n',
        )
        self.assertEqual(
            self._config('analog')['output_directory'],
            'dist/analog/.amplify',
        )


class TestBuildsWithAdapter(unittest.TestCase):
    def test_an_amplify_folder_next_to_the_config_or_in_a_build_folder(self):
        for output in (
            '.amplify',
            './.amplify',
            '.amplify/',
            '.output/.amplify',
            'dist/analog/.amplify',
        ):
            with self.subTest(output=output):
                self.assertTrue(
                    builds_with_adapter({'output_directory': output})
                )

    def test_any_other_folder(self):
        for output in (
            'dist',
            'build/client',
            '.amplify-out',
            '/abs/.amplify',
            '../elsewhere/.amplify',
            '',
        ):
            with self.subTest(output=output):
                self.assertFalse(
                    builds_with_adapter({'output_directory': output})
                )

    def test_no_block(self):
        self.assertFalse(builds_with_adapter(None))
        self.assertFalse(builds_with_adapter({'output_directory': None}))


class TestSetup(_TempApp):
    def test_remix_installs_the_adapter_then_its_server(self):
        self._lock('pnpm')
        self.assertEqual(
            adapter_install_commands('remix', self._tmpdir),
            [
                'pnpm add -D @aws-amplifygen3/adapter-nodejs',
                'pnpm add express @remix-run/express',
            ],
        )

    def test_a_package_the_app_has_is_not_installed_again(self):
        self._write(
            'package.json',
            json.dumps({'dependencies': {'nitro': '^3.0.0'}}),
        )
        self.assertEqual(
            adapter_install_commands(
                'solidstart', self._tmpdir, app_dir=self._tmpdir
            ),
            ['npm install -D @aws-amplifygen3/adapter-nodejs'],
        )
        self._write(
            'package.json',
            json.dumps({'dependencies': {'express': '^4.0.0'}}),
        )
        self.assertEqual(
            adapter_install_commands(
                'remix', self._tmpdir, app_dir=self._tmpdir
            )[1],
            'npm install @remix-run/express',
        )

    def test_analog_installs_the_adapter_alone(self):
        self.assertEqual(
            adapter_install_commands('analog', self._tmpdir),
            ['npm install -D @aws-amplifygen3/adapter-nodejs'],
        )

    def test_no_commands_for_a_framework_with_no_adapter_package(self):
        self.assertEqual(adapter_install_commands('vite', self._tmpdir), [])

    def test_the_offer_names_every_command(self):
        self.assertEqual(install_commands_text(['a b']), '"a b"')
        self.assertEqual(
            install_commands_text(['a b', 'c d']), '"a b" and "c d"'
        )

    def test_the_offer_says_a_dev_adapter_goes_to_devdependencies(self):
        self.assertEqual(
            adapter_install_offer(
                'nodeserver',
                ['npm install -D @aws-amplifygen3/adapter-nodejs'],
            ),
            'Install it to devDependencies with '
            '"npm install -D @aws-amplifygen3/adapter-nodejs"',
        )

    def test_the_offer_says_nothing_more_for_a_regular_dependency(self):
        self.assertEqual(
            adapter_install_offer(
                'astro', ['npm install @aws-amplifygen3/adapter-astro']
            ),
            'Install it with "npm install @aws-amplifygen3/adapter-astro"',
        )

    def test_the_offer_names_what_the_server_needs_apart(self):
        self.assertEqual(
            adapter_install_offer(
                'tanstackstart',
                [
                    'npm install -D @aws-amplifygen3/adapter-nodejs',
                    'npm install nitro',
                ],
            ),
            'Install it to devDependencies with '
            '"npm install -D @aws-amplifygen3/adapter-nodejs", '
            'and Nitro with "npm install nitro"',
        )

    def test_remix_is_wired_once_server_mjs_exists(self):
        self.assertFalse(adapter_is_wired('remix', self._tmpdir))
        self._write('server.mjs', '// anything\n')
        self.assertTrue(adapter_is_wired('remix', self._tmpdir))

    def test_tanstack_start_is_wired_by_the_nitro_plugin(self):
        self._write('vite.config.ts', "import { tanstackStart } from 'x';\n")
        self.assertFalse(adapter_is_wired('tanstackstart', self._tmpdir))
        self._write('vite.config.ts', "import { nitro } from 'nitro/vite';\n")
        self.assertTrue(adapter_is_wired('tanstackstart', self._tmpdir))

    def test_solidstart_1_builds_with_nitro_already(self):
        self._write('app.config.ts', 'export default defineConfig({});\n')
        self.assertTrue(adapter_is_wired('solidstart', self._tmpdir))

    def test_analog_has_nothing_to_wire(self):
        self.assertTrue(adapter_is_wired('analog', self._tmpdir))
        self.assertIsNone(adapter_config_step('analog', self._tmpdir))

    def test_remix_server_file_is_printed_whole(self):
        step = adapter_config_step('remix', self._tmpdir)
        self.assertIn('only once server.mjs exists:', step)
        server = os.path.join(self._tmpdir, 'server.mjs')
        self.assertIn(f'  Create {server}:', step)
        self.assertNotIn('...', step)
        for line in CONFIGURED_ADAPTERS['remix']['config_lines']:
            self.assertIn(line, step)
        # Blank lines in the file carry no indentation.
        self.assertNotIn('\n    \n', step)

    def test_the_server_file_listens_on_loopback_unless_told_otherwise(self):
        server = '\n'.join(CONFIGURED_ADAPTERS['remix']['config_lines'])
        self.assertIn("process.env.HOST ?? '127.0.0.1'", server)
        self.assertIn('process.env.PORT', server)

    def test_the_steps_say_a_dev_adapter_goes_to_devdependencies(self):
        steps = adapter_setup_steps('nodeserver', '.', self._tmpdir)
        self.assertIn(
            '  1. Install it to devDependencies:\n'
            '       npm install -D @aws-amplifygen3/adapter-nodejs\n',
            steps,
        )

    def test_the_steps_say_nothing_more_for_a_regular_dependency(self):
        steps = adapter_setup_steps('astro', '.', self._tmpdir)
        self.assertIn(
            '  1. Install it:\n'
            '       npm install @aws-amplifygen3/adapter-astro\n',
            steps,
        )

    def test_remix_setup_steps_are_numbered(self):
        steps = adapter_setup_steps('remix', self._tmpdir, self._tmpdir)
        self.assertIn('build needs it to write .amplify:', steps)
        self.assertIn('  1. Install it to devDependencies in ', steps)
        self.assertIn('npm install -D @aws-amplifygen3/adapter-nodejs', steps)
        self.assertIn(
            '  2. Install Express and the Remix request handler in ', steps
        )
        self.assertIn('npm install express @remix-run/express', steps)
        self.assertIn('  3. Create ', steps)

    def test_a_nitro_step_names_the_plugin(self):
        step = adapter_config_step('tanstackstart', self._tmpdir)
        self.assertIn(
            'writes .output/.amplify only once the Nitro plugin is in the '
            'Vite config:',
            step,
        )
        self.assertIn('add the Nitro plugin after tanstackStart()', step)
        self.assertIn("import { nitro } from 'nitro/vite';", step)

    def test_analog_setup_is_the_install_alone(self):
        steps = adapter_setup_steps('analog', self._tmpdir, self._tmpdir)
        self.assertIn('  1. Install it', steps)
        self.assertNotIn('  2. ', steps)


class _FakeCompleted:
    def __init__(self, returncode=0):
        self.returncode = returncode
        self.stdout = ''
        self.stderr = 'failed\n' if returncode else ''


class TestInstall(_TempApp):
    def test_installs_the_adapter_then_the_servers_packages(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            return _FakeCompleted()

        self.assertTrue(
            install_adapter_package(
                'remix',
                app_dir=self._tmpdir,
                lockfile_root=self._tmpdir,
                _run=fake_run,
            )
        )
        self.assertEqual(
            calls,
            [
                ['npm', 'install', '-D', '@aws-amplifygen3/adapter-nodejs'],
                ['npm', 'install', 'express', '@remix-run/express'],
            ],
        )

    def test_stops_at_the_first_failure(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            return _FakeCompleted(returncode=1)

        with mock.patch('sys.stderr', new=io.StringIO()):
            self.assertFalse(
                install_adapter_package(
                    'remix',
                    app_dir=self._tmpdir,
                    lockfile_root=self._tmpdir,
                    _run=fake_run,
                )
            )
        self.assertEqual(len(calls), 1)


class TestTheOffer(_TempApp):
    """``create`` and ``deploy`` offer the Node.js adapter as they offer the
    others, and an adapter with nothing to set leaves nothing to print."""

    def setUp(self):
        super().setUp()
        session = mock.MagicMock()
        self.create = CreateCommand(session)
        self.deploy = DeployCommand(session)

    def _app(self, deps):
        self._write('package.json', json.dumps({'dependencies': deps}))

    def _installs(self, module):
        return mock.patch(
            f'awscli.customizations.amplifygen3.{module}'
            '.install_adapter_package',
            return_value=True,
        )

    def test_create_prints_nothing_more_once_analog_is_installed(self):
        self._app({'@analogjs/platform': '^3.0.0'})
        with self._installs('app.create'):
            with mock.patch('sys.stdout', new=io.StringIO()):
                summary = self.create._setup_adapter(
                    'analog', self._tmpdir, True
                )
        self.assertEqual(summary, '')

    def test_deploy_prints_nothing_more_once_analog_is_installed(self):
        self._app({'@analogjs/platform': '^3.0.0'})
        stderr = io.StringIO()
        with self._installs('deploy.command'):
            with mock.patch('sys.stderr', new=stderr):
                self.deploy._offer_adapter_install(
                    'analog', self._tmpdir, True
                )
        self.assertEqual(
            stderr.getvalue(), 'Installing the Node.js adapter...\n'
        )

    def test_create_leaves_remixs_server_file_to_the_user(self):
        self._app({'@remix-run/react': '^2.16.8'})
        with self._installs('app.create'):
            with mock.patch('sys.stdout', new=io.StringIO()):
                summary = self.create._setup_adapter(
                    'remix', self._tmpdir, True
                )
        self.assertIn('Create ', summary)
        self.assertIn('server.mjs', summary)
        self.assertFalse(
            os.path.exists(os.path.join(self._tmpdir, 'server.mjs'))
        )

    def test_the_offer_names_both_install_commands(self):
        self._app({'@remix-run/react': '^2.16.8'})
        with mock.patch(
            'awscli.customizations.amplifygen3.app.create.confirm_offer',
            return_value=False,
        ) as offer:
            self.create._setup_adapter('remix', self._tmpdir, False)
        self.assertIn(
            'Install it to devDependencies with '
            '"npm install -D @aws-amplifygen3/adapter-nodejs", and Express '
            'and the Remix request handler with '
            '"npm install express @remix-run/express"?',
            offer.call_args[0][0],
        )

    def test_create_and_deploy_ask_to_install_to_devdependencies(self):
        self._app({'express': '^5.0.0'})
        expected = (
            'This app needs the Node.js framework adapter. Install it to '
            'devDependencies with '
            '"npm install -D @aws-amplifygen3/adapter-nodejs"?'
        )
        with mock.patch(
            'awscli.customizations.amplifygen3.app.create.confirm_offer',
            return_value=False,
        ) as offer:
            self.create._setup_adapter('nodeserver', self._tmpdir, False)
        self.assertEqual(offer.call_args[0][0], expected)
        with mock.patch(
            'awscli.customizations.amplifygen3.deploy.command.confirm_offer',
            return_value=False,
        ) as offer:
            with mock.patch('sys.stderr', new=io.StringIO()):
                self.deploy._offer_adapter_install(
                    'nodeserver', self._tmpdir, False
                )
        self.assertEqual(offer.call_args[0][0], expected)

    def test_an_app_wired_before_the_install_gets_no_step(self):
        # The SolidStart template comes with its Nitro plugin.
        self._app({'@solidjs/start': '^2.0.0'})
        self._write('vite.config.ts', 'import { nitro } from "nitro/vite";\n')
        with self._installs('app.create'):
            with mock.patch('sys.stdout', new=io.StringIO()):
                summary = self.create._setup_adapter(
                    'solidstart', self._tmpdir, True
                )
        self.assertEqual(summary, '')
        stderr = io.StringIO()
        with self._installs('deploy.command'):
            with mock.patch('sys.stderr', new=stderr):
                self.deploy._offer_adapter_install(
                    'solidstart', self._tmpdir, True
                )
        self.assertNotIn('One step left', stderr.getvalue())

    def test_a_set_up_remix_app_says_nothing(self):
        self._app(
            {
                '@remix-run/react': '^2.16.8',
                '@aws-amplifygen3/adapter-nodejs': '^1.0.0',
            }
        )
        self._write('server.mjs', '// the server\n')
        self.assertEqual(
            self.create._setup_adapter('remix', self._tmpdir, True), ''
        )


if __name__ == '__main__':
    unittest.main()
