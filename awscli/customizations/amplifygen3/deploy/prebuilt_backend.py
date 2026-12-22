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
"""Warn when a ``--prebuilt`` upload for an app with a backend has no
backend URL in it.

A build in Amplify gets ``AMPLIFY_BACKEND_URL`` and
``AMPLIFY_BACKEND_PUBLISHABLE_KEY`` from the service, and the framework
config inlines them into the browser bundle. A local build for
``--prebuilt`` gets them only from the shell, so one built without them
ships a page that cannot reach the backend, while the deploy succeeds and
the backend's ``/health`` answers.

So once the deployment says which URL it injected, the upload is searched
for that URL's host: for a directory, exactly the files the uploader put
in the archive (its ignore rules and link handling already applied).
Only a warning: an app whose backend calls are all server code reads the
variable when it runs, so its upload need not hold the URL.
``node_modules`` is skipped (dependencies never hold the app's
URL), and so is the search when the upload is too big to read quickly or
cannot be read: then nothing is said, rather than a guess.
"""

import os
import shlex
import zipfile
import zlib
from urllib.parse import urlparse

from awscli.customizations.amplifygen3 import _localfs
from awscli.customizations.amplifygen3.base import safe_stderr_write
from awscli.customizations.amplifygen3.constants import (
    BACKEND_PUBLISHABLE_KEY_ENV,
    BACKEND_URL_ENV,
)

#: Directories never searched: dependencies, and version control.
SKIPPED_DIRS = frozenset({'node_modules', '.git'})
#: A file bigger than this is not read (a bundle file is far smaller), and
#: an upload with one cannot be called :data:`MISSING`.
MAX_FILE_BYTES = 32 * 1024 * 1024
#: Past this many bytes read, the search gives up and says nothing.
MAX_TOTAL_BYTES = 512 * 1024 * 1024

#: What reading the upload can raise: a filesystem error, a bad zip, an
#: encrypted entry (RuntimeError), an unsupported compression method
#: (NotImplementedError), or a corrupt or cut-off entry.
READ_ERRORS = (
    OSError,
    zipfile.BadZipFile,
    RuntimeError,
    NotImplementedError,
    zlib.error,
    EOFError,
)

#: :func:`holds_text`'s answers.
FOUND, MISSING, UNKNOWN = 'found', 'missing', 'unknown'


def backend_host(url):
    """The host of ``url`` (``AMPLIFY_BACKEND_URL``), or None.

    The host, not the whole URL, is what is searched for: a bundle can
    carry the URL with or without a trailing slash or a path. A URL with
    no scheme (``abc.example.com:443``) is read as a host, not a path.
    """
    if not url:
        return None
    if '://' not in url:
        url = '//' + url
    host = urlparse(url).netloc
    if not host or any(c.isspace() for c in host):
        return None
    return host


def holds_text(source_type, path, text, archived=None):
    """Whether a file of the upload contains ``text``.

    ``source_type`` is the deployment source's: ``output`` for a directory,
    whose upload is ``archived`` (:attr:`.SourceUploader.archived`: the
    ``(archive name, path read)`` pairs it wrote), or ``zip`` for the zip
    file at ``path``.

    :data:`UNKNOWN` without ``archived`` for a directory, when the upload
    could not be read, holds more than :data:`MAX_TOTAL_BYTES` to read, or
    has no match outside a file too big to read (the text could be in that
    one).
    """
    needle = text.encode('utf-8')
    try:
        if source_type == 'zip':
            return _zip_holds(path, needle)
        if source_type == 'output' and archived is not None:
            return _files_hold(archived, needle)
    except READ_ERRORS:
        return UNKNOWN
    return UNKNOWN


def _files_hold(archived, needle):
    budget = MAX_TOTAL_BYTES
    skipped_big = False
    fs = _localfs.localfs()
    for name, path in archived:
        if SKIPPED_DIRS.intersection(name.split('/')[:-1]):
            continue
        size = fs.getsize(path)
        if size > MAX_FILE_BYTES:
            skipped_big = True
            continue
        budget -= size
        if budget < 0:
            return UNKNOWN
        if needle in _localfs.read_bytes(fs, path):
            return FOUND
    return UNKNOWN if skipped_big else MISSING


def _zip_holds(path, needle):
    budget = MAX_TOTAL_BYTES
    skipped_big = False
    # The archive is opened through the file-system layer, and zipfile
    # reads it from the handle.
    fs = _localfs.localfs()
    with (
        _localfs.open_read(fs, path) as handle,
        zipfile.ZipFile(handle) as archive,
    ):
        for info in archive.infolist():
            parts = info.filename.replace('\\', '/').split('/')
            if info.is_dir() or SKIPPED_DIRS.intersection(parts[:-1]):
                continue
            if info.file_size > MAX_FILE_BYTES:
                skipped_big = True
                continue
            budget -= info.file_size
            if budget < 0:
                return UNKNOWN
            if needle in archive.read(info):
                return FOUND
    return UNKNOWN if skipped_big else MISSING


def warn_if_backend_url_missing(
    source,
    url,
    app_name,
    environment,
    branch_arn=None,
    archived=None,
):
    """Warn on stderr when the ``--prebuilt`` upload ``source`` (a
    :class:`~.source.DeploymentSource`) holds no file with the host of
    ``url``, the ``AMPLIFY_BACKEND_URL`` the deployment injected.
    ``archived`` is the uploader's list of what it put in a directory's
    upload.

    Says nothing without a URL, for a source upload, or when the search
    cannot tell, or is cut short with Ctrl-C (the deploy already
    succeeded). Returns True when it warned.
    """
    host = backend_host(url)
    if host is None or source.type not in ('output', 'zip'):
        return False
    try:
        found = holds_text(source.type, source.value, host, archived)
    except KeyboardInterrupt:
        return False
    if found != MISSING:
        return False
    if branch_arn:
        target = f'--branch-arn {shlex.quote(branch_arn)}'
    else:
        target = (
            f'--app {shlex.quote(app_name)} --env {shlex.quote(environment)}'
        )
    where = source.value.replace(os.sep, '/')
    safe_stderr_write(
        f'\nWarning: no file in {where} contains this deployment\'s '
        f'backend URL ({host}), so a page built from it cannot reach the '
        'backend. A --prebuilt upload keeps what the local build inlined, '
        f'and that build did not have {BACKEND_URL_ENV} and '
        f'{BACKEND_PUBLISHABLE_KEY_ENV} set to this environment\'s '
        'values. If only server code calls the '
        'backend, it reads them when it runs: ignore this. Otherwise set '
        'both to what these print, build again and deploy again:\n'
        f'  {BACKEND_URL_ENV}:  aws amplifygen3 backend info {target} '
        '--query BackendUrl --output text\n'
        f'  {BACKEND_PUBLISHABLE_KEY_ENV}:  aws amplifygen3 backend info '
        f'{target} --query PublishableKey --output text\n'
    )
    return True
