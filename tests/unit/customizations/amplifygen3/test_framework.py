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
import subprocess
import tempfile
import unittest
from io import StringIO
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.framework import (
    BUILD_COMMANDS,
    CONFIG_PORT_UNREAD,
    DEFAULT_OUTPUT_DIRECTORY,
    DEV_COMMANDS,
    EXEC_COMMANDS,
    FRAMEWORK_MAP,
    INSTALL_COMMANDS,
    LEGACY_OUTPUT_DIRECTORIES,
    LOCK_FILES,
    OUTPUT_DIRECTORIES,
    RUN_SCRIPT_COMMANDS,
    STATIC_BUILDS,
    DevServer,
    angular_serve_port,
    complete_build_config,
    detect_framework,
    detect_package_manager,
    dev_command,
    dev_command_argv,
    dev_script,
    exec_command,
    get_build_config,
    get_default_build_config,
    get_fallback_build_config,
    get_static_build_config,
    host_is_loopback,
    install_adapter_package,
    install_framework_adapter,
    js_server_port,
    resolve_build_command,
    is_static_site,
    prebuilt_deploy_command,
    resolve_build_config,
    static_site_notice,
    resolve_install_command,
    resolve_output_directory,
    static_build_directories,
    static_output_directory,
    spawnable_argv,
    _STATIC_OUTPUT_READERS,
)
from awscli.customizations.amplifygen3 import framework as framework_mod


class TestDetectFramework(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write_package_json(self, data):
        path = os.path.join(self._tmpdir, 'package.json')
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f)

    # ------------------------------------------------------------------
    # Next.js
    # ------------------------------------------------------------------

    def test_nextjs_gte_16_detected(self):
        self._write_package_json({'dependencies': {'next': '^16.0.0'}})
        result = detect_framework(self._tmpdir)
        self.assertIsNotNone(result)
        framework, version = result
        self.assertEqual(framework, 'nextjs')
        self.assertGreaterEqual(version, (16,))

    def test_nextjs_lt_16_detected(self):
        self._write_package_json({'dependencies': {'next': '^14.0.0'}})
        result = detect_framework(self._tmpdir)
        self.assertIsNotNone(result)
        framework, version = result
        self.assertEqual(framework, 'nextjs')
        self.assertLess(version, (16,))

    def test_nextjs_in_dev_dependencies(self):
        self._write_package_json({'devDependencies': {'next': '15.0.0'}})
        framework, _ = detect_framework(self._tmpdir)
        self.assertEqual(framework, 'nextjs')

    def test_nextjs_latest_tag_treated_as_version_zero(self):
        self._write_package_json({'dependencies': {'next': 'latest'}})
        framework, version = detect_framework(self._tmpdir)
        self.assertEqual(framework, 'nextjs')
        self.assertEqual(version, (0,))

    def test_nextjs_wildcard_treated_as_version_zero(self):
        self._write_package_json({'dependencies': {'next': '*'}})
        framework, version = detect_framework(self._tmpdir)
        self.assertEqual(framework, 'nextjs')
        self.assertEqual(version, (0,))

    def test_nextjs_empty_version_treated_as_version_zero(self):
        self._write_package_json({'dependencies': {'next': ''}})
        framework, version = detect_framework(self._tmpdir)
        self.assertEqual(framework, 'nextjs')
        self.assertEqual(version, (0,))

    # ------------------------------------------------------------------
    # Other frameworks
    # ------------------------------------------------------------------

    def test_nuxtjs_detected(self):
        self._write_package_json({'dependencies': {'nuxt': '^3.0.0'}})
        framework, _ = detect_framework(self._tmpdir)
        self.assertEqual(framework, 'nuxtjs')

    def test_sveltekit_detected(self):
        self._write_package_json({'dependencies': {'@sveltejs/kit': '^2.0.0'}})
        framework, _ = detect_framework(self._tmpdir)
        self.assertEqual(framework, 'sveltekit')

    def test_remix_detected_via_react_package(self):
        self._write_package_json(
            {'dependencies': {'@remix-run/react': '^2.0.0'}}
        )
        framework, _ = detect_framework(self._tmpdir)
        self.assertEqual(framework, 'remix')

    def test_remix_detected_via_node_package(self):
        self._write_package_json(
            {'dependencies': {'@remix-run/node': '^2.0.0'}}
        )
        framework, _ = detect_framework(self._tmpdir)
        self.assertEqual(framework, 'remix')

    def test_astro_detected(self):
        self._write_package_json({'dependencies': {'astro': '^4.0.0'}})
        framework, _ = detect_framework(self._tmpdir)
        self.assertEqual(framework, 'astro')

    # ------------------------------------------------------------------
    # No framework
    # ------------------------------------------------------------------

    def test_no_framework_returns_none(self):
        self._write_package_json({'dependencies': {'lodash': '^4.0.0'}})
        self.assertIsNone(detect_framework(self._tmpdir))

    def test_no_package_json_returns_none(self):
        self.assertIsNone(detect_framework(self._tmpdir))

    def test_malformed_package_json_returns_none(self):
        path = os.path.join(self._tmpdir, 'package.json')
        with open(path, 'w') as f:
            f.write('not valid json')
        self.assertIsNone(detect_framework(self._tmpdir))


class TestDetectAdditionalFrameworks(unittest.TestCase):
    """The frameworks ported from the console's OUTPUT_DIRECTORIES table are
    detectable, so their output directories are reachable.
    """

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _detect(self, *dep_names):
        deps = {name: '^1.0.0' for name in dep_names}
        path = os.path.join(self._tmpdir, 'package.json')
        with open(path, 'w', encoding='utf-8') as f:
            json.dump({'dependencies': deps}, f)
        result = detect_framework(self._tmpdir)
        return result[0] if result else None

    def test_each_framework_is_detected_from_its_key(self):
        cases = {
            'vite': 'vite',
            'gatsby': 'gatsby',
            '@angular/core': 'angular',
            '@docusaurus/core': 'docusaurus',
            '@11ty/eleventy': 'eleventy',
            'vuepress': 'vuepress',
            'vitepress': 'vitepress',
            '@tanstack/react-start': 'tanstackstart',
            '@tanstack/start': 'tanstackstart',
            '@solidjs/start': 'solidstart',
            'solid-start': 'solidstart',
            '@analogjs/platform': 'analog',
            '@shopify/hydrogen': 'hydrogen',
            '@redwoodjs/core': 'redwood',
            '@react-router/dev': 'reactrouter',
            'react-scripts': 'createreactapp',
            'meteor-node-stubs': 'meteor',
            'vue': 'vue',
            'svelte': 'svelte',
            'webpack': 'webpack',
        }
        for dep, expected in cases.items():
            with self.subTest(dep=dep):
                self.assertEqual(self._detect(dep), expected)

    # ------------------------------------------------------------------
    # Priority: a specific framework wins over the generic one it builds on
    # ------------------------------------------------------------------

    def test_sveltekit_wins_over_svelte_and_vite(self):
        self.assertEqual(
            self._detect('@sveltejs/kit', 'svelte', 'vite'), 'sveltekit'
        )

    def test_nuxt_wins_over_vue(self):
        self.assertEqual(self._detect('nuxt', 'vue'), 'nuxtjs')

    def test_nextjs_wins_over_webpack(self):
        self.assertEqual(self._detect('next', 'webpack'), 'nextjs')

    def test_vitepress_wins_over_vite(self):
        self.assertEqual(self._detect('vitepress', 'vite'), 'vitepress')

    def test_vuepress_wins_over_vue(self):
        self.assertEqual(self._detect('vuepress', 'vue'), 'vuepress')

    def test_hydrogen_wins_over_remix_and_vite(self):
        self.assertEqual(
            self._detect('@shopify/hydrogen', '@remix-run/react', 'vite'),
            'hydrogen',
        )

    def test_analog_wins_over_angular_and_vite(self):
        self.assertEqual(
            self._detect('@analogjs/platform', '@angular/core', 'vite'),
            'analog',
        )

    def test_tanstack_start_wins_over_vite(self):
        self.assertEqual(
            self._detect('@tanstack/react-start', 'vite'), 'tanstackstart'
        )

    def test_solid_start_wins_over_vite(self):
        self.assertEqual(self._detect('@solidjs/start', 'vite'), 'solidstart')

    def test_react_router_wins_over_remix(self):
        self.assertEqual(
            self._detect('@react-router/dev', '@remix-run/react'),
            'reactrouter',
        )

    def test_redwood_wins_over_react_scripts(self):
        self.assertEqual(
            self._detect('@redwoodjs/core', 'react-scripts'), 'redwood'
        )


class TestOutputDirectories(unittest.TestCase):
    """OUTPUT_DIRECTORIES is ported from the console's table, with two
    deliberate divergences, and every framework the CLI can detect has an
    entry so none silently falls back.
    """

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_every_detectable_framework_has_an_output_directory(self):
        self.assertEqual(set(FRAMEWORK_MAP), set(OUTPUT_DIRECTORIES))

    def test_matches_the_console_table_except_where_it_is_wrong(self):
        expected = {
            'nextjs': '.amplify',
            'nuxtjs': '.amplify',
            'astro': '.amplify',
            'vite': 'dist',
            'gatsby': 'public',
            # Diverges from the console's 'public'. See OUTPUT_DIRECTORIES.
            'sveltekit': '.amplify',
            # Diverges from the console's 'public', which is the v1 answer
            # the console's remix.config detection restricts it to. v2 is
            # packaged by the Node.js adapter (NODE_SERVER_BUILDS).
            'remix': '.amplify',
            'svelte': 'public',
            # These three diverge from the console too: the Node.js adapter
            # packages their Nitro server inside the folder it writes.
            'solidstart': '.output/.amplify',
            # Diverges from the console's 'build', which holds no page: a
            # single-page app serves its client build.
            'reactrouter': 'build/client',
            'docusaurus': 'build',
            'createreactapp': 'build',
            'vuepress': 'src/.vuepress/dist',
            'vitepress': 'docs/.vitepress/dist',
            'redwood': 'web/dist',
            'eleventy': '_site',
            'meteor': 'bundle',
            'angular': 'dist',
            'vue': 'dist',
            'analog': 'dist/analog/.amplify',
            'webpack': 'dist',
            'hydrogen': 'dist',
            'tanstackstart': '.output/.amplify',
            # Not in the console. The Node.js adapter packages the server.
            'nodeserver': '.amplify',
        }
        self.assertEqual(OUTPUT_DIRECTORIES, expected)

    def test_get_build_config_uses_the_table(self):
        # A Node.js server app builds into the table's folder once the file
        # that starts its server is found.
        with open(os.path.join(self._tmpdir, 'server.js'), 'w') as f:
            f.write('// the server\n')
        for framework, expected in OUTPUT_DIRECTORIES.items():
            with self.subTest(framework=framework):
                result = get_build_config(framework, None, self._tmpdir)
                self.assertEqual(result['output_directory'], expected)

    def test_framework_without_an_entry_falls_back_to_the_default(self):
        # Mirrors the console's Framework.Other mapping to dist.
        with patch.dict(
            'awscli.customizations.amplifygen3.framework.FRAMEWORK_MAP',
            {'fake-fw': {'detect_keys': ['fake']}},
        ):
            result = get_build_config('fake-fw', None, self._tmpdir)
        self.assertEqual(result['output_directory'], DEFAULT_OUTPUT_DIRECTORY)
        self.assertEqual(DEFAULT_OUTPUT_DIRECTORY, 'dist')


class TestResolveOutputDirectory(unittest.TestCase):
    """Only the frameworks in LEGACY_OUTPUT_DIRECTORIES read the version."""

    def test_remix_v1_is_the_classic_compiler_layout(self):
        self.assertEqual(resolve_output_directory('remix', (1,)), 'public')
        self.assertEqual(
            resolve_output_directory('remix', (1, 19, 3)), 'public'
        )

    def test_remix_v2_and_later_is_the_nodejs_adapter_output(self):
        for version in ((2,), (2, 15, 0), (3,), (9, 0)):
            with self.subTest(version=version):
                self.assertEqual(
                    resolve_output_directory('remix', version), '.amplify'
                )

    def test_remix_with_an_unknown_version_uses_the_current_layout(self):
        """_parse_version yields (0,) for specs like "latest". Guessing the
        modern directory makes --prebuilt fail loudly on an old project;
        guessing 'public' silently uploads a modern one with no built JS."""
        for version in (None, (0,), ()):
            with self.subTest(version=version):
                self.assertEqual(
                    resolve_output_directory('remix', version), '.amplify'
                )

    def test_unversioned_frameworks_ignore_the_version(self):
        for version in (None, (0,), (1,), (2,), (99,)):
            with self.subTest(version=version):
                self.assertEqual(
                    resolve_output_directory('sveltekit', version), '.amplify'
                )
                self.assertEqual(
                    resolve_output_directory('gatsby', version), 'public'
                )

    def test_unknown_framework_falls_back_to_the_default(self):
        self.assertEqual(
            resolve_output_directory('nope', (1,)), DEFAULT_OUTPUT_DIRECTORY
        )

    def test_every_legacy_entry_names_a_real_framework(self):
        """A typo'd key would silently never apply."""
        self.assertEqual(
            set(LEGACY_OUTPUT_DIRECTORIES) - set(FRAMEWORK_MAP), set()
        )


class TestGetDefaultBuildConfig(unittest.TestCase):
    """get_default_build_config returns the standard npm build block used
    when neither a framework nor a package.json is present (e.g. an empty
    directory). It always returns a config, and resolves the install command
    from lock-file presence like the other producers.
    """

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _create_lock_file(self):
        path = os.path.join(self._tmpdir, 'package-lock.json')
        with open(path, 'w') as f:
            f.write('{}')

    def test_returns_standard_npm_build_block(self):
        result = get_default_build_config(self._tmpdir)
        self.assertEqual(result['build'], 'npm run build')
        self.assertEqual(result['output_directory'], 'dist')

    def test_install_is_npm_install_when_no_lock_file(self):
        # An empty directory has no lock file, so npm ci would fail at build
        # time -- npm install is used instead.
        result = get_default_build_config(self._tmpdir)
        self.assertEqual(result['install'], 'npm install')

    def test_install_is_npm_ci_when_lock_file_exists(self):
        self._create_lock_file()
        result = get_default_build_config(self._tmpdir)
        self.assertEqual(result['install'], 'npm ci')

    def test_returns_new_dict_each_call(self):
        a = get_default_build_config(self._tmpdir)
        a['install'] = 'yarn'
        b = get_default_build_config(self._tmpdir)
        self.assertEqual(b['install'], 'npm install')

    def test_does_not_invoke_subprocess(self):
        with patch('subprocess.run') as mock_run:
            get_default_build_config(self._tmpdir)
        mock_run.assert_not_called()


class TestDetectPackageManager(unittest.TestCase):
    """detect_package_manager resolves the package manager from lock-file
    presence in LOCK_FILES priority order (pnpm > yarn > npm > bun), and
    returns None when no lock file is present.
    """

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write(self, *names):
        for name in names:
            with open(os.path.join(self._tmpdir, name), 'w') as f:
                f.write('')

    def test_returns_none_when_no_lock_file(self):
        self.assertIsNone(detect_package_manager(self._tmpdir))

    def test_pnpm_lock_detected(self):
        self._write('pnpm-lock.yaml')
        self.assertEqual(detect_package_manager(self._tmpdir), 'pnpm')

    def test_yarn_lock_detected(self):
        self._write('yarn.lock')
        self.assertEqual(detect_package_manager(self._tmpdir), 'yarn')

    def test_package_lock_detected_as_npm(self):
        self._write('package-lock.json')
        self.assertEqual(detect_package_manager(self._tmpdir), 'npm')

    def test_bun_lock_detected(self):
        self._write('bun.lock')
        self.assertEqual(detect_package_manager(self._tmpdir), 'bun')

    def test_bun_lockb_detected(self):
        self._write('bun.lockb')
        self.assertEqual(detect_package_manager(self._tmpdir), 'bun')

    def test_package_json_alone_is_not_a_lock_file(self):
        self._write('package.json')
        self.assertIsNone(detect_package_manager(self._tmpdir))

    def test_missing_directory_returns_none(self):
        missing = os.path.join(self._tmpdir, 'does-not-exist')
        self.assertIsNone(detect_package_manager(missing))

    # ------------------------------------------------------------------
    # Priority: first match in LOCK_FILES order wins
    # ------------------------------------------------------------------

    def test_pnpm_wins_over_every_other_lock_file(self):
        self._write(
            'pnpm-lock.yaml',
            'yarn.lock',
            'package-lock.json',
            'bun.lockb',
        )
        self.assertEqual(detect_package_manager(self._tmpdir), 'pnpm')

    def test_yarn_wins_over_npm_and_bun(self):
        self._write('yarn.lock', 'package-lock.json', 'bun.lockb')
        self.assertEqual(detect_package_manager(self._tmpdir), 'yarn')

    def test_npm_wins_over_bun(self):
        self._write('package-lock.json', 'bun.lockb')
        self.assertEqual(detect_package_manager(self._tmpdir), 'npm')

    def test_does_not_invoke_subprocess(self):
        with patch('subprocess.run') as mock_run:
            detect_package_manager(self._tmpdir)
        mock_run.assert_not_called()


class TestCommandTables(unittest.TestCase):
    """Every manager named in LOCK_FILES, plus the undetected (None) case,
    needs an entry in all three command tables -- the producers index them
    directly, so a missing key would raise KeyError.
    """

    def test_every_manager_has_an_entry_in_every_table(self):
        managers = {pm for _, pm in LOCK_FILES} | {None}
        for table in (INSTALL_COMMANDS, BUILD_COMMANDS, EXEC_COMMANDS):
            self.assertEqual(set(table), managers)

    def test_undetected_installs_without_ci(self):
        # npm ci requires a package-lock.json and fails without one, so the
        # no-lock-file case must not use it.
        self.assertEqual(INSTALL_COMMANDS[None], 'npm install')
        self.assertEqual(INSTALL_COMMANDS['npm'], 'npm ci')

    def test_yarn_exec_defaults_to_npx_not_dlx(self):
        # The table holds the Yarn 1 spelling; exec_command() upgrades it to
        # ``yarn dlx`` only when the lock file says Yarn 2+.
        self.assertEqual(EXEC_COMMANDS['yarn'], 'npx')


class TestResolveBuildCommand(unittest.TestCase):
    """resolve_build_command runs adapter frameworks through the manager's
    exec command and everything else through its run command.
    """

    def test_nextjs_uses_the_managers_exec_command(self):
        adapter = '@aws-amplifygen3/adapter-nextjs'
        self.assertEqual(
            resolve_build_command('nextjs', 'npm'), f'npx {adapter}'
        )
        self.assertEqual(
            resolve_build_command('nextjs', 'pnpm'), f'pnpm dlx {adapter}'
        )
        self.assertEqual(
            resolve_build_command('nextjs', 'bun'), f'bunx {adapter}'
        )

    def test_nextjs_falls_back_to_npx_when_undetected(self):
        self.assertEqual(
            resolve_build_command('nextjs', None),
            'npx @aws-amplifygen3/adapter-nextjs',
        )

    def test_other_frameworks_use_the_managers_run_command(self):
        self.assertEqual(resolve_build_command('nuxtjs', 'pnpm'), 'pnpm build')
        self.assertEqual(resolve_build_command('astro', 'yarn'), 'yarn build')
        self.assertEqual(
            resolve_build_command('remix', 'bun', version=(1,)),
            'bun run build',
        )
        self.assertEqual(
            resolve_build_command('sveltekit', 'npm'), 'npm run build'
        )

    def test_unknown_framework_uses_the_run_command(self):
        self.assertEqual(resolve_build_command(None, 'pnpm'), 'pnpm build')


class TestYarnExecCommand(unittest.TestCase):
    """``yarn dlx`` exists only on Yarn 2+. On Yarn 1 it fails with
    ``error Command "dlx" not found``, and yarn has no equivalent of its
    own, so npx is used instead.
    """

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write_yarn_lock(self, body):
        with open(os.path.join(self._tmpdir, 'yarn.lock'), 'w') as f:
            f.write(body)

    def test_yarn_classic_uses_npx(self):
        self._write_yarn_lock('# yarn lockfile v1\n')
        self.assertEqual(exec_command('yarn', self._tmpdir), 'npx')

    def test_yarn_berry_uses_dlx(self):
        self._write_yarn_lock('__metadata:\n  version: 8\n')
        self.assertEqual(exec_command('yarn', self._tmpdir), 'yarn dlx')

    def test_other_managers_are_unaffected_by_the_lock_file(self):
        self._write_yarn_lock('__metadata:\n  version: 8\n')
        self.assertEqual(exec_command('npm', self._tmpdir), 'npx')
        self.assertEqual(exec_command('pnpm', self._tmpdir), 'pnpm dlx')
        self.assertEqual(exec_command('bun', self._tmpdir), 'bunx')
        self.assertEqual(exec_command(None, self._tmpdir), 'npx')

    def test_nextjs_adapter_on_yarn_classic_avoids_dlx(self):
        # A Yarn 1 project must not be handed ``yarn dlx``.
        self._write_yarn_lock('# yarn lockfile v1\n')
        result = get_build_config('nextjs', None, self._tmpdir)
        self.assertEqual(
            result['build'], 'npx @aws-amplifygen3/adapter-nextjs'
        )
        self.assertNotIn('dlx', result['build'])
        # The install command still uses yarn -- only exec differs.
        self.assertEqual(result['install'], 'yarn install --frozen-lockfile')

    def test_nextjs_adapter_on_yarn_berry_uses_dlx(self):
        self._write_yarn_lock('__metadata:\n  version: 8\n')
        result = get_build_config('nextjs', None, self._tmpdir)
        self.assertEqual(
            result['build'], 'yarn dlx @aws-amplifygen3/adapter-nextjs'
        )
        self.assertEqual(result['install'], 'yarn install --immutable')


class TestResolveInstallCommand(unittest.TestCase):
    """resolve_install_command is the single source of the install command
    shared by every build-config producer, resolved from the detected
    package manager."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_npm_install_when_no_lock_file(self):
        self.assertEqual(resolve_install_command(self._tmpdir), 'npm install')

    def test_npm_ci_when_lock_file_exists(self):
        with open(os.path.join(self._tmpdir, 'package-lock.json'), 'w') as f:
            f.write('{}')
        self.assertEqual(resolve_install_command(self._tmpdir), 'npm ci')

    def test_package_json_alone_does_not_imply_npm_ci(self):
        with open(os.path.join(self._tmpdir, 'package.json'), 'w') as f:
            f.write('{}')
        self.assertEqual(resolve_install_command(self._tmpdir), 'npm install')

    def _write_lock(self, name):
        with open(os.path.join(self._tmpdir, name), 'w') as f:
            f.write('')

    def test_pnpm_lock_gets_frozen_lockfile(self):
        self._write_lock('pnpm-lock.yaml')
        self.assertEqual(
            resolve_install_command(self._tmpdir),
            'pnpm install --frozen-lockfile',
        )

    def test_bun_lock_gets_frozen_lockfile(self):
        self._write_lock('bun.lockb')
        self.assertEqual(
            resolve_install_command(self._tmpdir),
            'bun install --frozen-lockfile',
        )

    def test_yarn_classic_lock_gets_frozen_lockfile(self):
        with open(os.path.join(self._tmpdir, 'yarn.lock'), 'w') as f:
            f.write('# yarn lockfile v1\n')
        self.assertEqual(
            resolve_install_command(self._tmpdir),
            'yarn install --frozen-lockfile',
        )

    def test_yarn_berry_lock_gets_immutable(self):
        # --frozen-lockfile is only a deprecated alias on Yarn 2+.
        with open(os.path.join(self._tmpdir, 'yarn.lock'), 'w') as f:
            f.write('__metadata:\n  version: 8\n')
        self.assertEqual(
            resolve_install_command(self._tmpdir),
            'yarn install --immutable',
        )

    def test_empty_yarn_lock_gets_frozen_lockfile(self):
        # Ambiguous lock file: prefer the flag every yarn version accepts.
        self._write_lock('yarn.lock')
        self.assertEqual(
            resolve_install_command(self._tmpdir),
            'yarn install --frozen-lockfile',
        )

    def test_metadata_word_inside_a_classic_lock_is_not_berry(self):
        # The berry marker is a top-level key, so the word appearing in a
        # package name or URL must not flip the flag.
        with open(os.path.join(self._tmpdir, 'yarn.lock'), 'w') as f:
            f.write(
                '# yarn lockfile v1\n\n'
                '"__metadata-helper@^1.0.0":\n'
                '  version "1.0.0"\n'
                '  resolved "https://r.example.com/__metadata/-/x.tgz"\n'
            )
        self.assertEqual(
            resolve_install_command(self._tmpdir),
            'yarn install --frozen-lockfile',
        )

    def test_berry_metadata_key_after_a_comment_is_detected(self):
        # Berry lock files open with a comment block before __metadata.
        with open(os.path.join(self._tmpdir, 'yarn.lock'), 'w') as f:
            f.write(
                '# This file is generated by running "yarn install"\n'
                '# Manual changes might be lost - proceed with caution!\n\n'
                '__metadata:\n  version: 8\n  cacheKey: 10c0\n'
            )
        self.assertEqual(
            resolve_install_command(self._tmpdir),
            'yarn install --immutable',
        )


class TestLockfileRootResolution(unittest.TestCase):
    """The build-config producers accept a separate lockfile_root so
    ``deploy --filter`` can detect the framework in the app subdirectory
    while resolving npm ci vs npm install from the upload root, where the
    monorepo lock file actually lives."""

    def setUp(self):
        # Upload root holds the lock file; the app subdir does not.
        self._root = tempfile.mkdtemp()
        self._app = os.path.join(self._root, 'apps', 'web')
        os.makedirs(self._app)
        with open(os.path.join(self._app, 'package.json'), 'w') as f:
            f.write('{"name": "web"}')
        with open(os.path.join(self._root, 'package-lock.json'), 'w') as f:
            f.write('{}')

    def tearDown(self):
        shutil.rmtree(self._root, ignore_errors=True)

    def test_default_build_config_uses_lockfile_root(self):
        result = get_default_build_config(lockfile_root=self._root)
        self.assertEqual(result['install'], 'npm ci')

    def test_fallback_build_config_uses_lockfile_root(self):
        result = get_fallback_build_config(self._app, lockfile_root=self._root)
        self.assertEqual(result['install'], 'npm ci')

    def test_get_build_config_uses_lockfile_root(self):
        result = get_build_config('nextjs', None, lockfile_root=self._root)
        self.assertEqual(result['install'], 'npm ci')


class TestGetFallbackBuildConfig(unittest.TestCase):
    """get_fallback_build_config returns a minimal npm build config when a
    package.json is present but no supported framework was detected.
    """

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write_package_json(self):
        path = os.path.join(self._tmpdir, 'package.json')
        with open(path, 'w', encoding='utf-8') as f:
            json.dump({'name': 'my-app'}, f)

    def _create_lock_file(self):
        path = os.path.join(self._tmpdir, 'package-lock.json')
        with open(path, 'w') as f:
            f.write('{}')

    def test_returns_none_when_no_package_json(self):
        # No package.json means the directory is not an npm project — no
        # build config should be written.
        self.assertIsNone(get_fallback_build_config(self._tmpdir))

    def test_returns_dict_when_package_json_exists(self):
        self._write_package_json()
        result = get_fallback_build_config(self._tmpdir)
        self.assertIsNotNone(result)
        self.assertIsInstance(result, dict)

    def test_install_is_npm_ci_when_lock_file_exists(self):
        self._write_package_json()
        self._create_lock_file()
        result = get_fallback_build_config(
            self._tmpdir, lockfile_root=self._tmpdir
        )
        self.assertEqual(result['install'], 'npm ci')

    def test_install_is_npm_install_when_no_lock_file(self):
        self._write_package_json()
        result = get_fallback_build_config(
            self._tmpdir, lockfile_root=self._tmpdir
        )
        self.assertEqual(result['install'], 'npm install')

    def test_includes_standard_build_command(self):
        self._write_package_json()
        result = get_fallback_build_config(self._tmpdir)
        self.assertEqual(result['build'], 'npm run build')

    def test_includes_dist_output_directory(self):
        self._write_package_json()
        result = get_fallback_build_config(self._tmpdir)
        self.assertEqual(result['output_directory'], 'dist')

    def test_returns_new_dict_each_call(self):
        """Callers should be able to mutate without affecting future calls."""
        self._write_package_json()
        self._create_lock_file()
        a = get_fallback_build_config(self._tmpdir, lockfile_root=self._tmpdir)
        a['install'] = 'yarn'
        b = get_fallback_build_config(self._tmpdir, lockfile_root=self._tmpdir)
        self.assertEqual(b['install'], 'npm ci')

    def test_does_not_invoke_subprocess(self):
        self._write_package_json()
        with patch('subprocess.run') as mock_run:
            get_fallback_build_config(self._tmpdir)
        mock_run.assert_not_called()


class TestGetBuildConfig(unittest.TestCase):
    """get_build_config returns the deploy config dict for a detected
    framework without running any subprocess. Next.js uses the OpenNext
    adapter run via ``npx @aws-amplifygen3/adapter-nextjs`` regardless of version;
    all other frameworks use ``npm run build``.
    """

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _create_lock_file(self):
        path = os.path.join(self._tmpdir, 'package-lock.json')
        with open(path, 'w') as f:
            f.write('{}')

    def test_nextjs_uses_opennext_adapter(self):
        result = get_build_config('nextjs', (16, 3, 0), self._tmpdir)
        self.assertIsNotNone(result)
        self.assertEqual(result['install'], 'npm install')
        self.assertEqual(
            result['build'], 'npx @aws-amplifygen3/adapter-nextjs'
        )
        self.assertEqual(result['output_directory'], '.amplify')

    def test_nextjs_uses_opennext_adapter_with_lock_file(self):
        self._create_lock_file()
        result = get_build_config('nextjs', (16, 2, 0), self._tmpdir)
        self.assertIsNotNone(result)
        self.assertEqual(result['install'], 'npm ci')
        self.assertEqual(
            result['build'], 'npx @aws-amplifygen3/adapter-nextjs'
        )
        self.assertEqual(result['output_directory'], '.amplify')

    def test_nextjs_older_version_uses_same_opennext_adapter(self):
        result = get_build_config('nextjs', (14, 0, 0), self._tmpdir)
        self.assertIsNotNone(result)
        self.assertEqual(
            result['build'], 'npx @aws-amplifygen3/adapter-nextjs'
        )
        self.assertEqual(result['output_directory'], '.amplify')

    def test_nextjs_version_zero_uses_same_opennext_adapter(self):
        # Covers "latest", "*", and empty version strings which parse to (0,)
        result = get_build_config('nextjs', (0,), self._tmpdir)
        self.assertEqual(
            result['build'], 'npx @aws-amplifygen3/adapter-nextjs'
        )

    def test_nuxtjs_returns_build_config(self):
        result = get_build_config('nuxtjs', (3,), self._tmpdir)
        self.assertIsNotNone(result)
        self.assertEqual(result['build'], 'npm run build')
        self.assertEqual(result['output_directory'], '.amplify')

    def test_sveltekit_returns_build_config(self):
        result = get_build_config('sveltekit', (2,), self._tmpdir)
        self.assertIsNotNone(result)
        self.assertEqual(result['build'], 'npm run build')
        # What @aws-amplifygen3/adapter-sveltekit writes; SvelteKit's
        # static source directory is static/, never public/.
        self.assertEqual(result['output_directory'], '.amplify')

    def test_remix_v2_builds_through_the_nodejs_adapter(self):
        result = get_build_config('remix', (2,), self._tmpdir)
        self.assertIsNotNone(result)
        self.assertEqual(
            result['build'],
            'npx @aws-amplifygen3/adapter-nodejs build --entrypoint '
            'server.mjs',
        )
        self.assertEqual(result['output_directory'], '.amplify')

    def test_remix_v1_returns_the_classic_compiler_build_config(self):
        result = get_build_config('remix', (1,), self._tmpdir)
        self.assertEqual(result['output_directory'], 'public')

    def test_astro_returns_build_config(self):
        result = get_build_config('astro', (4,), self._tmpdir)
        self.assertIsNotNone(result)
        self.assertEqual(result['build'], 'npm run build')
        self.assertEqual(result['output_directory'], '.amplify')

    def test_unknown_framework_returns_none(self):
        self.assertIsNone(get_build_config('unknown-fw', (1,), self._tmpdir))

    def test_does_not_invoke_subprocess(self):
        with patch('subprocess.run') as mock_run:
            get_build_config('nextjs', (16,), self._tmpdir)
        mock_run.assert_not_called()

    def test_returns_new_dict_each_call(self):
        """Callers should be able to mutate without affecting future calls."""
        self._create_lock_file()
        a = get_build_config('nuxtjs', (3,), self._tmpdir)
        a['install'] = 'yarn'
        b = get_build_config('nuxtjs', (3,), self._tmpdir)
        self.assertEqual(b['install'], 'npm ci')

    def test_install_is_npm_ci_when_lock_file_exists(self):
        self._create_lock_file()
        result = get_build_config('nuxtjs', (3,), self._tmpdir)
        self.assertEqual(result['install'], 'npm ci')

    def test_install_is_npm_install_when_no_lock_file(self):
        result = get_build_config('nuxtjs', (3,), self._tmpdir)
        self.assertEqual(result['install'], 'npm install')


class _AppDir(unittest.TestCase):
    """A temporary app directory to write config and source files in."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write(self, name, text):
        path = os.path.join(self._tmpdir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(text)

    def _static(self, framework):
        return static_output_directory(framework, self._tmpdir)


class TestNextStaticOutput(_AppDir):
    """Next.js is static when next.config sets ``output: 'export'``."""

    def test_static_export_writes_out(self):
        self._write(
            'next.config.ts',
            (
                'import type { NextConfig } from "next";\n'
                'const nextConfig: NextConfig = {\n'
                '  output: "export",\n'
                '};\n'
                'export default nextConfig;\n'
            ),
        )
        self.assertEqual(self._static('nextjs'), 'out')

    def test_dist_dir_names_the_folder(self):
        self._write(
            'next.config.mjs',
            "export default { output: 'export', distDir: './site/' }",
        )
        self.assertEqual(self._static('nextjs'), 'site')

    def test_a_server_build_is_not_static(self):
        self._write(
            'next.config.js', "module.exports = { output: 'standalone' }"
        )
        self.assertIsNone(self._static('nextjs'))

    def test_no_output_is_not_static(self):
        self._write('next.config.js', 'module.exports = {}')
        self.assertIsNone(self._static('nextjs'))

    def test_no_config_is_not_static(self):
        self.assertIsNone(self._static('nextjs'))

    def test_a_commented_out_export_is_not_static(self):
        self._write(
            'next.config.js', "module.exports = {\n  // output: 'export',\n}"
        )
        self.assertIsNone(self._static('nextjs'))

    def test_a_computed_output_is_not_read(self):
        # The build may or may not export, so the adapter, which builds
        # both, stays.
        self._write(
            'next.config.js',
            (
                "module.exports = { output: process.env.STATIC ? 'export' : undefined }"
            ),
        )
        self.assertIsNone(self._static('nextjs'))

    def test_a_dist_dir_outside_the_app_is_not_read(self):
        self._write(
            'next.config.js',
            "module.exports = { output: 'export', distDir: '../out' }",
        )
        self.assertIsNone(self._static('nextjs'))

    def test_a_spread_beside_output_may_set_it_again(self):
        self._write(
            'next.config.mjs',
            (
                "import base from './base.mjs';\n"
                "export default { output: 'export', ...base };\n"
            ),
        )
        self.assertIsNone(self._static('nextjs'))

    def test_an_output_in_another_object_is_not_the_apps(self):
        self._write(
            'next.config.js',
            (
                'const nextConfig = {\n'
                "  experimental: { output: 'export' },\n"
                '};\n'
                'module.exports = nextConfig;\n'
            ),
        )
        self.assertIsNone(self._static('nextjs'))

    def test_a_dist_dir_in_another_object_is_not_the_apps(self):
        self._write(
            'next.config.js',
            (
                '/** @type {import("next").NextConfig} */\n'
                'const nextConfig = {\n'
                "  output: 'export',\n"
                "  webpack: (config) => ({ ...config, distDir: 'elsewhere' }),\n"
                '};\n'
                'module.exports = nextConfig;\n'
            ),
        )
        self.assertEqual(self._static('nextjs'), 'out')

    def test_a_config_exported_with_satisfies_is_read(self):
        self._write(
            'next.config.ts',
            (
                'import type { NextConfig } from "next";\n'
                'const nextConfig = { output: "export" };\n'
                'export default nextConfig satisfies NextConfig;\n'
            ),
        )
        self.assertEqual(self._static('nextjs'), 'out')

    def test_a_config_exported_with_as_is_read(self):
        self._write(
            'next.config.ts',
            (
                'import type { NextConfig } from "next";\n'
                "const nextConfig = { output: 'export', distDir: 'site' };\n"
                'export default nextConfig as NextConfig\n'
            ),
        )
        self.assertEqual(self._static('nextjs'), 'site')

    def test_a_wrapped_config_is_not_read(self):
        # The wrapper's own settings are code.
        self._write(
            'next.config.mjs',
            (
                "import withMDX from '@next/mdx';\n"
                "export default withMDX({ output: 'export' });\n"
            ),
        )
        self.assertIsNone(self._static('nextjs'))

    def test_a_function_value_beside_output_is_read(self):
        self._write(
            'next.config.js',
            (
                "module.exports = {\n"
                "  output: 'export',\n"
                "  webpack: (config) => { config.resolve.fallback = {}; return config; },\n"
                "};\n"
            ),
        )
        self.assertEqual(self._static('nextjs'), 'out')


class TestNuxtStaticOutput(_AppDir):
    """Nuxt is static when nuxt.config sets ``ssr: false``: the config, not
    the build script, says what the app is."""

    def setUp(self):
        super().setUp()
        self._scripts({'build': 'nuxt build', 'generate': 'nuxt generate'})

    def _scripts(self, scripts):
        self._write('package.json', json.dumps({'scripts': scripts}))

    def _config(self, body):
        self._write(
            'nuxt.config.ts', f'export default defineNuxtConfig({body})\n'
        )

    def test_ssr_false_is_static(self):
        self._config(
            "{\n  compatibilityDate: '2025-07-15',\n  devtools: { enabled: true },"
            "\n  ssr: false,\n  modules: ['@nuxt/ui'],\n}"
        )
        self.assertEqual(self._static('nuxtjs'), '.output/public')

    def test_ssr_left_on_is_not_static(self):
        self._config("{ devtools: { enabled: true } }")
        self.assertIsNone(self._static('nuxtjs'))

    def test_ssr_false_for_some_routes_is_not_static(self):
        self._config("{ routeRules: { '/admin/**': { ssr: false } } }")
        self.assertIsNone(self._static('nuxtjs'))

    def test_a_production_override_that_turns_ssr_on_is_not_static(self):
        self._config('{ ssr: false, $production: { ssr: true } }')
        self.assertIsNone(self._static('nuxtjs'))

    def test_a_computed_ssr_is_not_read(self):
        self._config("{ ssr: process.env.SSR === '1' }")
        self.assertIsNone(self._static('nuxtjs'))

    def test_a_spread_config_is_not_read(self):
        self._config('{ ...base, ssr: false }')
        self.assertIsNone(self._static('nuxtjs'))

    def test_a_conditional_spread_is_not_read(self):
        # Its ':' made it look like a name: value property.
        self._config('{ ssr: false, ...isProd ? prodConfig : devConfig }')
        self.assertIsNone(self._static('nuxtjs'))

    def test_a_config_exported_from_a_variable_is_not_read(self):
        self._write(
            'nuxt.config.ts',
            (
                'const config = { ssr: false };\n'
                'export default defineNuxtConfig(config)\n'
            ),
        )
        self.assertIsNone(self._static('nuxtjs'))

    def test_server_routes_keep_the_server(self):
        # A static site would drop them without an error.
        self._config('{ ssr: false }')
        self._write(
            'server/api/hello.ts',
            'export default defineEventHandler(() => "hi")',
        )
        self.assertIsNone(self._static('nuxtjs'))

    def test_a_server_tsconfig_is_not_a_route(self):
        # Nuxt 3's starter writes server/tsconfig.json.
        self._config('{ ssr: false }')
        self._write('server/tsconfig.json', '{}')
        self.assertEqual(self._static('nuxtjs'), '.output/public')

    def test_a_nitro_preset_decides_the_build(self):
        self._config(
            "{ ssr: false, nitro: { preset: "
            "'@aws-amplifygen3/adapter-nuxt/nitro.config' } }"
        )
        self.assertIsNone(self._static('nuxtjs'))

    def test_route_rules_need_the_server(self):
        self._config(
            "{ ssr: false, routeRules: { '/old': { redirect: '/new' } } }"
        )
        self.assertIsNone(self._static('nuxtjs'))

    def test_without_a_generate_script_it_is_not_built_static(self):
        self._scripts({'build': 'nuxt build'})
        self._config('{ ssr: false }')
        self.assertIsNone(self._static('nuxtjs'))


class TestAstroStaticOutput(_AppDir):
    """Astro is static unless something needs a server: static is its
    default."""

    def _config(self, body):
        self._write(
            'astro.config.mjs',
            (
                "import { defineConfig } from 'astro/config';\n"
                f'export default defineConfig({body});\n'
            ),
        )

    def test_the_starter_is_static(self):
        self._config('{}')
        self._write(
            'src/pages/index.astro',
            "---\nconst title = 'Home';\n---\n<h1>It's {title}</h1>\n",
        )
        self.assertEqual(self._static('astro'), 'dist')

    def test_an_app_with_no_config_is_static(self):
        self.assertEqual(self._static('astro'), 'dist')

    def test_out_dir_names_the_folder(self):
        self._config("{ outDir: 'site' }")
        self.assertEqual(self._static('astro'), 'site')

    def test_an_adapter_keeps_its_build(self):
        # Even a static build is laid out for the adapter it names.
        self._write(
            'astro.config.mjs',
            (
                "import node from '@astrojs/node';\n"
                "export default defineConfig({ adapter: node({ mode: 'standalone' }) });\n"
            ),
        )
        self.assertIsNone(self._static('astro'))

    def test_server_output_is_not_static(self):
        self._config("{ output: 'server' }")
        self.assertIsNone(self._static('astro'))

    def test_a_page_rendered_on_demand_is_not_static(self):
        self._config('{}')
        self._write(
            'src/pages/api/time.ts',
            (
                'export const prerender = false;\n'
                'export const GET = () => new Response(String(Date.now()));\n'
            ),
        )
        self.assertIsNone(self._static('astro'))

    def test_a_prerendered_page_is_static(self):
        self._config('{}')
        self._write(
            'src/pages/about.astro',
            '---\nexport const prerender = true;\n---\n<p>About</p>\n',
        )
        self.assertEqual(self._static('astro'), 'dist')

    def test_prose_that_mentions_prerender_is_static(self):
        self._write(
            'src/pages/blog/caching.md',
            (
                '---\ntitle: Caching\n---\n'
                'Astro can prerender every page of a site at build time.\n'
            ),
        )
        self.assertEqual(self._static('astro'), 'dist')

    def test_a_comment_beside_a_prerendered_page_is_static(self):
        self._write(
            'src/pages/about.astro',
            (
                '---\n'
                '// We prerender this page: it never changes.\n'
                'export const prerender = true;\n'
                '---\n<p>About</p>\n'
            ),
        )
        self.assertEqual(self._static('astro'), 'dist')

    def test_a_re_exported_prerender_is_not_static(self):
        self._write(
            'src/pages/feed.ts',
            (
                "export { prerender } from '../config';\n"
                'export const GET = () => new Response("feed");\n'
            ),
        )
        self.assertIsNone(self._static('astro'))

    def test_a_prerender_key_set_false_is_not_static(self):
        self._write(
            'src/pages/notes.md',
            '---\ntitle: Notes\nprerender: false\n---\nNotes.\n',
        )
        self.assertIsNone(self._static('astro'))

    def test_a_commented_out_setting_keeps_the_adapter(self):
        # Settings are read in comments too, so a real one is never missed.
        self._write(
            'src/pages/index.astro',
            ('---\n// export const prerender = false;\n---\n<h1>Home</h1>\n'),
        )
        self.assertIsNone(self._static('astro'))

    def test_a_server_island_is_not_static(self):
        self._write('src/components/Card.astro', '<Avatar server:defer />\n')
        self.assertIsNone(self._static('astro'))

    def test_actions_are_not_static(self):
        self._write('src/actions/index.ts', 'export const server = {};\n')
        self.assertIsNone(self._static('astro'))

    def test_pages_are_read_in_the_src_dir(self):
        self._config("{ srcDir: 'app' }")
        self._write(
            'app/pages/api/time.ts', 'export const prerender = false;\n'
        )
        self.assertIsNone(self._static('astro'))

    def test_a_spread_config_may_set_an_adapter(self):
        # base may set output: 'server' or an adapter, which this file does
        # not show; reading it as static would drop the server routes.
        self._write(
            'astro.config.mjs',
            (
                "import { defineConfig } from 'astro/config';\n"
                "import base from './base.mjs';\n"
                'export default defineConfig({ ...base });\n'
            ),
        )
        self.assertIsNone(self._static('astro'))

    def test_a_shorthand_property_is_not_read(self):
        self._write(
            'astro.config.mjs',
            (
                "import node from '@astrojs/node';\n"
                "const output = 'server';\n"
                'export default defineConfig({ output });\n'
            ),
        )
        self.assertIsNone(self._static('astro'))

    def test_a_config_exported_from_a_variable_is_not_read(self):
        self._write(
            'astro.config.mjs',
            (
                "import { defineConfig } from 'astro/config';\n"
                "import shared from './shared.mjs';\n"
                'export default defineConfig(shared);\n'
            ),
        )
        self.assertIsNone(self._static('astro'))

    def test_other_settings_are_read_with_the_config(self):
        self._config(
            "{ site: 'https://example.com', integrations: [mdx()], "
            "vite: { plugins: [] } }"
        )
        self.assertEqual(self._static('astro'), 'dist')


class TestSvelteKitStaticOutput(_AppDir):
    """SvelteKit is static when @sveltejs/adapter-static is its adapter."""

    def test_adapter_static_writes_build(self):
        self._write(
            'svelte.config.js',
            (
                "import adapter from '@sveltejs/adapter-static';\n"
                "/** @type {import('@sveltejs/kit').Config} */\n"
                'const config = { kit: { adapter: adapter() } };\n'
                'export default config;\n'
            ),
        )
        self.assertEqual(self._static('sveltekit'), 'build')

    def test_the_pages_option_names_the_folder(self):
        self._write(
            'svelte.config.js',
            (
                "import adapter from '@sveltejs/adapter-static';\n"
                "export default { kit: { adapter: adapter({ pages: 'dist', "
                "assets: 'dist', fallback: '200.html' }) } };\n"
            ),
        )
        self.assertEqual(self._static('sveltekit'), 'dist')

    def test_assets_in_another_folder_are_not_read(self):
        self._write(
            'svelte.config.js',
            (
                "import adapter from '@sveltejs/adapter-static';\n"
                "export default { kit: { adapter: adapter({ pages: 'dist', "
                "assets: 'cdn' }) } };\n"
            ),
        )
        self.assertIsNone(self._static('sveltekit'))

    def test_another_adapter_is_not_static(self):
        self._write(
            'svelte.config.js',
            (
                "import adapter from '@sveltejs/adapter-auto';\n"
                'export default { kit: { adapter: adapter() } };\n'
            ),
        )
        self.assertIsNone(self._static('sveltekit'))

    def test_a_second_adapter_is_not_read(self):
        # Which one the build uses is code.
        self._write(
            'svelte.config.js',
            (
                "import staticAdapter from '@sveltejs/adapter-static';\n"
                "import nodeAdapter from '@sveltejs/adapter-node';\n"
                'export default { kit: { adapter: process.env.STATIC '
                '? staticAdapter() : nodeAdapter() } };\n'
            ),
        )
        self.assertIsNone(self._static('sveltekit'))

    def test_a_commented_out_import_is_not_an_adapter(self):
        self._write(
            'svelte.config.js',
            (
                "// import adapter from '@sveltejs/adapter-auto';\n"
                "import adapter from '@sveltejs/adapter-static';\n"
                'export default { kit: { adapter: adapter() } };\n'
            ),
        )
        self.assertEqual(self._static('sveltekit'), 'build')

    def test_the_adapter_set_in_vite_config_is_read(self):
        self._write(
            'vite.config.ts',
            (
                "import adapter from '@sveltejs/adapter-static';\n"
                "import { sveltekit } from '@sveltejs/kit/vite';\n"
                'export default defineConfig({ plugins: '
                '[sveltekit({ adapter: adapter() })] });\n'
            ),
        )
        self.assertEqual(self._static('sveltekit'), 'build')

    def test_no_config_is_not_static(self):
        self.assertIsNone(self._static('sveltekit'))

    def test_kit_files_assets_is_not_the_adapter_option(self):
        # kit.files.assets names the folder static files are copied from.
        self._write(
            'svelte.config.js',
            (
                "import adapter from '@sveltejs/adapter-static';\n"
                "export default { kit: { adapter: adapter(), "
                "files: { assets: 'static' } } };\n"
            ),
        )
        self.assertEqual(self._static('sveltekit'), 'build')

    def test_pages_is_read_from_the_adapter_call_alone(self):
        self._write(
            'svelte.config.js',
            (
                "import adapter from '@sveltejs/adapter-static';\n"
                "export default { kit: { adapter: adapter({ pages: 'dist' }), "
                "files: { assets: 'static' } } };\n"
            ),
        )
        self.assertEqual(self._static('sveltekit'), 'dist')

    def test_the_import_name_is_followed(self):
        self._write(
            'svelte.config.js',
            (
                "import staticAdapter from '@sveltejs/adapter-static';\n"
                "export default { kit: { adapter: staticAdapter({ pages: 'site', "
                "assets: 'site' }) } };\n"
            ),
        )
        self.assertEqual(self._static('sveltekit'), 'site')

    def test_options_from_a_variable_are_not_read(self):
        self._write(
            'svelte.config.js',
            (
                "import adapter from '@sveltejs/adapter-static';\n"
                "const options = { pages: 'dist' };\n"
                'export default { kit: { adapter: adapter(options) } };\n'
            ),
        )
        self.assertIsNone(self._static('sveltekit'))

    def test_options_with_a_spread_are_not_read(self):
        self._write(
            'svelte.config.js',
            (
                "import adapter from '@sveltejs/adapter-static';\n"
                'export default { kit: { adapter: adapter({ ...options }) } };\n'
            ),
        )
        self.assertIsNone(self._static('sveltekit'))

    def test_a_required_adapter_is_read(self):
        self._write(
            'svelte.config.cjs',
            (
                "const adapter = require('@sveltejs/adapter-static');\n"
                "module.exports = { kit: { adapter: adapter({ pages: 'out' }) } };\n"
            ),
        )
        # svelte.config.cjs is not one of the names SvelteKit reads.
        self.assertIsNone(self._static('sveltekit'))
        self._write(
            'svelte.config.js',
            (
                "const adapter = require('@sveltejs/adapter-static');\n"
                "module.exports = { kit: { adapter: adapter({ pages: 'out' }) } };\n"
            ),
        )
        self.assertEqual(self._static('sveltekit'), 'out')


class TestStaticBuildConfig(_AppDir):
    """A static app of an adapter framework builds without the adapter."""

    def _next_export_app(self):
        self._write(
            'package.json', json.dumps({'dependencies': {'next': '^16'}})
        )
        self._write('next.config.js', "module.exports = { output: 'export' }")

    def test_every_static_framework_has_a_reader(self):
        self.assertEqual(set(_STATIC_OUTPUT_READERS), set(STATIC_BUILDS))
        self.assertTrue(set(STATIC_BUILDS) <= set(FRAMEWORK_MAP))

    def test_other_frameworks_are_never_static_here(self):
        # Their build needs no adapter in the first place.
        self.assertIsNone(static_output_directory('vite', self._tmpdir))

    def test_run_script_commands_run_build_as_build_commands_do(self):
        for package_manager, command in BUILD_COMMANDS.items():
            self.assertEqual(
                RUN_SCRIPT_COMMANDS[package_manager].format('build'),
                command,
            )

    def test_a_static_next_app_builds_with_next_build(self):
        self._next_export_app()
        result = get_build_config(
            'nextjs', (16,), self._tmpdir, app_dir=self._tmpdir
        )
        self.assertEqual(
            result,
            {
                'install': 'npm install',
                'build': 'npm run build',
                'output_directory': 'out',
            },
        )

    def test_a_static_nuxt_app_is_generated(self):
        self._write('pnpm-lock.yaml', '')
        self._write(
            'package.json',
            json.dumps({'scripts': {'generate': 'nuxt generate'}}),
        )
        self._write(
            'nuxt.config.ts', 'export default defineNuxtConfig({ ssr: false })'
        )
        result = get_build_config(
            'nuxtjs', (4,), self._tmpdir, app_dir=self._tmpdir
        )
        self.assertEqual(
            result,
            {
                'install': 'pnpm install --frozen-lockfile',
                'build': 'pnpm generate',
                'output_directory': '.output/public',
            },
        )

    def test_without_an_app_dir_the_config_is_not_read(self):
        self._next_export_app()
        result = get_build_config('nextjs', (16,), self._tmpdir)
        self.assertEqual(result['output_directory'], '.amplify')

    def test_a_server_app_keeps_the_adapter_build(self):
        self._write('next.config.js', 'module.exports = {}')
        result = get_build_config(
            'nextjs', (16,), self._tmpdir, app_dir=self._tmpdir
        )
        self.assertEqual(
            result['build'], 'npx @aws-amplifygen3/adapter-nextjs'
        )
        self.assertEqual(result['output_directory'], '.amplify')

    def test_the_default_static_folder_of_each_framework(self):
        for framework, (_, directory) in STATIC_BUILDS.items():
            config = get_static_build_config(
                framework, lockfile_root=self._tmpdir
            )
            self.assertEqual(config['output_directory'], directory)

    def test_build_directories_start_with_the_default(self):
        for framework, (_, directory) in STATIC_BUILDS.items():
            self.assertEqual(
                static_build_directories(framework, self._tmpdir),
                [directory],
            )
        self.assertEqual(static_build_directories('vite', self._tmpdir), [])

    def test_build_directories_list_the_folder_the_config_names(self):
        # Also once the app is not static: an adapter beside outDir.
        self._write(
            'astro.config.mjs',
            (
                "import node from '@astrojs/node';\n"
                "export default defineConfig({ outDir: 'site', adapter: node() });\n"
            ),
        )
        self.assertIsNone(self._static('astro'))
        self.assertEqual(
            static_build_directories('astro', self._tmpdir),
            ['dist', 'site'],
        )

    def test_build_directories_hold_every_folder_a_static_app_writes(self):
        apps = {
            'nextjs': {
                'next.config.js': "module.exports = { output: 'export', distDir: 'site' }"
            },
            'astro': {
                'astro.config.mjs': "export default defineConfig({ outDir: 'site' })"
            },
            'sveltekit': {
                'svelte.config.js': (
                    "import adapter from '@sveltejs/adapter-static';\n"
                    "export default { kit: { adapter: adapter({ pages: 'site' }) } };\n"
                )
            },
        }
        for framework, files in apps.items():
            with self.subTest(framework):
                for name, text in files.items():
                    self._write(name, text)
                directory = self._static(framework)
                self.assertEqual(directory, 'site')
                self.assertIn(
                    directory,
                    static_build_directories(framework, self._tmpdir),
                )

    def test_resolve_build_config_reads_the_app_in_the_detection_dir(self):
        self._next_export_app()
        build_config, framework_result = resolve_build_config(self._tmpdir)
        self.assertEqual(framework_result[0], 'nextjs')
        self.assertEqual(build_config['build'], 'npm run build')
        self.assertEqual(build_config['output_directory'], 'out')


class TestBuildConfigsFollowDetectedPackageManager(unittest.TestCase):
    """The install and build commands in every producer's output follow the
    package manager detected from the lock file, not a hardcoded npm.
    """

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write_lock(self, name):
        with open(os.path.join(self._tmpdir, name), 'w') as f:
            f.write('')

    def _write_package_json(self):
        path = os.path.join(self._tmpdir, 'package.json')
        with open(path, 'w', encoding='utf-8') as f:
            json.dump({'name': 'my-app'}, f)

    def test_get_build_config_nextjs_under_pnpm(self):
        self._write_lock('pnpm-lock.yaml')
        result = get_build_config('nextjs', (16,), self._tmpdir)
        self.assertEqual(result['install'], 'pnpm install --frozen-lockfile')
        self.assertEqual(
            result['build'], 'pnpm dlx @aws-amplifygen3/adapter-nextjs'
        )
        self.assertEqual(result['output_directory'], '.amplify')

    def test_get_build_config_nextjs_under_bun(self):
        self._write_lock('bun.lockb')
        result = get_build_config('nextjs', (16,), self._tmpdir)
        self.assertEqual(result['install'], 'bun install --frozen-lockfile')
        self.assertEqual(
            result['build'], 'bunx @aws-amplifygen3/adapter-nextjs'
        )

    def test_get_build_config_other_framework_under_yarn(self):
        self._write_lock('yarn.lock')
        result = get_build_config('astro', (4,), self._tmpdir)
        self.assertEqual(result['install'], 'yarn install --frozen-lockfile')
        self.assertEqual(result['build'], 'yarn build')

    def test_get_fallback_build_config_under_pnpm(self):
        self._write_package_json()
        self._write_lock('pnpm-lock.yaml')
        result = get_fallback_build_config(
            self._tmpdir, lockfile_root=self._tmpdir
        )
        self.assertEqual(result['install'], 'pnpm install --frozen-lockfile')
        self.assertEqual(result['build'], 'pnpm build')
        self.assertEqual(result['output_directory'], 'dist')

    def test_get_default_build_config_under_yarn(self):
        self._write_lock('yarn.lock')
        result = get_default_build_config(lockfile_root=self._tmpdir)
        self.assertEqual(result['install'], 'yarn install --frozen-lockfile')
        self.assertEqual(result['build'], 'yarn build')

    def test_monorepo_lock_at_workspace_root_drives_the_commands(self):
        # --filter detects the framework in the app subdirectory but must
        # read the lock file from the upload root, where it actually lives.
        app = os.path.join(self._tmpdir, 'apps', 'web')
        os.makedirs(app)
        with open(os.path.join(app, 'package.json'), 'w') as f:
            f.write('{"name": "web"}')
        self._write_lock('pnpm-lock.yaml')
        result = get_build_config('nextjs', None, lockfile_root=self._tmpdir)
        self.assertEqual(result['install'], 'pnpm install --frozen-lockfile')
        self.assertEqual(
            result['build'], 'pnpm dlx @aws-amplifygen3/adapter-nextjs'
        )

    def test_does_not_invoke_subprocess(self):
        self._write_lock('pnpm-lock.yaml')
        with patch('subprocess.run') as mock_run:
            get_build_config('nextjs', (16,), self._tmpdir)
            get_default_build_config(lockfile_root=self._tmpdir)
        mock_run.assert_not_called()


class TestInstallFrameworkAdapter(unittest.TestCase):
    """install_framework_adapter runs ``npm install <adapter>`` and
    returns True/False. Failure is non-fatal — the caller writes the
    build config regardless of the install outcome.
    """

    def setUp(self):
        # npm is not on PATH, so the argv run gets is the bare command,
        # whatever this machine has installed.
        which_patch = patch.object(framework_mod, 'shutil')
        self.which = which_patch.start().which
        self.which.return_value = None
        self.addCleanup(which_patch.stop)

    def _mock_npm(self, returncode=0):
        mock_result = MagicMock()
        mock_result.returncode = returncode
        return patch('subprocess.run', return_value=mock_result)

    # ------------------------------------------------------------------
    # Adapter selection
    # ------------------------------------------------------------------

    def test_nextjs_has_no_adapter_to_install(self):
        # Next.js runs the OpenNext adapter via npx at build time, so there
        # is nothing to npm-install regardless of version.
        with self._mock_npm() as mock_run:
            ok = install_framework_adapter('.', 'nextjs', (16, 3, 0))
        mock_run.assert_not_called()
        self.assertTrue(ok)

    def test_nextjs_older_version_has_no_adapter_to_install(self):
        with self._mock_npm() as mock_run:
            ok = install_framework_adapter('.', 'nextjs', (14, 0, 0))
        mock_run.assert_not_called()
        self.assertTrue(ok)

    def test_nuxtjs_has_no_adapter_to_install(self):
        with self._mock_npm() as mock_run:
            ok = install_framework_adapter('.', 'nuxtjs', (3,))
        mock_run.assert_not_called()
        self.assertTrue(ok)

    def test_sveltekit_has_no_adapter_to_install(self):
        with self._mock_npm() as mock_run:
            ok = install_framework_adapter('.', 'sveltekit', (2,))
        mock_run.assert_not_called()
        self.assertTrue(ok)

    def test_remix_has_no_adapter_to_install(self):
        with self._mock_npm() as mock_run:
            ok = install_framework_adapter('.', 'remix', (2,))
        mock_run.assert_not_called()
        self.assertTrue(ok)

    def test_astro_has_no_adapter_to_install(self):
        with self._mock_npm() as mock_run:
            ok = install_framework_adapter('.', 'astro', (4,))
        mock_run.assert_not_called()
        self.assertTrue(ok)

    # ------------------------------------------------------------------
    # Generic install machinery
    #
    # No real framework currently declares a ``select_adapter`` (Next.js
    # runs the OpenNext adapter via npx), so the npm-install code path is
    # exercised here through a patched framework entry that does.
    # ------------------------------------------------------------------

    def _patch_framework_with_adapter(self, adapter='@scope/fake-adapter'):
        return patch.dict(
            'awscli.customizations.amplifygen3.framework.FRAMEWORK_MAP',
            {
                'fake-fw': {
                    'detect_keys': ['fake'],
                    'select_adapter': lambda v: adapter,
                }
            },
        )

    def test_success_returns_true(self):
        with self._patch_framework_with_adapter():
            with self._mock_npm():
                ok = install_framework_adapter('.', 'fake-fw', (1,))
        self.assertTrue(ok)

    def test_npm_install_called_with_correct_command(self):
        with self._patch_framework_with_adapter('@scope/fake-adapter'):
            with self._mock_npm() as mock_run:
                install_framework_adapter('/my/project', 'fake-fw', (1,))
        mock_run.assert_called_once()
        args = mock_run.call_args.args[0]
        self.assertEqual(args[0], 'npm')
        self.assertEqual(args[1], 'install')
        self.assertEqual(args[2], '@scope/fake-adapter')
        self.assertEqual(mock_run.call_args.kwargs['cwd'], '/my/project')

    # Windows: subprocess without a shell does not find npm.cmd from "npm".
    def test_npm_install_runs_npm_found_on_path(self):
        self.which.side_effect = {'npm': r'C:\nodejs\npm.cmd'}.get
        with self._patch_framework_with_adapter('@scope/fake-adapter'):
            with self._mock_npm() as mock_run:
                install_framework_adapter('.', 'fake-fw', (1,))
        self.assertEqual(
            mock_run.call_args.args[0],
            [r'C:\nodejs\npm.cmd', 'install', '@scope/fake-adapter'],
        )

    # ------------------------------------------------------------------
    # Failure paths (non-fatal, return False, warning printed)
    # ------------------------------------------------------------------

    def test_npm_nonzero_exit_prints_warning_and_returns_false(self):
        with self._patch_framework_with_adapter():
            with self._mock_npm(returncode=1):
                with patch('sys.stderr', new_callable=StringIO) as mock_err:
                    ok = install_framework_adapter('.', 'fake-fw', (1,))
        self.assertFalse(ok)
        self.assertIn('Failed to install', mock_err.getvalue())

    def test_npm_os_error_prints_warning_and_returns_false(self):
        with self._patch_framework_with_adapter():
            with patch('subprocess.run', side_effect=OSError('npm not found')):
                with patch('sys.stderr', new_callable=StringIO) as mock_err:
                    ok = install_framework_adapter('.', 'fake-fw', (1,))
        self.assertFalse(ok)
        self.assertIn('Failed to install', mock_err.getvalue())

    def test_npm_timeout_prints_warning_and_returns_false(self):
        with self._patch_framework_with_adapter():
            with patch(
                'subprocess.run',
                side_effect=subprocess.TimeoutExpired('npm', 120),
            ):
                with patch('sys.stderr', new_callable=StringIO) as mock_err:
                    ok = install_framework_adapter('.', 'fake-fw', (1,))
        self.assertFalse(ok)
        self.assertIn('timed out', mock_err.getvalue())

    def test_unknown_framework_prints_warning_and_returns_false(self):
        with patch('sys.stderr', new_callable=StringIO) as mock_err:
            ok = install_framework_adapter('.', 'unknown-fw', (1,))
        self.assertFalse(ok)
        self.assertIn('Unknown framework', mock_err.getvalue())


class TestResolveBuildConfig(unittest.TestCase):
    """resolve_build_config detects the framework and returns
    (build_config, framework_result), shared by deploy and app create."""

    _FW = 'awscli.customizations.amplifygen3.framework'

    def test_detected_framework_returns_config_and_result(self):
        with (
            patch(
                f'{self._FW}.detect_framework', return_value=('nextjs', (16,))
            ),
            patch(
                f'{self._FW}.get_build_config',
                return_value={
                    'install': 'npm ci',
                    'build': 'x',
                    'output_directory': '.amplify',
                },
            ) as gbc,
        ):
            build_config, framework_result = resolve_build_config('apps/www')
        self.assertEqual(framework_result, ('nextjs', (16,)))
        self.assertEqual(build_config['build'], 'x')
        # The app's config is read in the detection directory, but no
        # lockfile_root is passed: the lockfile is resolved against the
        # upload root inside the producer.
        gbc.assert_called_once_with('nextjs', (16,), app_dir='apps/www')

    def test_no_framework_uses_fallback_when_package_json(self):
        with (
            patch(f'{self._FW}.detect_framework', return_value=None),
            patch(
                f'{self._FW}.get_fallback_build_config',
                return_value={
                    'install': 'npm ci',
                    'build': 'npm run build',
                    'output_directory': 'dist',
                },
            ),
            patch('sys.stderr', new_callable=StringIO) as err,
        ):
            build_config, framework_result = resolve_build_config('apps/www')
        self.assertIsNone(framework_result)
        self.assertEqual(build_config['output_directory'], 'dist')
        self.assertIn('No supported framework detected', err.getvalue())

    def test_no_framework_no_package_json_uses_default(self):
        with (
            patch(f'{self._FW}.detect_framework', return_value=None),
            patch(f'{self._FW}.get_fallback_build_config', return_value=None),
            patch(
                f'{self._FW}.get_default_build_config',
                return_value={
                    'install': 'npm install',
                    'build': 'npm run build',
                    'output_directory': 'dist',
                },
            ),
            patch('sys.stderr', new_callable=StringIO) as err,
        ):
            build_config, framework_result = resolve_build_config('.')
        self.assertIsNone(framework_result)
        self.assertEqual(build_config['install'], 'npm install')
        self.assertIn('No supported framework detected', err.getvalue())

    def test_detection_runs_in_the_given_directory(self):
        with (
            patch(f'{self._FW}.detect_framework', return_value=None) as det,
            patch(f'{self._FW}.get_fallback_build_config', return_value=None),
            patch(f'{self._FW}.get_default_build_config', return_value={}),
            patch('sys.stderr', new_callable=StringIO),
        ):
            resolve_build_config('apps/www')
        det.assert_called_once_with('apps/www')

    def test_notice_names_the_detected_package_manager(self):
        with (
            patch(f'{self._FW}.detect_framework', return_value=None),
            patch(f'{self._FW}.detect_package_manager', return_value='pnpm'),
            patch(f'{self._FW}.get_fallback_build_config', return_value=None),
            patch(f'{self._FW}.get_default_build_config', return_value={}),
            patch('sys.stderr', new_callable=StringIO) as err,
        ):
            resolve_build_config('.')
        self.assertIn('standard pnpm build commands', err.getvalue())

    def test_notice_says_npm_when_no_lock_file(self):
        with (
            patch(f'{self._FW}.detect_framework', return_value=None),
            patch(f'{self._FW}.detect_package_manager', return_value=None),
            patch(f'{self._FW}.get_fallback_build_config', return_value=None),
            patch(f'{self._FW}.get_default_build_config', return_value={}),
            patch('sys.stderr', new_callable=StringIO) as err,
        ):
            resolve_build_config('.')
        self.assertIn('standard npm build commands', err.getvalue())


class TestCompleteBuildConfig(unittest.TestCase):
    """complete_build_config fills in the build settings a hand-written
    deploy block leaves out, using what resolve_build_config detects. It
    prints nothing."""

    _FW = 'awscli.customizations.amplifygen3.framework'
    _DETECTED = {
        'install': 'pnpm install --frozen-lockfile',
        'build': 'pnpm exec amplify-adapter build',
        'output_directory': '.amplify',
    }

    def _complete(
        self, block, detected=_DETECTED, filter_dir='apps/web', **kwargs
    ):
        with patch(
            f'{self._FW}.resolve_build_config', return_value=(detected, None)
        ) as resolve:
            completed = complete_build_config(block, filter_dir, **kwargs)
        return completed, resolve

    def test_missing_keys_come_from_the_detected_config(self):
        block = {'build': 'npm run build'}
        completed, resolve = self._complete(block, static_site=False)
        self.assertEqual(
            completed,
            {
                'install': self._DETECTED['install'],
                'build': 'npm run build',
                'output_directory': self._DETECTED['output_directory'],
            },
        )
        self.assertEqual(block, {'build': 'npm run build'})
        resolve.assert_called_once_with(
            'apps/web',
            static_site=False,
            notice=False,
        )

    def test_other_keys_the_block_names_are_kept(self):
        block = {'output_directory': 'out', 'root_directory': 'apps/web'}
        completed, _ = self._complete(block)
        self.assertEqual(completed['output_directory'], 'out')
        self.assertEqual(completed['root_directory'], 'apps/web')

    def test_it_detects_in_the_block_root_directory(self):
        """A monorepo-root amplify.jsonc names the app's folder in
        root_directory; detecting at the root would find no framework."""
        block = {'root_directory': 'apps/site', 'build': 'pnpm build'}
        _, resolve = self._complete(block, filter_dir=None)
        resolve.assert_called_once_with(
            'apps/site',
            static_site=True,
            notice=False,
        )

    def test_the_filter_folder_wins_over_the_block_root_directory(self):
        block = {'root_directory': 'apps/site', 'build': 'pnpm build'}
        _, resolve = self._complete(block, filter_dir='apps/web')
        resolve.assert_called_once_with(
            'apps/web',
            static_site=True,
            notice=False,
        )

    def test_with_neither_it_detects_here(self):
        _, resolve = self._complete({}, filter_dir=None)
        resolve.assert_called_once_with('.', static_site=True, notice=False)

    def test_a_complete_block_is_not_detected_again(self):
        block = dict(self._DETECTED, install='npm ci')
        completed, resolve = self._complete(block)
        self.assertIs(completed, block)
        resolve.assert_not_called()

    def test_nothing_to_build_leaves_the_block_as_it_is(self):
        block = {'build': 'true'}
        completed, _ = self._complete(block, detected=None)
        self.assertIs(completed, block)


class TestResolveBuildConfigNotice(unittest.TestCase):
    _FW = 'awscli.customizations.amplifygen3.framework'

    def test_notice_false_prints_nothing_on_the_fallback(self):
        with (
            patch(f'{self._FW}.detect_framework', return_value=None),
            patch(f'{self._FW}.is_static_site', return_value=False),
            patch('sys.stderr', new_callable=StringIO) as err,
        ):
            build_config, _ = resolve_build_config('.', notice=False)
        self.assertEqual(
            build_config['output_directory'],
            DEFAULT_OUTPUT_DIRECTORY,
        )
        self.assertEqual(err.getvalue(), '')


class TestStaticSite(unittest.TestCase):
    """An index.html with no package.json is a static site: nothing to build,
    so no npm block, and the notice says to deploy a folder with --prebuilt."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)

    def _write(self, name, text=''):
        with open(os.path.join(self.dir, name), 'w') as f:
            f.write(text)

    def test_a_static_site_gets_no_build_and_detection_prints_nothing(self):
        self._write('index.html', '<h1>hi</h1>')
        with patch('sys.stderr', new_callable=StringIO) as err:
            self.assertEqual(resolve_build_config(self.dir), (None, None))
        self.assertEqual(err.getvalue(), '')

    def test_a_git_app_is_not_judged_by_the_local_directory(self):
        self._write('index.html')
        with patch('sys.stderr', new_callable=StringIO):
            build_config, _ = resolve_build_config(self.dir, static_site=False)
        self.assertEqual(build_config['build'], 'npm run build')

    def test_the_prebuilt_command_runs_a_filter_app_from_its_directory(self):
        self.assertEqual(
            prebuilt_deploy_command(),
            'aws amplifygen3 deploy --prebuilt public',
        )
        self.assertEqual(
            prebuilt_deploy_command('apps/my site', 'production'),
            "cd 'apps/my site' && aws amplifygen3 deploy -e production --prebuilt public",
        )
        self.assertIn(
            "cd 'apps/my site' && aws amplifygen3 deploy --prebuilt public",
            static_site_notice('apps/my site'),
        )

    def test_an_index_html_in_public_is_a_static_site(self):
        os.mkdir(os.path.join(self.dir, 'public'))
        self._write(os.path.join('public', 'index.html'))
        self.assertTrue(is_static_site(self.dir))

    def test_a_filter_app_with_the_package_json_at_the_root_is_not_static(
        self,
    ):
        self._write('index.html')
        cwd = os.getcwd()
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        self.addCleanup(os.chdir, cwd)
        os.chdir(root)
        open('package.json', 'w').close()
        self.assertFalse(is_static_site(self.dir))

    def test_an_empty_directory_still_gets_the_npm_block(self):
        with patch('sys.stderr', new_callable=StringIO) as err:
            build_config, _ = resolve_build_config(self.dir)
        self.assertEqual(build_config['build'], 'npm run build')
        self.assertIn('standard npm build commands', err.getvalue())

    def test_an_index_html_beside_a_package_json_is_an_npm_project(self):
        self._write('index.html')
        self._write('package.json', '{"scripts": {"build": "x"}}')
        self.assertFalse(is_static_site(self.dir))
        with patch('sys.stderr', new_callable=StringIO):
            build_config, _ = resolve_build_config(self.dir)
        self.assertIsNotNone(build_config)


class TestDevCommand(unittest.TestCase):
    """dev_command maps a package manager to its dev script."""

    def test_dev_command_per_manager(self):
        self.assertEqual(dev_command('npm'), 'npm run dev')
        self.assertEqual(dev_command('yarn'), 'yarn dev')
        self.assertEqual(dev_command('pnpm'), 'pnpm dev')
        self.assertEqual(dev_command('bun'), 'bun run dev')

    def test_dev_command_none_falls_back_to_npm(self):
        self.assertEqual(dev_command(None), 'npm run dev')
        self.assertEqual(DEV_COMMANDS[None], 'npm run dev')


class TestDevServer(unittest.TestCase):
    """DevServer reads how the dev script's server is told its port."""

    def test_vite_family_gets_port_and_strict_port(self):
        # Vite ignores PORT and silently moves on when its port is busy.
        for script in (
            'vite',
            'vite dev',
            'vite --host',
            'vitepress dev docs',
            'react-router dev',
            'remix vite:dev',
            './node_modules/.bin/vite',
        ):
            with self.subTest(script=script):
                server = DevServer(script)
                self.assertEqual(
                    server.port_args(3001), ['--port', '3001', '--strictPort']
                )
                self.assertTrue(server.knows_port)

    def test_astro_and_angular_get_a_port_flag(self):
        for script in ('astro dev', 'ng serve'):
            with self.subTest(script=script):
                self.assertEqual(
                    DevServer(script).port_args(3001), ['--port', '3001']
                )

    def test_servers_that_read_port_get_no_flag(self):
        for script in (
            'next dev',
            'next dev --turbopack',
            'react-scripts start',
            'nuxt dev',
            'nuxi dev',
        ):
            with self.subTest(script=script):
                server = DevServer(script)
                self.assertEqual(server.port_args(3001), [])
                self.assertTrue(server.knows_port)

    def test_wrappers_and_env_assignments_are_skipped(self):
        for script in (
            'NODE_ENV=development vite',
            'cross-env NODE_ENV=development vite',
            'npx vite',
            'env FOO=1 vite dev',
        ):
            with self.subTest(script=script):
                self.assertEqual(
                    DevServer(script).port_args(3001),
                    ['--port', '3001', '--strictPort'],
                )

    def test_a_wrappers_own_options_are_skipped(self):
        for script, args in (
            ('npx --yes vite', ['--port', '3001', '--strictPort']),
            ('npx -y vite dev', ['--port', '3001', '--strictPort']),
            ('npx --package=vite vite', ['--port', '3001', '--strictPort']),
            ('npx -p @angular/cli ng serve', ['--port', '3001']),
            ('bunx -y astro dev', ['--port', '3001']),
            ('bunx --bun -p vite vite', ['--port', '3001', '--strictPort']),
            ('pnpx --silent vite', ['--port', '3001', '--strictPort']),
            ('env -u NODE_OPTIONS vite', ['--port', '3001', '--strictPort']),
            ('env -i PATH=/bin vite', ['--port', '3001', '--strictPort']),
            ('env -- vite', ['--port', '3001', '--strictPort']),
            ('npx -y next dev', []),
        ):
            with self.subTest(script=script):
                server = DevServer(script)
                self.assertEqual(server.port_args(3001), args)
                self.assertTrue(server.knows_port)
        self.assertEqual(
            DevServer('npx -y cross-env PORT=4100 next dev').pinned_port, 4100
        )

    def test_a_wrapper_running_a_command_string_is_not_read(self):
        # The command is one quoted argument (npx --call, pnpm dlx --shell-mode,
        # env -S), so its server and flags are not tokens of the script.
        for script in (
            "npx -c 'vite'",
            "npx --call='vite --port 4000'",
            "pnpx --shell-mode 'vite'",
            "env -S 'vite --host'",
        ):
            with self.subTest(script=script):
                server = DevServer(script)
                self.assertEqual(server.port_args(3001), [])
                self.assertFalse(server.knows_port)
                self.assertIsNone(server.pinned_port)

    def test_the_last_command_is_the_server(self):
        # The package manager appends arguments to the end of the script, which
        # is the long-running command in `build && serve` or `watch & serve`.
        self.assertEqual(
            DevServer('tsc -w & vite').port_args(3001),
            ['--port', '3001', '--strictPort'],
        )
        self.assertEqual(
            DevServer(
                'json-server --port 4000 db.json & next dev'
            ).pinned_port,
            None,
        )
        for script in (
            'vite && echo done',
            'vite | tee dev.log',
            'vite; echo',
        ):
            with self.subTest(script=script):
                server = DevServer(script)
                self.assertEqual(server.port_args(3001), [])
                self.assertFalse(server.knows_port)

    def test_unread_shell_and_unknown_servers_are_not_known(self):
        for script in (
            None,
            '',
            "vite 'unterminated",
            'vite $(cat flags)',
            '(cd web && vite)',
            'vite > dev.log',
            'node server.js',
            'rsbuild dev',
            'remix dev',
        ):
            with self.subTest(script=script):
                server = DevServer(script)
                self.assertEqual(server.port_args(3001), [])
                self.assertFalse(server.knows_port)
                self.assertIsNone(server.pinned_port)

    def test_a_pinned_port(self):
        for script, port in (
            ('next dev -p 4000', 4000),
            ('vite --port 5173', 5173),
            ('vite --port=5174', 5174),
            ('PORT=4100 next dev', 4100),
            ('cross-env PORT=4100 next dev', 4100),
            ('tsc && next dev -p 4000', 4000),
            ('node server.js --port 4200', 4200),
        ):
            with self.subTest(script=script):
                server = DevServer(script)
                self.assertEqual(server.pinned_port, port)
                self.assertTrue(server.knows_port)

    def test_port_env_does_not_pin_a_server_that_ignores_it(self):
        server = DevServer('PORT=4000 vite')
        self.assertIsNone(server.pinned_port)
        self.assertEqual(
            server.port_args(3001), ['--port', '3001', '--strictPort']
        )

    def test_no_pinned_port(self):
        for script in (
            'vite',
            'next dev',
            'tsc -p tsconfig.json && vite',
            'vite --port',
        ):
            with self.subTest(script=script):
                self.assertIsNone(DevServer(script).pinned_port)

    def test_a_pinned_vite_port_still_gets_strict_port(self):
        self.assertEqual(
            DevServer('vite --port 5173').port_args(5173), ['--strictPort']
        )
        self.assertEqual(
            DevServer('vite --port 5173 --strictPort').port_args(5173), []
        )

    def test_a_port_flag_is_never_repeated(self):
        # A second --port makes Vite's port an array.
        for script in (
            'vite --port $PORT',
            'vite --port=${PORT}',
            'astro dev --port $PORT',
        ):
            with self.subTest(script=script):
                self.assertNotIn('--port', DevServer(script).port_args(3001))
                self.assertTrue(DevServer(script).knows_port)
        self.assertFalse(DevServer('vite --port $VITE_PORT').knows_port)

    def test_only_the_servers_named_are_recognized(self):
        for script, recognized in (
            ('vite', True),
            ('remix vite:dev', True),
            ('astro dev', True),
            ('ng serve', True),
            ('next dev', True),
            ('react-scripts start', True),
            ('nuxi dev', True),
            # A port they set does not tell how they read a host or https.
            ('node server.js --port 4200', False),
            ('PORT=4000 node server.js', False),
            ('webpack serve --port 8080', False),
            ('remix dev', False),
            ('vite > dev.log', False),
            (None, False),
        ):
            with self.subTest(script=script):
                self.assertIs(DevServer(script).recognized, recognized)


class TestDevServerHost(unittest.TestCase):
    """DevServer reads how the dev script's server is told its host: only `next dev`
    and Create React App listen on every interface unless given one."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._tmpdir, True)

    def _file(self, name, text):
        with open(os.path.join(self._tmpdir, name), 'w') as f:
            f.write(text)

    def test_next_is_given_a_host_by_flag(self):
        for script in (
            'next dev',
            'next',
            'next --turbopack',
            'next -p 4000',
            'next dev --turbopack',
            'npx -y next dev',
            'cross-env NODE_OPTIONS=--inspect next dev',
            'tsc && next dev -p 4000',
            'next dev ./web',
            'next start',
            'HOST=0.0.0.0 next dev',
            'dotenv -e .env.local -- next dev',
        ):
            with self.subTest(script=script):
                server = DevServer(script, environ={})
                self.assertEqual(
                    server.host_args('localhost'), ['--hostname', 'localhost']
                )
                self.assertEqual(server.host_env('localhost'), {})
                self.assertIsNone(server.host)

    def test_only_the_next_commands_that_start_a_server_get_one(self):
        # Next's other commands reject --hostname.
        for script in ('next build', 'next lint', 'next info', 'next export'):
            with self.subTest(script=script):
                self.assertEqual(
                    DevServer(script, environ={}).host_args('localhost'), []
                )

    def test_create_react_app_is_given_a_host_by_HOST(self):
        for script in (
            'react-scripts start',
            'npx react-scripts start',
            'cross-env BROWSER=none react-scripts start',
        ):
            with self.subTest(script=script):
                server = DevServer(script, environ={})
                self.assertEqual(
                    server.host_env('localhost'), {'HOST': 'localhost'}
                )
                self.assertEqual(server.host_args('localhost'), [])

    def test_a_host_the_dev_script_sets_is_kept(self):
        for script, host in (
            ('next dev -H 0.0.0.0', '0.0.0.0'),
            ('next dev --hostname=0.0.0.0', '0.0.0.0'),
            ('next dev -H0.0.0.0', '0.0.0.0'),
            ('next dev --hostname localhost', 'localhost'),
            ('next dev -p 4000 -H $HOST', '$HOST'),
            ('HOST=0.0.0.0 react-scripts start', '0.0.0.0'),
            ('HOST= react-scripts start', '0.0.0.0'),
            ('cross-env HOST=127.0.0.1 react-scripts start', '127.0.0.1'),
        ):
            with self.subTest(script=script):
                server = DevServer(script, environ={})
                self.assertEqual(
                    (server.host, server.host_set_by),
                    (host, 'your dev script'),
                )
                self.assertEqual(server.host_args('localhost'), [])
                self.assertEqual(server.host_env('localhost'), {})

    def test_HOST_in_the_environment_is_kept_for_create_react_app_only(self):
        cra = DevServer('react-scripts start', environ={'HOST': '0.0.0.0'})
        self.assertEqual(
            (cra.host, cra.host_set_by),
            ('0.0.0.0', 'HOST in your environment'),
        )
        self.assertEqual(cra.host_env('localhost'), {})
        # Only Next's standalone server.js reads HOSTNAME, and many shells export it.
        nxt = DevServer(
            'next dev', environ={'HOST': '0.0.0.0', 'HOSTNAME': 'devbox'}
        )
        self.assertEqual(
            nxt.host_args('localhost'), ['--hostname', 'localhost']
        )

    def test_an_empty_HOST_is_no_host(self):
        # Create React App reads `process.env.HOST || '0.0.0.0'`.
        server = DevServer('react-scripts start', environ={'HOST': ''})
        self.assertEqual(server.host_env('localhost'), {'HOST': 'localhost'})

    def test_create_react_app_env_files_are_read_in_its_order(self):
        # react-scripts start loads these, and an earlier one's variable is never
        # overwritten by a later one.
        self._file('.env', 'HOST=0.0.0.0\n')
        self._file('.env.development', 'HOST=192.168.1.20\n')
        self._file('.env.local', "HOST='127.0.0.1'\n")
        server = DevServer('react-scripts start', self._tmpdir, environ={})
        self.assertEqual(
            (server.host, server.host_set_by), ('127.0.0.1', '.env.local')
        )
        self._file('.env.development.local', 'HOST = "::1"\nHOST=localhost\n')
        server = DevServer('react-scripts start', self._tmpdir, environ={})
        self.assertEqual(
            (server.host, server.host_set_by),
            ('localhost', '.env.development.local'),
        )

    def test_an_env_file_only_counts_with_a_host_create_react_app_reads(self):
        # An empty HOST in the first file that has one is set, so later files cannot
        # set it, and CRA's dotenv does not read an `export` line.
        self._file('.env.local', 'HOST=\n')
        self._file('.env', 'HOST=0.0.0.0\n')
        self.assertEqual(
            DevServer(
                'react-scripts start', self._tmpdir, environ={}
            ).host_env('localhost'),
            {'HOST': 'localhost'},
        )
        os.remove(os.path.join(self._tmpdir, '.env.local'))
        self._file('.env', 'export HOST=0.0.0.0\n# HOST=0.0.0.0\n')
        self.assertIsNone(
            DevServer('react-scripts start', self._tmpdir, environ={}).host
        )

    def test_a_wrapper_that_loads_or_unsets_variables_hides_the_host(self):
        # dotenv-cli and dotenvx keep a variable the environment has, env-cmd overrides
        # it, and `env -u HOST` drops it: which HOST CRA gets is not read.
        for script in (
            'dotenv -e .env.staging -- react-scripts start',
            'dotenvx run -f .env.staging -- react-scripts start',
            'env-cmd react-scripts start',
            'env-cmd -f .env.staging react-scripts start',
            'env -u HOST react-scripts start',
            'env -i react-scripts start',
        ):
            with self.subTest(script=script):
                server = DevServer(script, environ={})
                self.assertEqual(server.host_env('localhost'), {})
                self.assertIsNone(server.host)
        self.assertEqual(
            DevServer(
                'env BROWSER=none react-scripts start', environ={}
            ).host_env('localhost'),
            {'HOST': 'localhost'},
        )

    def test_a_proxy_in_package_json_blocks_the_host(self):
        self._file(
            'package.json', json.dumps({'proxy': 'http://localhost:4000'})
        )
        server = DevServer('react-scripts start', self._tmpdir, environ={})
        self.assertTrue(server.proxy_blocks_host)
        self.assertEqual(server.host_env('localhost'), {})
        # A host the customer set is theirs to keep, proxy or not.
        server = DevServer(
            'react-scripts start', self._tmpdir, environ={'HOST': '127.0.0.1'}
        )
        self.assertEqual(
            (server.host, server.proxy_blocks_host), ('127.0.0.1', False)
        )

    def test_the_environment_beats_the_env_files(self):
        self._file('.env', 'HOST=0.0.0.0\n')
        server = DevServer(
            'react-scripts start', self._tmpdir, environ={'HOST': 'localhost'}
        )
        self.assertEqual(server.host_set_by, 'HOST in your environment')

    def test_an_empty_HOST_in_the_environment_hides_the_env_files(self):
        # CRA's dotenv sets only a variable the environment lacks, so an exported empty
        # HOST keeps the one in .env.local from being read, and CRA binds 0.0.0.0.
        self._file('.env.local', 'HOST=127.0.0.1\n')
        server = DevServer(
            'react-scripts start', self._tmpdir, environ={'HOST': ''}
        )
        self.assertIsNone(server.host)
        self.assertEqual(server.host_env('localhost'), {'HOST': 'localhost'})

    def test_other_servers_are_given_no_host(self):
        # Vite and the CLIs built on it, Astro, Angular and Nuxt listen on localhost by
        # default, and a host flag would override the one their config sets.
        for script in (
            'vite',
            'vite --host',
            'astro dev',
            'ng serve',
            'nuxt dev',
            'react-router dev',
            'node server.js',
            'concurrently "next dev" "tsc -w"',
        ):
            with self.subTest(script=script):
                server = DevServer(script, environ={'HOST': '0.0.0.0'})
                self.assertEqual(server.host_args('localhost'), [])
                self.assertEqual(server.host_env('localhost'), {})
                self.assertIsNone(server.host)


class TestDevServerListenHostAndHttps(unittest.TestCase):
    """DevServer reads the host the servers that listen on localhost by default are
    given, and whether the dev script or the environment turns on https."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._tmpdir, True)

    def _file(self, name, text):
        with open(os.path.join(self._tmpdir, name), 'w') as f:
            f.write(text)

    def test_the_host_a_server_is_given(self):
        for script, environ, host in (
            ('vite --host 192.168.1.5', {}, '192.168.1.5'),
            ('vite --host=10.0.0.2', {}, '10.0.0.2'),
            ('react-router dev --host 10.0.0.2', {}, '10.0.0.2'),
            ('astro dev --host 10.0.0.2', {}, '10.0.0.2'),
            ('ng serve --host 0.0.0.0', {}, '0.0.0.0'),
            ('nuxt dev --host 10.0.0.2', {'HOST': 'localhost'}, '10.0.0.2'),
            # A bare --host is every interface.
            ('vite --host', {}, ''),
            ('vite --host --open', {}, ''),
            ('astro dev --host', {}, ''),
            # Nuxt reads `--host || NUXT_HOST || NITRO_HOST || HOST`.
            ('nuxt dev', {'HOST': '10.0.0.2'}, '10.0.0.2'),
            ('nuxi dev', {'NITRO_HOST': '10.0.0.3'}, '10.0.0.3'),
            (
                'nuxt dev',
                {'NUXT_HOST': 'localhost', 'HOST': '10.0.0.2'},
                'localhost',
            ),
            ('HOST=10.0.0.2 nuxt dev', {}, '10.0.0.2'),
            # An empty --host is no host to `||`, so the variables still apply.
            ('nuxt dev --host', {'HOST': '10.0.0.2'}, '10.0.0.2'),
            ('nuxt dev --host', {}, ''),
            ('NUXT_HOST= nuxt dev', {'NUXT_HOST': '10.0.0.2'}, None),
            ('nuxt dev', {'HOST': ''}, None),
        ):
            with self.subTest(script=script, environ=environ):
                self.assertEqual(
                    DevServer(script, environ=environ).listen_host, host
                )

    def test_no_host_for_a_server_whose_host_is_read_or_unread(self):
        # Next.js and Create React App: their host is `host`. Vite and Astro read
        # no HOST, and a server of no known kind is not read.
        for script, environ in (
            ('vite', {'HOST': '10.0.0.2'}),
            ('next dev -H 10.0.0.2', {}),
            ('react-scripts start', {'HOST': '10.0.0.2'}),
            ('node server.js --host 10.0.0.2', {}),
        ):
            with self.subTest(script=script):
                self.assertIsNone(
                    DevServer(script, environ=environ).listen_host
                )

    def test_https_from_a_flag(self):
        for script, https in (
            ('next dev --experimental-https', True),
            ('ng serve --ssl', True),
            ('ng serve --ssl=true', True),
            ('ng serve --ssl=false', False),
            ('nuxt dev --https', True),
            ('npx -y nuxi dev --https', True),
            ('vite', False),
            ('next dev', False),
        ):
            with self.subTest(script=script):
                self.assertIs(
                    DevServer(script, environ={}).serves_https, https
                )

    def test_https_from_create_react_apps_https_variable(self):
        for script, environ, https in (
            ('HTTPS=true react-scripts start', {}, True),
            ('react-scripts start', {'HTTPS': 'true'}, True),
            ('react-scripts start', {'HTTPS': 'false'}, False),
            ('HTTPS=false react-scripts start', {'HTTPS': 'true'}, False),
            # Only Create React App reads HTTPS.
            ('next dev', {'HTTPS': 'true'}, False),
        ):
            with self.subTest(script=script, environ=environ):
                self.assertIs(
                    DevServer(script, environ=environ).serves_https, https
                )

    def test_https_from_create_react_apps_env_files(self):
        self._file('.env.development', 'HTTPS=true\n')
        self.assertTrue(
            DevServer('react-scripts start', self._tmpdir, {}).serves_https
        )
        # The environment beats the files, as for HOST.
        self.assertFalse(
            DevServer(
                'react-scripts start', self._tmpdir, {'HTTPS': ''}
            ).serves_https
        )

    def test_the_variable_that_gives_nuxt_its_port_over_port(self):
        for script, environ, name in (
            ('nuxt dev', {'NUXT_PORT': '4000'}, 'NUXT_PORT'),
            ('nuxi dev', {'NITRO_PORT': '4000'}, 'NITRO_PORT'),
            ('NUXT_PORT=4000 nuxt dev', {}, 'NUXT_PORT'),
            ('NITRO_PORT=4000 PORT=3000 nuxt dev', {}, 'NITRO_PORT'),
            (
                'nuxt dev',
                {'NITRO_PORT': '5000', 'NUXT_PORT': '4000'},
                'NUXT_PORT',
            ),
            # A port flag beats them.
            ('nuxt dev --port 4000', {'NUXT_PORT': '5000'}, None),
            ('nuxt dev -p $PORT', {'NITRO_PORT': '5000'}, None),
            # An empty one is no port to `||`.
            ('NUXT_PORT= nuxt dev', {'NUXT_PORT': '5000'}, None),
            ('nuxt dev', {}, None),
            # Only Nuxt reads them.
            ('next dev', {'NUXT_PORT': '4000'}, None),
            ('vite', {'NITRO_PORT': '4000'}, None),
        ):
            with self.subTest(script=script, environ=environ):
                self.assertEqual(
                    DevServer(script, environ=environ).port_overridden_by,
                    name,
                )

    def test_env_unread_past_a_wrapper_that_loads_variables(self):
        for script, unread in (
            ('dotenv -e .env.lan -- nuxt dev', True),
            ('dotenvx run -- nuxi dev', True),
            ('dotenv -e .env.lan -- react-scripts start', True),
            ('env -u HOST react-scripts start', True),
            ('nuxt dev', False),
            ('react-scripts start', False),
            ('cross-env HOST=localhost react-scripts start', False),
            # Servers that read neither their host nor https from variables.
            ('dotenv -e .env.lan -- vite', False),
            ('dotenv -e .env.lan -- next dev', False),
        ):
            with self.subTest(script=script):
                self.assertIs(DevServer(script, environ={}).env_unread, unread)


class TestHostIsLoopback(unittest.TestCase):
    def test_localhost_and_loopback_addresses(self):
        for host in (
            'localhost',
            'LocalHost',
            '127.0.0.1',
            '127.1.2.3',
            '::1',
            '[::1]',
            '::ffff:127.0.0.1',
        ):
            with self.subTest(host=host):
                self.assertIs(host_is_loopback(host), True)

    def test_every_interface_and_other_addresses(self):
        for host in ('0.0.0.0', '::', '[::]', '192.168.1.20', 'fe80::1'):
            with self.subTest(host=host):
                self.assertIs(host_is_loopback(host), False)

    def test_a_name_or_a_value_run_cannot_read(self):
        for host in (
            'devbox.example.com',
            '127.evil.example',
            '$HOST',
            '',
            'localhost.evil',
        ):
            with self.subTest(host=host):
                self.assertIsNone(host_is_loopback(host))


class TestJsServerPort(unittest.TestCase):
    """js_server_port reads the port a Vite or Astro config's server options set."""

    def test_a_number_literal_is_read(self):
        for text in (
            'export default defineConfig({ server: { port: 8080 } })',
            'export default { "server": { "port": 8080, strictPort: true } }',
            "export default { base: `/${x}/{`, server: { proxy: { '/a': 'http://x:1/{' }, port: 8080 } }",
            'const server = { port: 8080 };\nexport default defineConfig({ server })',
            'const a = { server: { port: 8080 } }; export default { server: { port: 8080 } }',
        ):
            with self.subTest(text=text):
                self.assertEqual(js_server_port(text), 8080)

    def test_other_servers_ports_and_comments_are_not_the_dev_server_port(
        self,
    ):
        for text in (
            'export default defineConfig({ plugins: [react()] })',
            'export default defineConfig({ server: { hmr: { port: 24678 } }, preview: { port: 4173 } })',
            'export default defineConfig({ // server: { port: 1 }\n server: { /* port: 2 */ host: true } })',
            '',
        ):
            with self.subTest(text=text):
                self.assertIsNone(js_server_port(text))

    def test_a_port_set_any_other_way_is_unread(self):
        for text in (
            'export default defineConfig({ server: { port: Number(process.env.VITE_PORT) } })',
            'const port = 5000\nexport default { server: { port } }',
            'export default { server: (opts) => ({ port: 4322 }) }',
            'const a = { server: { port: 7 } }; export default { server: { port: 8 } }',
            'export default { server: { port: 9001 ',
        ):
            with self.subTest(text=text):
                self.assertEqual(js_server_port(text), CONFIG_PORT_UNREAD)


class TestAngularServePort(unittest.TestCase):
    @staticmethod
    def _doc(*projects):
        return json.dumps(
            {
                'projects': {
                    name: {'architect': {'serve': serve}}
                    for name, serve in projects
                }
            }
        )

    def test_the_serve_options_port(self):
        self.assertEqual(
            angular_serve_port(
                self._doc(('app', {'options': {'port': 4300}}))
            ),
            4300,
        )
        self.assertEqual(
            angular_serve_port(
                self._doc(
                    (
                        'app',
                        {'configurations': {'development': {'port': 4301}}},
                    )
                )
            ),
            4301,
        )

    def test_no_port(self):
        for text in (self._doc(('app', {'options': {}})), '{}', '[]', '{bad'):
            with self.subTest(text=text):
                self.assertIsNone(angular_serve_port(text))

    def test_the_project_the_script_names(self):
        doc = self._doc(('a', {'options': {'port': 4300}}), ('b', {}))
        self.assertEqual(angular_serve_port(doc), CONFIG_PORT_UNREAD)
        self.assertEqual(
            angular_serve_port(doc, ['serve', '--configuration', 'dev', 'a']),
            4300,
        )
        self.assertIsNone(angular_serve_port(doc, ['serve', 'b']))

    def test_unread(self):
        for text in (
            self._doc(('app', {'options': {'port': '4300'}})),
            self._doc(
                (
                    'app',
                    {
                        'options': {'port': 1},
                        'configurations': {'x': {'port': 2}},
                    },
                )
            ),
            '// a comment\n{"projects": {"app": {"port": 1}}}',
        ):
            with self.subTest(text=text):
                self.assertEqual(angular_serve_port(text), CONFIG_PORT_UNREAD)


class TestDevServerReadsTheFrameworkConfig(unittest.TestCase):
    """A port the server's own config sets is the server's port: local run does not override it."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._tmpdir, True)

    def _file(self, name, text):
        path = os.path.join(self._tmpdir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            f.write(text)

    def test_a_vite_config_port_is_pinned_and_held(self):
        self._file(
            'vite.config.ts',
            'export default defineConfig({ server: { port: 8080 } })',
        )
        server = DevServer('vite', self._tmpdir)
        self.assertEqual(
            (server.pinned_port, server.pinned_by), (8080, 'vite.config.ts')
        )
        self.assertEqual(server.port_args(8080), ['--strictPort'])
        self.assertTrue(server.knows_port)

    def test_astro_and_angular_config_ports_get_no_flag(self):
        self._file(
            'astro.config.mjs',
            'export default defineConfig({ server: { port: 4322 } })',
        )
        self._file(
            'angular.json',
            json.dumps(
                {
                    'projects': {
                        'app': {
                            'architect': {'serve': {'options': {'port': 4300}}}
                        }
                    }
                }
            ),
        )
        for script, port in (('astro dev', 4322), ('ng serve', 4300)):
            with self.subTest(script=script):
                server = DevServer(script, self._tmpdir)
                self.assertEqual(server.pinned_port, port)
                self.assertEqual(server.port_args(port), [])

    def test_the_config_the_script_names(self):
        self._file(
            'vite.config.ts', 'export default { server: { port: 1111 } }'
        )
        self._file(
            'web/custom.vite.ts', 'export default { server: { port: 2222 } }'
        )
        self._file(
            'docs/.vitepress/config.mts',
            'export default { vite: { server: { port: 3333 } } }',
        )
        self._file(
            'site/astro.config.mjs',
            'export default { server: { port: 4444 } }',
        )
        for script, port in (
            ('vite --config web/custom.vite.ts', 2222),
            ('vite -c=web/custom.vite.ts', 2222),
            ('vitepress dev docs', 3333),
            ('astro dev --root site', 4444),
        ):
            with self.subTest(script=script):
                self.assertEqual(
                    DevServer(script, self._tmpdir).pinned_port, port
                )

    def test_an_unread_config_port_leaves_the_server_alone(self):
        self._file(
            'vite.config.js',
            'export default { server: { port: Number(process.env.P) } }',
        )
        server = DevServer('vite', self._tmpdir)
        self.assertIsNone(server.pinned_port)
        self.assertEqual(server.port_unread_in, 'vite.config.js')
        self.assertEqual(server.port_args(3001), [])
        self.assertFalse(server.knows_port)

    def test_the_script_port_wins_over_the_config(self):
        self._file(
            'vite.config.ts',
            'export default { server: { port: Number(process.env.P) } }',
        )
        server = DevServer('vite --port 5173', self._tmpdir)
        self.assertEqual(
            (server.pinned_port, server.pinned_by), (5173, 'your dev script')
        )
        self.assertIsNone(server.port_unread_in)

    def test_without_a_config_port_the_planned_port_is_forced(self):
        self._file(
            'vite.config.ts',
            'export default { server: { host: true }, preview: { port: 4173 } }',
        )
        for root in (self._tmpdir, None):
            with self.subTest(root=root):
                self.assertEqual(
                    DevServer('vite', root).port_args(3001),
                    ['--port', '3001', '--strictPort'],
                )

    def test_servers_that_read_port_do_not_read_a_config(self):
        self._file(
            'vite.config.ts', 'export default { server: { port: 8080 } }'
        )
        self.assertIsNone(DevServer('next dev', self._tmpdir).pinned_port)


class TestDevCommandArgv(unittest.TestCase):
    """dev_command_argv forwards arguments to the dev script."""

    def test_npm_needs_a_separator(self):
        for manager in ('npm', None):
            with self.subTest(manager=manager):
                self.assertEqual(
                    dev_command_argv(manager, ['--port', '3001']),
                    ['npm', 'run', 'dev', '--', '--port', '3001'],
                )

    def test_other_managers_forward_directly(self):
        self.assertEqual(
            dev_command_argv('yarn', ['--port', '3001']),
            ['yarn', 'dev', '--port', '3001'],
        )
        self.assertEqual(
            dev_command_argv('pnpm', ['--port', '3001']),
            ['pnpm', 'dev', '--port', '3001'],
        )
        self.assertEqual(
            dev_command_argv('bun', ['--port', '3001']),
            ['bun', 'run', 'dev', '--port', '3001'],
        )

    def test_no_arguments_is_the_plain_dev_command(self):
        self.assertEqual(dev_command_argv('npm', []), ['npm', 'run', 'dev'])


class TestSpawnableArgv(unittest.TestCase):
    """spawnable_argv resolves the program so Windows finds npm.cmd."""

    def test_resolves_program_on_path(self):
        with patch.object(framework_mod, 'shutil') as sh:
            sh.which.return_value = '/usr/bin/yarn'
            self.assertEqual(
                spawnable_argv(['yarn', 'dev']), ['/usr/bin/yarn', 'dev']
            )
        sh.which.assert_called_once_with('yarn')

    def test_program_not_on_path_is_left_as_is(self):
        with patch.object(framework_mod, 'shutil') as sh:
            sh.which.return_value = None
            self.assertEqual(spawnable_argv(['pnpm', 'dev']), ['pnpm', 'dev'])

    def test_does_not_change_the_given_argv(self):
        argv = ['npm', 'install']
        with patch.object(framework_mod, 'shutil') as sh:
            sh.which.return_value = r'C:\nodejs\npm.cmd'
            spawnable_argv(argv)
        self.assertEqual(argv, ['npm', 'install'])


class TestInstallAdapterPackageResolvesTheProgram(unittest.TestCase):
    """Without an injected _run, the add command runs by its PATH location."""

    def test_runs_the_resolved_package_manager(self):
        tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmpdir, True)
        completed = MagicMock(returncode=0, stdout='', stderr='')
        with (
            patch.object(framework_mod, 'shutil') as sh,
            patch.object(
                framework_mod.subprocess, 'run', return_value=completed
            ) as run,
        ):
            sh.which.return_value = r'C:\nodejs\npm.cmd'
            self.assertTrue(
                install_adapter_package(
                    'astro', app_dir=tmpdir, lockfile_root=tmpdir
                )
            )
        self.assertEqual(
            run.call_args.args[0],
            [r'C:\nodejs\npm.cmd', 'install', '@aws-amplifygen3/adapter-astro'],
        )


class TestDevScript(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._tmpdir, True)

    def _package(self, doc):
        with open(os.path.join(self._tmpdir, 'package.json'), 'w') as f:
            f.write(doc if isinstance(doc, str) else json.dumps(doc))

    def test_reads_the_dev_script(self):
        self._package({'scripts': {'dev': 'vite', 'build': 'vite build'}})
        self.assertEqual(dev_script(self._tmpdir), 'vite')

    def test_none_without_a_string_dev_script(self):
        for doc in (
            {},
            {'scripts': {}},
            {'scripts': {'dev': ['vite']}},
            {'scripts': 'x'},
            '[1]',
            '{not json',
        ):
            with self.subTest(doc=doc):
                self._package(doc)
                self.assertIsNone(dev_script(self._tmpdir))

    def test_none_without_package_json(self):
        self.assertIsNone(dev_script(self._tmpdir))


class TestDevServerFindsTheServer(unittest.TestCase):
    """DevServer finds the dev server past assignments and wrappers, as a
    framework-independent read: a SvelteKit app's dev script is ``vite dev``."""

    _VITE_ARGS = ['--port', '3001', '--strictPort']

    def test_the_first_word_of_the_script(self):
        for script, args in (
            ('vite', self._VITE_ARGS),
            ('vite dev --host', self._VITE_ARGS),
            ('astro dev', ['--port', '3001']),
            ('next dev --turbopack', []),
        ):
            with self.subTest(script=script):
                server = DevServer(script)
                self.assertEqual(server.port_args(3001), args)
                self.assertTrue(server.knows_port)

    def test_skips_variable_assignments(self):
        self.assertEqual(
            DevServer('NODE_OPTIONS=--inspect vite').port_args(3001),
            self._VITE_ARGS,
        )

    def test_looks_past_wrappers(self):
        for script, args in (
            ('cross-env NODE_ENV=development vite', self._VITE_ARGS),
            ('cross-env-shell NODE_ENV=development vite', self._VITE_ARGS),
            ('dotenv -- vite dev', self._VITE_ARGS),
            ('dotenv -e .env.local -- vite', self._VITE_ARGS),
            ('dotenvx run -- vite', self._VITE_ARGS),
            ('dotenvx run vite', self._VITE_ARGS),
            ('env-cmd vite', self._VITE_ARGS),
            ('env-cmd -f .env -- astro dev', ['--port', '3001']),
            ('env PORT_HINT=1 astro dev', ['--port', '3001']),
        ):
            with self.subTest(script=script):
                server = DevServer(script)
                self.assertEqual(server.port_args(3001), args)
                self.assertTrue(server.knows_port)

    def test_a_dash_dash_after_the_command_is_the_commands(self):
        # cross-env and env do not end their options at --, so vite's own
        # arguments after it must not hide vite.
        for script in ('cross-env vite -- --open', 'env vite -- --open'):
            with self.subTest(script=script):
                self.assertEqual(
                    DevServer(script).port_args(3001), self._VITE_ARGS
                )

    def test_a_wrapper_option_value_is_not_a_dev_server(self):
        # env-cmd -f takes a value: it matches no dev server, so run passes only
        # PORT rather than guessing.
        server = DevServer('env-cmd -f .env vite')
        self.assertEqual(server.port_args(3001), [])
        self.assertFalse(server.knows_port)

    def test_an_unknown_wrapper_is_not_read_through(self):
        server = DevServer('concurrently vite')
        self.assertEqual(server.port_args(3001), [])
        self.assertFalse(server.knows_port)


class TestDevServerDefaultPort(unittest.TestCase):
    """A server that ignores PORT is planned from its own default, the origin its
    docs and the default trustedOrigins name."""

    def test_vite_family_defaults_to_5173(self):
        for script in (
            'vite',
            'vite dev',
            'cross-env NODE_ENV=dev vite',
            'dotenv -- vite',
            'vitepress dev docs',
            'react-router dev',
            'remix vite:dev',
        ):
            with self.subTest(script=script):
                self.assertEqual(DevServer(script).default_port, 5173)

    def test_astro_defaults_to_4321(self):
        for script in ('astro dev', 'npx astro dev'):
            with self.subTest(script=script):
                self.assertEqual(DevServer(script).default_port, 4321)

    def test_others_have_no_default(self):
        for script in (
            None,
            'next dev',
            'nuxt dev',
            'ng serve',
            'node server.js',
            'concurrently vite',
        ):
            with self.subTest(script=script):
                self.assertIsNone(DevServer(script).default_port)


if __name__ == '__main__':
    unittest.main()
