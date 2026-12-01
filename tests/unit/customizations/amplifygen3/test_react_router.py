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
"""React Router: a single-page app deploys, server rendering is warned about.

``ssr: false`` in react-router.config builds a single-page app into
'build/client', which deploys as it is. An app that renders on the server
cannot be packaged yet, so ``create`` and ``deploy`` say so rather than
publish pages that return 404.
"""

import io
import os
import shutil
import tempfile
import unittest
from unittest import mock

from awscli.customizations.amplifygen3.framework import (
    get_build_config,
    server_rendering_notice,
    static_output_directory,
)
from tests.unit.customizations.amplifygen3.app import test_create
from tests.unit.customizations.amplifygen3.deploy.test_command import (
    DeployCommand,
    _make_command,
    _make_parsed_args,
    _make_parsed_globals,
    _PatchContext,
)

_SPA_CONFIG = (
    'import type { Config } from "@react-router/dev/config";\n'
    'export default {\n'
    '  ssr: false,\n'
    '} satisfies Config;\n'
)
_SSR_CONFIG = (
    'import type { Config } from "@react-router/dev/config";\n'
    'export default {\n'
    '  // Server-side render by default, to enable SPA mode set this to `false`\n'
    '  ssr: true,\n'
    '} satisfies Config;\n'
)


class _TempApp(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _config(self, text, name='react-router.config.ts'):
        with open(
            os.path.join(self._tmpdir, name), 'w', encoding='utf-8'
        ) as f:
            f.write(text)


class TestSinglePageApp(_TempApp):
    def _static(self):
        return static_output_directory('reactrouter', self._tmpdir)

    def test_ssr_false_builds_into_build_client(self):
        self._config(_SPA_CONFIG)
        self.assertEqual(self._static(), 'build/client')
        self.assertEqual(
            get_build_config(
                'reactrouter', (8,), self._tmpdir, app_dir=self._tmpdir
            ),
            {
                'install': 'npm install',
                'build': 'npm run build',
                'output_directory': 'build/client',
            },
        )

    def test_the_build_directory_moves_the_client_build(self):
        self._config('export default { ssr: false, buildDirectory: "out" };\n')
        self.assertEqual(self._static(), 'out/client')

    def test_a_config_exported_through_a_variable(self):
        self._config(
            'const config: Config = { ssr: false };\nexport default config;\n'
        )
        self.assertEqual(self._static(), 'build/client')

    def test_any_config_file_extension(self):
        self._config(
            'export default { ssr: false };\n', 'react-router.config.js'
        )
        self.assertEqual(self._static(), 'build/client')

    def test_server_rendering_is_not_a_single_page_app(self):
        for label, text in (
            ('the scaffold', _SSR_CONFIG),
            ('set from code', 'export default { ssr: process.env.SSR };\n'),
            ('a spread', 'export default { ...base, ssr: false };\n'),
            ('no ssr', 'export default {};\n'),
            (
                'a build directory set from code',
                'export default { ssr: false, buildDirectory: dir };\n',
            ),
        ):
            with self.subTest(config=label):
                self._config(text)
                self.assertIsNone(self._static())

    def test_no_config_file_renders_on_the_server(self):
        # React Router's default is ssr: true.
        self.assertIsNone(self._static())

    def test_the_default_folder_is_the_client_build(self):
        # What a single-page app with a config this cannot read deploys.
        self.assertEqual(
            get_build_config('reactrouter', (8,), self._tmpdir)[
                'output_directory'
            ],
            'build/client',
        )


class TestServerRenderingNotice(_TempApp):
    def test_warns_for_an_app_that_renders_on_the_server(self):
        self._config(_SSR_CONFIG)
        notice = server_rendering_notice('reactrouter', self._tmpdir)
        self.assertTrue(notice.startswith('Warning: '))
        self.assertIn("Server rendering isn't supported yet", notice)
        self.assertIn('return 404', notice)
        config = os.path.join(self._tmpdir, 'react-router.config.ts')
        self.assertIn(f'set ssr: false in {config}', notice)

    def test_names_the_config_file_the_app_has(self):
        self._config('export default {};\n', 'react-router.config.mjs')
        notice = server_rendering_notice('reactrouter', self._tmpdir)
        self.assertIn('react-router.config.mjs', notice)

    def test_names_the_default_config_file_when_there_is_none(self):
        notice = server_rendering_notice('reactrouter', self._tmpdir)
        self.assertIn('react-router.config.ts', notice)

    def test_silent_for_a_single_page_app(self):
        self._config(_SPA_CONFIG)
        self.assertIsNone(server_rendering_notice('reactrouter', self._tmpdir))

    def test_silent_for_every_other_framework(self):
        for framework in ('nextjs', 'remix', 'vite', None):
            with self.subTest(framework=framework):
                self.assertIsNone(
                    server_rendering_notice(framework, self._tmpdir)
                )


class TestCreateWarns(unittest.TestCase):
    """``create`` writes the notice to stderr, beside its summary."""

    # The create run, with everything but the summary mocked.
    _run_happy_path = test_create.TestPostCreateMessaging._run_happy_path

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmpdir = tempfile.mkdtemp()
        os.chdir(self._tmpdir)

    def tearDown(self):
        os.chdir(self._cwd)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _stderr(self, framework, build_config=None):
        stderr = io.StringIO()
        patches = [mock.patch('sys.stderr', new=stderr)]
        if build_config is not None:
            patches.append(
                mock.patch(
                    'awscli.customizations.amplifygen3.app.create'
                    '.builds_with_adapter',
                    return_value=True,
                )
            )
        for patch in patches:
            patch.start()
        try:
            self._run_happy_path(detect_framework_return=framework)
        finally:
            for patch in patches:
                patch.stop()
        return stderr.getvalue()

    def test_create_warns_for_server_rendering(self):
        self.assertIn(
            "Server rendering isn't supported yet",
            self._stderr(('reactrouter', (8,))),
        )

    def test_create_is_silent_for_a_single_page_app(self):
        with open('react-router.config.ts', 'w', encoding='utf-8') as f:
            f.write(_SPA_CONFIG)
        self.assertNotIn(
            'Server rendering', self._stderr(('reactrouter', (8,)))
        )

    def test_create_is_silent_when_the_build_writes_an_adapter_output(self):
        self.assertNotIn(
            'Server rendering',
            self._stderr(('reactrouter', (8,)), build_config=True),
        )


class TestDeployWarns(unittest.TestCase):
    """``deploy`` warns too, including for an app whose amplify.jsonc has a
    deploy block, which skips framework detection."""

    def _stderr(self, deploy_block, prebuilt=None, notice=True):
        cmd, _ = _make_command()
        stderr = io.StringIO()
        with (
            _PatchContext(
                config_file_exists=True,
                config_data={
                    'name': 'my-app',
                    'env': {'preview': {}},
                    'deploy': deploy_block,
                },
            ),
            mock.patch(
                'awscli.customizations.amplifygen3.deploy.command'
                '.detect_framework',
                return_value=('reactrouter', (8,)),
            ),
            mock.patch(
                'awscli.customizations.amplifygen3.deploy.command'
                '.server_rendering_notice',
                return_value='Warning: React Router notice\n'
                if notice
                else None,
            ) as server_notice,
            mock.patch.object(DeployCommand, '_offer_adapter_install'),
            mock.patch('sys.stderr', new=stderr),
        ):
            cmd._deploy(
                _make_parsed_args(prebuilt=prebuilt), _make_parsed_globals()
            )
        return stderr.getvalue(), server_notice

    def _block(self, output_directory):
        return {
            'install': 'npm ci',
            'build': 'npm run build',
            'output_directory': output_directory,
        }

    def test_deploy_warns_for_server_rendering(self):
        written, server_notice = self._stderr(self._block('build/client'))
        self.assertIn('Warning: React Router notice', written)
        server_notice.assert_called_once_with('reactrouter', '.')

    def test_deploy_is_silent_when_the_build_writes_an_adapter_output(self):
        written, server_notice = self._stderr(self._block('.amplify'))
        self.assertNotIn('React Router notice', written)
        server_notice.assert_not_called()

    def test_deploy_is_silent_for_a_single_page_app(self):
        written, _ = self._stderr(self._block('build/client'), notice=False)
        self.assertNotIn('React Router notice', written)


if __name__ == '__main__':
    unittest.main()
