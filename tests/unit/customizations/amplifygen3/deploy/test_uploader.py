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
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3.deploy import (
    uploader as uploader_module,
)
from awscli.customizations.amplifygen3.deploy.uploader import (
    SYMLINK_NOTICE_LIMIT,
    SourceUploader,
    SymlinkReport,
    format_symlink_notice,
)
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.testutils import skip_if_windows


_UPLOAD_ID = 'upload-abc-123'
_UPLOAD_URL = 'https://s3.example.com/presigned-put'


def _make_uploader():
    api = MagicMock()
    api.create_source_upload.return_value = {
        'SourceUploadId': _UPLOAD_ID,
        'ZipUpload': {'UploadUrl': _UPLOAD_URL},
    }
    return SourceUploader(api), api


def _list_archive_members(data):
    """Return the list of member names from a zip bytes payload."""
    with zipfile.ZipFile(io.BytesIO(data), mode='r') as zf:
        return zf.namelist()


class TestUploadSourceReturnsUploadId(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._original_dir = os.getcwd()
        os.chdir(self._tmpdir)

    def tearDown(self):
        os.chdir(self._original_dir)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_returns_upload_id_from_api(self):
        open(os.path.join(self._tmpdir, 'index.js'), 'w').close()
        uploader, api = _make_uploader()
        result = uploader.upload_source()
        self.assertEqual(result, _UPLOAD_ID)

    def test_calls_create_source_upload_with_digest(self):
        open(os.path.join(self._tmpdir, 'index.js'), 'w').close()
        uploader, api = _make_uploader()
        uploader.upload_source()
        digest_arg = api.create_source_upload.call_args.args[0]
        self.assertRegex(digest_arg, r'^[A-Za-z0-9+/]{43}=$')

    def test_calls_put_presigned_url_with_upload_url(self):
        open(os.path.join(self._tmpdir, 'index.js'), 'w').close()
        uploader, api = _make_uploader()
        uploader.upload_source()
        self.assertEqual(api.put_presigned_url.call_count, 1)
        url_arg = api.put_presigned_url.call_args.args[0]
        self.assertEqual(url_arg, _UPLOAD_URL)


class TestUploadSourceGitignoreExclusion(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._original_dir = os.getcwd()
        os.chdir(self._tmpdir)

    def tearDown(self):
        os.chdir(self._original_dir)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write(self, rel_path, content=''):
        full = os.path.join(self._tmpdir, rel_path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, 'w') as f:
            f.write(content)

    def _captured_archive(self):
        uploader, api = _make_uploader()
        uploader.upload_source()
        return api.put_presigned_url.call_args.args[1]

    def test_includes_regular_files(self):
        self._write('index.js')
        self._write('src/app.js')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('index.js', members)
        self.assertIn('src/app.js', members)

    def test_excludes_git_directory(self):
        self._write('index.js')
        self._write('.git/config', 'git config content')
        self._write('.git/HEAD', 'ref: refs/heads/main')
        members = _list_archive_members(self._captured_archive())
        self.assertNotIn('.git', members)
        self.assertFalse(any(m.startswith('.git/') for m in members))

    def test_excludes_node_modules_with_no_gitignore_and_no_config(self):
        """node_modules is dropped from a source upload unconditionally --
        no .gitignore or .amplifyignore entry required."""
        self._write('index.js')
        self._write('node_modules/lodash/index.js')
        self._write('node_modules/.package-lock.json')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('index.js', members)
        self.assertFalse(any('node_modules' in m for m in members))

    def test_excludes_node_modules_when_gitignore_negates_it(self):
        """An explicit un-ignore in .gitignore must not re-include it."""
        self._write('.gitignore', '!node_modules\n')
        self._write('index.js')
        self._write('node_modules/lodash/index.js')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('index.js', members)
        self.assertFalse(any('node_modules' in m for m in members))

    def test_excludes_nested_node_modules_in_monorepo(self):
        """Workspace packages each have their own node_modules."""
        self._write('index.js')
        self._write('packages/api/src/app.js')
        self._write('packages/api/node_modules/express/index.js')
        self._write('packages/web/node_modules/react/index.js')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('packages/api/src/app.js', members)
        self.assertFalse(any('node_modules' in m for m in members))

    def test_keeps_files_merely_named_like_node_modules(self):
        """Only the exact directory name is excluded, not lookalikes."""
        self._write('node_modules_notes.md')
        self._write('src/node_modules.js')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('node_modules_notes.md', members)
        self.assertIn('src/node_modules.js', members)

    def test_excludes_files_matching_gitignore_pattern(self):
        self._write('.gitignore', 'node_modules\n*.log\n')
        self._write('index.js')
        self._write('node_modules/lodash/index.js')
        self._write('debug.log')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('index.js', members)
        self.assertFalse(any('node_modules' in m for m in members))
        self.assertNotIn('debug.log', members)

    def test_excludes_nested_files_matching_gitignore_pattern(self):
        self._write('.gitignore', 'dist\n')
        self._write('src/index.js')
        self._write('dist/bundle.js')
        self._write('dist/bundle.js.map')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('src/index.js', members)
        self.assertFalse(any('dist' in m for m in members))

    def test_excludes_directories_with_trailing_slash_in_gitignore(self):
        self._write('.gitignore', 'node_modules/\ndist/\n')
        self._write('index.js')
        self._write('node_modules/lodash/index.js')
        self._write('dist/bundle.js')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('index.js', members)
        self.assertFalse(any('node_modules' in m for m in members))
        self.assertFalse(any('dist' in m for m in members))

    def test_gitignore_comments_are_not_treated_as_patterns(self):
        self._write('.gitignore', '# this is a comment\nnode_modules\n')
        self._write('index.js')
        self._write('node_modules/pkg/index.js')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('index.js', members)
        self.assertFalse(any('node_modules' in m for m in members))

    def test_no_gitignore_includes_all_non_git_files(self):
        self._write('index.js')
        self._write('src/app.js')
        self._write('package.json')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('index.js', members)
        self.assertIn('src/app.js', members)
        self.assertIn('package.json', members)

    def test_gitignore_itself_is_included_in_archive(self):
        self._write('.gitignore', 'node_modules\n')
        self._write('index.js')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('.gitignore', members)

    def test_archive_is_valid_zip(self):
        self._write('index.js')
        data = self._captured_archive()
        self.assertIsInstance(data, bytes)
        self.assertTrue(len(data) > 0)
        self.assertTrue(zipfile.is_zipfile(io.BytesIO(data)))
        with zipfile.ZipFile(io.BytesIO(data), mode='r') as zf:
            self.assertIsNotNone(zf)


class TestGitignoreSemantics(unittest.TestCase):
    """Gitignore-dialect matching rules the uploader must implement.

    These cover the three pattern shapes that _load_gitignore_patterns
    preserves as structured fields: root-anchored (leading /), directory-only
    (trailing /), and plain patterns that match at any depth.
    """

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._original_dir = os.getcwd()
        os.chdir(self._tmpdir)

    def tearDown(self):
        os.chdir(self._original_dir)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write(self, rel_path, content=''):
        full = os.path.join(self._tmpdir, rel_path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, 'w') as f:
            f.write(content)

    def _captured_archive(self):
        uploader, api = _make_uploader()
        uploader.upload_source()
        return api.put_presigned_url.call_args.args[1]

    def test_root_anchored_pattern_matches_only_at_top_level(self):
        """A leading '/' anchors the pattern to the archive root.

        '/dist' must exclude ./dist but NOT ./src/dist.
        """
        self._write('.gitignore', '/dist\n')
        self._write('index.js')
        self._write('dist/bundle.js')
        self._write('src/dist/nested.js')
        self._write('packages/foo/dist/artifact.js')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('index.js', members)
        self.assertIn('src/dist/nested.js', members)
        self.assertIn('packages/foo/dist/artifact.js', members)
        self.assertFalse(
            any(m.startswith('dist/') or m == 'dist' for m in members),
            f'Expected top-level dist/ to be excluded, got {members}',
        )

    def test_root_anchored_directory_pattern_matches_only_at_top_level(self):
        """Leading '/' combined with trailing '/' should still only anchor at root."""
        self._write('.gitignore', '/build/\n')
        self._write('index.js')
        self._write('build/out.js')
        self._write('modules/foo/build/out.js')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('index.js', members)
        self.assertIn('modules/foo/build/out.js', members)
        self.assertFalse(
            any(m.startswith('build/') or m == 'build' for m in members),
        )

    def test_unanchored_pattern_matches_at_any_depth(self):
        """Without a leading '/', a pattern matches any segment at any depth."""
        self._write('.gitignore', 'node_modules\n')
        self._write('index.js')
        self._write('node_modules/pkg/a.js')
        self._write('packages/foo/node_modules/pkg/b.js')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('index.js', members)
        self.assertFalse(any('node_modules' in m for m in members))

    def test_directory_only_pattern_does_not_match_files(self):
        """A trailing '/' restricts the pattern to directory entries.

        A gitignore entry 'logs/' must exclude a directory named logs but
        leave a plain file with a different name untouched. (A file literally
        named 'logs' at the same location as a directory cannot coexist on
        the filesystem, so we verify the directory-only behavior by keeping
        an unrelated sibling file and confirming it is not swept up by the
        'logs/' pattern.)
        """
        self._write('.gitignore', 'logs/\n')
        self._write('index.js')
        self._write('logs/app.log')
        self._write('notes.txt')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('index.js', members)
        self.assertIn('notes.txt', members)
        self.assertFalse(
            any(m.startswith('logs/') or m == 'logs' for m in members),
            f'Expected logs/ directory to be excluded, got {members}',
        )

    def test_unanchored_glob_matches_by_basename(self):
        """'*.log' should exclude log files at any depth."""
        self._write('.gitignore', '*.log\n')
        self._write('index.js')
        self._write('debug.log')
        self._write('nested/trace.log')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('index.js', members)
        self.assertFalse(any(m.endswith('.log') for m in members))

    def test_root_anchored_glob(self):
        """'/*.log' should exclude top-level log files only."""
        self._write('.gitignore', '/*.log\n')
        self._write('debug.log')
        self._write('nested/trace.log')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('nested/trace.log', members)
        self.assertNotIn('debug.log', members)


class TestGitignoreNegationAndWildcards(unittest.TestCase):
    """'!' negation and git's wildcard rules, as git applies them.

    For .gitignore files, each expectation is what
    ``git ls-files --others --exclude-standard`` keeps for the same tree, so
    a deploy uploads what ``git check-ignore`` says is not ignored. Git has
    no .amplifyignore: those tests follow the uploader's own rule that
    .amplifyignore has the last word over every .gitignore.
    """

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._original_dir = os.getcwd()
        os.chdir(self._tmpdir)

    def tearDown(self):
        os.chdir(self._original_dir)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write(self, rel_path, content=''):
        full = os.path.join(self._tmpdir, rel_path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, 'w') as f:
            f.write(content)

    def _members(self, ignore_files, files):
        for rel_path, content in ignore_files.items():
            self._write(rel_path, content)
        for rel_path in files:
            self._write(rel_path)
        uploader, api = _make_uploader()
        uploader.upload_source()
        return set(
            _list_archive_members(api.put_presigned_url.call_args.args[1])
        ) - set(ignore_files)

    def test_negation_re_includes_a_directory(self):
        """The ticket: 'lib/' matches src/lib/ too, '!src/lib/' brings it
        back."""
        members = self._members(
            {'.gitignore': 'lib/\n!src/lib/\n'},
            ['lib/x.py', 'src/lib/format.js', 'src/app.js'],
        )
        self.assertEqual(members, {'src/lib/format.js', 'src/app.js'})

    def test_negation_without_the_trailing_slash(self):
        members = self._members(
            {'.gitignore': 'lib/\n!src/lib\n'},
            ['lib/x.py', 'src/lib/format.js', 'src/app.js'],
        )
        self.assertEqual(members, {'src/lib/format.js', 'src/app.js'})

    def test_negation_after_a_name_pattern(self):
        """'lib' (no slash) matches the directory name, not the files in
        it, so '!src/lib' re-includes everything under src/lib/."""
        members = self._members(
            {'.gitignore': 'lib\n!src/lib\n'},
            ['lib/x.py', 'src/lib/format.js'],
        )
        self.assertEqual(members, {'src/lib/format.js'})

    def test_amplifyignore_negation_re_includes_a_gitignored_path(self):
        members = self._members(
            {'.gitignore': 'lib/\n', '.amplifyignore': '!src/lib/\n'},
            ['lib/x.py', 'src/lib/format.js'],
        )
        self.assertEqual(members, {'src/lib/format.js'})

    def test_gitignore_negation_cannot_undo_an_amplifyignore_exclusion(self):
        """A '!' written for git, even in a deeper .gitignore, does not
        upload what .amplifyignore leaves out of the deploy."""
        members = self._members(
            {'.amplifyignore': '*.map\n', 'web/.gitignore': '!app.map\n'},
            ['web/app.map', 'web/b.map', 'web/index.js'],
        )
        self.assertEqual(members, {'web/index.js'})

    def test_amplifyignore_negation_overrides_a_deeper_gitignore(self):
        members = self._members(
            {'.amplifyignore': '!*.gen.ts\n', 'web/.gitignore': '*.gen.ts\n'},
            ['web/api.gen.ts', 'web/index.js'],
        )
        self.assertEqual(members, {'web/api.gen.ts', 'web/index.js'})

    def test_deeper_amplifyignore_overrides_a_shallower_one(self):
        members = self._members(
            {'.amplifyignore': '*.map\n', 'web/.amplifyignore': '!app.map\n'},
            ['web/app.map', 'web/b.map'],
        )
        self.assertEqual(members, {'web/app.map'})

    def test_cannot_re_include_a_file_in_an_excluded_directory(self):
        members = self._members(
            {'.gitignore': 'lib/\n!lib/keep.js\n'},
            ['lib/keep.js', 'lib/other.js', 'index.js'],
        )
        self.assertEqual(members, {'index.js'})

    def test_last_matching_pattern_wins(self):
        members = self._members(
            {'.gitignore': '*.log\n!keep.log\n'},
            ['a.log', 'keep.log', 'sub/keep.log', 'sub/b.log'],
        )
        self.assertEqual(members, {'keep.log', 'sub/keep.log'})

    def test_negation_before_the_pattern_has_no_effect(self):
        members = self._members(
            {'.gitignore': '!*.log\n*.log\n'}, ['a.log', 'b.js']
        )
        self.assertEqual(members, {'b.js'})

    def test_deeper_ignore_file_overrides_a_shallower_one(self):
        members = self._members(
            {'.gitignore': '*.gen.ts\n', 'pkg/.gitignore': '!api.gen.ts\n'},
            ['a.gen.ts', 'pkg/api.gen.ts', 'pkg/b.gen.ts'],
        )
        self.assertEqual(members, {'pkg/api.gen.ts'})

    def test_env_example_idiom(self):
        members = self._members(
            {'.gitignore': '.env*\n!.env.example\n'},
            ['.env', '.env.local', '.env.example', 'index.js'],
        )
        self.assertEqual(members, {'.env.example', 'index.js'})

    def test_escaped_exclamation_mark_is_literal(self):
        members = self._members(
            {'.gitignore': '\\!important\n'}, ['!important', 'important']
        )
        self.assertEqual(members, {'important'})

    def test_star_does_not_cross_a_slash(self):
        members = self._members(
            {'.gitignore': 'doc/*.txt\n'}, ['doc/a.txt', 'doc/sub/b.txt']
        )
        self.assertEqual(members, {'doc/sub/b.txt'})

    def test_allowlist_inside_a_directory(self):
        members = self._members(
            {'.gitignore': 'public/*\n!public/keep/\n'},
            ['public/a.js', 'public/keep/b.js', 'public/keep/deep/c.js'],
        )
        self.assertEqual(
            members, {'public/keep/b.js', 'public/keep/deep/c.js'}
        )

    def test_leading_double_star_matches_at_the_top_too(self):
        members = self._members(
            {'.gitignore': '**/cache\n'}, ['cache/a', 'x/cache/b', 'y.js']
        )
        self.assertEqual(members, {'y.js'})

    def test_middle_double_star_matches_zero_or_more_directories(self):
        members = self._members(
            {'.gitignore': 'a/**/b\n'}, ['a/b', 'a/x/b', 'a/x/y/b', 'c.js']
        )
        self.assertEqual(members, {'c.js'})

    def test_three_stars_between_slashes_act_like_two(self):
        members = self._members(
            {'.gitignore': 'a/***/b\n'}, ['a/b', 'a/x/b', 'a/x/y/b', 'c.js']
        )
        self.assertEqual(members, {'c.js'})

    def test_question_mark_matches_one_character_but_not_a_slash(self):
        members = self._members(
            {'.gitignore': 'src/a?c\n'}, ['src/abc', 'src/abbc', 'src/a/c']
        )
        self.assertEqual(members, {'src/abbc', 'src/a/c'})

    def test_character_class_with_a_range(self):
        members = self._members(
            {'.gitignore': 'f[a-c].txt\n'}, ['fa.txt', 'fc.txt', 'fd.txt']
        )
        self.assertEqual(members, {'fd.txt'})

    def test_negated_character_class(self):
        members = self._members(
            {'.gitignore': 'f[!a].txt\ng[^a].txt\n'},
            ['fa.txt', 'fb.txt', 'ga.txt', 'gb.txt'],
        )
        self.assertEqual(members, {'fa.txt', 'ga.txt'})

    def test_closing_bracket_first_in_a_class_is_a_member(self):
        members = self._members(
            {'.gitignore': '[]x].md\n'}, ['].md', 'x.md', 'y.md']
        )
        self.assertEqual(members, {'y.md'})

    def test_reversed_range_matches_only_its_first_character(self):
        """git reads 'z-a' as just 'z'; re.compile would reject it, which
        must not abort the deploy."""
        members = self._members(
            {'.gitignore': 'f[z-a].txt\n'}, ['fz.txt', 'fa.txt', 'fb.txt']
        )
        self.assertEqual(members, {'fa.txt', 'fb.txt'})

    def test_unclosed_bracket_never_matches(self):
        members = self._members({'.gitignore': '[abc\n'}, ['[abc', 'a'])
        self.assertEqual(members, {'[abc', 'a'})

    def test_character_class_never_matches_a_slash(self):
        members = self._members({'.gitignore': 'a[/]b\n'}, ['a/b'])
        self.assertEqual(members, {'a/b'})

    @unittest.skipIf(os.sep == '\\', 'a file name cannot end in \\')
    def test_trailing_backslash_never_matches(self):
        members = self._members({'.gitignore': 'foo\\\n'}, ['foo\\', 'foo'])
        self.assertEqual(members, {'foo\\', 'foo'})


class TestAmplifyignore(unittest.TestCase):
    """.amplifyignore uses the gitignore dialect, is read at every directory
    level, and is applied on top of .gitignore."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._original_dir = os.getcwd()
        os.chdir(self._tmpdir)

    def tearDown(self):
        os.chdir(self._original_dir)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write(self, rel_path, content=''):
        full = os.path.join(self._tmpdir, rel_path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, 'w') as f:
            f.write(content)

    def _captured_archive(self):
        uploader, api = _make_uploader()
        uploader.upload_source()
        return api.put_presigned_url.call_args.args[1]

    def test_excludes_files_matching_amplifyignore(self):
        self._write('.amplifyignore', 'docs\n')
        self._write('index.js')
        self._write('docs/guide.md')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('index.js', members)
        self.assertFalse(any('docs' in m for m in members))

    def test_archived_lists_what_the_archive_holds(self):
        """``archived`` names exactly the files written, ignore rules
        applied, so a later check can read what was uploaded."""
        self._write('.amplifyignore', 'docs\n')
        self._write('index.js')
        self._write('docs/guide.md')
        uploader, api = _make_uploader()
        uploader.upload_source()
        members = _list_archive_members(
            api.put_presigned_url.call_args.args[1]
        )
        self.assertEqual(
            sorted(name for name, _ in uploader.archived), sorted(members)
        )
        for name, path in uploader.archived:
            self.assertTrue(os.path.isfile(path), path)

    def test_gitignore_and_amplifyignore_both_apply(self):
        """.gitignore rules still apply; .amplifyignore adds to them."""
        self._write('.gitignore', 'node_modules\n')
        self._write('.amplifyignore', 'docs\n')
        self._write('index.js')
        self._write('node_modules/pkg/a.js')
        self._write('docs/guide.md')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('index.js', members)
        self.assertFalse(any('node_modules' in m for m in members))
        self.assertFalse(any('docs' in m for m in members))

    def test_no_amplifyignore_includes_all(self):
        self._write('index.js')
        self._write('docs/guide.md')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('index.js', members)
        self.assertIn('docs/guide.md', members)

    def test_amplifyignore_honors_gitignore_dialect(self):
        """Root-anchoring, directory-only, and any-depth semantics behave
        exactly as they do for .gitignore (shared parser/matcher)."""
        self._write('.amplifyignore', '/dist\nlogs/\n*.log\n')
        self._write('index.js')
        self._write('dist/bundle.js')  # anchored -> excluded at root
        self._write('src/dist/keep.js')  # anchored -> NOT excluded nested
        self._write('logs/app.txt')  # dir-only -> excluded
        self._write('nested/trace.log')  # glob -> excluded at any depth
        members = _list_archive_members(self._captured_archive())
        self.assertIn('index.js', members)
        self.assertIn('src/dist/keep.js', members)
        self.assertFalse(
            any(m == 'dist' or m.startswith('dist/') for m in members)
        )
        self.assertFalse(any(m.startswith('logs/') for m in members))
        self.assertFalse(any(m.endswith('.log') for m in members))

    def test_nested_amplifyignore_scoped_to_its_subtree(self):
        """A package-level .amplifyignore applies only within its own subtree,
        layered on top of the root, exactly like a nested .gitignore."""
        self._write('apps/web/.amplifyignore', '/build\n')
        self._write('apps/web/app.js')
        self._write('apps/web/build/out.js')  # dropped by nested file
        self._write(
            'apps/web/src/build/keep.js'
        )  # kept: /build anchored to apps/web
        self._write('apps/api/build/out.js')  # kept: sibling, no leak
        members = _list_archive_members(self._captured_archive())
        self.assertIn('apps/web/app.js', members)
        self.assertIn('apps/web/src/build/keep.js', members)
        self.assertIn('apps/api/build/out.js', members)
        self.assertNotIn('apps/web/build/out.js', members)

    def test_amplifyignore_itself_is_included_in_archive(self):
        self._write('.amplifyignore', 'docs\n')
        self._write('index.js')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('.amplifyignore', members)


class TestResolveExcludedOutputDir(unittest.TestCase):
    """The pure normalisation step, independent of any filesystem."""

    def _resolve(self, value):
        return SourceUploader.resolve_excluded_output_dir(value)

    def test_plain_directory(self):
        self.assertEqual(self._resolve('dist'), frozenset({'dist'}))

    def test_nested_directory(self):
        self.assertEqual(self._resolve('web/dist'), frozenset({'web/dist'}))

    def test_strips_leading_dot_slash_and_trailing_slash(self):
        self.assertEqual(self._resolve('./dist/'), frozenset({'dist'}))

    def test_normalises_backslashes(self):
        """output_directory is written with forward slashes, but a Windows
        caller joins it with os.sep."""
        self.assertEqual(
            self._resolve('web' + os.sep + 'dist'), frozenset({'web/dist'})
        )

    def test_none_and_empty_resolve_to_nothing(self):
        for value in (None, '', '/', './'):
            with self.subTest(value=value):
                self.assertEqual(self._resolve(value), frozenset())

    def test_upload_root_itself_resolves_to_nothing(self):
        """'.' would otherwise prune the entire archive."""
        for value in ('.', './.', 'dist/..'):
            with self.subTest(value=value):
                self.assertEqual(self._resolve(value), frozenset())

    def test_path_escaping_the_root_resolves_to_nothing(self):
        for value in ('..', '../dist', 'web/../..'):
            with self.subTest(value=value):
                self.assertEqual(self._resolve(value), frozenset())

    def test_ambiguous_public_resolves_to_nothing(self):
        """The classic Rollup Svelte template reports 'public' and mixes
        committed source (index.html) into it, so it cannot be dropped --
        even though Gatsby's 'public' is pure build output."""
        self.assertEqual(self._resolve('public'), frozenset())

    def test_ambiguous_name_is_checked_on_the_basename(self):
        self.assertEqual(self._resolve('apps/web/public'), frozenset())

    def test_name_merely_containing_an_ambiguous_one_is_excluded(self):
        self.assertEqual(
            self._resolve('public_html'), frozenset({'public_html'})
        )


class TestSourceOutputDirectoryExclusion(unittest.TestCase):
    """A source deploy is rebuilt server-side, so local build output is
    dropped from the upload even when .gitignore does not list it."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._original_dir = os.getcwd()
        os.chdir(self._tmpdir)

    def tearDown(self):
        os.chdir(self._original_dir)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write(self, rel_path, content=''):
        full = os.path.join(self._tmpdir, rel_path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, 'w') as f:
            f.write(content)

    def _members(self, output_directory=None):
        uploader, api = _make_uploader()
        uploader.upload_source(output_directory=output_directory)
        return _list_archive_members(api.put_presigned_url.call_args.args[1])

    def test_excludes_output_dir_with_only_secrets_gitignored(self):
        """The reported bug: `local init` writes only '.secrets/', so build
        output shipped with every source deploy."""
        self._write('.gitignore', '.secrets/\n')
        self._write('package.json', '{}')
        self._write('src/app.js')
        self._write('dist/bundle.js')
        members = self._members('dist')
        self.assertIn('src/app.js', members)
        self.assertIn('package.json', members)
        self.assertFalse(any(m.startswith('dist/') for m in members))

    def test_excludes_nested_output_dir(self):
        """redwood -> 'web/dist', vitepress -> 'docs/.vitepress/dist'."""
        self._write('web/src/app.js')
        self._write('web/dist/bundle.js')
        members = self._members('web/dist')
        self.assertIn('web/src/app.js', members)
        self.assertNotIn('web/dist/bundle.js', members)

    def test_only_excludes_at_the_upload_root(self):
        """Anchored, unlike node_modules: a source directory deeper in the
        tree that shares the name must survive."""
        self._write('dist/bundle.js')
        self._write('packages/ui/dist/index.js')
        self._write('src/dist/keep.js')
        members = self._members('dist')
        self.assertNotIn('dist/bundle.js', members)
        self.assertIn('packages/ui/dist/index.js', members)
        self.assertIn('src/dist/keep.js', members)

    def test_keeps_a_file_named_like_the_output_dir(self):
        """Only directories are build output."""
        self._write('dist', 'this is a file, not a build directory')
        members = self._members('dist')
        self.assertIn('dist', members)

    def test_keeps_ambiguous_public_output_dir(self):
        """Dropping a classic Svelte 'public/' takes the hand-authored
        index.html with it, shipping a build that cannot run."""
        self._write('public/index.html')
        self._write('public/global.css')
        members = self._members('public')
        self.assertIn('public/index.html', members)
        self.assertIn('public/global.css', members)

    def test_no_output_dir_leaves_the_archive_unchanged(self):
        """The caller passes None when nothing is configured."""
        self._write('index.js')
        self._write('dist/bundle.js')
        members = self._members(None)
        self.assertIn('index.js', members)
        self.assertIn('dist/bundle.js', members)

    def test_absent_output_dir_is_not_an_error(self):
        self._write('index.js')
        members = self._members('dist')
        self.assertIn('index.js', members)

    def test_gitignore_still_applies_alongside_the_exclusion(self):
        self._write('.gitignore', '*.log\n')
        self._write('index.js')
        self._write('debug.log')
        self._write('dist/bundle.js')
        members = self._members('dist')
        self.assertIn('index.js', members)
        self.assertNotIn('debug.log', members)
        self.assertNotIn('dist/bundle.js', members)

    def test_node_modules_is_still_excluded(self):
        self._write('index.js')
        self._write('node_modules/react/index.js')
        self._write('dist/bundle.js')
        members = self._members('dist')
        self.assertIn('index.js', members)
        self.assertFalse(any('node_modules' in m for m in members))
        self.assertNotIn('dist/bundle.js', members)

    def test_does_not_descend_into_the_excluded_output_dir(self):
        """Pruned from os.walk, so a large build output costs no I/O."""
        self._write('dist/a/b/c/deep.js')
        self._write('dist/.gitignore', '!bundle.js\n')
        members = self._members('dist')
        self.assertFalse(any(m.startswith('dist/') for m in members))


class TestUploadOutputDir(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._output_dir = os.path.join(self._tmpdir, 'dist')
        os.makedirs(self._output_dir)
        self._config_path = os.path.join(self._tmpdir, 'amplify.jsonc')

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write_output(self, rel_path, content=''):
        full = os.path.join(self._output_dir, rel_path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, 'w') as f:
            f.write(content)

    def _captured_archive(self, config_path=None):
        uploader, api = _make_uploader()
        uploader.upload_output_dir(
            self._output_dir,
            config_path if config_path is not None else self._config_path,
        )
        return api.put_presigned_url.call_args.args[1]

    def test_returns_upload_id(self):
        self._write_output('index.html')
        with open(self._config_path, 'w') as f:
            f.write('{}')
        uploader, api = _make_uploader()
        result = uploader.upload_output_dir(
            self._output_dir, self._config_path
        )
        self.assertEqual(result, _UPLOAD_ID)

    def test_node_modules_in_prebuilt_output_is_uploaded(self):
        """A pre-built artifact skips the server-side build, so nothing
        reinstalls dependencies on the other side -- node_modules has to
        travel with the archive."""
        self._write_output('index.html')
        self._write_output('server/node_modules/react/index.js')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('index.html', members)
        self.assertIn('server/node_modules/react/index.js', members)

    def test_top_level_node_modules_in_prebuilt_output_is_uploaded(self):
        self._write_output('index.js')
        self._write_output('node_modules/lodash/index.js')
        self._write_output('node_modules/.package-lock.json')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('node_modules/lodash/index.js', members)
        self.assertIn('node_modules/.package-lock.json', members)

    def test_gitignore_in_output_dir_cannot_drop_prebuilt_node_modules(self):
        self._write_output('.gitignore', 'node_modules\n')
        self._write_output('index.html')
        self._write_output('node_modules/pkg/a.js')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('node_modules/pkg/a.js', members)

    def test_amplifyignore_in_output_dir_cannot_drop_prebuilt_node_modules(
        self,
    ):
        self._write_output('.amplifyignore', 'node_modules\n')
        self._write_output('index.html')
        self._write_output('node_modules/pkg/a.js')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('node_modules/pkg/a.js', members)

    def test_prebuilt_output_still_honors_other_amplifyignore(self):
        """Force-including node_modules does not disable .amplifyignore for
        everything else."""
        self._write_output('.amplifyignore', '*.env\n')
        self._write_output('index.html')
        self._write_output('node_modules/pkg/a.js')
        self._write_output('secrets.env')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('index.html', members)
        self.assertIn('node_modules/pkg/a.js', members)
        self.assertNotIn('secrets.env', members)

    def test_amplifyignore_still_applies_inside_node_modules_lookalikes(self):
        """Only exact 'node_modules' path segments are force-included."""
        self._write_output('.amplifyignore', 'node_modules_notes.md\n')
        self._write_output('index.html')
        self._write_output('node_modules_notes.md')
        self._write_output('src/node_modules.js')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('src/node_modules.js', members)
        self.assertNotIn('node_modules_notes.md', members)

    def test_git_dir_inside_node_modules_is_still_excluded(self):
        """ALWAYS_EXCLUDED takes precedence over the force-include."""
        self._write_output('node_modules/pkg/a.js')
        self._write_output('node_modules/pkg/.git/config')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('node_modules/pkg/a.js', members)
        self.assertFalse(any('.git/' in m for m in members))

    def test_ignore_file_inside_force_included_subtree_is_not_applied(self):
        """Ignore files nested inside a force-included subtree can't affect
        the output -- _is_excluded short-circuits on force-include -- so a
        stray .gitignore/.amplifyignore in node_modules does not drop its
        contents. (Also the reason those reads are skipped for performance.)"""
        self._write_output('index.html')
        self._write_output('node_modules/.amplifyignore', 'pkg/\n*.js\n')
        self._write_output('node_modules/pkg/a.js')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('node_modules/pkg/a.js', members)

    def test_no_ignore_reads_inside_force_included_subtree(self):
        """Perf: once the walk is inside a force-included subtree, ignore
        files there can't change the output, so we skip the per-directory
        disk reads. A real node_modules has thousands of dirs; reading each
        one's .gitignore/.amplifyignore would be pure wasted I/O. Spy on the
        per-directory loader and assert it is never called under
        node_modules (but still called at the root)."""
        self._write_output('index.html')
        for pkg in ('react', 'react/lib', 'lodash', 'next/dist/server'):
            self._write_output(f'node_modules/{pkg}/index.js')
            self._write_output(f'node_modules/{pkg}/.gitignore', '*.js\n')
        base_dirs = []
        original = SourceUploader._load_dir_ignore_patterns

        def spy(self, abs_dir, base_dir):
            base_dirs.append(base_dir)
            return original(self, abs_dir, base_dir)

        with patch.object(SourceUploader, '_load_dir_ignore_patterns', spy):
            self._captured_archive()
        inside_node_modules = [
            b
            for b in base_dirs
            if b == 'node_modules' or b.startswith('node_modules/')
        ]
        self.assertEqual(inside_node_modules, [])
        self.assertIn('', base_dirs)  # the root is still read

    def test_calls_create_source_upload_with_digest(self):
        self._write_output('index.html')
        with open(self._config_path, 'w') as f:
            f.write('{}')
        uploader, api = _make_uploader()
        uploader.upload_output_dir(self._output_dir, self._config_path)
        digest_arg = api.create_source_upload.call_args.args[0]
        self.assertRegex(digest_arg, r'^[A-Za-z0-9+/]{43}=$')

    def test_includes_output_dir_files_in_archive(self):
        self._write_output('index.html', '<html/>')
        self._write_output('assets/style.css', 'body {}')
        with open(self._config_path, 'w') as f:
            f.write('{}')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('index.html', members)
        self.assertIn('assets/style.css', members)

    def test_includes_config_file_in_archive_when_present(self):
        self._write_output('index.html')
        with open(self._config_path, 'w') as f:
            f.write('{"name": "my-app"}')
        members = _list_archive_members(self._captured_archive())
        self.assertIn('amplify.jsonc', members)

    def test_config_file_added_at_archive_root_not_nested(self):
        self._write_output('index.html')
        with open(self._config_path, 'w') as f:
            f.write('{}')
        members = _list_archive_members(self._captured_archive())
        config_entries = [m for m in members if 'amplify.jsonc' in m]
        self.assertEqual(len(config_entries), 1)
        self.assertEqual(config_entries[0], 'amplify.jsonc')

    def test_skips_config_file_when_not_present(self):
        self._write_output('index.html')
        missing_config = os.path.join(self._tmpdir, 'nonexistent.jsonc')
        members = _list_archive_members(
            self._captured_archive(config_path=missing_config)
        )
        config_entries = [m for m in members if m.endswith('.jsonc')]
        self.assertEqual(config_entries, [])

    def test_skips_config_file_when_path_is_none(self):
        self._write_output('index.html')
        uploader, api = _make_uploader()
        uploader.upload_output_dir(self._output_dir, None)
        data = api.put_presigned_url.call_args.args[1]
        members = _list_archive_members(data)
        config_entries = [m for m in members if m.endswith('.jsonc')]
        self.assertEqual(config_entries, [])

    def test_calls_put_presigned_url_with_upload_url(self):
        self._write_output('index.html')
        with open(self._config_path, 'w') as f:
            f.write('{}')
        uploader, api = _make_uploader()
        uploader.upload_output_dir(self._output_dir, self._config_path)
        url_arg = api.put_presigned_url.call_args.args[0]
        self.assertEqual(url_arg, _UPLOAD_URL)


class TestGitignoredBuildOutputStillUploads(unittest.TestCase):
    """create adds /.amplify/ to the project's .gitignore. That
    must not change what a prebuilt deploy of .amplify/ uploads: the walk
    starts inside the output folder, so the project's .gitignore is never
    read. Nor a source deploy, which drops the output folder anyway and,
    the entry being anchored, keeps any other folder called .amplify."""

    BUNDLE = (
        'deployment-manifest.json',
        'static/index.html',
        'compute/default/index.mjs',
        'compute/default/node_modules/next/index.js',
    )

    def setUp(self):
        self._dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._dir)
        orig = os.getcwd()
        os.chdir(self._dir)
        self.addCleanup(os.chdir, orig)
        for rel in ('package.json', 'amplify.jsonc', 'app/page.tsx') + tuple(
            os.path.join('.amplify', p) for p in self.BUNDLE
        ):
            os.makedirs(os.path.dirname(rel) or '.', exist_ok=True)
            with open(rel, 'w') as f:
                f.write('{}')
        self._reset_gitignore()

    def _reset_gitignore(self):
        # create-next-app's own entries, which do not cover .amplify/.
        with open('.gitignore', 'w') as f:
            f.write('/node_modules\n/.next/\n')

    def _ignore_amplify(self):
        # The line create adds (config.AMPLIFY_BUILD_OUTPUT_GITIGNORE_ENTRY).
        with open('.gitignore', 'a') as f:
            f.write('/.amplify/\n')

    def _prebuilt_members(self, output_dir):
        uploader, api = _make_uploader()
        uploader.upload_output_dir(output_dir, 'amplify.jsonc')
        return sorted(
            _list_archive_members(api.put_presigned_url.call_args.args[1])
        )

    def _source_members(self):
        uploader, api = _make_uploader()
        uploader.upload_source(output_directory='.amplify')
        return sorted(
            _list_archive_members(api.put_presigned_url.call_args.args[1])
        )

    def test_prebuilt_archive_is_the_same_once_the_folder_is_ignored(self):
        # Bare --prebuilt resolves to the relative output_directory; an
        # explicit --prebuilt <dir> to an absolute path. Both are covered.
        for output_dir in ('.amplify', os.path.join(self._dir, '.amplify')):
            with self.subTest(output_dir=output_dir):
                self._reset_gitignore()
                before = self._prebuilt_members(output_dir)
                self._ignore_amplify()
                after = self._prebuilt_members(output_dir)
                self.assertEqual(before, after)
                self.assertEqual(
                    after, sorted(self.BUNDLE + ('amplify.jsonc',))
                )

    def test_source_archive_is_the_same_once_the_folder_is_ignored(self):
        before = self._source_members()
        self._ignore_amplify()
        after = self._source_members()
        self.assertEqual(before, after)
        self.assertFalse([m for m in after if m.startswith('.amplify/')])

    def test_another_folder_called_amplify_still_uploads(self):
        # The entry is anchored, so a monorepo package's own .amplify/ (any
        # folder of that name below the project root) is uploaded as before.
        os.makedirs(os.path.join('packages', 'ui', '.amplify'))
        with open(
            os.path.join('packages', 'ui', '.amplify', 'x.json'), 'w'
        ) as f:
            f.write('{}')
        before = self._source_members()
        self._ignore_amplify()
        after = self._source_members()
        self.assertEqual(before, after)
        self.assertIn('packages/ui/.amplify/x.json', after)


class TestUploadOutputDirMigrations(unittest.TestCase):
    """A backend app's migrations folder is added at the archive root.

    Build output never contains it, and the service reads migrations from
    ``migrations/`` at the root of the uploaded archive.
    """

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._output_dir = os.path.join(self._tmpdir, 'dist')
        self._migrations_dir = os.path.join(self._tmpdir, 'migrations')
        self._config_path = os.path.join(self._tmpdir, 'amplify.jsonc')
        self._write(self._output_dir, 'index.html', '<html/>')
        self._write(self._tmpdir, 'amplify.jsonc', '{}')

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    @staticmethod
    def _write(base, rel_path, content=''):
        full = os.path.join(base, rel_path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        # newline='' so Windows writes the content as given, without CRLF.
        with open(full, 'w', newline='') as f:
            f.write(content)

    def _archive(self, migrations_dir):
        uploader, api = _make_uploader()
        uploader.upload_output_dir(
            self._output_dir, self._config_path, migrations_dir=migrations_dir
        )
        return api.put_presigned_url.call_args.args[1]

    def test_migrations_are_added_at_the_archive_root(self):
        self._write(self._migrations_dir, '20260101000000_init.sql')
        self._write(self._migrations_dir, '20260102000000_notes.sql')
        members = _list_archive_members(self._archive(self._migrations_dir))
        self.assertEqual(
            sorted(members),
            [
                'amplify.jsonc',
                'index.html',
                'migrations/20260101000000_init.sql',
                'migrations/20260102000000_notes.sql',
            ],
        )

    def test_migration_contents_are_unchanged(self):
        sql = 'create table public.notes (id bigint primary key);\n'
        self._write(self._migrations_dir, '20260101000000_init.sql', sql)
        data = self._archive(self._migrations_dir)
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            self.assertEqual(
                zf.read('migrations/20260101000000_init.sql').decode(), sql
            )

    def test_nothing_is_added_without_a_migrations_dir(self):
        self._write(self._migrations_dir, '20260101000000_init.sql')
        members = _list_archive_members(self._archive(None))
        self.assertFalse(any(m.startswith('migrations/') for m in members))

    def test_a_missing_migrations_folder_is_skipped(self):
        members = _list_archive_members(self._archive(self._migrations_dir))
        self.assertEqual(sorted(members), ['amplify.jsonc', 'index.html'])

    def test_ignore_rules_in_the_output_do_not_drop_migrations(self):
        """Like amplify.jsonc, the folder is added outside the walk."""
        self._write(self._output_dir, '.amplifyignore', 'migrations\n*.sql\n')
        self._write(self._migrations_dir, '20260101000000_init.sql')
        members = _list_archive_members(self._archive(self._migrations_dir))
        self.assertIn('migrations/20260101000000_init.sql', members)

    def test_every_file_in_the_folder_is_added(self):
        """The whole folder goes in, as a hand copy into the output would."""
        self._write(self._migrations_dir, '20260101000000_init.sql')
        self._write(self._migrations_dir, 'README.md')
        self._write(self._migrations_dir, '.gitkeep')
        self._write(self._migrations_dir, 'seed/data.sql')
        members = _list_archive_members(self._archive(self._migrations_dir))
        self.assertEqual(
            sorted(m for m in members if m.startswith('migrations/')),
            [
                'migrations/.gitkeep',
                'migrations/20260101000000_init.sql',
                'migrations/README.md',
                'migrations/seed/data.sql',
            ],
        )

    def _upload(self, follow_symlinks=False):
        api = _make_uploader()[1]
        uploader = SourceUploader(api, follow_symlinks=follow_symlinks)
        uploader.upload_output_dir(
            self._output_dir,
            self._config_path,
            migrations_dir=self._migrations_dir,
        )
        data = api.put_presigned_url.call_args.args[1]
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            files = {n: zf.read(n).decode() for n in zf.namelist()}
        return uploader, files

    def test_a_link_to_a_file_in_the_folder_is_added_with_its_contents(self):
        self._write(self._migrations_dir, 'shared/init.sql', 'select 1;')
        _symlink(
            os.path.join('shared', 'init.sql'),
            os.path.join(self._migrations_dir, '20260101000000_init.sql'),
        )
        uploader, files = self._upload()
        self.assertEqual(
            files['migrations/20260101000000_init.sql'], 'select 1;'
        )
        self.assertEqual(uploader.symlinks.skipped_outside, [])

    def test_a_link_outside_the_folder_is_left_out_and_reported(self):
        """The same rule as the walk: migrations/x.sql -> ~/.aws/credentials
        must not upload the credentials."""
        secret = os.path.join(self._tmpdir, 'outside', 'credentials')
        self._write(
            self._tmpdir, os.path.join('outside', 'credentials'), 'secret'
        )
        os.makedirs(self._migrations_dir)
        _symlink(
            secret,
            os.path.join(self._migrations_dir, '20260101000000_init.sql'),
        )
        uploader, files = self._upload()
        self.assertNotIn('migrations/20260101000000_init.sql', files)
        self.assertNotIn('secret', files.values())
        self.assertEqual(
            uploader.symlinks.skipped_outside,
            [('migrations/20260101000000_init.sql', os.path.realpath(secret))],
        )

    def test_the_warning_for_a_migrations_link_does_not_offer_an_ignore_file(
        self,
    ):
        """.amplifyignore does not apply to the migrations folder, so the
        warning says to remove the link instead."""
        self._write(
            self._tmpdir, os.path.join('outside', 'credentials'), 'secret'
        )
        os.makedirs(self._migrations_dir)
        _symlink(
            os.path.join(self._tmpdir, 'outside', 'credentials'),
            os.path.join(self._migrations_dir, '20260101000000_init.sql'),
        )
        uploader, _ = self._upload()
        text = format_symlink_notice(uploader.symlinks)
        self.assertIn('migrations/20260101000000_init.sql', text)
        self.assertIn(
            'To silence this warning, replace it with the real file.', text
        )
        self.assertNotIn('.amplifyignore', text)

    def test_follow_symlinks_adds_a_link_outside_the_folder(self):
        shared = os.path.join(self._tmpdir, 'shared', 'init.sql')
        self._write(
            self._tmpdir, os.path.join('shared', 'init.sql'), 'select 1;'
        )
        os.makedirs(self._migrations_dir)
        _symlink(
            shared,
            os.path.join(self._migrations_dir, '20260101000000_init.sql'),
        )
        uploader, files = self._upload(follow_symlinks=True)
        self.assertEqual(
            files['migrations/20260101000000_init.sql'], 'select 1;'
        )
        self.assertEqual(
            uploader.symlinks.followed_outside,
            [('migrations/20260101000000_init.sql', os.path.realpath(shared))],
        )

    def test_a_broken_link_is_left_out_and_reported(self):
        os.makedirs(self._migrations_dir)
        _symlink(
            'missing.sql',
            os.path.join(self._migrations_dir, '20260101000000_init.sql'),
        )
        uploader, files = self._upload()
        self.assertNotIn('migrations/20260101000000_init.sql', files)
        self.assertEqual(
            uploader.symlinks.skipped_broken,
            [('migrations/20260101000000_init.sql', 'missing.sql')],
        )

    def test_an_artifact_with_its_own_migrations_folder_is_left_as_is(self):
        self._write(self._output_dir, 'migrations/20260101000000_own.sql')
        self._write(self._migrations_dir, '20260102000000_project.sql')
        members = _list_archive_members(self._archive(self._migrations_dir))
        self.assertEqual(
            [m for m in members if m.startswith('migrations/')],
            ['migrations/20260101000000_own.sql'],
        )


class TestUploadZip(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._zip_path = os.path.join(self._tmpdir, 'build.zip')
        self._zip_content = b'PK\x03\x04fake zip content'
        with open(self._zip_path, 'wb') as f:
            f.write(self._zip_content)

    def tearDown(self):
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_returns_upload_id(self):
        uploader, _ = _make_uploader()
        result = uploader.upload_zip(self._zip_path)
        self.assertEqual(result, _UPLOAD_ID)

    def test_calls_create_source_upload_with_digest(self):
        uploader, api = _make_uploader()
        uploader.upload_zip(self._zip_path)
        digest_arg = api.create_source_upload.call_args.args[0]
        self.assertRegex(digest_arg, r'^[A-Za-z0-9+/]{43}=$')

    def test_calls_put_presigned_url_with_upload_url(self):
        uploader, api = _make_uploader()
        uploader.upload_zip(self._zip_path)
        url_arg = api.put_presigned_url.call_args.args[0]
        self.assertEqual(url_arg, _UPLOAD_URL)

    def test_passes_file_bytes_to_put_presigned_url(self):
        uploader, api = _make_uploader()
        uploader.upload_zip(self._zip_path)
        data_arg = api.put_presigned_url.call_args.args[1]
        self.assertEqual(data_arg, self._zip_content)

    def test_reads_exact_file_contents(self):
        content = b'\x00\x01\x02binary content\xff\xfe'
        with open(self._zip_path, 'wb') as f:
            f.write(content)
        uploader, api = _make_uploader()
        uploader.upload_zip(self._zip_path)
        data_arg = api.put_presigned_url.call_args.args[1]
        self.assertEqual(data_arg, content)

    def test_put_presigned_url_called_exactly_once(self):
        uploader, api = _make_uploader()
        uploader.upload_zip(self._zip_path)
        self.assertEqual(api.put_presigned_url.call_count, 1)


class TestMatcherPathSeparatorNormalization(unittest.TestCase):
    """Verify the matcher treats os.sep-style paths the same as
    forward-slash paths.

    These are unit tests against the matcher internals rather than the
    full upload path because the test suite runs on a single platform —
    we want to exercise the backslash-path branch even on macOS/Linux
    where os.walk would naturally yield forward slashes. The fix lives
    in _is_excluded (normalises once, up front), so both matchers must
    be able to rely on forward-slash input.

    To make these tests portable, os.sep is patched to '\\\\' inside
    each test — that simulates the Windows platform without requiring
    the test runner to actually be on Windows.
    """

    def _uploader(self):
        return SourceUploader(MagicMock())

    def _as_windows(self):
        """Context manager that makes os.sep look like Windows ('\\\\')
        within the uploader module. The uploader reads os.sep at match
        time, so patching the module attribute is sufficient."""
        import awscli.customizations.amplifygen3.deploy.uploader as uploader_module

        return patch.object(uploader_module.os, 'sep', '\\')

    def test_is_excluded_normalises_backslash_paths_for_gitignore(self):
        """.gitignore has 'config/local.json'; Windows os.walk produces
        'config\\local.json'. The matcher must still exclude it."""
        uploader = self._uploader()
        gitignore_patterns = [('config/local.json', False, False, '', False)]
        with self._as_windows():
            self.assertTrue(
                uploader._is_excluded(
                    'config\\local.json', False, gitignore_patterns
                )
            )

    def test_is_excluded_forward_slash_paths_still_work(self):
        """Forward-slash paths (native on POSIX, possible on Windows when
        os.walk is given a forward-slash root) must continue to match
        regardless of what os.sep is."""
        uploader = self._uploader()
        gitignore_patterns = [('config/local.json', False, False, '', False)]
        # Works on POSIX (os.sep == '/').
        self.assertTrue(
            uploader._is_excluded(
                'config/local.json', False, gitignore_patterns
            )
        )
        # And still works even when os.sep is '\\' (Windows-like); the
        # replace(os.sep, '/') call is a no-op on a path that's already
        # using forward slashes.
        with self._as_windows():
            self.assertTrue(
                uploader._is_excluded(
                    'config/local.json', False, gitignore_patterns
                )
            )

    def test_is_excluded_backslash_path_respects_root_anchoring(self):
        """A root-anchored gitignore entry like '/dist' must still anchor
        correctly when the walked path uses backslashes."""
        uploader = self._uploader()
        gitignore_patterns = [('dist', True, False, '', False)]
        with self._as_windows():
            # Top-level dist -> excluded.
            self.assertTrue(
                uploader._is_excluded('dist', True, gitignore_patterns)
            )
            # Nested dist (backslash-separated) -> NOT excluded, because
            # the anchored pattern is depth-preserving.
            self.assertFalse(
                uploader._is_excluded('src\\dist', True, gitignore_patterns)
            )

    def _rules(self, text):
        tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmpdir, ignore_errors=True)
        path = os.path.join(tmpdir, '.amplifyignore')
        with open(path, 'w') as f:
            f.write(text)
        return self._uploader()._load_ignore_file(path, '')

    def test_backslash_in_a_pattern_is_a_separator_on_windows(self):
        """Windows users write 'config\\secrets.json'; it excluded the file
        before negation support and must keep doing so."""
        uploader = self._uploader()
        with self._as_windows():
            rules = self._rules('config\\secrets.json\n\\dist\\\n')
            self.assertTrue(
                uploader._is_excluded('config\\secrets.json', False, rules)
            )
            self.assertTrue(uploader._is_excluded('dist', True, rules))
            self.assertFalse(uploader._is_excluded('src\\dist', True, rules))

    def test_leading_escape_is_kept_on_windows(self):
        uploader = self._uploader()
        with self._as_windows():
            rules = self._rules('\\!important\n\\#notes\n')
            self.assertTrue(uploader._is_excluded('!important', False, rules))
            self.assertTrue(uploader._is_excluded('#notes', False, rules))

    @skip_if_windows('On Windows a backslash in a pattern is a separator.')
    def test_backslash_is_an_escape_elsewhere(self):
        """Off Windows, as in git, 'config\\secrets.json' means
        'configsecrets.json'."""
        uploader = self._uploader()
        rules = self._rules('config\\secrets.json\n')
        self.assertFalse(
            uploader._is_excluded('config/secrets.json', False, rules)
        )
        self.assertTrue(
            uploader._is_excluded('configsecrets.json', False, rules)
        )


def _symlink(target, link):
    """Create a symlink, skipping the test where the OS refuses (Windows
    without developer mode).

    Windows cannot follow a link whose relative target is written with
    '/', so the target is written with the platform's separator.
    """
    try:
        os.symlink(os.path.normpath(target), link)
    except (OSError, NotImplementedError) as e:
        raise unittest.SkipTest(f'symlinks unavailable: {e}')


def _read_archive(data):
    with zipfile.ZipFile(io.BytesIO(data), mode='r') as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def _api():
    api = MagicMock()
    api.create_source_upload.return_value = {
        'SourceUploadId': _UPLOAD_ID,
        'ZipUpload': {'UploadUrl': _UPLOAD_URL},
    }
    return api


class TestSymlinkHandling(unittest.TestCase):
    """A file symlink is uploaded as its target only when the target is a
    regular file inside the upload root, or --follow-symlinks is on.

    Layout, with the upload rooted at ``app/``::

        <tmp>/outside/secret.txt   FAKE-SECRET, outside the upload root
        <tmp>/app/public/index.html
    """

    def setUp(self):
        # realpath: on macOS the temp dir lives behind the /tmp -> /private
        # symlink, and the report holds resolved paths.
        self._tmpdir = os.path.realpath(tempfile.mkdtemp())
        self._original_dir = os.getcwd()
        self._outside = os.path.join(self._tmpdir, 'outside')
        self._app = os.path.join(self._tmpdir, 'app')
        os.makedirs(self._outside)
        os.makedirs(os.path.join(self._app, 'public'))
        self._secret = os.path.join(self._outside, 'secret.txt')
        with open(self._secret, 'w') as f:
            f.write('FAKE-SECRET')
        with open(os.path.join(self._app, 'public', 'index.html'), 'w') as f:
            f.write('<html/>')
        os.chdir(self._app)

    def tearDown(self):
        os.chdir(self._original_dir)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _upload(self, follow_symlinks=False):
        api = _api()
        uploader = SourceUploader(api, follow_symlinks=follow_symlinks)
        uploader.upload_source()
        return uploader, _read_archive(api.put_presigned_url.call_args.args[1])

    def _upload_prebuilt(self, output_dir, follow_symlinks=False):
        api = _api()
        uploader = SourceUploader(api, follow_symlinks=follow_symlinks)
        uploader.upload_output_dir(output_dir, None)
        return uploader, _read_archive(api.put_presigned_url.call_args.args[1])

    def test_relative_link_outside_root_is_skipped(self):
        _symlink('../../outside/secret.txt', 'public/outside.txt')
        uploader, files = self._upload()
        self.assertNotIn('public/outside.txt', files)
        self.assertIn('public/index.html', files)
        self.assertEqual(
            uploader.symlinks.skipped_outside,
            [('public/outside.txt', self._secret)],
        )
        self.assertEqual(uploader.symlinks.followed_outside, [])

    def test_absolute_link_outside_root_is_skipped(self):
        _symlink(self._secret, 'public/hosts.txt')
        uploader, files = self._upload()
        self.assertNotIn('public/hosts.txt', files)
        self.assertEqual(
            uploader.symlinks.skipped_outside,
            [('public/hosts.txt', self._secret)],
        )

    def test_no_uploaded_byte_comes_from_an_outside_file(self):
        _symlink('../../outside/secret.txt', 'public/outside.txt')
        _, files = self._upload()
        for content in files.values():
            self.assertNotIn(b'FAKE-SECRET', content)

    def test_follow_symlinks_uploads_target_under_link_name(self):
        _symlink('../../outside/secret.txt', 'public/outside.txt')
        uploader, files = self._upload(follow_symlinks=True)
        self.assertEqual(files['public/outside.txt'], b'FAKE-SECRET')
        self.assertEqual(
            uploader.symlinks.followed_outside,
            [('public/outside.txt', self._secret)],
        )
        self.assertEqual(uploader.symlinks.skipped_outside, [])

    def test_dangling_link_is_skipped_without_raising(self):
        # A dangling link must not abort the deploy.
        _symlink('/nonexistent/kernel.txt', 'public/kernel.txt')
        uploader, files = self._upload()
        self.assertNotIn('public/kernel.txt', files)
        # The report shows the link text, which _symlink writes with the
        # platform's separator.
        link_text = os.path.normpath('/nonexistent/kernel.txt')
        self.assertEqual(
            uploader.symlinks.skipped_broken,
            [('public/kernel.txt', link_text)],
        )

    def test_dangling_link_is_skipped_even_with_follow_symlinks(self):
        _symlink('/nonexistent/kernel.txt', 'public/kernel.txt')
        uploader, files = self._upload(follow_symlinks=True)
        self.assertNotIn('public/kernel.txt', files)
        self.assertEqual(len(uploader.symlinks.skipped_broken), 1)
        self.assertEqual(uploader.symlinks.followed_outside, [])

    def test_link_loop_is_skipped_as_broken(self):
        _symlink('loop-b', 'public/loop-a')
        _symlink('loop-a', 'public/loop-b')
        uploader, files = self._upload()
        self.assertNotIn('public/loop-a', files)
        self.assertEqual(len(uploader.symlinks.skipped_broken), 2)

    @unittest.skipUnless(os.path.exists('/dev/null'), 'needs /dev/null')
    def test_link_to_a_device_is_skipped_even_with_follow_symlinks(self):
        # A device is not a regular file, and /dev/zero would never finish
        # reading, so devices are never followed.
        _symlink('/dev/null', 'public/null')
        uploader, files = self._upload(follow_symlinks=True)
        self.assertNotIn('public/null', files)
        self.assertEqual(
            uploader.symlinks.skipped_broken, [('public/null', '/dev/null')]
        )

    def test_link_inside_root_is_uploaded_as_its_target(self):
        os.makedirs('assets')
        with open('assets/logo.svg', 'w') as f:
            f.write('<svg/>')
        _symlink('../assets/logo.svg', 'public/logo.svg')
        uploader, files = self._upload()
        self.assertEqual(files['public/logo.svg'], b'<svg/>')
        self.assertEqual(files['assets/logo.svg'], b'<svg/>')
        self.assertEqual(uploader.symlinks.skipped_outside, [])
        self.assertEqual(uploader.symlinks.skipped_broken, [])

    def test_sibling_with_root_name_as_prefix_is_outside(self):
        # <tmp>/app-evil starts with the string <tmp>/app but is not inside
        # it; a string-prefix check would wrongly let this through.
        evil = os.path.join(self._tmpdir, 'app-evil')
        os.makedirs(evil)
        with open(os.path.join(evil, 'secret.txt'), 'w') as f:
            f.write('FAKE-SECRET')
        _symlink('../../app-evil/secret.txt', 'public/evil.txt')
        uploader, files = self._upload()
        self.assertNotIn('public/evil.txt', files)
        self.assertEqual(len(uploader.symlinks.skipped_outside), 1)

    def test_ignored_link_is_neither_uploaded_nor_reported(self):
        _symlink('../../outside/secret.txt', 'public/outside.txt')
        _symlink('/nonexistent/kernel.txt', 'public/kernel.txt')
        with open('.amplifyignore', 'w') as f:
            f.write('public/outside.txt\npublic/kernel.txt\n')
        uploader, files = self._upload()
        self.assertNotIn('public/outside.txt', files)
        self.assertEqual(uploader.symlinks.skipped_outside, [])
        self.assertEqual(uploader.symlinks.skipped_broken, [])

    def test_link_to_an_outside_directory_is_left_out(self):
        # A link to an outside directory is not followed, with or without
        # the flag, and the warning says so.
        _symlink(self._outside, 'public/linked')
        for follow in (False, True):
            uploader, files = self._upload(follow_symlinks=follow)
            self.assertFalse(any(n.startswith('public/linked') for n in files))
            self.assertEqual(uploader.symlinks.followed_outside, [])
            self.assertEqual(
                uploader.symlinks.skipped_directories,
                [('public/linked', self._outside)],
            )

    def test_symlinked_prebuilt_root_is_not_flagged(self):
        # --prebuilt distlink where distlink -> dist: files under it are
        # inside the resolved root, and an in-root link still resolves.
        os.makedirs('dist')
        with open('dist/index.html', 'w') as f:
            f.write('<html/>')
        _symlink('index.html', 'dist/home.html')
        _symlink('dist', 'distlink')
        uploader, files = self._upload_prebuilt('distlink')
        self.assertEqual(files['index.html'], b'<html/>')
        self.assertEqual(files['home.html'], b'<html/>')
        self.assertEqual(uploader.symlinks.skipped_outside, [])

    def test_prebuilt_link_outside_output_dir_is_skipped(self):
        # The upload root for --prebuilt is the output directory, so a link
        # from dist/ back into the project is outside it.
        os.makedirs('dist')
        with open('dist/index.html', 'w') as f:
            f.write('<html/>')
        _symlink('../public/index.html', 'dist/copied.html')
        _symlink('../../outside/secret.txt', 'dist/outside.txt')
        uploader, files = self._upload_prebuilt('dist')
        self.assertEqual(sorted(files), ['index.html'])
        self.assertEqual(uploader.symlinks.root_dir, 'dist')
        self.assertEqual(
            sorted(uploader.symlinks.skipped_outside),
            [
                (
                    'copied.html',
                    os.path.join(self._app, 'public', 'index.html'),
                ),
                ('outside.txt', self._secret),
            ],
        )

    def _write(self, path, content):
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        with open(path, 'w') as f:
            f.write(content)

    def test_link_to_git_config_is_skipped_even_with_follow_symlinks(self):
        # The target is inside the root, but .git is never uploaded, so a
        # link must not carry it out (git config can hold remote URLs with
        # embedded tokens).
        self._write('.git/config', 'url = https://FAKE-TOKEN@example.com')
        _symlink('../.git/config', 'public/gitcfg')
        for follow in (False, True):
            uploader, files = self._upload(follow_symlinks=follow)
            self.assertNotIn('public/gitcfg', files)
            for content in files.values():
                self.assertNotIn(b'FAKE-TOKEN', content)
            self.assertEqual(
                uploader.symlinks.skipped_excluded,
                [('public/gitcfg', '.git/config')],
            )
            self.assertEqual(uploader.symlinks.followed_outside, [])

    def test_link_into_node_modules_is_skipped_in_source_upload(self):
        self._write('node_modules/pkg/native.node', 'BINARY')
        _symlink('../node_modules/pkg/native.node', 'public/native.node')
        uploader, files = self._upload()
        self.assertNotIn('public/native.node', files)
        self.assertEqual(
            uploader.symlinks.skipped_excluded,
            [('public/native.node', 'node_modules/pkg/native.node')],
        )

    def test_link_into_build_output_dir_is_skipped_in_source_upload(self):
        self._write('dist/app.js', 'built')
        _symlink('../dist/app.js', 'public/app.js')
        api = _api()
        uploader = SourceUploader(api)
        uploader.upload_source(output_directory='dist')
        files = _read_archive(api.put_presigned_url.call_args.args[1])
        self.assertNotIn('public/app.js', files)
        self.assertEqual(
            uploader.symlinks.skipped_excluded,
            [('public/app.js', 'dist/app.js')],
        )

    def test_link_to_gitignored_file_is_skipped(self):
        self._write('.env', 'API_KEY=FAKE-SECRET')
        self._write('.gitignore', '.env\n')
        _symlink('../.env', 'public/env')
        uploader, files = self._upload()
        self.assertNotIn('public/env', files)
        self.assertNotIn('.env', files)
        self.assertEqual(
            uploader.symlinks.skipped_excluded, [('public/env', '.env')]
        )

    def test_target_in_an_ignored_directory_is_skipped(self):
        # secrets/ is pruned, so the walk never enters it.
        self._write('secrets/key.pem', 'FAKE-SECRET')
        self._write('.amplifyignore', 'secrets/\n')
        _symlink('../secrets/key.pem', 'public/key.pem')
        uploader, files = self._upload()
        self.assertNotIn('public/key.pem', files)
        self.assertEqual(
            uploader.symlinks.skipped_excluded,
            [('public/key.pem', 'secrets/key.pem')],
        )

    def test_target_excluded_by_a_nested_ignore_file_is_skipped(self):
        # The pattern lives in private/.amplifyignore. Links are resolved
        # after the walk, so it applies whatever order the walk visits
        # public/ and private/ in.
        self._write('private/key.pem', 'FAKE-SECRET')
        self._write('private/readme.txt', 'ok')
        self._write('private/.amplifyignore', 'key.pem\n')
        _symlink('../private/key.pem', 'public/key.pem')
        _symlink('../private/readme.txt', 'public/readme.txt')
        uploader, files = self._upload()
        self.assertNotIn('public/key.pem', files)
        self.assertEqual(files['public/readme.txt'], b'ok')
        self.assertEqual(
            uploader.symlinks.skipped_excluded,
            [('public/key.pem', 'private/key.pem')],
        )

    def test_prebuilt_link_into_node_modules_is_uploaded(self):
        # A prebuilt upload keeps node_modules even when ignored, so a link
        # into it is a link to an included file.
        self._write('dist/node_modules/pkg/index.js', 'module')
        self._write('dist/.gitignore', 'node_modules\n')
        _symlink('node_modules/pkg/index.js', 'dist/entry.js')
        uploader, files = self._upload_prebuilt('dist')
        self.assertEqual(files['entry.js'], b'module')
        self.assertEqual(uploader.symlinks.skipped_excluded, [])

    def test_report_is_reset_for_each_archive(self):
        _symlink('../../outside/secret.txt', 'public/outside.txt')
        uploader, _ = self._upload()
        os.remove('public/outside.txt')
        uploader.upload_source()
        self.assertEqual(uploader.symlinks.skipped_outside, [])

    def test_unreadable_file_raises_amplify_error_naming_it(self):
        uploader, _ = _make_uploader()
        # Archive writes go through SourceUploader._zip_write (the
        # file-system layer), not ZipFile.write.
        with patch.object(
            SourceUploader,
            '_zip_write',
            side_effect=PermissionError(13, 'Permission denied'),
        ):
            with self.assertRaises(AmplifyError) as cm:
                uploader.upload_source()
        self.assertIn('public/index.html', str(cm.exception))
        self.assertIn('Permission denied', str(cm.exception))
        self.assertIn('.amplifyignore', cm.exception.hint)

    def test_unreadable_extra_file_raises_amplify_error_naming_it(self):
        # The config file added to a prebuilt upload goes through the same
        # error handling as the walked files.
        self._write('dist/index.html', '<html/>')
        self._write('amplify.jsonc', '{}')
        real_write = SourceUploader._zip_write

        def write(uploader, zf, filename, arcname):
            if filename == 'amplify.jsonc':
                raise PermissionError(13, 'Permission denied')
            return real_write(uploader, zf, filename, arcname)

        uploader, _ = _make_uploader()
        with patch.object(SourceUploader, '_zip_write', write):
            with self.assertRaises(AmplifyError) as cm:
                uploader.upload_output_dir('dist', 'amplify.jsonc')
        self.assertEqual(
            str(cm.exception),
            'Could not read amplify.jsonc for the upload: Permission denied.',
        )
        # Extra files ignore .amplifyignore, so the hint must not offer it.
        self.assertNotIn('.amplifyignore', cm.exception.hint)
        self.assertIsInstance(cm.exception.__cause__, PermissionError)


class _DirectoryLinkCase(unittest.TestCase):
    """An upload rooted at ``<tmp>/app``, the working directory."""

    def setUp(self):
        self._tmpdir = os.path.realpath(tempfile.mkdtemp())
        self._original_dir = os.getcwd()
        self._app = os.path.join(self._tmpdir, 'app')
        os.makedirs(self._app)
        os.chdir(self._app)
        self._write('public/index.html', '<html/>')

    def tearDown(self):
        os.chdir(self._original_dir)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write(self, path, content='x'):
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        with open(path, 'w') as f:
            f.write(content)

    def _upload(self, follow_symlinks=False, **kwargs):
        api = _api()
        uploader = SourceUploader(api, follow_symlinks=follow_symlinks)
        uploader.upload_source(**kwargs)
        return uploader, _read_archive(api.put_presigned_url.call_args.args[1])

    def _upload_prebuilt(self, output_dir):
        api = _api()
        uploader = SourceUploader(api)
        uploader.upload_output_dir(output_dir, None)
        return uploader, _read_archive(api.put_presigned_url.call_args.args[1])

    def _assert_nothing_reported(self, report):
        self.assertEqual(report.skipped_outside, [])
        self.assertEqual(report.skipped_broken, [])
        self.assertEqual(report.skipped_excluded, [])
        self.assertEqual(report.skipped_directories, [])


class TestDirectorySymlinks(_DirectoryLinkCase):
    """A link to a directory inside the upload root is uploaded as a copy of
    that directory, keeping only the files the upload keeps at their real
    path. Other directory links are left out and reported.

    ``<tmp>/outside`` is outside the upload root.
    """

    def test_nitro_version_links_are_uploaded(self):
        # Nitro's layout when it traces two versions of one package.
        modules = '.amplify/compute/default/node_modules'
        self._write(f'{modules}/.nitro/semver@7.8.6/index.js', 'semver 7')
        self._write(f'{modules}/.nitro/semver@6.3.2/index.js', 'semver 6')
        self._write(f'{modules}/make-dir/index.js', 'make-dir')
        os.makedirs(f'{modules}/make-dir/node_modules')
        _symlink('.nitro/semver@7.8.6', f'{modules}/semver')
        _symlink(
            '../../.nitro/semver@6.3.2',
            f'{modules}/make-dir/node_modules/semver',
        )
        uploader, files = self._upload_prebuilt('.amplify')
        modules = 'compute/default/node_modules'
        self.assertEqual(files[f'{modules}/semver/index.js'], b'semver 7')
        self.assertEqual(
            files[f'{modules}/make-dir/node_modules/semver/index.js'],
            b'semver 6',
        )
        self.assertEqual(
            files[f'{modules}/.nitro/semver@7.8.6/index.js'], b'semver 7'
        )
        self._assert_nothing_reported(uploader.symlinks)

    def test_a_link_inside_a_linked_directory_is_followed(self):
        modules = 'dist/node_modules'
        self._write(f'{modules}/.nitro/a@1/index.js', 'a 1')
        self._write(f'{modules}/.nitro/b@2/index.js', 'b 2')
        os.makedirs(f'{modules}/.nitro/a@1/node_modules')
        _symlink('../../b@2', f'{modules}/.nitro/a@1/node_modules/b')
        _symlink('.nitro/a@1', f'{modules}/a')
        uploader, files = self._upload_prebuilt('dist')
        self.assertEqual(files['node_modules/a/index.js'], b'a 1')
        self.assertEqual(
            files['node_modules/a/node_modules/b/index.js'], b'b 2'
        )
        self._assert_nothing_reported(uploader.symlinks)

    def test_source_link_to_a_directory_is_uploaded_as_a_copy(self):
        self._write('assets/logo.svg', '<svg/>')
        _symlink('../assets', 'public/assets')
        uploader, files = self._upload()
        self.assertEqual(files['public/assets/logo.svg'], b'<svg/>')
        self.assertEqual(files['assets/logo.svg'], b'<svg/>')
        self._assert_nothing_reported(uploader.symlinks)

    def test_a_file_excluded_at_its_real_path_is_not_uploaded(self):
        # The pattern is anchored to private/, so it does not match the
        # path through the link; the real-path check still drops the file.
        self._write('private/key.pem', 'FAKE-SECRET')
        self._write('private/readme.txt', 'ok')
        self._write('.amplifyignore', '/private/key.pem\n')
        _symlink('../private', 'public/private')
        uploader, files = self._upload()
        self.assertEqual(files['public/private/readme.txt'], b'ok')
        self.assertNotIn('public/private/key.pem', files)
        for content in files.values():
            self.assertNotIn(b'FAKE-SECRET', content)

    def test_ignore_rules_apply_under_the_link_name(self):
        self._write('docs/guide.md', 'guide')
        self._write('docs/draft.md', 'draft')
        self._write('.amplifyignore', 'public/docs/draft.md\n')
        _symlink('../docs', 'public/docs')
        _, files = self._upload()
        self.assertEqual(files['public/docs/guide.md'], b'guide')
        self.assertNotIn('public/docs/draft.md', files)
        self.assertEqual(files['docs/draft.md'], b'draft')

    def test_link_to_an_ignored_directory_is_reported_as_excluded(self):
        self._write('secrets/key.pem', 'FAKE-SECRET')
        self._write('.amplifyignore', 'secrets/\n')
        _symlink('../secrets', 'public/hidden')
        for follow in (False, True):
            uploader, files = self._upload(follow_symlinks=follow)
            self.assertFalse(any(n.startswith('public/hidden') for n in files))
            for content in files.values():
                self.assertNotIn(b'FAKE-SECRET', content)
            self.assertEqual(
                uploader.symlinks.skipped_excluded,
                [('public/hidden', 'secrets')],
            )

    def test_links_inside_an_excluded_directory_upload_nothing(self):
        # secrets/ is ignored, so nothing reached through public/hidden is
        # uploaded, not even through a link inside it to an included
        # directory. Only the outer link is reported.
        self._write('secrets/key.pem', 'FAKE-SECRET')
        self._write('assets/logo.svg', '<svg/>')
        self._write('.amplifyignore', 'secrets/\n')
        _symlink('../assets', 'secrets/assets')
        _symlink('../secrets', 'public/hidden')
        uploader, files = self._upload()
        self.assertFalse(any(n.startswith('public/hidden') for n in files))
        self.assertEqual(files['assets/logo.svg'], b'<svg/>')
        self.assertEqual(
            uploader.symlinks.skipped_excluded,
            [('public/hidden', 'secrets')],
        )

    def test_link_to_git_is_excluded_without_entering_it(self):
        self._write('.git/config', 'url = https://FAKE-TOKEN@example.com')
        _symlink('../.git', 'public/git')
        uploader, files = self._upload(follow_symlinks=True)
        self.assertFalse(any(n.startswith('public/git') for n in files))
        self.assertEqual(
            uploader.symlinks.skipped_excluded, [('public/git', '.git')]
        )

    def test_link_into_node_modules_is_excluded_in_source_upload(self):
        self._write('node_modules/lib/index.js', 'lib')
        _symlink('../node_modules/lib', 'public/vendor')
        uploader, files = self._upload()
        self.assertFalse(any(n.startswith('public/vendor') for n in files))
        self.assertEqual(
            uploader.symlinks.skipped_excluded,
            [('public/vendor', 'node_modules/lib')],
        )

    def test_link_into_build_output_is_excluded_in_source_upload(self):
        self._write('dist/app.js', 'built')
        _symlink('../dist', 'public/dist')
        uploader, files = self._upload(output_directory='dist')
        self.assertFalse(any(n.startswith('public/dist') for n in files))
        self.assertEqual(
            uploader.symlinks.skipped_excluded, [('public/dist', 'dist')]
        )

    def test_link_to_an_enclosing_directory_is_skipped(self):
        _symlink('.', 'public/self')
        _symlink('..', 'public/up')
        uploader, files = self._upload()
        self.assertEqual(sorted(files), ['public/index.html'])
        self.assertEqual(
            sorted(uploader.symlinks.skipped_directories),
            [('public/self', 'public'), ('public/up', '.')],
        )

    def test_links_into_each_other_stop_after_one_round(self):
        self._write('a/f.txt', 'f')
        self._write('b/g.txt', 'g')
        _symlink('../b', 'a/to_b')
        _symlink('../a', 'b/to_a')
        uploader, files = self._upload()
        self.assertEqual(files['a/to_b/g.txt'], b'g')
        self.assertEqual(files['b/to_a/f.txt'], b'f')
        self.assertEqual(files['a/to_b/to_a/f.txt'], b'f')
        self.assertEqual(
            sorted(uploader.symlinks.skipped_directories),
            [('a/to_b/to_a/to_b', 'b'), ('b/to_a/to_b/to_a', 'a')],
        )

    def test_ignored_directory_link_is_neither_followed_nor_reported(self):
        outside = os.path.join(self._tmpdir, 'outside')
        os.makedirs(outside)
        _symlink(outside, 'public/linked')
        _symlink('.', 'public/self')
        self._write('.amplifyignore', 'public/linked\npublic/self\n')
        uploader, _ = self._upload()
        self._assert_nothing_reported(uploader.symlinks)


class TestJunctionDetection(unittest.TestCase):
    """A Windows junction counts as a directory link, on every Python."""

    def _fake_os(self, islink=False, reparse_tag=None, lstat_error=None):
        def lstat(path):
            if lstat_error:
                raise lstat_error
            return SimpleNamespace(st_reparse_tag=reparse_tag)

        return SimpleNamespace(
            path=SimpleNamespace(islink=lambda path: islink), lstat=lstat
        )

    def _is_link_or_junction(self, fake_os):
        with patch.object(uploader_module, 'os', fake_os):
            return uploader_module._is_link_or_junction('dir')

    def test_a_symlink_counts(self):
        self.assertTrue(self._is_link_or_junction(self._fake_os(islink=True)))

    def test_a_junction_counts_before_python_3_12(self):
        # No os.path.isjunction: the reparse tag decides.
        fake = self._fake_os(reparse_tag=0xA0000003)
        self.assertTrue(self._is_link_or_junction(fake))

    def test_a_plain_folder_does_not_count(self):
        for fake in (
            self._fake_os(reparse_tag=0),
            self._fake_os(),
            self._fake_os(lstat_error=FileNotFoundError()),
        ):
            with self.subTest(fake=fake):
                self.assertFalse(self._is_link_or_junction(fake))

    def test_os_path_isjunction_is_used_where_it_exists(self):
        fake = self._fake_os(reparse_tag=0xA0000003)
        fake.path.isjunction = lambda path: False
        self.assertFalse(self._is_link_or_junction(fake))


def _junction(target, link):
    """Create a Windows directory junction at *link* pointing to *target*."""
    try:
        import _winapi

        _winapi.CreateJunction(os.path.abspath(target), os.path.abspath(link))
    except (ImportError, AttributeError, OSError) as e:
        raise unittest.SkipTest(f'junctions unavailable: {e}')


@unittest.skipUnless(
    sys.platform == 'win32', 'junctions exist only on Windows'
)
class TestDirectoryJunctions(_DirectoryLinkCase):
    """A junction is handled like a symlink to a directory. Without that,
    os.walk enters it as a plain folder and none of the link checks apply.
    """

    def test_a_junction_inside_the_root_is_uploaded_as_a_copy(self):
        modules = 'dist/node_modules'
        self._write(f'{modules}/.nitro/semver@7.8.6/index.js', 'semver 7')
        _junction(f'{modules}/.nitro/semver@7.8.6', f'{modules}/semver')
        uploader, files = self._upload_prebuilt('dist')
        self.assertEqual(files['node_modules/semver/index.js'], b'semver 7')
        self._assert_nothing_reported(uploader.symlinks)

    def test_a_junction_outside_the_root_is_left_out(self):
        outside = os.path.join(self._tmpdir, 'outside')
        self._write(os.path.join(outside, 'secret.txt'), 'FAKE-SECRET')
        _junction(outside, 'public/linked')
        uploader, files = self._upload(follow_symlinks=True)
        self.assertFalse(any(n.startswith('public/linked') for n in files))
        self.assertEqual(
            uploader.symlinks.skipped_directories,
            [('public/linked', os.path.realpath(outside))],
        )

    def test_a_junction_to_git_is_excluded(self):
        self._write('.git/config', 'url = https://FAKE-TOKEN@example.com')
        _junction('.git', 'public/git')
        uploader, files = self._upload()
        self.assertFalse(any(n.startswith('public/git') for n in files))
        self.assertEqual(
            uploader.symlinks.skipped_excluded, [('public/git', '.git')]
        )

    def test_a_junction_to_an_enclosing_folder_is_not_entered(self):
        _junction('.', 'public/up')
        uploader, files = self._upload()
        self.assertEqual(sorted(files), ['public/index.html'])
        self.assertEqual(
            uploader.symlinks.skipped_directories, [('public/up', '.')]
        )

    def test_a_junction_in_the_migrations_folder_is_left_out(self):
        self._write('migrations/0001_init.sql', 'select 1;')
        self._write('elsewhere/0002_more.sql', 'select 2;')
        _junction('elsewhere', 'migrations/linked')
        self._write('dist/index.html', '<html/>')
        api = _api()
        SourceUploader(api).upload_output_dir(
            'dist', None, migrations_dir='migrations'
        )
        files = _read_archive(api.put_presigned_url.call_args.args[1])
        self.assertIn('migrations/0001_init.sql', files)
        self.assertFalse(any(n.startswith('migrations/linked') for n in files))


class TestFormatSymlinkNotice(unittest.TestCase):
    def test_empty_report_prints_nothing(self):
        self.assertEqual(format_symlink_notice(SymlinkReport()), '')

    def test_skipped_outside_names_both_ways_forward(self):
        report = SymlinkReport()
        report.skipped_outside.append(('public/a', '/home/u/.ssh/id_rsa'))
        self.assertEqual(
            format_symlink_notice(report),
            'Warning: skipped 1 symlink that points outside the upload '
            'directory:\n'
            '  public/a -> /home/u/.ssh/id_rsa\n'
            'Its target would be published at your deployment URL. To '
            'upload it anyway, rerun with --follow-symlinks. To silence '
            'this warning, add it to .amplifyignore.\n',
        )

    def test_plural_counts_agree(self):
        report = SymlinkReport()
        report.skipped_outside += [('a', '/x'), ('b', '/y')]
        report.skipped_broken += [('c', '/p'), ('d', '/q')]
        text = format_symlink_notice(report)
        self.assertIn('skipped 2 symlinks that point outside', text)
        self.assertIn('skipped 2 symlinks whose targets are missing', text)
        self.assertIn('Their targets would be published', text)
        self.assertEqual(text.count('add them to .amplifyignore.'), 2)

    def test_singular_broken_wording(self):
        report = SymlinkReport()
        report.skipped_broken.append(('public/kernel.txt', '/proc/version'))
        text = format_symlink_notice(report)
        self.assertIn('skipped 1 symlink whose target is missing', text)
        self.assertIn('  public/kernel.txt -> /proc/version\n', text)
        self.assertNotIn('--follow-symlinks', text)

    def test_followed_links_are_confirmed(self):
        report = SymlinkReport()
        report.followed_outside.append(('public/a.css', '/repo/a.css'))
        self.assertEqual(
            format_symlink_notice(report),
            'Uploaded 1 symlink that points outside the upload directory '
            '(--follow-symlinks):\n'
            '  public/a.css -> /repo/a.css\n',
        )

    def test_skipped_excluded_wording(self):
        report = SymlinkReport()
        report.skipped_excluded.append(('public/gitcfg', '.git/config'))
        self.assertEqual(
            format_symlink_notice(report),
            'Warning: skipped 1 symlink that points to a file or directory '
            'excluded from the upload:\n'
            '  public/gitcfg -> .git/config\n'
            'A link cannot upload what .gitignore, .amplifyignore or a '
            'built-in rule (such as .git or node_modules) excludes. To '
            'silence this warning, add it to .amplifyignore.\n',
        )

    def test_skipped_directories_wording(self):
        report = SymlinkReport('dist')
        report.skipped_directories.append(('vendor', '/home/u/shared'))
        self.assertEqual(
            format_symlink_notice(report),
            'Warning: skipped 1 symlink to a directory that cannot be '
            'uploaded:\n'
            '  vendor -> /home/u/shared\n'
            'A link to a directory is uploaded only when the directory is '
            'inside the upload directory and does not contain the link. '
            '--follow-symlinks applies only to links to files. To silence '
            'this warning, add it to .amplifyignore in dist.\n',
        )

    def test_skipped_directories_plural(self):
        report = SymlinkReport()
        report.skipped_directories += [('a', '/x'), ('b', '/y')]
        text = format_symlink_notice(report)
        self.assertIn('skipped 2 symlinks to directories that cannot', text)
        self.assertIn('add them to .amplifyignore.', text)

    def test_long_lists_are_capped(self):
        report = SymlinkReport()
        report.skipped_outside += [
            (f'f{i}', f'/x/{i}') for i in range(SYMLINK_NOTICE_LIMIT + 5)
        ]
        text = format_symlink_notice(report)
        self.assertEqual(text.count(' -> '), SYMLINK_NOTICE_LIMIT)
        self.assertIn('  ... and 5 more\n', text)

    def test_prebuilt_hint_names_the_output_directory(self):
        report = SymlinkReport('dist')
        report.skipped_broken.append(('a', '/p'))
        self.assertIn(
            'add it to .amplifyignore in dist.',
            format_symlink_notice(report),
        )

    def test_mixed_links_name_both_ways_to_silence(self):
        report = SymlinkReport('dist')
        report.skipped_outside.append(('assets/a.txt', '/etc/a'))
        report.skipped_outside.append(('migrations/b.sql', '/etc/b'))
        report.outside_ignore_rules.add('migrations/b.sql')
        self.assertIn(
            'To silence this warning, add the links from the build output to '
            '.amplifyignore in dist, and replace the others with the real files.',
            format_symlink_notice(report),
        )


def _archive_files(data):
    """``{name: text}`` for every member of a zip bytes payload."""
    with zipfile.ZipFile(io.BytesIO(data), mode='r') as zf:
        return {name: zf.read(name).decode('utf-8') for name in zf.namelist()}


class TestSourceUploadConfigFile(unittest.TestCase):
    """A source upload carries the config the deploy read as
    ``amplify.jsonc``, the name the service reads, whatever ``--config``
    called it, and holds no other config. Local files are not changed."""

    _ROOT_CONFIG = '{"name": "root"}'
    _OTHER_CONFIG = '{"name": "staging"}'

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._original_dir = os.getcwd()
        os.chdir(self._tmpdir)
        self.addCleanup(shutil.rmtree, self._tmpdir, True)
        self.addCleanup(os.chdir, self._original_dir)

    def _write(self, rel_path, content=''):
        full = os.path.join(self._tmpdir, rel_path)
        os.makedirs(os.path.dirname(full) or '.', exist_ok=True)
        with open(full, 'w') as f:
            f.write(content)

    def _upload(self, **kwargs):
        uploader, api = _make_uploader()
        uploader.upload_source(**kwargs)
        return _archive_files(api.put_presigned_url.call_args.args[1])

    def test_config_flag_file_is_uploaded_as_amplify_jsonc(self):
        self._write('index.js')
        self._write('amplify.jsonc', self._ROOT_CONFIG)
        self._write('amplify1.jsonc', self._OTHER_CONFIG)
        files = self._upload(config_path='amplify1.jsonc')
        self.assertEqual(files['amplify.jsonc'], self._OTHER_CONFIG)
        self.assertNotIn('amplify1.jsonc', files)
        self.assertIn('index.js', files)

    def test_local_files_are_not_changed(self):
        self._write('amplify.jsonc', self._ROOT_CONFIG)
        self._write('amplify1.jsonc', self._OTHER_CONFIG)
        self._upload(config_path='amplify1.jsonc')
        with open('amplify.jsonc') as f:
            self.assertEqual(f.read(), self._ROOT_CONFIG)
        with open('amplify1.jsonc') as f:
            self.assertEqual(f.read(), self._OTHER_CONFIG)
        self.assertEqual(
            sorted(os.listdir('.')),
            ['amplify.jsonc', 'amplify1.jsonc'],
        )

    def test_config_in_a_subdirectory_lands_at_the_root(self):
        self._write('amplify.jsonc', self._ROOT_CONFIG)
        self._write('configs/staging.jsonc', self._OTHER_CONFIG)
        files = self._upload(config_path='configs/staging.jsonc')
        self.assertEqual(files['amplify.jsonc'], self._OTHER_CONFIG)
        self.assertNotIn('configs/staging.jsonc', files)

    def test_config_outside_the_app_is_uploaded(self):
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside, True)
        shared = os.path.join(outside, 'shared.jsonc')
        with open(shared, 'w') as f:
            f.write(self._OTHER_CONFIG)
        self._write('amplify.jsonc', self._ROOT_CONFIG)
        files = self._upload(config_path=shared)
        self.assertEqual(files['amplify.jsonc'], self._OTHER_CONFIG)
        self.assertEqual(
            [n for n in files if n.endswith('.jsonc')],
            ['amplify.jsonc'],
        )

    def test_default_config_is_uploaded_once_unchanged(self):
        self._write('amplify.jsonc', self._ROOT_CONFIG)
        files = self._upload(config_path='amplify.jsonc')
        self.assertEqual(files['amplify.jsonc'], self._ROOT_CONFIG)
        self.assertEqual(
            [n for n in files if n.endswith('.jsonc')],
            ['amplify.jsonc'],
        )

    def test_config_is_uploaded_even_when_ignored(self):
        # The service needs it, so .gitignore/.amplifyignore cannot drop it.
        self._write('.amplifyignore', '*.jsonc\n')
        self._write('amplify1.jsonc', self._OTHER_CONFIG)
        files = self._upload(config_path='amplify1.jsonc')
        self.assertEqual(files['amplify.jsonc'], self._OTHER_CONFIG)

    def test_filter_app_config_lands_beside_the_app(self):
        # --filter apps/web --config staging.jsonc reads
        # apps/web/staging.jsonc; the service reads apps/web/amplify.jsonc.
        self._write('amplify.jsonc', self._ROOT_CONFIG)
        self._write('apps/web/amplify.jsonc', '{"name": "web"}')
        self._write('apps/web/staging.jsonc', self._OTHER_CONFIG)
        files = self._upload(
            config_path='apps/web/staging.jsonc',
            config_arcname='apps/web/amplify.jsonc',
        )
        self.assertEqual(files['apps/web/amplify.jsonc'], self._OTHER_CONFIG)
        self.assertNotIn('apps/web/staging.jsonc', files)
        # The workspace root's own config is not the app's; it is untouched.
        self.assertEqual(files['amplify.jsonc'], self._ROOT_CONFIG)

    def test_missing_config_changes_nothing(self):
        self._write('amplify.jsonc', self._ROOT_CONFIG)
        files = self._upload(config_path='does-not-exist.jsonc')
        self.assertEqual(files['amplify.jsonc'], self._ROOT_CONFIG)

    def test_no_config_path_keeps_the_old_behavior(self):
        self._write('amplify.jsonc', self._ROOT_CONFIG)
        self._write('amplify1.jsonc', self._OTHER_CONFIG)
        files = self._upload()
        self.assertEqual(files['amplify.jsonc'], self._ROOT_CONFIG)
        self.assertEqual(files['amplify1.jsonc'], self._OTHER_CONFIG)


class TestPrebuiltUploadConfigFile(unittest.TestCase):
    """A ``--prebuilt`` upload carries the config as the root
    ``amplify.jsonc`` too, not under the ``--config`` file's own name."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._tmpdir, True)
        self._output_dir = os.path.join(self._tmpdir, 'dist')
        os.makedirs(self._output_dir)
        with open(os.path.join(self._output_dir, 'index.html'), 'w') as f:
            f.write('<h1>ok</h1>')

    def _upload(self, config_name, content='{"name": "staging"}'):
        config_path = os.path.join(self._tmpdir, config_name)
        with open(config_path, 'w') as f:
            f.write(content)
        uploader, api = _make_uploader()
        uploader.upload_output_dir(self._output_dir, config_path)
        return _archive_files(api.put_presigned_url.call_args.args[1])

    def test_config_flag_file_is_uploaded_as_amplify_jsonc(self):
        files = self._upload('amplify1.jsonc')
        self.assertEqual(files['amplify.jsonc'], '{"name": "staging"}')
        self.assertNotIn('amplify1.jsonc', files)
        self.assertIn('index.html', files)

    def test_an_amplify_jsonc_in_the_output_is_replaced(self):
        with open(os.path.join(self._output_dir, 'amplify.jsonc'), 'w') as f:
            f.write('{"name": "stale"}')
        files = self._upload('amplify1.jsonc')
        self.assertEqual(files['amplify.jsonc'], '{"name": "staging"}')


class TestEmailTemplatesInTheUpload(unittest.TestCase):
    """A backend's email templates travel at the archive root as
    ``email-templates/``, where the service reads them, for both a source and a
    prebuilt upload, whatever the ignore rules or the app layout."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._original_dir = os.getcwd()
        os.chdir(self._tmpdir)

    def tearDown(self):
        os.chdir(self._original_dir)
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write(self, rel_path, content=''):
        full = os.path.join(self._tmpdir, rel_path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, 'w') as f:
            f.write(content)

    def _archive(self, upload):
        uploader, api = _make_uploader()
        upload(uploader)
        data = api.put_presigned_url.call_args.args[1]
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            return {name: zf.read(name) for name in zf.namelist()}

    def test_a_source_upload_carries_ignored_templates_once(self):
        self._write('email-templates/verification.html', 'v')
        self._write('.amplifyignore', 'email-templates/\n')
        archive = self._archive(
            lambda u: u.upload_source(email_templates_dir='email-templates')
        )
        names = [n for n in archive if n.startswith('email-templates/')]
        self.assertEqual(names, ['email-templates/verification.html'])

    def test_a_monorepo_app_s_templates_go_to_the_archive_root(self):
        self._write('apps/web/email-templates/resetPassword.html', 'r')
        archive = self._archive(
            lambda u: u.upload_source(
                email_templates_dir=os.path.join(
                    'apps', 'web', 'email-templates'
                )
            )
        )
        self.assertEqual(archive['email-templates/resetPassword.html'], b'r')
        # The walk still carries the app's own copy where it sits.
        self.assertIn('apps/web/email-templates/resetPassword.html', archive)

    def test_a_prebuilt_upload_carries_the_app_s_templates(self):
        self._write('dist/index.html', '<html/>')
        self._write('email-templates/magicLink.html', 'm')
        archive = self._archive(
            lambda u: u.upload_output_dir(
                'dist', None, email_templates_dir='email-templates'
            )
        )
        self.assertEqual(archive['email-templates/magicLink.html'], b'm')
        self.assertIn('index.html', archive)

    def test_a_backend_upload_leaves_another_root_folder_out(self):
        # A monorepo root's email-templates/ belongs to another app.
        self._write('email-templates/welcome.html', 'w')
        self._write('apps/web/index.js')
        archive = self._archive(
            lambda u: u.upload_source(
                email_templates_dir=os.path.join(
                    'apps', 'web', 'email-templates'
                )
            )
        )
        self.assertFalse(
            any(n.startswith('email-templates/') for n in archive)
        )

    def test_a_frontend_upload_keeps_the_folder_as_a_file_like_any_other(self):
        self._write('email-templates/welcome.html', 'w')
        archive = self._archive(lambda u: u.upload_source())
        self.assertIn('email-templates/welcome.html', archive)

    def test_no_folder_adds_nothing(self):
        self._write('index.js')
        archive = self._archive(
            lambda u: u.upload_source(email_templates_dir='email-templates')
        )
        self.assertFalse(
            any(n.startswith('email-templates/') for n in archive)
        )


if __name__ == '__main__':
    unittest.main()
