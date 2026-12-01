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
import unittest
from datetime import datetime, timezone

from awscrt.crypto import ECType
from botocore.exceptions import ClientError, NoCredentialsError

from awscli.customizations.amplifygen3.local import _registry
from awscli.customizations.amplifygen3.local import _signature as sig
from tests.unit.customizations.amplifygen3.local import signature_fixtures as f

AWS_ROOT = sig._pem_to_der(sig.AWS_SIGNER_ROOT_PEM)
TRUST_TEST = f.trust(f.PROFILE)


def _verify(
    envelope=f.ENVELOPE,
    digest=f.TARGET_DIGEST,
    size=len(f.TARGET_INDEX),
    media_type=f.TARGET_MEDIA_TYPE,
    trusts=TRUST_TEST,
    now=f.NOW,
    root=None,
):
    return sig.verify_envelope(
        envelope, digest, size, media_type, trusts, now, root or f.root_der()
    )


def _edit(envelope, **members):
    jws = json.loads(envelope)
    jws.update(members)
    return json.dumps(jws).encode()


def _flip(text, at=10):
    """`text` (base64url) with one character changed."""
    return text[:at] + ("A" if text[at] != "A" else "B") + text[at + 1 :]


class _Client:
    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.calls = (
            answer or {"revokedEntities": []},
            error,
            [],
        )

    def get_revocation_status(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.answer


class _Session:
    def __init__(self, client):
        self.client, self.regions = client, []

    def create_client(self, service, region_name):
        assert service == "signer"
        self.regions.append(region_name)
        return self.client


class EnvelopeTest(unittest.TestCase):
    """`verify_envelope` on a signature shaped like AWS Signer's, and the
    envelopes it refuses."""

    def test_the_pin_is_one_profile_s_sha256(self):
        self.assertRegex(sig.TRUSTED_SIGNING_PROFILE_SHA256, r"^[0-9a-f]{64}$")
        trusts = sig.trust_profile_sha256(sig.profile_sha256(f.PROFILE))
        self.assertTrue(trusts(f.PROFILE))
        # Another profile of the same name, in another account, does not match.
        name = f.PROFILE.split(":/signing-profiles/", 1)[1]
        self.assertFalse(
            trusts(
                f"arn:aws:signer:us-east-2:123456789012:/signing-profiles/{name}"
            )
        )

    def test_still_verifies_after_its_signing_certificate_expires(self):
        # Certificates are checked at the signing time; only the signature's
        # own expiry (2038) bounds `now`.
        _verify(now=datetime(2030, 1, 1, tzinfo=timezone.utc))

    def test_refused_once_the_signature_expires(self):
        with self.assertRaisesRegex(sig.SignatureError, "expired"):
            _verify(now=datetime(2038, 2, 3, tzinfo=timezone.utc))

    def test_refused_for_another_digest_size_or_media_type(self):
        for kwargs in (
            {"digest": "sha256:" + "0" * 64},
            {"size": len(f.TARGET_INDEX) + 1},
            {"media_type": _registry.DOCKER_LIST},
        ):
            with (
                self.subTest(**kwargs),
                self.assertRaisesRegex(sig.SignatureError, "not sha256:"),
            ):
                _verify(**kwargs)

    def test_refused_from_an_untrusted_profile(self):
        with self.assertRaisesRegex(sig.SignatureError, "not trusted"):
            _verify(trusts=f.trust(f.RELEASE_PROFILE))

    def test_refused_under_the_aws_signer_root(self):
        # The generated chain ends at its own root, not AWS Signer's.
        with self.assertRaisesRegex(sig.SignatureError, "AWS Signer root"):
            _verify(root=AWS_ROOT)

    def test_refused_when_the_payload_is_tampered_with(self):
        jws = json.loads(f.ENVELOPE)
        body = f.decode(jws["payload"])
        body["targetArtifact"]["digest"] = "sha256:" + "1" * 64
        with self.assertRaisesRegex(sig.SignatureError, "does not verify"):
            _verify(
                _edit(
                    f.ENVELOPE,
                    payload=f.b64url(json.dumps(body).encode()),
                ),
                digest="sha256:" + "1" * 64,
            )

    def test_refused_when_the_signature_is_tampered_with(self):
        jws = json.loads(f.ENVELOPE)
        with self.assertRaisesRegex(sig.SignatureError, "does not verify"):
            _verify(_edit(f.ENVELOPE, signature=_flip(jws["signature"])))

    def test_refused_when_the_protected_header_is_tampered_with(self):
        jws = json.loads(f.ENVELOPE)
        header = f.decode(jws["protected"])
        header[sig.SIGNING_JOB] = header[sig.SIGNING_JOB][:-1] + "0"
        with self.assertRaisesRegex(sig.SignatureError, "does not verify"):
            _verify(
                _edit(
                    f.ENVELOPE,
                    protected=f.b64url(json.dumps(header).encode()),
                )
            )

    def test_refused_with_a_reordered_or_truncated_chain(self):
        x5c = json.loads(f.ENVELOPE)["header"]["x5c"]
        for name, chain in (
            ("reordered", [x5c[1], x5c[0], x5c[2]]),
            ("no root", x5c[:2]),
            ("no CA", [x5c[0], x5c[2]]),
            ("leaf only", x5c[:1]),
            ("root first", x5c[::-1]),
        ):
            with self.subTest(name), self.assertRaises(sig.SignatureError):
                _verify(_edit(f.ENVELOPE, header={"x5c": chain}))

    def test_refused_with_an_unknown_unprotected_header_or_jws_member(self):
        x5c = json.loads(f.ENVELOPE)["header"]["x5c"]
        with self.assertRaisesRegex(sig.SignatureError, "unknown unprotected"):
            _verify(
                _edit(
                    f.ENVELOPE,
                    header={"x5c": x5c, "io.cncf.notary.timestamp": "x"},
                )
            )
        with self.assertRaisesRegex(sig.SignatureError, "unexpected members"):
            _verify(_edit(f.ENVELOPE, signatures=[]))

    def test_refused_when_unreadable(self):
        for envelope in (
            b"not json",
            b"{}",
            _edit(f.ENVELOPE, header={"x5c": ["%%%"]}),
            _edit(f.ENVELOPE, protected="e30"),
        ):
            with (
                self.subTest(envelope=envelope[:20]),
                self.assertRaises(sig.SignatureError),
            ):
                _verify(envelope)


class RevocationTest(unittest.TestCase):
    def test_asks_aws_signer_what_the_plugin_asks(self):
        client = _Client()
        session = _Session(client)
        signature = _verify()
        self.assertEqual(sig.signer_revocation(session)(signature), [])
        # The profile's Region.
        self.assertEqual(session.regions, ["us-east-2"])
        self.assertEqual(
            client.calls,
            [
                {
                    "signatureTimestamp": f.SIGNING_DT,
                    "platformId": "Notation-OCI-SHA384-ECDSA",
                    "profileVersionArn": f.PROFILE_VERSION,
                    "jobArn": f.JOB,
                    "certificateHashes": signature.certificate_hashes,
                }
            ],
        )

    def test_returns_the_revoked_entities(self):
        client = _Client({"revokedEntities": [f.JOB]})
        self.assertEqual(
            sig.signer_revocation(_Session(client))(_verify()), [f.JOB]
        )

    def test_no_answer_is_unavailable_not_a_verdict(self):
        denied = ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "no"}},
            "GetRevocationStatus",
        )
        for error in (NoCredentialsError(), denied, OSError("unreachable")):
            with (
                self.subTest(error=type(error).__name__),
                self.assertRaises(sig.RevocationUnavailable),
            ):
                sig.signer_revocation(_Session(_Client(error=error)))(
                    _verify()
                )

    def test_an_unexpected_error_is_not_taken_for_no_answer(self):
        with self.assertRaises(KeyError):
            sig.signer_revocation(_Session(_Client(error=KeyError("bug"))))(
                _verify()
            )


class GeneratedChainTest(unittest.TestCase):
    """A chain and signature shaped like AWS Signer's, broken one property at a time."""

    def _refused(self, pattern, envelope, **kwargs):
        with self.assertRaisesRegex(sig.SignatureError, pattern):
            _verify(envelope, **kwargs)

    def _certs(self, **kwargs):
        return f.envelope(certs=f.chain(**kwargs))

    def test_the_baseline_verifies(self):
        signature = _verify(f.envelope())
        self.assertEqual(
            (signature.profile_version, signature.job, signature.signing_time),
            (f.PROFILE_VERSION, f.JOB, f.SIGNING_DT),
        )
        self.assertEqual(len(signature.certificate_hashes), 3)
        self.assertEqual(
            signature.certificate_hashes[2][:96],
            signature.certificate_hashes[2][96:],
        )

    def test_leaf_extended_key_usage(self):
        for eku in (f.SERVER_AUTH, f.ANY_EKU):
            with self.subTest(eku=eku):
                leaf = {
                    "extensions": [
                        f.basic_constraints(False, critical=False),
                        f.key_usage({f.KU_DIGITAL_SIGNATURE}),
                        f.extended_key_usage([f.CODE_SIGNING, eku]),
                    ]
                }
                self._refused("not for code signing", self._certs(leaf=leaf))
        no_eku = {"extensions": [f.key_usage({f.KU_DIGITAL_SIGNATURE})]}
        _verify(self._certs(leaf=no_eku))

    def test_leaf_key_usage(self):
        for name, ext in (
            (
                "keyCertSign",
                f.key_usage({f.KU_DIGITAL_SIGNATURE, f.KU_KEY_CERT_SIGN}),
            ),
            ("no digitalSignature", f.key_usage({f.KU_NON_REPUDIATION})),
            (
                "not critical",
                f.key_usage({f.KU_DIGITAL_SIGNATURE}, critical=False),
            ),
        ):
            with self.subTest(name):
                self._refused(
                    "key usage", self._certs(leaf={"extensions": [ext]})
                )
        self._refused(
            "key usage",
            self._certs(
                leaf={"extensions": [f.extended_key_usage([f.CODE_SIGNING])]}
            ),
        )
        # As notation: nonRepudiation beside digitalSignature is a signing key.
        _verify(
            self._certs(
                leaf={
                    "extensions": [
                        f.key_usage(
                            {f.KU_DIGITAL_SIGNATURE, f.KU_NON_REPUDIATION}
                        )
                    ]
                }
            )
        )

    def test_leaf_is_not_a_ca(self):
        leaf = {
            "extensions": [
                f.basic_constraints(True),
                f.key_usage({f.KU_DIGITAL_SIGNATURE}),
            ]
        }
        self._refused("is a CA", self._certs(leaf=leaf))

    def test_leaf_key_is_p384(self):
        self._refused(
            "not P-384", f.envelope(certs=f.chain(leaf_curve=ECType.P_256))
        )

    def test_ca_basic_constraints(self):
        ku = f.key_usage({f.KU_KEY_CERT_SIGN})
        for name, ca in (
            ("absent", {"extensions": [ku]}),
            ("cA false", {"extensions": [f.basic_constraints(False), ku]}),
        ):
            with self.subTest(name):
                self._refused("not a CA", self._certs(ca=ca))

    def test_ca_key_usage(self):
        for name, ext in (
            (
                "no keyCertSign",
                f.key_usage({f.KU_DIGITAL_SIGNATURE, f.KU_CRL_SIGN}),
            ),
            (
                "not critical",
                f.key_usage({f.KU_KEY_CERT_SIGN}, critical=False),
            ),
        ):
            with self.subTest(name):
                ca = {"extensions": [f.basic_constraints(True, 0), ext]}
                self._refused("may not sign certificates", self._certs(ca=ca))

    def test_path_length(self):
        root = {
            "extensions": [
                f.basic_constraints(True, 0),
                f.key_usage({f.KU_KEY_CERT_SIGN}),
            ]
        }
        certs = f.chain(root=root)
        self._refused("path length", f.envelope(certs=certs), root=certs[2])

    def test_unknown_critical_extension(self):
        exts = list(f.LEAF_DEFAULTS["extensions"])
        self._refused(
            "unknown critical",
            self._certs(
                leaf={
                    "extensions": exts
                    + [f.extension("1.2.3.4", b"\x05\x00", critical=True)]
                }
            ),
        )
        _verify(
            self._certs(
                leaf={
                    "extensions": exts
                    + [f.extension("1.2.3.4", b"\x05\x00", critical=False)]
                }
            )
        )

    def test_every_certificate_valid_at_the_signing_time(self):
        late = {"not_before": datetime(2026, 11, 5, 13, tzinfo=timezone.utc)}
        self._refused("certificate 0 was not valid", self._certs(leaf=late))
        expired = {"not_after": datetime(2026, 11, 5, 11, tzinfo=timezone.utc)}
        self._refused("certificate 1 was not valid", self._certs(ca=expired))

    def test_each_certificate_signed_by_the_next(self):
        self._refused(
            "not signed by the next",
            f.envelope(certs=f.chain(ca_signs_leaf_with="root")),
        )
        self._refused(
            "not signed by the next", self._certs(ca={"issuer_key": "leaf"})
        )
        renamed = {"issuer": "Another CA"}
        self._refused("not signed by the next", self._certs(leaf=renamed))

    def test_only_the_root_is_self_issued(self):
        self._refused(
            "self-issued", self._certs(ca={"issuer": "Test Signer CA"})
        )

    def test_a_malformed_extension_or_key_is_refused_not_crashing(self):
        empty_oid = f.extension(
            "2.5.29.37", f.seq(f.tlv(0x06, b"")), critical=True
        )
        self._refused(
            "unreadable certificate",
            self._certs(
                leaf={
                    "extensions": [
                        f.key_usage({f.KU_DIGITAL_SIGNATURE}),
                        empty_oid,
                    ]
                }
            ),
        )
        leaf, ca, root = f.chain()
        point = f.key("ca").export_key(f.ECExportFormat.SPKI)[-97:]
        bad_ca = ca.replace(point, b"\x04" + b"\xff" * 96)
        self.assertNotEqual(bad_ca, ca)
        self._refused(
            "unreadable certificate key",
            f.envelope(certs=[leaf, bad_ca, root]),
        )

    def test_a_duplicate_extension_is_refused(self):
        exts = list(f.LEAF_DEFAULTS["extensions"])
        self._refused(
            "duplicate certificate extension",
            self._certs(
                leaf={
                    "extensions": exts
                    + [f.key_usage({f.KU_DIGITAL_SIGNATURE})]
                }
            ),
        )

    def test_a_certificate_signature_with_unused_bits_is_refused(self):
        self._refused(
            "bad certificate signature",
            self._certs(ca={"signature_unused_bits": 1}),
        )

    def test_certificate_signature_algorithms_agree(self):
        self._refused(
            "disagree", self._certs(leaf={"inner_hash_name": "sha256"})
        )

    def test_signed_by_the_leaf_key(self):
        self._refused(
            "does not verify", f.envelope(signing_key=f.key("other"))
        )
        self._refused(
            "not an ES384 signature", f.envelope(raw_signature=b"\x01" * 64)
        )

    def test_protected_header(self):
        crit = f.protected_header()["crit"]
        cases = {
            "ES256": (f.protected_header(alg="ES256"), "not ES384"),
            "another payload type": (
                f.protected_header(cty="application/json"),
                "not a Notary Project payload",
            ),
            "another scheme": (
                f.protected_header(scheme="notary.x509"),
                "signing scheme",
            ),
            "another plugin": (
                f.protected_header(plugin="com.example.plugin"),
                "verification plugin",
            ),
            "an unknown header": (
                f.protected_header(**{"com.example.extra": "x"}),
                "unknown protected headers",
            ),
            "no crit": (
                f.protected_header(crit=None),
                "no critical header list",
            ),
            "empty crit": (
                f.protected_header(crit=[]),
                "no critical header list",
            ),
            "a repeated crit entry": (
                f.protected_header(crit=crit + crit[:1]),
                "no critical header list",
            ),
            "signing time not critical": (
                f.protected_header(
                    crit=[
                        c
                        for c in crit
                        if c != "io.cncf.notary.authenticSigningTime"
                    ]
                ),
                "not marked critical",
            ),
            "expiry not critical": (
                f.protected_header(
                    crit=[c for c in crit if c != "io.cncf.notary.expiry"]
                ),
                "not marked critical",
            ),
            "a critical header that is absent": (
                f.protected_header(
                    crit=crit + ["io.cncf.notary.verificationPluginMinVersion"]
                ),
                "cannot be processed",
            ),
            "alg marked critical": (
                f.protected_header(crit=crit + ["alg"]),
                "cannot be processed",
            ),
            "expiry before signing": (
                f.protected_header(expiry="2026-11-05T11:00:00Z"),
                "before it was made",
            ),
            "unreadable signing time": (
                f.protected_header(signing_time="yesterday"),
                "unreadable signing time",
            ),
            "no signing time": (
                f.protected_header(signing_time=None),
                "cannot be processed",
            ),
            "no profile version": (
                f.protected_header(
                    profile_version=None,
                    crit=[c for c in crit if c != sig.PROFILE_VERSION],
                ),
                "names no AWS Signer",
            ),
            "a job in another account": (
                f.protected_header(
                    job=f.JOB.replace("111122223333", "444455556666")
                ),
                "not in the signing profile's account",
            ),
            "a job in another Region": (
                f.protected_header(
                    job=f.JOB.replace("us-east-2", "us-west-2")
                ),
                "not in the signing profile's account",
            ),
        }
        for name, (header, pattern) in cases.items():
            with self.subTest(name):
                self._refused(pattern, f.envelope(protected=header))

    def test_expiry_is_optional(self):
        crit = [
            c
            for c in f.protected_header()["crit"]
            if c != "io.cncf.notary.expiry"
        ]
        _verify(
            f.envelope(protected=f.protected_header(expiry=None, crit=crit))
        )

    def test_trusted_profile_ignores_the_version(self):
        other_version = f.protected_header(
            profile_version=f.PROFILE + "/ZyXwVuTsRq"
        )
        _verify(f.envelope(protected=other_version))
        self._refused(
            "not trusted",
            f.envelope(),
            trusts=f.trust(f.PROFILE + "2"),
        )
        self._refused(
            "not trusted",
            f.envelope(),
            trusts=f.trust(f.PROFILE.lower()),
        )


class TrustRegistryAccountTest(unittest.TestCase):
    def test_trusts_any_profile_in_the_registry_account_and_region(self):
        trusts = sig.trust_registry_account("111122223333", "us-east-2")
        self.assertTrue(trusts(f.PROFILE))
        self.assertFalse(
            trusts(f.PROFILE.replace("111122223333", "444455556666"))
        )
        self.assertFalse(trusts(f.PROFILE.replace("us-east-2", "us-west-2")))
        self.assertFalse(trusts(f.PROFILE + "/AbCdEfGhIj"))
        self.assertFalse(trusts("not an arn"))


class VerifyImageSignaturesTest(unittest.TestCase):
    def setUp(self):
        self.registry = f.FakeRegistry()

    def _verify(
        self, trusts=TRUST_TEST, revocation=None, manifest=f.TARGET_INDEX
    ):
        return sig.verify_image_signatures(
            self.registry,
            "amplify-local",
            f.TARGET_DIGEST,
            manifest,
            f.TARGET_MEDIA_TYPE,
            trusts,
            revocation=revocation,
            now=f.NOW,
            root_der=f.root_der(),
        )

    def test_the_default_root_is_aws_signer_s(self):
        # With no `root_der`, only a chain to AWS Signer's root verifies.
        self.registry.add(f.TARGET_DIGEST, f.ENVELOPE)
        with self.assertRaisesRegex(sig.SignatureError, "AWS Signer root"):
            sig.verify_image_signatures(
                self.registry,
                "amplify-local",
                f.TARGET_DIGEST,
                f.TARGET_INDEX,
                f.TARGET_MEDIA_TYPE,
                TRUST_TEST,
                now=f.NOW,
            )

    def test_reads_the_envelope_from_a_notation_signature_manifest(self):
        # The shape Notation pushes: the envelope its one layer, the image its subject.
        manifest = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "artifactType": "application/vnd.cncf.notary.signature",
                "config": {
                    "mediaType": "application/vnd.oci.empty.v1+json",
                    "digest": f.digest_of(b"{}"),
                    "size": 2,
                },
                "layers": [
                    {
                        "mediaType": sig.JWS_MEDIA_TYPE,
                        "digest": f.digest_of(f.ENVELOPE),
                        "size": len(f.ENVELOPE),
                    }
                ],
                "subject": {
                    "mediaType": f.TARGET_MEDIA_TYPE,
                    "digest": f.TARGET_DIGEST,
                    "size": len(f.TARGET_INDEX),
                },
                "annotations": {sig.PROFILE_VERSION: f.PROFILE_VERSION},
            }
        ).encode()

        class Registry:
            def manifest(self, repository, reference):
                return manifest, "application/vnd.oci.image.manifest.v1+json"

            def blob(self, repository, digest):
                assert digest == f.digest_of(f.ENVELOPE)
                return f.ENVELOPE

        descriptor = {"digest": f.digest_of(manifest)}
        self.assertEqual(
            sig._envelope(Registry(), "amplify-local", descriptor), f.ENVELOPE
        )

    def test_refuses_a_manifest_that_is_not_the_digest(self):
        self.registry.add(f.TARGET_DIGEST, f.envelope())
        with self.assertRaisesRegex(sig.SignatureError, "the manifest is not"):
            self._verify(manifest=f.TARGET_INDEX + b" ")

    def test_refuses_an_unsigned_image(self):
        with self.assertRaisesRegex(
            sig.SignatureError, "no signature from a trusted signing profile"
        ):
            self._verify()

    def test_an_untrusted_annotation_does_not_hide_a_revoked_signature(self):
        # Annotations are unsigned: a copy of a trusted, revoked signature
        # re-pushed with another profile's annotation is still read, verified
        # by its signed header and asked about.
        other = f.PROFILE.replace("TestProfile_1", "Other_1") + "/AbCdEfGhIj"
        revoked_job = f.JOB[:-1] + "6"
        self.registry.add(f.TARGET_DIGEST, f.envelope())
        self.registry.add(
            f.TARGET_DIGEST,
            f.envelope(protected=f.protected_header(job=revoked_job)),
            annotated_profile_version=other,
        )
        with self.assertRaises(sig.Revoked):
            self._verify(
                revocation=lambda s: [s.job] if s.job == revoked_job else []
            )

    def test_annotations_are_not_read(self):
        self.registry.add(
            f.TARGET_DIGEST, f.envelope(), annotated_profile_version=None
        )
        self.registry.signatures[f.TARGET_DIGEST][0][0]["annotations"] = ["x"]
        self.assertEqual(self._verify().profile_version, f.PROFILE_VERSION)

    def test_reads_and_checks_a_signature_with_no_annotation(self):
        self.registry.add(
            f.TARGET_DIGEST, f.envelope(), annotated_profile_version=None
        )
        self.assertEqual(self._verify().profile_version, f.PROFILE_VERSION)
        other = f.protected_header(
            profile_version=f.PROFILE.replace("TestProfile_1", "Other_1")
            + "/AbCdEfGhIj"
        )
        self.registry = f.FakeRegistry()
        self.registry.add(
            f.TARGET_DIGEST,
            f.envelope(protected=other),
            annotated_profile_version=None,
        )
        with self.assertRaisesRegex(sig.SignatureError, "not trusted"):
            self._verify()

    def test_one_good_signature_is_enough(self):
        # One by another key, one with no JWS envelope, one good.
        self.registry.add(
            f.TARGET_DIGEST, f.envelope(signing_key=f.key("other"))
        )
        self.registry.add(f.TARGET_DIGEST, f.envelope(), layers=[])
        self.registry.add(f.TARGET_DIGEST, f.envelope())
        self.assertEqual(self._verify().job, f.JOB)

    def test_a_signature_that_cannot_be_read_refuses_the_image(self):
        # It may be a revoked one: the readable, unrevoked one does not vouch
        # for the image, and the caller sees a registry failure, not a verdict.
        revoked_job = f.JOB[:-1] + "6"
        self.registry.add(f.TARGET_DIGEST, f.envelope())
        unreadable = f.envelope(protected=f.protected_header(job=revoked_job))
        self.registry.add(f.TARGET_DIGEST, unreadable)
        self.registry.fail_blob.add(f.digest_of(unreadable))
        with self.assertRaises(_registry.RegistryError):
            self._verify(
                revocation=lambda s: [s.job] if s.job == revoked_job else []
            )

    def test_reports_why_every_signature_failed(self):
        self.registry.add(
            f.TARGET_DIGEST, f.envelope(signing_key=f.key("other"))
        )
        self.registry.add(f.TARGET_DIGEST, f.envelope(), layers=[])
        with self.assertRaisesRegex(
            sig.SignatureError, "does not verify.*no single JWS envelope"
        ):
            self._verify()

    def test_refuses_too_many_signatures_rather_than_truncating(self):
        for i in range(sig._MAX_SIGNATURES + 1):
            self.registry.add(
                f.TARGET_DIGEST,
                f.envelope(
                    protected=f.protected_header(job=f.JOB[:-2] + f"{i:02d}")
                ),
            )
        with self.assertRaisesRegex(sig.SignatureError, "more than"):
            self._verify()

    def test_any_revoked_signature_refuses_the_image(self):
        # Two signing jobs over one image, the second one revoked: the
        # unrevoked one does not rescue it.
        revoked_job = f.JOB[:-1] + "6"
        self.registry.add(f.TARGET_DIGEST, f.envelope())
        self.registry.add(
            f.TARGET_DIGEST,
            f.envelope(protected=f.protected_header(job=revoked_job)),
        )
        asked = []

        def revocation(signature):
            asked.append(signature.job)
            return [revoked_job] if signature.job == revoked_job else []

        with self.assertRaises(sig.Revoked) as raised:
            self._verify(revocation=revocation)
        self.assertIn(revoked_job, str(raised.exception))
        self.assertEqual(asked, [f.JOB, revoked_job])

    def test_says_when_revocation_was_checked(self):
        self.registry.add(f.TARGET_DIGEST, f.envelope())
        self.assertTrue(
            self._verify(revocation=lambda s: []).revocation_checked
        )
        self.assertFalse(self._verify().revocation_checked)

        def unavailable(signature):
            raise sig.RevocationUnavailable("no credentials")

        self.assertFalse(
            self._verify(revocation=unavailable).revocation_checked
        )

    def test_a_revoked_answer_wins_over_another_signature_with_no_answer(self):
        revoked_job = f.JOB[:-1] + "6"
        self.registry.add(f.TARGET_DIGEST, f.envelope())
        self.registry.add(
            f.TARGET_DIGEST,
            f.envelope(protected=f.protected_header(job=revoked_job)),
        )

        def revocation(signature):
            if signature.job == f.JOB:
                raise sig.RevocationUnavailable("throttled")
            return [revoked_job]

        with self.assertRaises(sig.Revoked):
            self._verify(revocation=revocation)


class EncodingTest(unittest.TestCase):
    def test_rfc3339_fractions_and_offsets(self):
        self.assertEqual(
            sig._rfc3339("2026-11-05T12:00:00Z", "t"),
            datetime(2026, 11, 5, 12, tzinfo=timezone.utc),
        )
        self.assertEqual(
            sig._rfc3339("2026-11-05T12:00:00.123456789Z", "t"), f.SIGNING_DT
        )
        self.assertEqual(
            sig._rfc3339("2026-11-05T14:00:00+02:00", "t"),
            datetime(2026, 11, 5, 12, tzinfo=timezone.utc),
        )
        for bad in (
            "2026-11-05",
            "2026-11-05T12:00:00",
            None,
            "2026-11-05 12:00:00Z",
            5,
            "2026-13-45T25:00:00Z",
        ):
            with self.subTest(bad=bad), self.assertRaises(sig.SignatureError):
                sig._rfc3339(bad, "t")

    def test_utctime_years_pivot_at_1950(self):
        for text, year in ((b"550101000000Z", 1955), (b"490101000000Z", 2049)):
            buf = f.tlv(0x17, text)
            self.assertEqual(sig._time(buf, (0x17, 0, 2, len(buf))).year, year)
        buf = f.tlv(0x18, b"20550101000000Z")
        self.assertEqual(sig._time(buf, (0x18, 0, 2, len(buf))).year, 2055)
        for tag, text in (
            (0x17, b"5501010000Z"),
            (0x18, b"550101000000Z"),
            (0x17, b"55-101000000Z"),
            (0x04, b"550101000000Z"),
        ):
            buf = f.tlv(tag, text)
            with (
                self.subTest(text=text),
                self.assertRaises(sig.SignatureError),
            ):
                sig._time(buf, (tag, 0, 2, len(buf)))

    def test_pinned_root_is_the_published_aws_signer_root(self):
        import hashlib

        self.assertEqual(
            hashlib.sha256(AWS_ROOT).hexdigest(),
            "90a87d0543c3f094dbff9589b6649affe2f3d6e0f308799be2258461c686473f",
        )

    def test_malformed_certificates_are_refused_not_crashing(self):
        leaf = f.chain()[0]
        for name, der in (
            ("truncated", leaf[:-5]),
            ("trailing bytes", leaf + b"\x00"),
            ("not a sequence", b"\x04" + leaf[1:]),
            ("empty", b""),
            ("long length", b"\x30\x85\x00\x00\x00\x00\x01\x00"),
        ):
            with self.subTest(name), self.assertRaises(sig.SignatureError):
                sig._Cert(der)
