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
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from awscli.customizations.amplifygen3.deploy.source import (
    DeploymentSource,
    resolve_deployment_source,
)
from awscli.customizations.amplifygen3.exceptions import (
    ConfigError,
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)


class TestResolveDeploymentSourceNoBuildFlag(unittest.TestCase):
    """prebuilt=None → upload current directory as source."""

    def test_returns_source_type(self):
        result = resolve_deployment_source(None, {})
        self.assertEqual(result.type, 'source')

    def test_returns_none_value(self):
        result = resolve_deployment_source(None, {})
        self.assertIsNone(result.value)

    def test_returns_deployment_source_namedtuple(self):
        result = resolve_deployment_source(None, {})
        self.assertIsInstance(result, DeploymentSource)


class TestResolveDeploymentSourceOutputDir(unittest.TestCase):
    """prebuilt='' → zip deploy.output_directory from config."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_returns_output_type_with_deploy_output_directory(self):
        result = resolve_deployment_source(
            '', {'deploy': {'output_directory': self._tmpdir}}
        )
        self.assertEqual(result.type, 'output')
        self.assertEqual(result.value, self._tmpdir)

    def test_falls_back_to_build_output_directory(self):
        result = resolve_deployment_source(
            '', {'build': {'output_directory': self._tmpdir}}
        )
        self.assertEqual(result.type, 'output')
        self.assertEqual(result.value, self._tmpdir)

    def test_deploy_output_directory_takes_precedence_over_build(self):
        other_dir = tempfile.mkdtemp()
        try:
            result = resolve_deployment_source(
                '',
                {
                    'deploy': {'output_directory': self._tmpdir},
                    'build': {'output_directory': other_dir},
                },
            )
            self.assertEqual(result.value, self._tmpdir)
        finally:
            shutil.rmtree(other_dir, ignore_errors=True)

    def test_raises_when_output_directory_missing_from_config(self):
        with self.assertRaises(AmplifyError) as ctx:
            resolve_deployment_source('', {})
        self.assertIn('deploy.output_directory', str(ctx.exception))

    def test_raises_when_deploy_section_present_but_no_output_directory(self):
        with self.assertRaises(AmplifyError) as ctx:
            resolve_deployment_source('', {'deploy': {}})
        self.assertIn('deploy.output_directory', str(ctx.exception))

    def test_raises_when_output_directory_not_on_disk(self):
        missing_dir = os.path.join(self._tmpdir, 'does_not_exist')
        with self.assertRaises(AmplifyError) as ctx:
            resolve_deployment_source(
                '', {'deploy': {'output_directory': missing_dir}}
            )
        self.assertIn(missing_dir, str(ctx.exception))

    def test_raises_when_output_directory_is_a_file_not_a_dir(self):
        file_path = os.path.join(self._tmpdir, 'not_a_dir.txt')
        open(file_path, 'w').close()
        with self.assertRaises(AmplifyError) as ctx:
            resolve_deployment_source(
                '', {'deploy': {'output_directory': file_path}}
            )
        self.assertIn(file_path, str(ctx.exception))


class TestResolveDeploymentSourceConfigDir(unittest.TestCase):
    """prebuilt='' with config_dir → output_directory resolves next to config.

    output_directory is written inside the config file, so when --config
    points at a config in another folder the path must be joined onto that
    folder rather than looked up relative to cwd.
    """

    def setUp(self):
        self._config_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._config_dir, ignore_errors=True)

    def test_output_directory_resolved_relative_to_config_dir(self):
        os.mkdir(os.path.join(self._config_dir, 'dist'))
        result = resolve_deployment_source(
            '',
            {'deploy': {'output_directory': 'dist'}},
            config_dir=self._config_dir,
        )
        self.assertEqual(result.type, 'output')
        self.assertEqual(result.value, os.path.join(self._config_dir, 'dist'))

    def test_missing_output_directory_reports_joined_path(self):
        # The folder exists nowhere; the error should name the path we
        # actually looked for (config-relative), not the bare 'dist'.
        with self.assertRaises(ConfigError) as ctx:
            resolve_deployment_source(
                '',
                {'deploy': {'output_directory': 'dist'}},
                config_dir=self._config_dir,
            )
        self.assertIn(
            os.path.join(self._config_dir, 'dist'), str(ctx.exception)
        )

    def test_config_dir_none_looks_relative_to_cwd(self):
        # Without config_dir the behaviour is unchanged: 'dist' is resolved
        # against the current working directory.
        original_dir = os.getcwd()
        os.mkdir(os.path.join(self._config_dir, 'dist'))
        try:
            os.chdir(self._config_dir)
            result = resolve_deployment_source(
                '', {'deploy': {'output_directory': 'dist'}}
            )
            self.assertEqual(result.value, 'dist')
        finally:
            os.chdir(original_dir)

    def test_absolute_output_directory_ignores_config_dir(self):
        # os.path.join leaves an absolute output_directory untouched, so an
        # explicitly-rooted path is not accidentally re-based on config_dir.
        abs_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, abs_dir, ignore_errors=True)
        result = resolve_deployment_source(
            '',
            {'deploy': {'output_directory': abs_dir}},
            config_dir=self._config_dir,
        )
        self.assertEqual(result.value, abs_dir)


class TestResolveDeploymentSourceZip(unittest.TestCase):
    """prebuilt='<path>' or 'file://...' → upload local zip file."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._zip_path = os.path.join(self._tmpdir, 'build.zip')
        open(self._zip_path, 'w').close()

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_returns_zip_type_for_bare_path(self):
        result = resolve_deployment_source(self._zip_path, {})
        self.assertEqual(result.type, 'zip')

    def test_returns_absolute_path_as_value(self):
        result = resolve_deployment_source(self._zip_path, {})
        self.assertEqual(result.value, os.path.abspath(self._zip_path))

    def test_resolves_relative_path_to_absolute(self):
        original_dir = os.getcwd()
        try:
            os.chdir(self._tmpdir)
            result = resolve_deployment_source('build.zip', {})
            self.assertTrue(os.path.isabs(result.value))
            self.assertEqual(result.value, os.path.abspath('build.zip'))
        finally:
            os.chdir(original_dir)

    def test_file_uri_scheme_is_resolved(self):
        file_uri = f'file://{self._zip_path}'
        result = resolve_deployment_source(file_uri, {})
        self.assertEqual(result.type, 'zip')
        self.assertEqual(result.value, os.path.abspath(self._zip_path))

    def test_raises_when_zip_file_not_found(self):
        missing = os.path.join(self._tmpdir, 'missing.zip')
        with self.assertRaises(AmplifyError) as ctx:
            resolve_deployment_source(missing, {})
        self.assertIn('Path not found', str(ctx.exception))
        self.assertIn(missing, str(ctx.exception))

    def test_raises_when_file_uri_target_not_found(self):
        missing = os.path.join(self._tmpdir, 'missing.zip')
        with self.assertRaises(AmplifyError) as ctx:
            resolve_deployment_source(f'file://{missing}', {})
        self.assertIn('Path not found', str(ctx.exception))


class TestResolveDeploymentSourceNamedDirectory(unittest.TestCase):
    """prebuilt='<dir>' or 'file://<dir>' → zip the named directory."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_returns_output_type_for_directory(self):
        result = resolve_deployment_source(self._tmpdir, {})
        self.assertEqual(result.type, 'output')

    def test_returns_absolute_path_as_value(self):
        result = resolve_deployment_source(self._tmpdir, {})
        self.assertEqual(result.value, os.path.abspath(self._tmpdir))

    def test_returns_output_type_for_relative_directory(self):
        parent = os.path.dirname(self._tmpdir)
        name = os.path.basename(self._tmpdir)
        original_dir = os.getcwd()
        try:
            os.chdir(parent)
            result = resolve_deployment_source(name, {})
            self.assertEqual(result.type, 'output')
            self.assertEqual(result.value, os.path.abspath(name))
        finally:
            os.chdir(original_dir)

    def test_trailing_slash_is_treated_as_directory(self):
        result = resolve_deployment_source(self._tmpdir + os.sep, {})
        self.assertEqual(result.type, 'output')
        self.assertEqual(result.value, os.path.abspath(self._tmpdir))

    def test_file_uri_directory_is_treated_as_directory(self):
        result = resolve_deployment_source(f'file://{self._tmpdir}', {})
        self.assertEqual(result.type, 'output')
        self.assertEqual(result.value, os.path.abspath(self._tmpdir))

    def test_relative_file_uri_names_a_directory_under_cwd(self):
        # Read as the AWS CLI reads file://: the rest is the path. As a URL,
        # file://dist has host 'dist' and no path, which is cwd itself.
        os.mkdir(os.path.join(self._tmpdir, 'dist'))
        original_dir = os.getcwd()
        try:
            os.chdir(self._tmpdir)
            result = resolve_deployment_source('file://dist', {})
            self.assertEqual(result.type, 'output')
            self.assertEqual(result.value, os.path.abspath('dist'))
        finally:
            os.chdir(original_dir)

    def test_file_uri_expands_home_like_other_cli_file_values(self):
        os.mkdir(os.path.join(self._tmpdir, 'dist'))
        home = {'HOME': self._tmpdir, 'USERPROFILE': self._tmpdir}
        with patch.dict(os.environ, home):
            result = resolve_deployment_source('file://~/dist', {})
        self.assertEqual(result.type, 'output')
        self.assertEqual(
            result.value, os.path.abspath(os.path.join(self._tmpdir, 'dist'))
        )


class TestSourceResolutionCodesSplitOnProvenance(unittest.TestCase):
    """Where the bad value came from decides the code.

    ``--prebuilt <path>`` is a value the caller typed, so a path that
    is not there is 252. The output directory is read out of
    ``amplify.jsonc``, so both of its failures are 253 -- one function,
    two provenances, two codes.
    """

    def setUp(self):
        self._dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._dir)

    def test_missing_output_directory_key_is_a_config_failure(self):
        with self.assertRaises(ConfigError) as ctx:
            resolve_deployment_source('', {'deploy': {}})
        self.assertEqual(ctx.exception.exit_code, CONFIGURATION_ERROR_RC)

    def test_output_directory_absent_on_disk_is_a_config_failure(self):
        config = {
            'deploy': {
                'output_directory': os.path.join(
                    self._dir,
                    'never-built',
                )
            }
        }
        with self.assertRaises(ConfigError) as ctx:
            resolve_deployment_source('', config)
        self.assertEqual(ctx.exception.exit_code, CONFIGURATION_ERROR_RC)

    def test_prebuilt_path_absent_on_disk_stays_a_parameter_failure(self):
        with self.assertRaises(ValidationError) as ctx:
            resolve_deployment_source(
                os.path.join(self._dir, 'nope.zip'),
                {},
            )
        self.assertEqual(ctx.exception.exit_code, PARAM_VALIDATION_ERROR_RC)


if __name__ == '__main__':
    unittest.main()
