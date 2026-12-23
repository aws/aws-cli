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
"""Express, Fastify, Koa and Hono apps (the ``nodeserver`` framework).

An app that depends on one of them runs a Node.js HTTP server, which
``@aws-amplifygen3/adapter-nodejs`` packages from the file that starts it.
These cover how the app is detected, how that file is found, the build
config each app gets, and the warning ``create`` and ``deploy`` print
when the build would leave the server out.
"""

import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from awscli.customizations.amplifygen3.framework import (
    NODE_SERVER,
    NODE_SERVER_PACKAGES,
    adapter_install_commands,
    adapter_is_wired,
    detect_framework,
    get_build_config,
    node_server_files,
    node_server_notice,
    resolve_build_config,
    server_rendering_notice,
)
from tests.unit.customizations.amplifygen3.app import test_create

_ADAPTER = 'npx @aws-amplifygen3/adapter-nodejs build --entrypoint'


class _TempApp(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write(self, name, text='// file\n'):
        path = os.path.join(self._tmpdir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(text)

    def _app(self, dependencies=None, dev=None, scripts=None, **fields):
        package_json = dict(fields)
        if dependencies is not None:
            package_json['dependencies'] = dependencies
        if dev is not None:
            package_json['devDependencies'] = dev
        if scripts is not None:
            package_json['scripts'] = scripts
        self._write('package.json', json.dumps(package_json))

    def _express(self, start=None, dev=None, **fields):
        self._app(
            {'express': '^5.1.0'},
            dev=dev,
            scripts={'start': start} if start else None,
            **fields,
        )

    def _files(self):
        return node_server_files(self._tmpdir)


class TestDetection(_TempApp):
    def test_each_server_package_is_a_node_server(self):
        for package in NODE_SERVER_PACKAGES:
            with self.subTest(package=package):
                self._app({package: '^1.2.0'})
                self.assertEqual(
                    detect_framework(self._tmpdir), (NODE_SERVER, (1, 2, 0))
                )

    def test_the_server_wins_over_the_frontend_it_builds(self):
        for frontend in ('vite', 'react-scripts', 'vue', 'webpack'):
            with self.subTest(frontend=frontend):
                self._app({'express': '^5.0.0'}, dev={frontend: '^7.0.0'})
                self.assertEqual(
                    detect_framework(self._tmpdir)[0], NODE_SERVER
                )

    def test_a_framework_that_runs_its_own_server_wins(self):
        for package, framework in (
            ('@remix-run/react', 'remix'),
            ('next', 'nextjs'),
            ('@angular/core', 'angular'),
        ):
            with self.subTest(framework=framework):
                self._app({package: '^2.0.0', 'express': '^4.0.0'})
                self.assertEqual(detect_framework(self._tmpdir)[0], framework)

    def test_a_server_in_dev_dependencies_is_a_dev_tool(self):
        self._app(dev={'express': '^5.0.0', 'vite': '^7.0.0'})
        self.assertEqual(detect_framework(self._tmpdir)[0], 'vite')

    def test_hono_alone_runs_on_other_runtimes(self):
        self._app({'hono': '^4.0.0'}, dev={'vite': '^7.0.0'})
        self.assertEqual(detect_framework(self._tmpdir)[0], 'vite')

    def test_skip_passes_a_framework_over(self):
        self._app({'express': '^5.0.0'}, dev={'vite': '^7.0.0'})
        self.assertEqual(
            detect_framework(self._tmpdir, skip=(NODE_SERVER,))[0], 'vite'
        )


class TestTheServerFile(_TempApp):
    def test_the_file_the_start_script_runs(self):
        for start, expected in (
            ('node server.js', 'server.js'),
            ('node ./dist/server.mjs', 'dist/server.mjs'),
            ('cross-env NODE_ENV=production node server.cjs', 'server.cjs'),
            ('NODE_ENV=production node index.js', 'index.js'),
            (
                'node --env-file .env --import ./tracing.mjs dist/main.js',
                'dist/main.js',
            ),
            ('node --enable-source-maps=true -- app.js', 'app.js'),
            ('npm run build && node dist/index.js', 'dist/index.js'),
        ):
            with self.subTest(start=start):
                self._express(start)
                self.assertEqual(self._files(), (expected, None))

    def test_a_file_the_build_writes_need_not_exist_yet(self):
        self._express('node dist/server.js')
        self.assertFalse(
            os.path.exists(os.path.join(self._tmpdir, 'dist/server.js'))
        )
        self.assertEqual(self._files()[0], 'dist/server.js')

    def test_a_path_without_an_extension_resolves_as_node_does(self):
        # The Vite SSR templates start `node server`.
        self._express('cross-env NODE_ENV=production node server')
        self.assertEqual(self._files()[0], 'server.js')
        # express-generator's bin/www is a file with no extension.
        self._write('bin/www')
        self._express('node ./bin/www')
        self.assertEqual(self._files()[0], 'bin/www')
        self._write('lib/index.js')
        self._express('node lib')
        self.assertEqual(self._files()[0], 'lib/index.js')

    def test_node_dot_runs_main(self):
        self._express('node .', main='src/app.js')
        self.assertEqual(self._files()[0], 'src/app.js')

    def test_scripts_run_by_name_are_followed(self):
        for start in (
            'npm run serve',
            'npm run-script serve',
            'yarn serve',
            'yarn run serve',
            'pnpm serve',
            'pnpm run serve',
            'bun run serve',
        ):
            with self.subTest(start=start):
                self._app(
                    {'fastify': '^5.0.0'},
                    scripts={'start': start, 'serve': 'node app.mjs'},
                )
                self.assertEqual(self._files()[0], 'app.mjs')

    def test_a_script_that_runs_itself_ends(self):
        self._app(
            {'koa': '^2.0.0'},
            scripts={'start': 'npm start', 'a': 'npm run b', 'b': 'npm run a'},
        )
        self.assertEqual(self._files(), (None, None))
        self._app(
            {'koa': '^2.0.0'}, scripts={'start': 'yarn a', 'a': 'yarn start'}
        )
        self.assertEqual(self._files(), (None, None))

    def test_a_typescript_server(self):
        for start, expected in (
            ('tsx server/index.ts', 'server/index.ts'),
            ('tsx watch src/index.ts', 'src/index.ts'),
            ('npx tsx src/index.mts', 'src/index.mts'),
            ('ts-node --project tsconfig.json src/main.ts', 'src/main.ts'),
            (
                'node --experimental-strip-types server/amplify.ts',
                'server/amplify.ts',
            ),
            ('node --import tsx server.ts', 'server.ts'),
        ):
            with self.subTest(start=start):
                self._express(start)
                self.assertEqual(self._files(), (None, expected))

    def test_javascript_wins_over_typescript(self):
        self._write('dist/index.js')
        self._express('tsx src/index.ts', main='dist/index.js')
        self.assertEqual(self._files(), ('dist/index.js', 'src/index.ts'))

    def test_main_only_when_it_is_a_file(self):
        # `npm init` writes main: index.js whether or not there is one.
        self._express(main='index.js')
        self.assertEqual(self._files(), (None, None))
        self._write('index.js')
        self.assertEqual(self._files(), ('index.js', None))

    def test_one_server_file_at_the_root(self):
        self._express()
        self._write('server.mjs')
        self.assertEqual(self._files(), ('server.mjs', None))
        # Two are ambiguous, as the adapter's own inference finds them.
        self._write('server.js')
        self.assertEqual(self._files(), (None, None))

    def test_nothing_that_runs_a_file(self):
        for start in (
            'node -e "require(\'./server\')"',
            'node --test',
            'fastify start -l info app.js',
            'vite preview',
            'node server.js > server.log',
            'node ../shared/server.js',
            'node /srv/server.js',
        ):
            with self.subTest(start=start):
                self._express(start)
                self.assertEqual(self._files(), (None, None))


class TestBuildConfig(_TempApp):
    def _config(self):
        return get_build_config(
            NODE_SERVER, (5,), self._tmpdir, app_dir=self._tmpdir
        )

    def test_the_adapter_packages_the_server(self):
        self._express('node dist-server/amplify.js', dev={'vite': '^7.0.0'})
        self.assertEqual(
            self._config(),
            {
                'install': 'npm install',
                'build': f'{_ADAPTER} dist-server/amplify.js',
                'output_directory': '.amplify',
            },
        )

    def test_the_adapter_runs_from_the_apps_own_install(self):
        self._write('pnpm-lock.yaml', '')
        self._express('node server.js')
        config = self._config()
        self.assertEqual(config['install'], 'pnpm install --frozen-lockfile')
        self.assertEqual(
            config['build'],
            'pnpm exec adapter-nodejs build --entrypoint server.js',
        )

    def test_the_file_is_quoted_for_the_shell(self):
        self._express('node "my server.js"')
        self.assertEqual(self._config()['build'], f"{_ADAPTER} 'my server.js'")

    def test_without_a_javascript_file_the_frontend_build_is_kept(self):
        # The report: an Express + Vite app whose server is TypeScript.
        self._express(
            'node --experimental-strip-types server/amplify.ts',
            dev={'vite': '^7.0.0'},
        )
        self.assertEqual(
            self._config(),
            {
                'install': 'npm install',
                'build': 'npm run build',
                'output_directory': 'dist',
            },
        )
        self._express(dev={'react-scripts': '^5.0.0'})
        self.assertEqual(self._config()['output_directory'], 'build')

    def test_without_a_file_or_a_frontend_the_npm_block(self):
        self._express()
        self.assertEqual(
            self._config(),
            {
                'install': 'npm install',
                'build': 'npm run build',
                'output_directory': 'dist',
            },
        )

    def test_with_no_app_dir_the_lock_file_root_is_read(self):
        self._express('node server.js')
        self.assertEqual(
            get_build_config(NODE_SERVER, (0,), self._tmpdir)['build'],
            f'{_ADAPTER} server.js',
        )

    def test_create_and_deploy_detect_it(self):
        self._express('node server.js', dev={'vite': '^7.0.0'})
        build_config, framework = resolve_build_config(self._tmpdir)
        self.assertEqual(framework[0], NODE_SERVER)
        self.assertEqual(build_config['build'], f'{_ADAPTER} server.js')

    def test_the_adapter_is_offered_with_nothing_to_wire(self):
        self.assertEqual(
            adapter_install_commands(NODE_SERVER, self._tmpdir),
            ['npm install -D @aws-amplifygen3/adapter-nodejs'],
        )
        self.assertTrue(adapter_is_wired(NODE_SERVER, self._tmpdir))


class TestNotice(_TempApp):
    def _notice(self):
        return server_rendering_notice(NODE_SERVER, self._tmpdir)

    def test_a_javascript_server_the_deploy_block_leaves_out(self):
        self._express('node server.js')
        notice = self._notice()
        self.assertIn('This app runs an Express server (', notice)
        self.assertIn(
            "deploy block in amplify.jsonc doesn't package it", notice
        )
        self.assertIn(f'\n  {_ADAPTER} server.js\n', notice)
        self.assertIn('output_directory to .amplify', notice)

    def test_a_typescript_server(self):
        self._express('tsx watch server/index.ts')
        notice = self._notice()
        self.assertIn('server/index.ts, which is TypeScript', notice)
        self.assertIn('compile the server to JavaScript', notice)
        self.assertIn(f'\n  {_ADAPTER} <compiled server file>\n', notice)

    def test_no_server_file(self):
        self._app(
            {'fastify': '^5.0.0'}, scripts={'start': 'fastify start app.js'}
        )
        notice = self._notice()
        self.assertIn('This app depends on Fastify, but no file', notice)
        self.assertIn(f'\n  {_ADAPTER} <server file>\n', notice)
        self.assertIn('listening on HOST and PORT', notice)

    def test_names_the_install_until_the_adapter_is_a_dependency(self):
        self._express('node server.js')
        self.assertIn(
            'Install the adapter first: npm install -D '
            '@aws-amplifygen3/adapter-nodejs',
            self._notice(),
        )
        self._express(
            'node server.js', dev={'@aws-amplifygen3/adapter-nodejs': '^1'}
        )
        self.assertNotIn('Install the adapter', self._notice())

    def test_the_command_follows_the_lock_file_at_the_upload_root(self):
        self._express('node server.js')
        self._write('yarn.lock', '# yarn lockfile v1\n')
        notice = node_server_notice(self._tmpdir, self._tmpdir)
        self.assertIn(
            '  yarn adapter-nodejs build --entrypoint server.js', notice
        )
        self.assertIn('yarn add -D @aws-amplifygen3/adapter-nodejs', notice)

    def test_silent_without_a_server_dependency(self):
        self._app(dev={'express': '^5.0.0'})
        self.assertIsNone(self._notice())
        self.assertIsNone(server_rendering_notice('vite', self._tmpdir))


class TestCreateWarns(unittest.TestCase):
    """``create`` warns beside its summary when the build leaves the server
    out."""

    _run_happy_path = test_create.TestPostCreateMessaging._run_happy_path

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmpdir = tempfile.mkdtemp()
        os.chdir(self._tmpdir)

    def tearDown(self):
        os.chdir(self._cwd)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_create_warns_for_a_typescript_server(self):
        with open('package.json', 'w', encoding='utf-8') as f:
            json.dump(
                {
                    'dependencies': {'express': '^5.1.0'},
                    'devDependencies': {'vite': '^7.0.0'},
                    'scripts': {'start': 'tsx server/amplify.ts'},
                },
                f,
            )
        stderr = io.StringIO()
        with mock.patch('sys.stderr', new=stderr):
            self._run_happy_path(detect_framework_return=(NODE_SERVER, (5,)))
        self.assertIn(
            'This app runs an Express server from server/amplify.ts',
            stderr.getvalue(),
        )


if __name__ == '__main__':
    unittest.main()
