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
import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from awscli.customizations.amplifygen3.backend_core import seed_core


@contextlib.contextmanager
def _chdir_tmp():
    """Enter a fresh temp dir as cwd, restoring cwd before the dir is removed.

    The finally restores cwd BEFORE TemporaryDirectory deletes the dir, so the
    process is never left inside a deleted directory (which fails on Windows,
    where the cwd cannot be removed).

    Yields the cwd as the OS reports it, not tempfile's path: on macOS the temp
    dir lives under /var, a symlink to /private/var, and Path.cwd() returns the
    resolved /private/var path the code under test sees.
    """
    cwd = os.getcwd()
    with tempfile.TemporaryDirectory() as d:
        os.chdir(d)
        try:
            yield os.getcwd()
        finally:
            os.chdir(cwd)


class _FakeResponse:
    """Minimal context-manager stand-in for a urlopen 200 response."""

    def __init__(self, body_bytes):
        self._body = body_bytes

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


class TestResolveSeedPath(unittest.TestCase):
    def test_defaults_to_seed_sql_in_cwd(self):
        with _chdir_tmp() as d:
            self.assertEqual(
                seed_core.resolve_seed_path(), Path(d) / 'seed.sql'
            )

    def test_honors_file_arg(self):
        with _chdir_tmp() as d:
            self.assertEqual(
                seed_core.resolve_seed_path('data.sql'), Path(d) / 'data.sql'
            )


class TestReadSeedFile(unittest.TestCase):
    def test_reads_utf8(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'seed.sql'
            p.write_text("insert into t values ('café');", encoding='utf-8')
            self.assertEqual(
                seed_core.read_seed_file(p), "insert into t values ('café');"
            )

    def test_missing_raises_filenotfound(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(FileNotFoundError):
                seed_core.read_seed_file(Path(d) / 'nope.sql')


class TestPostSeed(unittest.TestCase):
    def test_posts_sql_payload_to_mgmt_seed(self):
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured['url'] = req.full_url
            captured['method'] = req.get_method()
            captured['data'] = req.data
            captured['headers'] = dict(req.header_items())
            return _FakeResponse(b'{"ok": true}')

        with patch('urllib.request.urlopen', side_effect=fake_urlopen):
            resp = seed_core.post_seed(
                'http://localhost:8443', 'insert into t values (1);'
            )

        self.assertEqual(resp, {"ok": True})
        self.assertEqual(captured['url'], 'http://localhost:8443/mgmt/seed')
        self.assertEqual(captured['method'], 'POST')
        self.assertEqual(
            json.loads(captured['data']), {"sql": "insert into t values (1);"}
        )
        # Header names are normalized to capitalized form by urllib.
        self.assertEqual(
            captured['headers'].get('Content-type'), 'application/json'
        )

    def test_cloud_caller_can_inject_apikey_header(self):
        """The shared POST supports the cloud path's service-key auth header."""
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured['headers'] = dict(req.header_items())
            return _FakeResponse(b'{}')

        with patch('urllib.request.urlopen', side_effect=fake_urlopen):
            seed_core.post_seed(
                'https://backend.example',
                'select 1;',
                headers={'apikey': 'secret-token'},
            )

        self.assertEqual(captured['headers'].get('Apikey'), 'secret-token')


if __name__ == '__main__':
    unittest.main()
