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
import tempfile
import unittest
import zipfile
from io import StringIO
from unittest.mock import patch

from awscli.customizations.amplifygen3.deploy import prebuilt_backend
from awscli.customizations.amplifygen3.deploy.prebuilt_backend import (
    FOUND,
    MISSING,
    UNKNOWN,
    backend_host,
    holds_text,
    warn_if_backend_url_missing,
)
from awscli.customizations.amplifygen3.deploy.source import DeploymentSource

_URL = 'https://abc123.data.amplify.aws'
_HOST = 'abc123.data.amplify.aws'
_BRANCH_ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/my-app/'
    'environment/preview/branch/feature-x'
)


def _write(root, relpath, text):
    path = os.path.join(root, *relpath.split('/'))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        f.write(text)


class TestBackendHost(unittest.TestCase):
    def test_WHEN_a_url_THEN_its_host(self):
        self.assertEqual(backend_host(_URL + '/'), _HOST)

    def test_WHEN_the_url_has_no_scheme_THEN_its_host(self):
        self.assertEqual(backend_host('abc.example.com'), 'abc.example.com')
        self.assertEqual(
            backend_host('abc.example.com:443/x'), 'abc.example.com:443'
        )

    def test_WHEN_a_scheme_with_no_host_THEN_none(self):
        self.assertIsNone(backend_host('https://'))

    def test_WHEN_no_url_THEN_none(self):
        self.assertIsNone(backend_host(None))
        self.assertIsNone(backend_host(''))
        self.assertIsNone(backend_host('not a url'))


def _archived(root):
    """``(archive name, path)`` of every file under ``root``, as
    :attr:`SourceUploader.archived` lists an upload that keeps them all."""
    return [
        (
            os.path.relpath(os.path.join(d, n), root).replace(os.sep, '/'),
            os.path.join(d, n),
        )
        for d, _, names in os.walk(root)
        for n in sorted(names)
    ]


class TestHoldsTextInADirectory(unittest.TestCase):
    """A directory upload is searched as the uploader archived it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def _holds(self, archived=None):
        if archived is None:
            archived = _archived(self.root)
        return holds_text('output', self.root, _HOST, archived)

    def test_WHEN_a_bundle_file_inlines_the_url_THEN_found(self):
        _write(self.root, 'static/_next/chunk.js', f'createClient("{_URL}")')
        self.assertEqual(self._holds(), FOUND)

    def test_WHEN_no_file_has_it_THEN_missing(self):
        _write(self.root, 'static/_next/chunk.js', 'createClient("","")')
        self.assertEqual(self._holds(), MISSING)

    def test_WHEN_only_a_file_the_upload_left_out_has_it_THEN_missing(self):
        # Ignored by .amplifyignore, say: not archived, so not searched.
        _write(self.root, 'app.js', 'x')
        _write(self.root, 'notes/ignored.js', _URL)
        self.assertEqual(
            self._holds([('app.js', os.path.join(self.root, 'app.js'))]),
            MISSING,
        )

    def test_WHEN_the_upload_read_it_from_elsewhere_THEN_found(self):
        # A link followed out of the directory: archived under its own name,
        # read from where it points.
        _write(self.root, 'outside/chunk.js', _URL)
        self.assertEqual(
            self._holds(
                [('a.js', os.path.join(self.root, 'outside', 'chunk.js'))]
            ),
            FOUND,
        )

    def test_WHEN_only_node_modules_has_it_THEN_missing(self):
        _write(self.root, 'compute/node_modules/x/index.js', _URL)
        self.assertEqual(self._holds(), MISSING)

    def test_WHEN_nothing_says_what_was_archived_THEN_unknown(self):
        _write(self.root, 'app.js', 'x')
        self.assertEqual(holds_text('output', self.root, _HOST), UNKNOWN)

    def test_WHEN_only_a_file_too_big_to_read_could_have_it_THEN_unknown(self):
        _write(self.root, 'big.js', _URL)
        _write(self.root, 'a.js', 'x')
        with patch.object(prebuilt_backend, 'MAX_FILE_BYTES', 4):
            self.assertEqual(self._holds(), UNKNOWN)

    def test_WHEN_a_small_file_has_it_beside_a_big_one_THEN_found(self):
        _write(self.root, 'big.js', 'x' * 100)
        _write(self.root, 'a.js', _HOST)
        with patch.object(prebuilt_backend, 'MAX_FILE_BYTES', len(_HOST)):
            self.assertEqual(self._holds(), FOUND)

    def test_WHEN_the_upload_is_too_big_to_search_THEN_unknown(self):
        _write(self.root, 'a.js', 'x' * 100)
        with patch.object(prebuilt_backend, 'MAX_TOTAL_BYTES', 10):
            self.assertEqual(self._holds(), UNKNOWN)

    def test_WHEN_a_file_cannot_be_read_THEN_unknown(self):
        _write(self.root, 'a.js', 'x')
        archived = _archived(self.root)
        # Files are read through the file-system layer (os.open).
        with patch(
            'awscli.localfs.core.LocalFS.open_read',
            side_effect=PermissionError(),
        ):
            self.assertEqual(self._holds(archived), UNKNOWN)

    def test_WHEN_a_file_is_gone_since_the_upload_THEN_unknown(self):
        self.assertEqual(
            self._holds([('a.js', os.path.join(self.root, 'a.js'))]), UNKNOWN
        )


class TestHoldsTextInAZip(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._tmp.name, 'build.zip')

    def tearDown(self):
        self._tmp.cleanup()

    def _zip(self, entries):
        with zipfile.ZipFile(self.path, 'w') as archive:
            for name, text in entries.items():
                archive.writestr(name, text)

    def test_WHEN_an_entry_inlines_the_url_THEN_found(self):
        self._zip({'static/app.js': _URL, 'migrations/': ''})
        self.assertEqual(holds_text('zip', self.path, _HOST), FOUND)

    def test_WHEN_only_node_modules_has_it_THEN_missing(self):
        self._zip({'node_modules/x/index.js': _URL, 'static/app.js': ''})
        self.assertEqual(holds_text('zip', self.path, _HOST), MISSING)

    def test_WHEN_only_an_entry_too_big_to_read_could_have_it_THEN_unknown(
        self,
    ):
        self._zip({'static/big.js': _URL, 'static/app.js': 'x'})
        with patch.object(prebuilt_backend, 'MAX_FILE_BYTES', 4):
            self.assertEqual(holds_text('zip', self.path, _HOST), UNKNOWN)

    def test_WHEN_an_entry_cannot_be_read_THEN_unknown(self):
        self._zip({'static/app.js': 'x'})
        for error in (
            RuntimeError('File is encrypted, password required'),
            NotImplementedError('compression type 99'),
        ):
            with (
                patch.object(zipfile.ZipFile, 'read', side_effect=error),
                self.subTest(error=error),
            ):
                self.assertEqual(holds_text('zip', self.path, _HOST), UNKNOWN)

    def test_WHEN_the_file_is_not_a_zip_THEN_unknown(self):
        with open(self.path, 'w') as f:
            f.write('not a zip')
        self.assertEqual(holds_text('zip', self.path, _HOST), UNKNOWN)


class TestWarnIfBackendUrlMissing(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def _warn(self, source, url=_URL, branch_arn=None):
        with patch('sys.stderr', new_callable=StringIO) as stderr:
            warned = warn_if_backend_url_missing(
                source,
                url,
                'my-app',
                'preview',
                branch_arn=branch_arn,
                archived=_archived(self.root),
            )
        return warned, stderr.getvalue()

    def test_WHEN_the_upload_lacks_the_url_THEN_it_warns_with_the_fix(self):
        # Setup
        _write(self.root, 'index.html', '<script src="app.js"></script>')

        # Call
        warned, stderr = self._warn(DeploymentSource('output', self.root))

        # Verify
        self.assertTrue(warned)
        self.assertIn(
            f"contains this deployment's backend URL ({_HOST})", stderr
        )
        self.assertIn('If only server code calls the backend', stderr)
        self.assertIn(
            '  AMPLIFY_BACKEND_URL:  aws amplifygen3 backend info '
            '--app my-app --env preview --query BackendUrl --output text\n',
            stderr,
        )
        self.assertIn(
            '  AMPLIFY_BACKEND_PUBLISHABLE_KEY:  aws amplifygen3 backend info '
            '--app my-app --env preview --query PublishableKey --output text\n',
            stderr,
        )

    def test_WHEN_deployed_against_a_branch_THEN_the_fix_names_it(self):
        warned, stderr = self._warn(
            DeploymentSource('output', self.root),
            branch_arn=_BRANCH_ARN,
        )
        self.assertTrue(warned)
        self.assertIn(f'backend info --branch-arn {_BRANCH_ARN} ', stderr)
        self.assertNotIn('--app', stderr)

    def test_WHEN_the_upload_has_the_url_THEN_silent(self):
        _write(self.root, 'app.js', _URL)
        self.assertEqual(
            self._warn(DeploymentSource('output', self.root)),
            (False, ''),
        )

    def test_WHEN_the_deployment_names_no_url_THEN_silent(self):
        self.assertEqual(
            self._warn(DeploymentSource('output', self.root), url=None),
            (False, ''),
        )

    def test_WHEN_a_source_upload_THEN_silent(self):
        self.assertEqual(
            self._warn(DeploymentSource('source', None)),
            (False, ''),
        )

    def test_WHEN_a_directory_upload_THEN_it_searches_what_was_archived(
        self,
    ):
        _write(self.root, 'app.js', 'x')
        with patch.object(
            prebuilt_backend, 'holds_text', return_value=FOUND
        ) as holds:
            self._warn(DeploymentSource('output', self.root))
        holds.assert_called_once_with(
            'output', self.root, _HOST, _archived(self.root)
        )

    def test_WHEN_the_search_is_cut_short_with_ctrl_c_THEN_silent(self):
        with patch.object(
            prebuilt_backend, 'holds_text', side_effect=KeyboardInterrupt
        ):
            self.assertEqual(
                self._warn(DeploymentSource('output', self.root)),
                (False, ''),
            )

    def test_WHEN_the_search_cannot_tell_THEN_silent(self):
        with patch.object(
            prebuilt_backend, 'holds_text', return_value=UNKNOWN
        ):
            self.assertEqual(
                self._warn(DeploymentSource('output', self.root)),
                (False, ''),
            )
