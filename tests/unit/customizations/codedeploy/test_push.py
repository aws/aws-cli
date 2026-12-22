# Copyright 2014 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
# http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.

import io
import os
import shutil
import tempfile
import zipfile
from argparse import Namespace

from botocore.exceptions import ClientError

import awscli
from awscli.compat import ZIP_COMPRESSION_MODE, StringIO
from awscli.customizations.codedeploy.push import Push
from awscli.customizations.exceptions import ParamValidationError
from awscli.localfs import FileSystemPolicy, LocalFS, SymlinkMode
from awscli.testutils import mock, skip_if_windows, unittest


def _legacy_compress(source, ignore_hidden_files=False):
    """Copy of Push._compress at 8d5c629108, returning the archive bytes."""
    source_path = os.path.abspath(source)
    appspec_path = os.path.sep.join([source_path, 'appspec.yml'])
    with tempfile.TemporaryFile('w+b') as tf:
        zf = zipfile.ZipFile(tf, 'w', allowZip64=True)
        try:
            contains_appspec = False
            for root, dirs, files in os.walk(source, topdown=True):
                if ignore_hidden_files:
                    files = [fn for fn in files if not fn.startswith('.')]
                    dirs[:] = [dn for dn in dirs if not dn.startswith('.')]
                for fn in files:
                    filename = os.path.join(root, fn)
                    filename = os.path.abspath(filename)
                    arcname = filename[len(source_path) + 1 :]
                    if filename == appspec_path:
                        contains_appspec = True
                    zf.write(filename, arcname, ZIP_COMPRESSION_MODE)
            if not contains_appspec:
                raise RuntimeError(f'{appspec_path} was not found')
        finally:
            zf.close()
        tf.seek(0)
        return tf.read()


class TestPush(unittest.TestCase):
    def setUp(self):
        self.application_name = 'MyApp'
        self.description = 'MyApp revision'
        self.source = '/tmp'
        self.appspec = 'appspec.yml'
        self.appspec_path = f'{self.source}/{self.appspec}'
        self.bucket = 'foo'
        self.key = 'bar/baz.zip'
        self.s3_location = 's3://' + self.bucket + '/' + self.key
        self.eTag = '"1a2b3cd45e"'
        self.version_id = '12341234-1234-1234-1234-123412341234'
        self.upload_id = 'upload_id'
        self.region = 'us-east-1'
        self.endpoint_url = 'https://codedeploy.aws.amazon.com'

        self.args = Namespace()
        self.args.application_name = self.application_name
        self.args.s3_location = self.s3_location
        self.args.ignore_hidden_files = False
        self.args.no_ignore_hidden_files = False
        self.args.description = self.description
        self.args.source = self.source

        self.globals = Namespace()
        self.globals.region = self.region
        self.globals.endpoint_url = self.endpoint_url
        self.globals.verify_ssl = False

        self.upload_response = {
            'ETag': self.eTag,
            'VersionId': self.version_id,
        }
        self.revision = {
            'revisionType': 'S3',
            's3Location': {
                'bucket': self.bucket,
                'key': self.key,
                'bundleType': 'zip',
                'eTag': self.eTag,
                'version': self.version_id,
            },
        }

        self.bundle_mock = mock.MagicMock()
        self.bundle_mock.tell.return_value = 5 << 20
        self.bundle_mock.read.return_value = b'a' * (5 << 20)
        self.bundle_mock.__enter__.return_value = self.bundle_mock
        self.bundle_mock.__exit__.return_value = None

        self.zipfile_mock = mock.MagicMock()
        self.zipfile_mock.write.return_value = None
        self.zipfile_mock.close.return_value = None
        self.zipfile_mock.__enter__.return_value = self.zipfile_mock
        self.zipfile_mock.__exit__.return_value = None

        self.session = mock.MagicMock()
        # A Mock session would hand back a Mock as the localfs component.
        self.session.get_component.side_effect = ValueError

        self.push = Push(self.session)
        self.push.s3 = mock.MagicMock()
        self.push.s3.put_object.return_value = self.upload_response
        self.push.s3.create_multipart_upload.return_value = {
            'UploadId': self.upload_id
        }
        self.push.s3.upload_part.return_value = {'ETag': self.eTag}
        self.push.s3.complete_multipart_upload.return_value = (
            self.upload_response
        )
        self.push.codedeploy = mock.MagicMock()

    def test_run_main_throws_on_invalid_args(self):
        self.push._validate_args = mock.MagicMock()
        self.push._validate_args.side_effect = RuntimeError()
        with self.assertRaises(RuntimeError):
            self.push._run_main(self.args, self.globals)

    def test_run_main_creates_clients(self):
        self.push._validate_args = mock.MagicMock()
        self.push._push = mock.MagicMock()
        self.push._run_main(self.args, self.globals)
        self.session.create_client.assert_has_calls(
            [
                mock.call(
                    'codedeploy',
                    region_name=self.region,
                    endpoint_url=self.endpoint_url,
                    verify=self.globals.verify_ssl,
                ),
                mock.call('s3', region_name=self.region),
            ]
        )

    def test_run_main_calls_push(self):
        self.push._validate_args = mock.MagicMock()
        self.push._push = mock.MagicMock()
        self.push._run_main(self.args, self.globals)
        self.push._push.assert_called_with(self.args)

    @mock.patch.object(
        awscli.customizations.codedeploy.push, 'validate_s3_location'
    )
    def test_validate_args_throws_on_invalid_s3_url(
        self, validate_s3_location
    ):
        self.args.s3_location = 's3:/foo/bar/baz'
        validate_s3_location.side_effect = RuntimeError()
        with self.assertRaises(RuntimeError):
            self.push._validate_args(self.args)

    def test_validate_args_throws_on_ignore_and_no_ignore_hidden_files(self):
        self.args.ignore_hidden_files = True
        self.args.no_ignore_hidden_files = True
        with self.assertRaises(ParamValidationError):
            self.push._validate_args(self.args)

    def test_validate_args_default_description(self):
        self.args.description = None
        self.push._validate_args(self.args)
        self.assertRegex(self.args.description, 'Uploaded by AWS CLI .* UTC')

    def test_push_throws_on_upload_to_s3_error(self):
        self.args.bucket = self.bucket
        self.args.key = self.key
        self.push._compress = mock.MagicMock(return_value=self.bundle_mock)
        self.push._upload_to_s3 = mock.MagicMock()
        self.push._upload_to_s3.side_effect = RuntimeError()
        with self.assertRaises(RuntimeError):
            self.push._push(self.args)

    def test_push_strips_quotes_from_etag(self):
        self.args.bucket = self.bucket
        self.args.key = self.key
        self.push._compress = mock.MagicMock(return_value=self.bundle_mock)
        self.push._upload_to_s3 = mock.MagicMock(
            return_value=self.upload_response
        )
        self.push._register_revision = mock.MagicMock()
        self.push._push(self.args)
        self.push._register_revision.assert_called_with(self.args)
        self.assertEqual(
            str(self.args.eTag), self.upload_response['ETag'].replace('"', "")
        )

    @mock.patch('sys.stdout', new_callable=StringIO)
    def test_push_output_message(self, stdout_mock):
        self.args.bucket = self.bucket
        self.args.key = self.key
        self.push._compress = mock.MagicMock(return_value=self.bundle_mock)
        self.push._upload_to_s3 = mock.MagicMock(
            return_value=self.upload_response
        )
        self.push._register_revision = mock.MagicMock()
        self.push._push(self.args)
        output = stdout_mock.getvalue().strip()
        expected_revision_output = (
            '--s3-location bucket={0},key={1},'
            'bundleType=zip,eTag={2},version={3}'.format(
                self.bucket,
                self.key,
                self.eTag.replace('"', ""),
                self.version_id,
            )
        )
        expected_output = (
            'To deploy with this revision, run:\n'
            'aws deploy create-deployment '
            f'--application-name {self.application_name} {expected_revision_output} '
            '--deployment-group-name <deployment-group-name> '
            '--deployment-config-name <deployment-config-name> '
            '--description <description>'
        )
        self.assertEqual(expected_output, output)

    def _make_source(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        source = os.path.join(root, 'source')
        os.makedirs(os.path.join(source, 'scripts', 'nested'))
        os.makedirs(os.path.join(source, '.git'))
        for rel, data in [
            ('appspec.yml', 'version: 0.0\n'),
            ('scripts/start.sh', '#!/bin/sh\necho start\n' * 50),
            ('scripts/nested/deep.txt', 'deep'),
            ('.env', 'SECRET=1'),
            ('.git/config', '[core]'),
        ]:
            with open(os.path.join(source, *rel.split('/')), 'w') as f:
                f.write(data)
        return root, source

    def _bundle_bytes(self, source, ignore_hidden_files=False):
        with self.push._compress(source, ignore_hidden_files) as bundle:
            bundle.seek(0)
            return bundle.read()

    def test_compress_throws_when_no_appspec(self):
        root, source = self._make_source()
        os.remove(os.path.join(source, 'appspec.yml'))
        with self.assertRaises(RuntimeError) as cm:
            with self.push._compress(source, False):
                pass
        self.assertEqual(
            str(cm.exception),
            '%s was not found' % os.path.join(source, 'appspec.yml'),
        )

    def test_compress_writes_to_zip_file(self):
        root, source = self._make_source()
        with self.push._compress(source, False) as bundle:
            with zipfile.ZipFile(bundle) as zf:
                self.assertIn(self.appspec, zf.namelist())
                info = zf.getinfo(self.appspec)
                self.assertEqual(info.compress_type, ZIP_COMPRESSION_MODE)

    def test_compress_matches_legacy_bundle(self):
        root, source = self._make_source()
        for ignore_hidden in (False, True):
            expected = _legacy_compress(source, ignore_hidden)
            self.assertEqual(
                self._bundle_bytes(source, ignore_hidden), expected
            )

    @skip_if_windows('Symlinks require elevated privileges on Windows')
    def test_compress_matches_legacy_bundle_with_links(self):
        # Linked files are archived with their target's content; linked
        # folders are not entered.
        root, source = self._make_source()
        outside = os.path.join(root, 'outside')
        os.mkdir(outside)
        with open(os.path.join(outside, 'target.txt'), 'w') as f:
            f.write('outside')
        os.symlink(
            os.path.join(outside, 'target.txt'),
            os.path.join(source, 'link.txt'),
        )
        os.symlink(outside, os.path.join(source, 'linked-dir'))
        expected = _legacy_compress(source, False)
        actual = self._bundle_bytes(source)
        self.assertEqual(actual, expected)
        with zipfile.ZipFile(io.BytesIO(actual)) as zf:
            self.assertIn('link.txt', zf.namelist())
            self.assertFalse(
                any(n.startswith('linked-dir') for n in zf.namelist())
            )

    @skip_if_windows('Symlinks require elevated privileges on Windows')
    def test_compress_honors_symlink_skip_policy(self):
        root, source = self._make_source()
        target = os.path.join(root, 'target.txt')
        with open(target, 'w') as f:
            f.write('outside')
        os.symlink(target, os.path.join(source, 'link.txt'))
        fs = LocalFS(FileSystemPolicy(symlinks=SymlinkMode.SKIP))
        with mock.patch(
            'awscli.customizations.codedeploy.push.get_localfs',
            return_value=fs,
        ):
            data = self._bundle_bytes(source)
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            self.assertNotIn('link.txt', zf.namelist())
            self.assertIn(self.appspec, zf.namelist())

    def test_upload_to_s3_with_put_object(self):
        self.args.bucket = self.bucket
        self.args.key = self.key
        response = self.push._upload_to_s3(self.args, self.bundle_mock)
        self.assertDictEqual(self.upload_response, response)
        self.push.s3.put_object.assert_called_with(
            Bucket=self.bucket, Key=self.key, Body=self.bundle_mock
        )
        self.assertFalse(self.push.s3.create_multipart_upload.called)
        self.assertFalse(self.push.s3.upload_part.called)
        self.assertFalse(self.push.s3.complete_multipart_upload.called)
        self.assertFalse(self.push.s3.abort_multipart_upload.called)

    def test_upload_to_s3_with_multipart_upload(self):
        self.args.bucket = self.bucket
        self.args.key = self.key
        self.bundle_mock.tell.return_value = 6 << 20
        self.bundle_mock.read.return_value = b'a' * (6 << 20)
        response = self.push._upload_to_s3(self.args, self.bundle_mock)
        self.assertDictEqual(self.upload_response, response)
        self.assertFalse(self.push.s3.put_object.called)
        self.push.s3.create_multipart_upload.assert_called_with(
            Bucket=self.bucket, Key=self.key
        )
        self.push.s3.upload_part.assert_called_with(
            Bucket=self.bucket,
            Key=self.key,
            UploadId=self.upload_id,
            PartNumber=1,
            Body=mock.ANY,
        )
        self.push.s3.complete_multipart_upload.assert_called_with(
            Bucket=self.bucket,
            Key=self.key,
            UploadId=self.upload_id,
            MultipartUpload={'Parts': [{'PartNumber': 1, 'ETag': self.eTag}]},
        )
        self.assertFalse(self.push.s3.abort_multipart_upload.called)

    def test_upload_to_s3_with_multipart_upload_aborted_on_error(self):
        self.args.bucket = self.bucket
        self.args.key = self.key
        self.bundle_mock.tell.return_value = 6 << 20
        self.bundle_mock.read.return_value = b'a' * (6 << 20)
        self.push.s3.upload_part.side_effect = ClientError(
            {'Error': {'Code': 'Error', 'Message': 'Error'}}, 'UploadPart'
        )
        with self.assertRaises(ClientError):
            self.push._upload_to_s3(self.args, self.bundle_mock)
        self.assertFalse(self.push.s3.put_object.called)
        self.push.s3.create_multipart_upload.assert_called_with(
            Bucket=self.bucket, Key=self.key
        )
        self.assertTrue(self.push.s3.upload_part.called)
        self.assertFalse(self.push.s3.complete_multipart_upload.called)
        self.push.s3.abort_multipart_upload.assert_called_with(
            Bucket=self.bucket, Key=self.key, UploadId=self.upload_id
        )

    def test_register_revision(self):
        self.args.bucket = self.bucket
        self.args.key = self.key
        self.args.eTag = self.eTag
        self.args.version = self.version_id
        self.push._register_revision(self.args)
        self.push.codedeploy.register_application_revision.assert_called_with(
            applicationName=self.application_name,
            description=self.description,
            revision=self.revision,
        )


if __name__ == "__main__":
    unittest.main()
