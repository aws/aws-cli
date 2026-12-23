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
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from botocore.exceptions import NoCredentialsError

from awscli.customizations.amplifygen3.local import _image, _registry
from awscli.customizations.amplifygen3.local import _signature as sig
from tests.unit.customizations.amplifygen3.local import signature_fixtures as f

TRUST_TEST = f.trust(f.PROFILE)
REPO = "111122223333.dkr.ecr.us-east-2.amazonaws.com/amplify-local"


def _index(version=None):
    doc = {
        "schemaVersion": 2,
        "mediaType": _registry.OCI_INDEX,
        "manifests": [],
    }
    if version:
        doc["annotations"] = {_image.VERSION_ANNOTATION: version}
    return json.dumps(doc).encode()


class _Registry(f.FakeRegistry):
    """The fixture registry, also serving image manifests by tag."""

    def __init__(self):
        super().__init__()
        self.tags = {}

    def tag(self, tag, index):
        self.tags[tag] = index
        digest = _registry.digest_of(index)
        self.add(
            digest, f.envelope(body=f.payload(digest=digest, size=len(index)))
        )
        return digest

    def manifest(self, repository, reference):
        if reference in self.tags:
            return self.tags[reference], _registry.OCI_INDEX
        return super().manifest(repository, reference)


class _Signer:
    def __init__(self, revoked=None, error=None):
        self.revoked, self.error = revoked or [], error

    def get_revocation_status(self, **kwargs):
        if self.error:
            raise self.error
        return {
            "revokedEntities": self.revoked
            if kwargs["jobArn"] in self.revoked
            else []
        }


class _Session:
    def __init__(self, client):
        self.client = client

    def create_client(self, name, region_name=None):
        return self.client


class _TagsFileTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = patch.object(
            _image, "VERIFIED_TAGS_FILE", Path(tmp.name) / "tags.json"
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class CheckTest(_TagsFileTest):
    def setUp(self):
        super().setUp()
        self.registry = _Registry()

    def _check(self, reference="current", session=None):
        return _image.check(
            self.registry,
            "amplify-local",
            reference,
            TRUST_TEST,
            session,
            now=f.NOW,
            root_der=f.root_der(),
        )

    def test_a_tag_resolves_to_the_digest_of_the_bytes_and_its_signed_version(
        self,
    ):
        digest = self.registry.tag("current", _index("0.5.0"))
        checked = self._check(session=_Session(_Signer()))
        self.assertEqual(checked, _image.Checked(digest, "0.5.0", True, None))

    def test_a_release_before_signed_names_has_no_version(self):
        self.registry.tag("0.4.0", _index())
        self.assertIsNone(self._check("0.4.0", _Session(_Signer())).version)

    def test_no_answer_from_aws_signer_is_reported_with_its_reason(self):
        self.registry.tag("current", _index("0.5.0"))
        checked = self._check(
            session=_Session(_Signer(error=NoCredentialsError()))
        )
        self.assertFalse(checked.revocation_checked)
        self.assertIn("Unable to locate credentials", checked.revocation_error)
        self.assertEqual(self._check().revocation_error, "no AWS session")

    def test_a_revoked_digest_is_refused_and_forgotten(self):
        digest = self.registry.tag("current", _index("0.5.0"))
        _image.record(REPO, "current", digest, now=1000)
        _image.record(REPO, "0.5.0", digest, now=1000)
        _image.record(REPO, "0.4.0", "sha256:" + "4" * 64, now=1000)
        with self.assertRaises(sig.Revoked):
            self._check(session=_Session(_Signer(revoked=[f.JOB])))
        doc = json.loads(_image.VERIFIED_TAGS_FILE.read_text())
        self.assertEqual(list(doc[REPO]), ["0.4.0"])

    def test_an_unsigned_image_is_refused(self):
        self.registry.tags["current"] = _index("0.5.0")
        with self.assertRaisesRegex(sig.SignatureError, "no signature"):
            self._check(session=_Session(_Signer()))

    def test_signatures_unreadable_after_the_manifest_answered_name_its_digest(
        self,
    ):
        digest = self.registry.tag("current", _index("0.5.0"))
        with patch.object(
            self.registry,
            "referrers",
            side_effect=_registry.RegistryError("HTTP 503"),
        ):
            with self.assertRaises(_image.SignaturesUnreadable) as caught:
                self._check(session=_Session(_Signer()))
        self.assertEqual(caught.exception.digest, digest)
        # Not a registry error: the caller's offline fallback must not catch it.
        self.assertNotIsInstance(caught.exception, _registry.RegistryError)

    def test_a_missing_tag_is_not_found(self):
        with self.assertRaises(_registry.NotFound):
            self._check("0.9.9")


class TrustTest(unittest.TestCase):
    RELEASED = _image.PUBLIC_IMAGE_REPOSITORY.split("/", 1)

    def test_the_release_trusts_the_publishing_profile_alone(self):
        trusts = _image.trusts_for(*self.RELEASED)
        self.assertTrue(trusts(f.RELEASE_PROFILE))
        # Another profile in the publishing account is not trusted.
        self.assertFalse(trusts(f.RELEASE_PROFILE[:-4] + "Xxxx"))
        self.assertTrue(_image.is_released(*self.RELEASED))

    def test_ecr_public_trusts_the_publishing_profile_alone(self):
        trusts = _image.trusts_for(_registry.PUBLIC_REGISTRY, "k2e6k2x7/local")
        self.assertTrue(trusts(f.RELEASE_PROFILE))
        self.assertFalse(
            trusts(
                "arn:aws:signer:us-east-1:111122223333:/signing-profiles/P_1"
            )
        )

    def test_a_stack_repository_trusts_its_own_account_and_region(self):
        trusts = _image.trusts_for(
            "111122223333.dkr.ecr.us-east-1.amazonaws.com", "amplify-local-me"
        )
        self.assertTrue(
            trusts(
                "arn:aws:signer:us-east-1:111122223333:/signing-profiles/P_1"
            )
        )
        self.assertFalse(
            trusts(
                "arn:aws:signer:us-east-2:111122223333:/signing-profiles/P_1"
            )
        )
        self.assertFalse(trusts(f.RELEASE_PROFILE))
        self.assertFalse(
            _image.is_released(
                "111122223333.dkr.ecr.us-east-1.amazonaws.com", "amplify-local"
            )
        )

    def test_no_rule_outside_amazon_ecr(self):
        self.assertIsNone(
            _image.trusts_for("registry.example.com", "amplify-local")
        )

    def test_versions(self):
        for good in ("0.4.0", "1.0.0-rc.1", "v2"):
            self.assertTrue(_image.is_version(good), good)
        for bad in (
            "current",
            "Current",
            "mailpit-0.5.0",
            "mailpit-current",
            "latest-arm64",
            "-1",
            "a b",
            "sha256:ab",
            "",
        ):
            self.assertFalse(_image.is_version(bad), bad)


class VerifiedTagsTest(_TagsFileTest):
    DIGEST = "sha256:" + "a" * 64
    NOW = 10_000_000

    def _cached(self, tag="current", exists=lambda ref: True, **kwargs):
        return _image.cached(tag, exists, now=self.NOW, **kwargs)

    def test_a_tag_runs_its_own_digest_within_the_offline_window(self):
        _image.record(REPO, "current", self.DIGEST, now=self.NOW - 3600)
        self.assertEqual(
            self._cached(repository_uri=REPO), (f"{REPO}@{self.DIGEST}", 3600)
        )

    def test_not_after_the_offline_window(self):
        _image.record(
            REPO,
            "current",
            self.DIGEST,
            now=self.NOW - _image.OFFLINE_MAX_AGE_SECS - 1,
        )
        self.assertIsNone(self._cached(repository_uri=REPO))
        _image.record(
            REPO,
            "current",
            self.DIGEST,
            now=self.NOW - _image.OFFLINE_MAX_AGE_SECS,
        )
        self.assertIsNotNone(self._cached(repository_uri=REPO))

    def test_a_tag_never_runs_another_tags_digest(self):
        _image.record(REPO, "0.4.0", self.DIGEST, now=self.NOW)
        self.assertIsNone(self._cached("current", repository_uri=REPO))
        self.assertIsNone(self._cached("0.3.0", repository_uri=REPO))

    def test_only_an_image_the_store_still_has(self):
        _image.record(REPO, "current", self.DIGEST, now=self.NOW)
        self.assertIsNone(
            self._cached(repository_uri=REPO, exists=lambda ref: False)
        )

    def test_another_repository_is_not_used(self):
        _image.record(
            "111122223333.dkr.ecr.us-east-1.amazonaws.com/amplify-local-me",
            "current",
            self.DIGEST,
            now=self.NOW,
        )
        self.assertIsNone(self._cached(repository_uri=REPO))

    def test_the_release_is_found_only_under_its_own_repository(self):
        public = _image.PUBLIC_IMAGE_REPOSITORY
        # Another repository with the same digest.
        other = "111122223333.dkr.ecr.us-east-2.amazonaws.com/amplify-local"
        _image.record(other, "current", self.DIGEST, now=self.NOW)
        self.assertIsNone(self._cached(repository_uri=public))
        _image.record(public, "current", self.DIGEST, now=self.NOW - 60)
        self.assertEqual(
            self._cached(repository_uri=public),
            (f"{public}@{self.DIGEST}", 60),
        )
        self.assertEqual(
            self._cached(repository_uri=other),
            (f"{other}@{self.DIGEST}", 0),
        )

    def test_a_future_or_malformed_record_is_not_used(self):
        _image.VERIFIED_TAGS_FILE.write_text(
            json.dumps(
                {
                    REPO: {
                        "current": {
                            "digest": self.DIGEST,
                            "verified_at": self.NOW + 60,
                        },
                        "0.4.0": {
                            "digest": self.DIGEST,
                            "verified_at": "yesterday",
                        },
                        "0.3.0": {"digest": 1, "verified_at": self.NOW},
                        "0.2.0": "sha256:ab",
                    }
                }
            )
        )
        for tag in ("current", "0.4.0", "0.3.0", "0.2.0"):
            self.assertIsNone(self._cached(tag, repository_uri=REPO), tag)

    def test_an_unreadable_file_is_empty(self):
        _image.VERIFIED_TAGS_FILE.write_text("{not json")
        self.assertIsNone(self._cached(repository_uri=REPO))
        _image.record(REPO, "current", self.DIGEST, now=self.NOW)
        self.assertIsNotNone(self._cached(repository_uri=REPO))

    def test_forget_drops_every_tag_naming_the_digest(self):
        other = "sha256:" + "b" * 64
        _image.record(REPO, "current", self.DIGEST, now=self.NOW)
        _image.record(REPO, "0.5.0", self.DIGEST, now=self.NOW)
        _image.record(REPO, "0.4.0", other, now=self.NOW)
        _image.forget(self.DIGEST)
        self.assertIsNone(self._cached("current", repository_uri=REPO))
        self.assertIsNone(self._cached("0.5.0", repository_uri=REPO))
        self.assertIsNotNone(self._cached("0.4.0", repository_uri=REPO))

    def test_the_file_is_replaced_whole(self):
        _image.record(REPO, "current", self.DIGEST, now=self.NOW)
        directory = _image.VERIFIED_TAGS_FILE.parent
        self.assertEqual(
            [p.name for p in directory.iterdir()],
            [_image.VERIFIED_TAGS_FILE.name],
        )
        with patch.object(
            _image, "VERIFIED_TAGS_FILE", directory / "missing" / "tags.json"
        ):
            _image.record(REPO, "current", self.DIGEST, now=self.NOW)
            self.assertIsNotNone(self._cached(repository_uri=REPO))


class TestRecordedVersion(_TagsFileTest):
    """A verified digest is recorded with the release version its index names."""

    DIGEST = "sha256:" + "e" * 64

    def test_the_version_is_recorded_and_read_back_by_digest(self):
        _image.record(REPO, "current", self.DIGEST, now=1000, version="0.14.0")
        self.assertEqual(
            _image.recorded_version(f"{REPO}@{self.DIGEST}"), "0.14.0"
        )

    def test_a_record_with_no_version_names_none(self):
        _image.record(REPO, "current", self.DIGEST, now=1000)
        self.assertIsNone(_image.recorded_version(f"{REPO}@{self.DIGEST}"))
        self.assertIsNone(
            _image.recorded_version(f"{REPO}@sha256:" + "f" * 64)
        )
        self.assertIsNone(_image.recorded_version(f"{REPO}:current"))
