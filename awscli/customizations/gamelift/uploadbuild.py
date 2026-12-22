# Copyright 2015 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import os
import sys
import threading
import zipfile

from s3transfer import S3Transfer

from awscli.customizations.commands import BasicCommand
from awscli.customizations.s3.utils import human_readable_size
from awscli.localfs import SkipReport, SymlinkMode, get_localfs


def parse_tags(raw_tags_list):
    """Parse tags from Key=Value format to GameLift API format."""
    tags_list = []
    if raw_tags_list:
        for tag in raw_tags_list:
            if '=' in tag:
                key, value = tag.split('=', 1)
            else:
                key, value = tag, ''
            tags_list.append({'Key': key, 'Value': value})
    return tags_list


class UploadBuildCommand(BasicCommand):
    NAME = 'upload-build'
    DESCRIPTION = 'Upload a new build to AWS GameLift.'
    ARG_TABLE = [
        {
            'name': 'name',
            'required': True,
            'help_text': 'The name of the build',
        },
        {
            'name': 'build-version',
            'required': True,
            'help_text': 'The version of the build',
        },
        {
            'name': 'build-root',
            'required': True,
            'help_text': 'The path to the directory containing the build to upload',
        },
        {
            'name': 'server-sdk-version',
            'required': False,
            'help_text': 'The version of the GameLift server SDK used to '
            'create the game server',
        },
        {
            'name': 'operating-system',
            'required': False,
            'help_text': 'The operating system the build runs on',
        },
        {
            'name': 'tags',
            'required': False,
            'nargs': '+',
            'help_text': 'Tags to assign to the build. Format: Key=Value',
        },
    ]

    def _run_main(self, args, parsed_globals):
        gamelift_client = self._session.create_client(
            'gamelift',
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            verify=parsed_globals.verify_ssl,
        )
        fs = get_localfs(self._session)
        # Validate a build directory
        if not validate_directory(args.build_root, fs=fs):
            sys.stderr.write(
                'Fail to upload %s. '
                'The build root directory is empty or does not exist.\n'
                % (args.build_root)
            )

            return 255
        # Create a build based on the operating system given.
        create_build_kwargs = {
            'Name': args.name,
            'Version': args.build_version,
        }
        if args.operating_system:
            create_build_kwargs['OperatingSystem'] = args.operating_system
        if args.server_sdk_version:
            create_build_kwargs['ServerSdkVersion'] = args.server_sdk_version
        if args.tags:
            create_build_kwargs['Tags'] = parse_tags(args.tags)
        response = gamelift_client.create_build(**create_build_kwargs)
        build_id = response['Build']['BuildId']

        # Retrieve a set of credentials and the s3 bucket and key.
        response = gamelift_client.request_upload_credentials(BuildId=build_id)
        upload_credentials = response['UploadCredentials']
        bucket = response['StorageLocation']['Bucket']
        key = response['StorageLocation']['Key']

        # Create the S3 Client for uploading the build based on the
        # credentials returned from creating the build.
        access_key = upload_credentials['AccessKeyId']
        secret_key = upload_credentials['SecretAccessKey']
        session_token = upload_credentials['SessionToken']
        s3_client = self._session.create_client(
            's3',
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            aws_session_token=session_token,
            region_name=parsed_globals.region,
            verify=parsed_globals.verify_ssl,
        )

        s3_transfer_mgr = S3Transfer(s3_client)

        # Same name pattern and 0600 mode as tempfile.mkstemp.
        tmp = fs.named_temp_file(suffix='%s.zip' % build_id, delete=False)
        tmp.close()
        temporary_zipfile = tmp.name
        try:
            report = SkipReport()
            zip_directory(
                temporary_zipfile, args.build_root, fs=fs, report=report
            )
            fs.emit(report)
            # s3transfer opens the archive by name: checked hand-off.
            s3_transfer_mgr.upload_file(
                fs.for_native(temporary_zipfile, consumer='s3transfer'),
                bucket,
                key,
                callback=ProgressPercentage(
                    temporary_zipfile,
                    label='Uploading ' + args.build_root + ':',
                ),
            )
        finally:
            fs.remove(temporary_zipfile, missing_ok=True)

        sys.stdout.write(
            'Successfully uploaded %s to AWS GameLift\n'
            'Build ID: %s\n' % (args.build_root, build_id)
        )

        return 0


def zip_directory(zipfile_name, source_root, fs=None, report=None):
    fs = fs or get_localfs(None)
    source_root = os.path.abspath(source_root)

    def entries():
        for entry in _walk_build_root(fs, source_root, report):
            yield entry.path, os.path.relpath(entry.path, source_root)

    with fs.build_zip(
        None,
        entries=entries(),
        dest=zipfile_name,
        compression=zipfile.ZIP_DEFLATED,
    ):
        pass


def validate_directory(source_root, fs=None):
    # For Python26 on Windows, passing an empty string equates to the
    # current directory, which is not intended behavior.
    if not source_root:
        return False
    fs = fs or get_localfs(None)
    # We walk the root because we want to validate there's at least one file
    # that exists recursively from the root directory
    for _ in _walk_build_root(fs, source_root):
        return True
    return False


def _walk_build_root(fs, root, report=None):
    # os.walk's default: follow linked files, never enter linked folders.
    return fs.walk(root, report=report, default_mode=SymlinkMode.FOLLOW_FILES)


# TODO: Remove this class once available to CLI from s3transfer
# docstring.
class ProgressPercentage:
    def __init__(self, filename, label=None):
        self._filename = filename
        self._label = label
        if self._label is None:
            self._label = self._filename
        self._size = float(os.path.getsize(filename))
        self._seen_so_far = 0
        self._lock = threading.Lock()

    def __call__(self, bytes_amount):
        with self._lock:
            self._seen_so_far += bytes_amount
            if self._size > 0:
                percentage = (self._seen_so_far / self._size) * 100
                sys.stdout.write(
                    "\r%s  %s / %s  (%.2f%%)"
                    % (
                        self._label,
                        human_readable_size(self._seen_so_far),
                        human_readable_size(self._size),
                        percentage,
                    )
                )
                sys.stdout.flush()
