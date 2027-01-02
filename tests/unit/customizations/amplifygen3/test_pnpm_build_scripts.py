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
"""pnpm's build-script allowlist, told to the user before and after it bites.

pnpm 11+ refuses to run a dependency's install script the project has not
allowed, and fails the install rather than warning. ``esbuild`` and
``sharp`` need theirs, so a pnpm app cannot deploy until the project says
so. ``create`` and a first ``deploy`` say this up front; a failed deploy
says it again from the exact packages pnpm named.
"""

import os
import shutil
import tempfile
import unittest

from awscli.customizations.amplifygen3.framework import (
    DEFAULT_PNPM_BUILD_SCRIPT_DEPS,
    PNPM_ALLOW_BUILDS_KEY,
    PNPM_BUILD_SCRIPT_DEPS,
    PNPM_CONFIG_FILE,
    pnpm_allow_builds_step,
    pnpm_ignored_builds_hint,
)

_LOCK_FILE_FOR = {
    'npm': 'package-lock.json',
    'yarn': 'yarn.lock',
    'pnpm': 'pnpm-lock.yaml',
    'bun': 'bun.lock',
}

# The failure as the service reports it, copied from a real deploy. pnpm
# wraps the package list, which is the detail that matters here.
REAL_FAILURE = """Deployment failed: command failed: command failed with \
exit code Some(1): pnpm install --no-frozen-lockfile
Stderr: Error: ERR_PNPM_IGNORED_BUILDS
  × installing dependencies
  ╰─▶ Ignored build scripts: esbuild@0.25.12, esbuild@0.25.4, esbuild@0.27.7,
      sharp@0.34.5
  help: Run "pnpm approve-builds" to pick which dependencies should be allowed
        to run scripts.
 (StatusReasonCode: BUILD_FAILED)"""


def _allowed_packages(text):
    """The package names inside the fenced ``allowBuilds`` block."""
    names = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.endswith(': true'):
            names.append(stripped[: -len(': true')].strip('"'))
    return names


class _TempApp(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _use_package_manager(self, manager):
        path = os.path.join(self._tmpdir, _LOCK_FILE_FOR[manager])
        with open(path, 'w') as f:
            f.write('{}')


class TestPnpmAllowBuildsStep(_TempApp):
    def test_only_pnpm_needs_the_step(self):
        # npm, yarn and bun run install scripts by default.
        for manager in ('npm', 'yarn', 'bun'):
            with self.subTest(manager=manager):
                directory = tempfile.mkdtemp(dir=self._tmpdir)
                lock = _LOCK_FILE_FOR[manager]
                with open(os.path.join(directory, lock), 'w') as f:
                    f.write('{}')
                self.assertIsNone(
                    pnpm_allow_builds_step('astro', lockfile_root=directory)
                )

    def test_pnpm_gets_the_step(self):
        self._use_package_manager('pnpm')
        step = pnpm_allow_builds_step('astro', lockfile_root=self._tmpdir)
        self.assertIsNotNone(step)
        self.assertIn(PNPM_ALLOW_BUILDS_KEY, step)
        self.assertIn(PNPM_CONFIG_FILE, step)

    def test_astro_allows_the_packages_the_real_failure_named(self):
        # The deploy that prompted this failed on exactly these two.
        self._use_package_manager('pnpm')
        step = pnpm_allow_builds_step('astro', lockfile_root=self._tmpdir)
        self.assertEqual(_allowed_packages(step), ['esbuild', 'sharp'])

    def test_each_framework_gets_its_own_packages(self):
        self._use_package_manager('pnpm')
        expected = {
            'astro': ['esbuild', 'sharp'],
            'nextjs': ['esbuild', 'sharp'],
            'nuxtjs': ['esbuild'],
            'sveltekit': ['esbuild'],
        }
        for framework, packages in expected.items():
            with self.subTest(framework=framework):
                step = pnpm_allow_builds_step(
                    framework,
                    lockfile_root=self._tmpdir,
                )
                self.assertEqual(_allowed_packages(step), packages)

    def _needs_sentence(self, framework):
        """The 'The build needs X to run theirs' clause, X included."""
        step = pnpm_allow_builds_step(framework, lockfile_root=self._tmpdir)
        line = next(ln for ln in step.splitlines() if 'The build needs' in ln)
        return line.split('The build needs ', 1)[1]

    def test_one_package_is_named_on_its_own(self):
        # ', '.join(packages[:-1]) is '' for a single-package list, so
        # joining that with the last name produced "needs and esbuild".
        self._use_package_manager('pnpm')
        self.assertEqual(
            self._needs_sentence('nuxtjs'), 'esbuild to run theirs:'
        )

    def test_two_packages_are_joined_with_and(self):
        self._use_package_manager('pnpm')
        self.assertEqual(
            self._needs_sentence('astro'), 'esbuild and sharp to run theirs:'
        )

    def test_no_framework_produces_a_malformed_list(self):
        # The sentence is prose the user reads, and every framework with one
        # package took the broken path -- Nuxt, SvelteKit and the default,
        # which is every framework not named in the table.
        self._use_package_manager('pnpm')
        for framework in (*PNPM_BUILD_SCRIPT_DEPS, 'vite', 'unknown'):
            with self.subTest(framework=framework):
                sentence = self._needs_sentence(framework)
                self.assertFalse(sentence.startswith('and '), sentence)
                self.assertFalse(sentence.startswith(', '), sentence)
                self.assertNotIn('  ', sentence)
                packages = PNPM_BUILD_SCRIPT_DEPS.get(
                    framework, DEFAULT_PNPM_BUILD_SCRIPT_DEPS
                )
                for name in packages:
                    self.assertIn(name, sentence)

    def test_an_unlisted_framework_falls_back(self):
        # Next.js is not the only framework a pnpm app can use, and every
        # Vite-based build needs esbuild.
        self._use_package_manager('pnpm')
        step = pnpm_allow_builds_step('vite', lockfile_root=self._tmpdir)
        self.assertEqual(
            _allowed_packages(step), list(DEFAULT_PNPM_BUILD_SCRIPT_DEPS)
        )

    def test_applies_to_a_framework_with_no_adapter(self):
        # The whole reason this is not part of adapter_setup_steps: that
        # returns None for Next.js and for frameworks with no adapter.
        self._use_package_manager('pnpm')
        self.assertIsNotNone(
            pnpm_allow_builds_step('nextjs', lockfile_root=self._tmpdir)
        )

    def test_names_the_workspace_root_not_the_app_subdirectory(self):
        # pnpm-workspace.yaml defines the workspace root, so a second one
        # under packages/web would declare that package its own workspace
        # instead of configuring the install that runs. The file to edit is
        # always the one beside the lock file.
        self._use_package_manager('pnpm')
        app_dir = os.path.join(self._tmpdir, 'packages', 'web')
        os.makedirs(app_dir)
        step = pnpm_allow_builds_step('astro', lockfile_root=self._tmpdir)
        self.assertIn(
            f'{os.path.join(self._tmpdir, PNPM_CONFIG_FILE)} '
            'at the workspace root',
            step,
        )
        self.assertNotIn('packages', step)

    def test_names_the_lockfile_directory_when_it_is_not_the_cwd(self):
        self._use_package_manager('pnpm')
        nested = os.path.join(self._tmpdir, 'repo')
        os.makedirs(nested)
        with open(os.path.join(nested, 'pnpm-lock.yaml'), 'w') as f:
            f.write('{}')
        step = pnpm_allow_builds_step('astro', lockfile_root=nested)
        self.assertIn(os.path.join(nested, PNPM_CONFIG_FILE), step)

    def test_both_messages_name_the_same_place(self):
        # The step and the failure hint are the same instruction at
        # different moments, so they must not disagree about where the file
        # is -- the review that caught this flagged exactly that.
        self._use_package_manager('pnpm')
        step = pnpm_allow_builds_step('astro', lockfile_root=self._tmpdir)
        hint = pnpm_ignored_builds_hint(
            'ERR_PNPM_IGNORED_BUILDS  Ignored build scripts: esbuild@1.0.0'
        )
        place = f'{PNPM_CONFIG_FILE} at the workspace root'
        self.assertIn(place, step)
        self.assertIn(place, hint)

    def test_the_snippet_is_fenced(self):
        self._use_package_manager('pnpm')
        step = pnpm_allow_builds_step('astro', lockfile_root=self._tmpdir)
        self.assertEqual(
            sum(1 for line in step.splitlines() if line.strip() == '```'), 2
        )


class TestPnpmIgnoredBuildsHint(unittest.TestCase):
    def test_none_for_an_unrelated_failure(self):
        self.assertIsNone(pnpm_ignored_builds_hint('MIGRATION_FAILED'))
        self.assertIsNone(pnpm_ignored_builds_hint(''))
        self.assertIsNone(pnpm_ignored_builds_hint(None))

    def test_reads_every_package_across_the_wrapped_list(self):
        # pnpm wraps the list, so the hint reads past the first newline: sharp,
        # the package most likely to be missing, is on a later line.
        hint = pnpm_ignored_builds_hint(REAL_FAILURE)
        self.assertEqual(_allowed_packages(hint), ['esbuild', 'sharp'])

    def test_collapses_repeated_versions_of_one_package(self):
        # The real failure names esbuild three times, at three versions.
        hint = pnpm_ignored_builds_hint(REAL_FAILURE)
        self.assertEqual(hint.count('esbuild'), 1)

    def test_does_not_swallow_pnpms_own_help_line(self):
        hint = pnpm_ignored_builds_hint(REAL_FAILURE)
        self.assertNotIn('approve-builds', _allowed_packages(hint))
        self.assertNotIn('help', _allowed_packages(hint))

    def test_quotes_a_scoped_package_so_the_yaml_parses(self):
        # '@' opens a YAML reserved indicator, so a plain
        # scalar cannot start with one.
        hint = pnpm_ignored_builds_hint(
            'ERR_PNPM_IGNORED_BUILDS\n'
            'Ignored build scripts: @swc/core@1.2.3, sharp@0.34.5\n'
            '  help: Run "pnpm approve-builds"'
        )
        self.assertIn('"@swc/core": true', hint)
        self.assertEqual(_allowed_packages(hint), ['@swc/core', 'sharp'])

    def test_names_the_config_file_and_key(self):
        hint = pnpm_ignored_builds_hint(REAL_FAILURE)
        self.assertIn(PNPM_CONFIG_FILE, hint)
        self.assertIn(PNPM_ALLOW_BUILDS_KEY, hint)

    def test_falls_back_when_the_list_cannot_be_read(self):
        # Still better than the generic "see the build logs".
        hint = pnpm_ignored_builds_hint('Error: ERR_PNPM_IGNORED_BUILDS')
        self.assertIsNotNone(hint)
        self.assertIn(PNPM_CONFIG_FILE, hint)
        self.assertIn('Ignored build scripts', hint)
