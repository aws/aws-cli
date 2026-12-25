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
import io
import json
import os
import tempfile
import unittest
import urllib.error
from email.message import Message
from unittest.mock import patch

from awscli.customizations.amplifygen3.backend_core.error_kinds import (
    exit_code_for_kind,
)
from awscli.customizations.amplifygen3.local import seed as seed_mod
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)


def _http_error(code, content_type, body_bytes):
    """Build a urllib HTTPError whose .read()/.headers behave like a real one."""
    hdrs = Message()
    hdrs['content-type'] = content_type
    return urllib.error.HTTPError(
        'http://localhost:8443/mgmt/seed',
        code,
        'err',
        hdrs,
        io.BytesIO(body_bytes),
    )


class Args:
    def __init__(self, **kwargs):
        self.file = kwargs.get('file')


class TestLocalSeed(unittest.TestCase):
    def setUp(self):
        # JSON mode keeps output deterministic and off the TTY path.
        self.out = Output(json_mode=True)

    @contextlib.contextmanager
    def _run_in(self):
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmpdir:
            os.chdir(tmpdir)
            try:
                yield tmpdir
            finally:
                # Restore cwd BEFORE TemporaryDirectory removes the dir, so
                # the process is never left inside a deleted directory (which
                # fails on Windows, where the cwd can't be removed).
                os.chdir(cwd)

    def _write(self, d, name, content):
        with open(os.path.join(d, name), 'w') as f:
            f.write(content)

    def _run_expecting_error(self, args):
        """Run cmd_seed, expect an error exit, and return the emitted error dict.

        In json_mode Output.error writes the structured payload to stderr before
        raising, so capturing stderr lets a test assert on the error *kind* --
        not just the exit code -- and thus tell the error branches apart.
        """
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(LocalCommandExit) as ctx:
                seed_mod.cmd_seed(args, self.out)
        error = json.loads(stderr.getvalue())["error"]
        self.assertEqual(ctx.exception.code, exit_code_for_kind(error["kind"]))
        return error

    def test_missing_seed_file_errors(self):
        with self._run_in() as d:
            err = self._run_expecting_error(Args())
            self.assertEqual(err["kind"], "seed_not_found")

    def test_empty_seed_file_is_noop(self):
        with self._run_in() as d:
            self._write(d, 'seed.sql', '   \n')
            # Empty file: no endpoint resolution, no HTTP call.
            with patch.object(seed_mod.seed_core, 'post_seed') as posted:
                seed_mod.cmd_seed(Args(), self.out)
            posted.assert_not_called()

    def test_applies_seed_to_local(self):
        with self._run_in() as d:
            self._write(d, 'seed.sql', "insert into t values (1);")
            posted = []
            with (
                patch.object(
                    seed_mod._config,
                    'load_config',
                    return_value={
                        'local': {'endpoint': 'http://localhost:8443'}
                    },
                ),
                patch.object(
                    seed_mod.seed_core,
                    'post_seed',
                    side_effect=lambda url, sql: (
                        posted.append((url, sql)) or {}
                    ),
                ),
            ):
                seed_mod.cmd_seed(Args(), self.out)
            self.assertEqual(
                posted,
                [('http://localhost:8443', "insert into t values (1);")],
            )

    def test_custom_file_flag(self):
        with self._run_in() as d:
            self._write(d, 'data.sql', "insert into t values (2);")
            posted = []
            with (
                patch.object(
                    seed_mod._config,
                    'load_config',
                    return_value={
                        'local': {'endpoint': 'http://localhost:8443'}
                    },
                ),
                patch.object(
                    seed_mod.seed_core,
                    'post_seed',
                    side_effect=lambda url, sql: posted.append(sql) or {},
                ),
            ):
                seed_mod.cmd_seed(Args(file='data.sql'), self.out)
            self.assertEqual(posted, ["insert into t values (2);"])

    def test_no_local_stack_errors(self):
        with self._run_in() as d:
            self._write(d, 'seed.sql', "insert into t values (1);")
            with patch.object(
                seed_mod._config, 'load_config', return_value={}
            ):
                err = self._run_expecting_error(Args())
            self.assertEqual(err["kind"], "not_running")

    def test_malformed_config_shapes_error_cleanly(self):
        # A non-dict top level, or an explicit "local": null, must yield the
        # structured "not_running" error rather than an AttributeError.
        with self._run_in() as d:
            self._write(d, 'seed.sql', "insert into t values (1);")
            for cfg in ([], {'local': None}, 'nope'):
                with patch.object(
                    seed_mod._config, 'load_config', return_value=cfg
                ):
                    err = self._run_expecting_error(Args())
                self.assertEqual(err["kind"], "not_running")

    def test_http_error_surfaces_structured(self):
        with self._run_in() as d:
            self._write(d, 'seed.sql', "insert into t values (1);")
            with (
                patch.object(
                    seed_mod._config,
                    'load_config',
                    return_value={
                        'local': {'endpoint': 'http://localhost:8443'}
                    },
                ),
                patch.object(
                    seed_mod.seed_core,
                    'post_seed',
                    side_effect=_http_error(
                        500, 'application/json', b'{"error": "bad sql"}'
                    ),
                ),
            ):
                err = self._run_expecting_error(Args())
            # The HTTP branch fired (not connection/seed_error) and surfaced the
            # server's message from the JSON body.
            self.assertEqual(err["kind"], "http_500")
            self.assertEqual(err["message"], "bad sql")

    def test_connection_error_surfaces_structured(self):
        with self._run_in() as d:
            self._write(d, 'seed.sql', "insert into t values (1);")
            with (
                patch.object(
                    seed_mod._config,
                    'load_config',
                    return_value={
                        'local': {'endpoint': 'http://localhost:8443'}
                    },
                ),
                patch.object(
                    seed_mod.seed_core,
                    'post_seed',
                    side_effect=urllib.error.URLError('refused'),
                ),
            ):
                err = self._run_expecting_error(Args())
            self.assertEqual(err["kind"], "connection_error")

    def test_read_oserror_routes_to_error(self):
        # A non-FileNotFound read failure (e.g. permission denied) must route to
        # the "read_error" branch, distinct from the "seed_not_found" branch that
        # FileNotFoundError takes. No endpoint resolution / HTTP call should occur.
        with self._run_in() as d:
            self._write(d, 'seed.sql', "insert into t values (1);")
            with (
                patch.object(
                    seed_mod.seed_core,
                    'read_seed_file',
                    side_effect=PermissionError('denied'),
                ),
                patch.object(seed_mod.seed_core, 'post_seed') as posted,
            ):
                err = self._run_expecting_error(Args())
            self.assertEqual(err["kind"], "read_error")
            posted.assert_not_called()

    def test_post_seed_malformed_json_body_routes_to_error(self):
        # A 200 /mgmt/seed response with a malformed/empty JSON body makes
        # post_seed raise ValueError; that must surface as the "seed_error"
        # branch rather than escape as a raw traceback.
        with self._run_in() as d:
            self._write(d, 'seed.sql', "insert into t values (1);")
            with (
                patch.object(
                    seed_mod._config,
                    'load_config',
                    return_value={
                        'local': {'endpoint': 'http://localhost:8443'}
                    },
                ),
                patch.object(
                    seed_mod.seed_core,
                    'post_seed',
                    side_effect=ValueError('no json'),
                ),
            ):
                err = self._run_expecting_error(Args())
            self.assertEqual(err["kind"], "seed_error")


if __name__ == '__main__':
    unittest.main()
