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
"""The adapter-install offer, as ``create`` and ``deploy`` make it.

Nuxt, Astro and SvelteKit need an adapter package installed and named in
their framework config before the build writes ``.amplify``, and Next.js
needs its adapter installed, with nothing to name. Both commands offer to
install the package and leave the config edit to the user. What matters in
both is that every path which does *not* end in a successful install still
tells the user what to do, and that an app already set up is left alone.
"""

import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from awscli.customizations.amplifygen3.app.create import CreateCommand
from awscli.customizations.amplifygen3.deploy.command import DeployCommand
from awscli.customizations.amplifygen3.framework import (
    install_adapter_package,
)


class _AdapterOfferCase(unittest.TestCase):
    """An app directory plus the two commands under test."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        session = mock.MagicMock()
        self.create = CreateCommand(session)
        self.deploy = DeployCommand(session)

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write(self, name, text):
        with open(os.path.join(self._tmpdir, name), 'w') as f:
            f.write(text)

    def _astro_app(self, *, declared=False, wired=False):
        deps = {'astro': '^5.17.2'}
        if declared:
            deps['@aws-amplifygen3/adapter-astro'] = '^0.1.10'
        self._write('package.json', json.dumps({'dependencies': deps}))
        self._write('package-lock.json', '{}')
        config = "import { defineConfig } from 'astro/config';\n"
        if wired:
            config += "import amplify from '@aws-amplifygen3/adapter-astro';\n"
        self._write('astro.config.mjs', config)

    def _install_succeeds(self):
        return mock.patch(
            'awscli.customizations.amplifygen3.app.create'
            '.install_adapter_package',
            return_value=True,
        )

    def _install_fails(self):
        return mock.patch(
            'awscli.customizations.amplifygen3.app.create'
            '.install_adapter_package',
            return_value=False,
        )

    def _never_installs(self):
        """Assert the command does not shell out at all."""
        return mock.patch(
            'awscli.customizations.amplifygen3.app.create'
            '.install_adapter_package',
            side_effect=AssertionError('should not have installed'),
        )


class TestCreateAdapterOffer(_AdapterOfferCase):
    def _setup(self, skip_prompt, environ=None):
        with mock.patch.dict(os.environ, environ or {}, clear=False):
            return self.create._setup_adapter(
                'astro', self._tmpdir, skip_prompt
            )

    def test_headless_without_the_flag_prints_both_steps_and_installs_nothing(
        self,
    ):
        # The behaviour that existed before the offer, preserved: a CI
        # create of an un-set-up app still succeeds and still says how.
        self._astro_app()
        with self._never_installs():
            with mock.patch.dict(os.environ, {'CI': 'true'}):
                summary = self.create._setup_adapter(
                    'astro', self._tmpdir, False
                )
        self.assertIn('1. Install it', summary)
        self.assertIn('2. In ', summary)

    def test_flag_installs_then_prints_only_the_config_step(self):
        self._astro_app()
        with self._install_succeeds():
            with mock.patch('sys.stdout', new=io.StringIO()):
                with mock.patch.dict(os.environ, {'CI': 'true'}):
                    summary = self.create._setup_adapter(
                        'astro', self._tmpdir, True
                    )
        self.assertNotIn('1. Install it', summary)
        self.assertIn('One step left', summary)
        self.assertIn('astro.config.mjs', summary)

    def test_a_failed_install_falls_back_to_both_steps(self):
        self._astro_app()
        with self._install_fails():
            with mock.patch('sys.stdout', new=io.StringIO()):
                with mock.patch.dict(os.environ, {'CI': 'true'}):
                    summary = self.create._setup_adapter(
                        'astro', self._tmpdir, True
                    )
        self.assertIn('1. Install it', summary)
        self.assertIn('2. In ', summary)

    def test_a_declined_offer_prints_both_steps(self):
        self._astro_app()
        with self._never_installs():
            with mock.patch('builtins.input', return_value='n'):
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop('CI', None)
                    with mock.patch('sys.stderr', new=io.StringIO()):
                        summary = self.create._setup_adapter(
                            'astro', self._tmpdir, False
                        )
        self.assertIn('1. Install it', summary)

    def test_an_already_wired_app_says_nothing(self):
        self._astro_app(declared=True, wired=True)
        with self._never_installs():
            summary = self._setup(skip_prompt=True, environ={'CI': 'true'})
        self.assertEqual(summary, '')

    def test_a_declared_but_unwired_app_gets_only_the_config_step(self):
        # Re-running create on a half-set-up app must not offer to install
        # a package that is already a dependency.
        self._astro_app(declared=True, wired=False)
        with self._never_installs():
            summary = self._setup(skip_prompt=True, environ={'CI': 'true'})
        self.assertIn('One step left', summary)
        self.assertNotIn('1. Install it', summary)

    def test_a_framework_with_no_adapter_package_says_nothing(self):
        self._write('package.json', json.dumps({'dependencies': {}}))
        with self._never_installs():
            summary = self.create._setup_adapter('vite', self._tmpdir, True)
        self.assertEqual(summary, '')


class TestCreateOffersTheAdapterOnlyForAnAdapterBuild(unittest.TestCase):
    """``create`` makes the offer only when the app's build writes .amplify.
    A static app's build is the framework's own, so it needs no adapter."""

    _MODULE = 'awscli.customizations.amplifygen3.app.create'

    def _patch(self, name, **kwargs):
        patcher = mock.patch(f'{self._MODULE}.{name}', **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _offers_adapter(self, output_directory, summary=''):
        """Run create on an Astro app whose build writes *output_directory*,
        with ``_setup_adapter`` patched to return *summary*; returns that
        patch, and leaves what create printed in ``self.stdout``."""
        args = mock.MagicMock()
        args.name = 'my-app'
        args.git = None
        args.git_owner = None
        args.git_branch = None
        args.config = 'amplify.jsonc'
        args.filter = None
        args.role_permissions_mode = None
        args.yes = False
        parsed_globals = mock.MagicMock()
        parsed_globals.region = 'us-east-1'
        # A bare MagicMock would make `output` and `query` truthy Mocks
        # and select structured output.
        parsed_globals.output = None
        parsed_globals.query = None
        build_config = {
            'install': 'npm ci',
            'build': 'npm run build',
            'output_directory': output_directory,
        }
        self._patch('resolve_app_name', return_value='my-app')
        self._patch('validate_aws_credentials')
        api_cls = self._patch('AmplifyApiClient')
        api_cls.return_value.get_app.return_value = None
        self._patch('resolve_asset_source', return_value={'type': 'local'})
        self._patch(
            'resolve_build_config',
            return_value=(build_config, ('astro', (5,))),
        )
        self._patch('create_iam_roles', return_value=[])
        writer_cls = self._patch('AmplifyConfigWriter')
        writer_cls.return_value.read.return_value = {}
        self._patch('exists', return_value=False)
        # Would add .amplify to a real .gitignore in the working directory.
        self._patch('_gitignore_build_output', return_value='')
        self.stdout = io.StringIO()
        stdout = mock.patch('sys.stdout', new=self.stdout)
        stdout.start()
        self.addCleanup(stdout.stop)
        command = CreateCommand(mock.MagicMock())
        with mock.patch.object(
            CreateCommand,
            '_setup_adapter',
            return_value=summary,
        ) as setup:
            command._run_main(args, parsed_globals)
        return setup

    def test_offers_the_adapter_for_a_build_that_writes_amplify(self):
        self.assertTrue(self._offers_adapter('.amplify').called)

    def test_a_static_build_is_not_offered_the_adapter(self):
        # A static Astro site deploys dist, which Astro writes on its own.
        self.assertFalse(self._offers_adapter('dist').called)

    def test_passes_the_framework_name_and_the_detected_version(self):
        # The version decides which config file the steps name, so dropping
        # it here would point a SvelteKit 3 user at a svelte.config.js that
        # kit 3 refuses to run with.
        setup = self._offers_adapter('.amplify')
        setup.assert_called_once_with('astro', '.', False, (5,))

    def test_the_pnpm_step_comes_before_the_adapter_steps(self):
        # pnpm 11+ writes the adapter to package.json and the lock file and
        # then fails its install on a blocked build script, so the install
        # step only works once allowBuilds is set.
        self._patch('pnpm_allow_builds_step', return_value='<pnpm step>\n')
        self._offers_adapter('.amplify', summary='\n<adapter steps>\n')
        printed = self.stdout.getvalue()
        self.assertLess(
            printed.index('<pnpm step>'), printed.index('<adapter steps>')
        )


class TestDeployAdapterOffer(_AdapterOfferCase):
    """``deploy`` writes the same guidance to stderr and never fails on it."""

    def _offer(self, framework, skip_prompt, environ=None, install=True):
        patcher = mock.patch(
            'awscli.customizations.amplifygen3.deploy.command'
            '.install_adapter_package',
            return_value=install,
        )
        stderr = io.StringIO()
        with patcher:
            with mock.patch('sys.stderr', new=stderr):
                with mock.patch.dict(os.environ, environ or {}, clear=False):
                    self.deploy._offer_adapter_install(
                        framework, self._tmpdir, skip_prompt
                    )
        return stderr.getvalue()

    def test_headless_without_the_flag_prints_both_steps(self):
        self._astro_app()
        written = self._offer('astro', False, {'CI': 'true'})
        self.assertIn('1. Install it', written)
        self.assertIn('2. In ', written)

    def test_flag_installs_then_prints_only_the_config_step(self):
        self._astro_app()
        written = self._offer('astro', True, {'CI': 'true'})
        self.assertNotIn('1. Install it', written)
        self.assertIn('One step left', written)

    def test_a_failed_install_falls_back_to_both_steps(self):
        self._astro_app()
        written = self._offer('astro', True, {'CI': 'true'}, install=False)
        self.assertIn('1. Install it', written)

    def test_an_already_wired_app_is_silent(self):
        # The common case on a repeat deploy: no nagging.
        self._astro_app(declared=True, wired=True)
        written = self._offer('astro', False, {'CI': 'true'})
        self.assertEqual(written, '')

    def test_a_declared_but_unwired_app_gets_only_the_config_step(self):
        self._astro_app(declared=True, wired=False)
        written = self._offer('astro', False, {'CI': 'true'})
        self.assertIn('One step left', written)
        self.assertNotIn('1. Install it', written)

    def test_a_framework_with_no_adapter_package_is_silent(self):
        self._write('package.json', json.dumps({'dependencies': {}}))
        self.assertEqual(self._offer('vite', True, {'CI': 'true'}), '')

    def test_no_framework_detected_is_silent(self):
        # _select_build_config returns None when nothing needed detection.
        self.assertEqual(self._offer(None, True, {'CI': 'true'}), '')


class TestNextjsAdapterOffer(_AdapterOfferCase):
    """Next.js goes through the same offer, with nothing to wire: its
    adapter is a devDependency the build command runs, named in no config
    file. So a successful install leaves nothing to say, and every other
    path prints the install step alone."""

    _COMMAND = 'npm install -D @aws-amplifygen3/adapter-nextjs'
    _PROMPT = (
        'This app needs the Next.js framework adapter. Install it to '
        f'devDependencies with "{_COMMAND}"?'
    )

    def _nextjs_app(self, app_dir=None, declared=False):
        """A Next.js 16.2 app in *app_dir* (the temp dir by default)."""
        app_dir = app_dir or self._tmpdir
        os.makedirs(app_dir, exist_ok=True)
        package = {'dependencies': {'next': '^16.2.0'}}
        if declared:
            package['devDependencies'] = {
                '@aws-amplifygen3/adapter-nextjs': '^1.1.0'
            }
        with open(os.path.join(app_dir, 'package.json'), 'w') as f:
            json.dump(package, f)
        return app_dir

    def _create(self, skip_prompt, app_dir=None, install=None):
        """create's summary for the app in *app_dir*, run headless.

        *install* patches install_adapter_package; None asserts the offer
        never installs.
        """
        if install is None:
            patcher = self._never_installs()
        else:
            patcher = mock.patch(
                'awscli.customizations.amplifygen3.app.create'
                '.install_adapter_package',
                return_value=install,
            )
        with patcher as installer:
            with mock.patch('sys.stdout', new=io.StringIO()):
                with mock.patch.dict(os.environ, {'CI': 'true'}):
                    summary = self.create._setup_adapter(
                        'nextjs', app_dir or self._tmpdir, skip_prompt
                    )
        return summary, installer

    def _deploy(self, skip_prompt, app_dir=None, install=True):
        """What deploy wrote to stderr for the app in *app_dir*, headless."""
        stderr = io.StringIO()
        with mock.patch(
            'awscli.customizations.amplifygen3.deploy.command'
            '.install_adapter_package',
            return_value=install,
        ) as installer:
            with mock.patch('sys.stderr', new=stderr):
                with mock.patch.dict(os.environ, {'CI': 'true'}):
                    self.deploy._offer_adapter_install(
                        'nextjs', app_dir or self._tmpdir, skip_prompt
                    )
        return stderr.getvalue(), installer

    def test_create_and_deploy_ask_to_install_to_devdependencies(self):
        self._nextjs_app()
        with mock.patch(
            'awscli.customizations.amplifygen3.app.create.confirm_offer',
            return_value=False,
        ) as offer:
            with self._never_installs():
                self.create._setup_adapter('nextjs', self._tmpdir, False)
        self.assertEqual(offer.call_args[0][0], self._PROMPT)
        with mock.patch(
            'awscli.customizations.amplifygen3.deploy.command.confirm_offer',
            return_value=False,
        ) as offer:
            with mock.patch('sys.stderr', new=io.StringIO()):
                self.deploy._offer_adapter_install(
                    'nextjs', self._tmpdir, False
                )
        self.assertEqual(offer.call_args[0][0], self._PROMPT)

    def test_create_installs_it_in_the_app_and_says_nothing_more(self):
        self._nextjs_app()
        summary, installer = self._create(True, install=True)
        installer.assert_called_once_with('nextjs', app_dir=self._tmpdir)
        self.assertEqual(summary, '')

    def test_deploy_installs_it_in_the_app_and_says_nothing_more(self):
        self._nextjs_app()
        written, installer = self._deploy(True)
        installer.assert_called_once_with('nextjs', app_dir=self._tmpdir)
        self.assertEqual(written, 'Installing the Next.js adapter...\n')

    def test_headless_without_the_flag_prints_only_the_install_step(self):
        self._nextjs_app()
        summary, _ = self._create(False)
        written, installer = self._deploy(False)
        installer.assert_not_called()
        for text in (summary, written):
            self.assertIn('1. Install it to devDependencies', text)
            self.assertIn(self._COMMAND, text)
            # Nothing to set in a config file, so no second step.
            self.assertNotIn('2. ', text)

    def test_a_declined_offer_prints_the_install_step(self):
        self._nextjs_app()
        with mock.patch(
            'awscli.customizations.amplifygen3.app.create.confirm_offer',
            return_value=False,
        ):
            summary, _ = self._create(False)
        self.assertIn('1. Install it to devDependencies', summary)

    def test_a_failed_install_prints_the_install_step(self):
        self._nextjs_app()
        summary, _ = self._create(True, install=False)
        written, _ = self._deploy(True, install=False)
        for text in (summary, written):
            self.assertIn('1. Install it to devDependencies', text)
            self.assertIn(self._COMMAND, text)

    def test_an_app_that_has_it_is_left_alone(self):
        # A repeat create or first deploy of an app already set up.
        self._nextjs_app(declared=True)
        summary, _ = self._create(False)
        written, installer = self._deploy(False)
        installer.assert_not_called()
        self.assertEqual(summary, '')
        self.assertEqual(written, '')

    def test_filter_installs_in_the_app_folder_and_names_it(self):
        app_dir = self._nextjs_app(os.path.join(self._tmpdir, 'apps', 'www'))
        _, installer = self._create(True, app_dir=app_dir, install=True)
        installer.assert_called_once_with('nextjs', app_dir=app_dir)
        summary, _ = self._create(False, app_dir=app_dir)
        self.assertIn(
            f'1. Install it to devDependencies in {app_dir}:', summary
        )

    def test_the_install_command_runs_in_the_app_folder(self):
        app_dir = self._nextjs_app(os.path.join(self._tmpdir, 'apps', 'www'))
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return mock.Mock(returncode=0, stdout='', stderr='')

        self.assertTrue(
            install_adapter_package('nextjs', app_dir=app_dir, _run=fake_run)
        )
        argv, kwargs = calls[0]
        self.assertEqual(argv, self._COMMAND.split())
        self.assertEqual(kwargs['cwd'], app_dir)


class TestAdapterFlagsAreDeclared(unittest.TestCase):
    """The opt-in flags are deliberately named apart on the two commands."""

    def test_create_declares_yes_with_a_short_alias(self):
        names = [a['name'] for a in CreateCommand.ARG_TABLE]
        self.assertNotIn('yes', names)  # spliced in by _build_arg_table
        command = CreateCommand(mock.MagicMock())
        arg = command.arg_table['yes']
        self.assertEqual(arg.cli_type_name, 'boolean')

    def test_deploy_declares_allow_install_separately_from_yes(self):
        names = [a['name'] for a in DeployCommand.ARG_TABLE]
        self.assertIn('allow-install', names)
        # --yes keeps its own meaning: confirming backend deletion.
        self.assertIn('yes', names)
        yes_help = next(
            a['help_text']
            for a in DeployCommand.ARG_TABLE
            if a['name'] == 'yes'
        )
        self.assertIn('--allow-destroy', yes_help)


class TestVersionReachesTheSteps(_AdapterOfferCase):
    """Both commands name the config file the detected version uses.

    SvelteKit moved the adapter out of svelte.config.js in kit 3, and kit 3
    refuses to start when that file exists, so a version that stops short
    of the printed steps costs the user a working app rather than a little
    convenience.
    """

    def _kit_app(self, config_file):
        self._write(
            'package.json',
            json.dumps({'devDependencies': {'@sveltejs/kit': '^3.4.0'}}),
        )
        self._write('package-lock.json', '{}')
        self._write(config_file, 'export default {};\n')

    def test_create_names_the_vite_config_for_kit_3(self):
        self._kit_app('vite.config.ts')
        with self._never_installs():
            with mock.patch.dict(os.environ, {'CI': 'true'}, clear=False):
                summary = self.create._setup_adapter(
                    'sveltekit', self._tmpdir, False, (3, 4, 0)
                )
        self.assertIn('vite.config.ts', summary)
        self.assertNotIn('svelte.config', summary)

    def test_create_names_the_svelte_config_for_kit_2(self):
        self._kit_app('svelte.config.js')
        with self._never_installs():
            with mock.patch.dict(os.environ, {'CI': 'true'}, clear=False):
                summary = self.create._setup_adapter(
                    'sveltekit', self._tmpdir, False, (2, 70, 4)
                )
        self.assertIn('svelte.config.js', summary)
        self.assertNotIn('vite.config', summary)

    def test_deploy_names_the_vite_config_for_kit_3(self):
        self._kit_app('vite.config.ts')
        stderr = io.StringIO()
        with mock.patch('sys.stderr', new=stderr):
            with mock.patch.dict(os.environ, {'CI': 'true'}, clear=False):
                self.deploy._offer_adapter_install(
                    'sveltekit', self._tmpdir, False, (3, 4, 0)
                )
        written = stderr.getvalue()
        self.assertIn('vite.config.ts', written)
        self.assertNotIn('svelte.config', written)

    def test_deploy_names_the_svelte_config_for_kit_2(self):
        self._kit_app('svelte.config.js')
        stderr = io.StringIO()
        with mock.patch('sys.stderr', new=stderr):
            with mock.patch.dict(os.environ, {'CI': 'true'}, clear=False):
                self.deploy._offer_adapter_install(
                    'sveltekit', self._tmpdir, False, (2, 70, 4)
                )
        written = stderr.getvalue()
        self.assertIn('svelte.config.js', written)
        self.assertNotIn('vite.config', written)

    def test_a_wired_kit_3_app_is_left_alone_by_both_commands(self):
        # The adapter is installed and wired in the Vite config, so neither
        # command prints the config step: both read vite.config.* as well as
        # svelte.config.*.
        self._write(
            'package.json',
            json.dumps(
                {
                    'devDependencies': {
                        '@sveltejs/kit': '^3.4.0',
                        '@aws-amplifygen3/adapter-sveltekit': '^0.1.9',
                    }
                }
            ),
        )
        self._write('package-lock.json', '{}')
        self._write(
            'vite.config.ts',
            "import adapter from '@aws-amplifygen3/adapter-sveltekit';\n"
            "import { sveltekit } from '@sveltejs/kit/vite';\n"
            'export default defineConfig({\n'
            '  plugins: [sveltekit({ adapter: adapter() })],\n'
            '});\n',
        )
        with self._never_installs():
            summary = self.create._setup_adapter(
                'sveltekit', self._tmpdir, False, (3, 4, 0)
            )
        self.assertEqual(summary, '')
        stderr = io.StringIO()
        with mock.patch('sys.stderr', new=stderr):
            self.deploy._offer_adapter_install(
                'sveltekit', self._tmpdir, False, (3, 4, 0)
            )
        self.assertEqual(stderr.getvalue(), '')
