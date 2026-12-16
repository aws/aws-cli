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
"""End-to-end tests for ``aws amplifygen3 var`` (environment variables).

Covers the single-variable lifecycle (set -> get -> list -> unset), the
bulk upload/download round-trip through a dotenv file, and secret masking.
Marked ``baseline`` and gated by the package conftest
(``AMPLIFYGEN3_BASELINE_TESTS=1``, which the release pipeline sets, or
``AMPLIFYGEN3_INTEG_TESTS=1``); requires credentials. The app under test
is the session-shared app (created/deleted once by the ``shared_app``
fixture). The target environment defaults to ``preview`` and can be
overridden with ``AMPLIFYGEN3_TEST_ENV``.
"""

import json
import os
import tempfile
import uuid

import pytest

from awscli.customizations.amplifygen3.exit_codes import (
    SERVICE_NOT_FOUND_RC,
)
from awscli.testutils import aws, unittest
from tests.integration.customizations.amplifygen3.service_utils import (
    cleanup,
    service_env,
)


def _random_key():
    # EnvVarKey must be a valid identifier; start with a letter and keep
    # to uppercase letters/digits/underscore.
    return f'INTEG_{uuid.uuid4().hex[:8].upper()}'


#: ``var.masking.MASK_TOKEN``. Duplicated rather than imported: these tests
#: treat the CLI as a black box, so a changed token should fail here.
MASK_TOKEN = '******'


@pytest.mark.baseline
@pytest.mark.usefixtures('use_shared_app')
class TestVarLifecycle(unittest.TestCase):
    """set -> get -> list -> unset, plus upload/download and masking."""

    def setUp(self):
        self.app = self.shared_app_name
        self.env_name = os.environ.get('AMPLIFYGEN3_TEST_ENV', 'preview')
        self.svc_env = service_env()

    def _base(self):
        return f'--app {self.app} --env {self.env_name}'

    def _unset(self, key):
        # Retries while throttled; tolerates a key that was never set (and a
        # key the test already unset in its body).
        cleanup(
            self.svc_env,
            f'amplifygen3 var unset {key} {self._base()}',
            f"variable '{key}'",
        )

    def _get_var(self, key):
        """``var get`` for one key, parsed.

        A bare ``{'Key', 'Value', 'Type'}`` with no envelope, unlike
        ``var list`` which nests under ``Variables``.
        """
        p = aws(
            f'amplifygen3 var get {key} {self._base()} --output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        return json.loads(p.stdout)

    def _list_vars(self):
        """``var list`` as a ``{key: entry}`` mapping."""
        p = aws(
            f'amplifygen3 var list {self._base()} --output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)
        return {v['Key']: v for v in json.loads(p.stdout)['Variables']}

    def test_set_get_list_unset(self):
        key = _random_key()
        value = 'integ-value-123'
        self.addCleanup(self._unset, key)

        # set
        p = aws(
            f'amplifygen3 var set {key} {value} {self._base()}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        # get -- the value is retrievable, under the field that carries it
        entry = self._get_var(key)
        self.assertEqual(entry['Key'], key)
        self.assertEqual(entry['Value'], value)

        # list -- the key appears
        self.assertIn(key, self._list_vars())

        # unset -- removal succeeds
        p = aws(
            f'amplifygen3 var unset {key} {self._base()}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        # get after unset -- key is gone, reported as not-found
        p = aws(
            f'amplifygen3 var get {key} {self._base()}', env_vars=self.svc_env
        )
        self.assertEqual(p.rc, SERVICE_NOT_FOUND_RC, p.stderr)

    def test_unset_of_a_missing_key_is_side_effect_free(self):
        """Unsetting a key that was never set leaves the environment alone.

        This is the documented guarantee: the wire DELETE is idempotent and
        side-effect-free on the failure path. The exit code is deliberately
        not pinned here -- whether a missing key surfaces as a success or a
        not-found depends on whether the service 404s a DELETE, and the
        suite's own cleanup helper is written to tolerate either. What must
        hold regardless is that nothing else in the environment changed.
        """
        before = aws(
            f'amplifygen3 var list {self._base()} --output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(before.rc, 0, before.stderr)

        aws(
            f'amplifygen3 var unset {_random_key()} {self._base()}',
            env_vars=self.svc_env,
        )

        after = aws(
            f'amplifygen3 var list {self._base()} --output json',
            env_vars=self.svc_env,
        )
        self.assertEqual(after.rc, 0, after.stderr)
        self.assertEqual(json.loads(before.stdout), json.loads(after.stdout))

    def test_upload_download_roundtrip(self):
        key = _random_key()
        value = 'from-dotenv-456'
        self.addCleanup(self._unset, key)

        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, 'upload.env')
            with open(src, 'w') as f:
                f.write(f'{key}={value}\n')

            # upload the dotenv file. --secrets '' means "no secret keys"
            # and skips the interactive selection (which aborts in CI).
            p = aws(
                f"amplifygen3 var upload {src} --secrets '' {self._base()}",
                env_vars=self.svc_env,
            )
            self.assertEqual(p.rc, 0, p.stderr)

            # download into a fresh file and confirm the pair round-trips
            dst = os.path.join(tmp, 'download.env')
            p = aws(
                f'amplifygen3 var download {dst} {self._base()}',
                env_vars=self.svc_env,
            )
            self.assertEqual(p.rc, 0, p.stderr)
            with open(dst) as f:
                downloaded = f.read()
            self.assertIn(key, downloaded)
            self.assertIn(value, downloaded)

    def test_secret_value_is_masked(self):
        """A secret is stored and reads back as the mask token.

        Positively as well as negatively: checking only that the plaintext is
        absent would also pass if the set had stored nothing. ``Type`` travels
        alongside ``Value`` so a caller can tell a masked secret from a literal
        ``******`` (``var/masking.py``), so both are pinned.
        """
        key = _random_key()
        secret = 'super-secret-789'
        self.addCleanup(self._unset, key)

        # --secret reads the value from stdin (no-echo prompt / pipe).
        p = aws(
            f'amplifygen3 var set {key} --secret {self._base()}',
            env_vars=self.svc_env,
            input_data=f'{secret}\n'.encode(),
        )
        self.assertEqual(p.rc, 0, p.stderr)

        entry = self._get_var(key)
        self.assertEqual(entry['Type'], 'SENSITIVE')
        self.assertEqual(entry['Value'], MASK_TOKEN)
        self.assertNotIn(secret, json.dumps(entry))

        # The human view prints the value alone, so for a secret it is
        # exactly the mask token.
        p = aws(
            f'amplifygen3 var get {key} {self._base()}', env_vars=self.svc_env
        )
        self.assertEqual(p.rc, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), MASK_TOKEN)

        listed = self._list_vars()
        self.assertEqual(listed[key]['Value'], MASK_TOKEN)
        self.assertEqual(listed[key]['Type'], 'SENSITIVE')
        self.assertNotIn(secret, json.dumps(listed))

    def test_set_overwrites_existing_value(self):
        key = _random_key()
        self.addCleanup(self._unset, key)

        p = aws(
            f'amplifygen3 var set {key} first-value {self._base()}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        # setting the same key again replaces the value rather than
        # creating a duplicate
        p = aws(
            f'amplifygen3 var set {key} second-value {self._base()}',
            env_vars=self.svc_env,
        )
        self.assertEqual(p.rc, 0, p.stderr)

        self.assertEqual(self._get_var(key)['Value'], 'second-value')

    def test_upload_marks_selected_key_secret(self):
        secret_key = _random_key()
        plain_key = _random_key()
        secret_val = 'bulk-secret-abc'
        plain_val = 'bulk-plain-def'
        self.addCleanup(self._unset, secret_key)
        self.addCleanup(self._unset, plain_key)

        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, 'upload.env')
            with open(src, 'w') as f:
                f.write(f'{secret_key}={secret_val}\n')
                f.write(f'{plain_key}={plain_val}\n')

            # mark only secret_key as a Secret via the --secrets selector
            p = aws(
                f'amplifygen3 var upload {src} --secrets {secret_key} '
                f'{self._base()}',
                env_vars=self.svc_env,
            )
            self.assertEqual(p.rc, 0, p.stderr)

        # Both keys must be present: asserting only that secret_val is
        # absent would also pass if upload dropped secret_key entirely.
        listed = self._list_vars()
        self.assertEqual(listed[plain_key]['Value'], plain_val)
        self.assertEqual(listed[secret_key]['Type'], 'SENSITIVE')
        self.assertEqual(listed[secret_key]['Value'], MASK_TOKEN)
        self.assertNotIn(secret_val, json.dumps(listed))

    def test_reuploading_a_downloaded_secret_keeps_it(self):
        """Round-tripping a secret through a file leaves it a secret.

        ``download`` is lossy: it writes a secret as ``KEY=``. ``upload``
        reads an empty value for a variable that is already a secret as
        "keep the stored value", names the key, and sends nothing for it
        (``var/upload.py``). Only the key's own line is re-uploaded, so
        the shared environment's other variables are not rewritten.
        """
        key = _random_key()
        self.addCleanup(self._unset, key)

        p = aws(
            f'amplifygen3 var set {key} --secret {self._base()}',
            env_vars=self.svc_env,
            input_data=b'round-trip-secret\n',
        )
        self.assertEqual(p.rc, 0, p.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'roundtrip.env')
            p = aws(
                f'amplifygen3 var download {path} {self._base()}',
                env_vars=self.svc_env,
            )
            self.assertEqual(p.rc, 0, p.stderr)
            with open(path) as f:
                line = next(ln for ln in f if ln.startswith(f'{key}='))
            self.assertEqual(line, f'{key}=\n')
            reupload = os.path.join(tmp, 'reupload.env')
            with open(reupload, 'w') as f:
                f.write(line)

            p = aws(
                f"amplifygen3 var upload {reupload} --secrets '' "
                f'{self._base()}',
                env_vars=self.svc_env,
            )
            self.assertEqual(p.rc, 0, p.stderr)
            self.assertIn('Keeping these secrets unchanged', p.stderr)
            self.assertIn(key, p.stderr)

        self.assertEqual(self._get_var(key)['Type'], 'SENSITIVE')

    def test_download_masks_secret_value(self):
        """A downloaded file carries the secret's Key with an empty value.

        Unlike ``get``/``list``, download writes ``KEY=`` rather than the mask
        token, so the file is safe to keep and re-upload (``var/download.py``).
        Asserting the line is present separates "empty on purpose" from "never
        written" -- the absence check alone passes on an empty download.
        """
        key = _random_key()
        secret = 'download-secret-xyz'
        self.addCleanup(self._unset, key)

        p = aws(
            f'amplifygen3 var set {key} --secret {self._base()}',
            env_vars=self.svc_env,
            input_data=f'{secret}\n'.encode(),
        )
        self.assertEqual(p.rc, 0, p.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            dst = os.path.join(tmp, 'download.env')
            p = aws(
                f'amplifygen3 var download {dst} {self._base()}',
                env_vars=self.svc_env,
            )
            self.assertEqual(p.rc, 0, p.stderr)
            with open(dst) as f:
                downloaded = f.read()
        # the Key is exported, with an empty value ...
        self.assertIn(f'{key}=\n', downloaded)
        # ... and the plaintext secret is nowhere in the file
        self.assertNotIn(secret, downloaded)
