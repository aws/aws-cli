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
"""Test vectors for the in-process signature verifier: certificate chains and
JWS envelopes built here, with keys made per run, shaped like AWS Signer's (a
self-signed root, one CA, a code-signing leaf) so that one property at a time
can be broken.
"""

import base64
import hashlib
import json
from datetime import datetime, timezone

from awscrt.crypto import EC, ECExportFormat, ECType

from awscli.customizations.amplifygen3.local import _registry
from awscli.customizations.amplifygen3.local import _signature as sig


def trust(profile_arn):
    """Trust `profile_arn` (any version) alone, as the CLI trusts the release's."""
    return sig.trust_profile_sha256(sig.profile_sha256(profile_arn))


# The release signing profile in tests: `conftest.py` pins its hash as the
# release's (`_image.TRUSTED_SIGNING_PROFILE_SHA256`).
RELEASE_PROFILE = (
    "arn:aws:signer:us-east-2:123456789012:/signing-profiles/ReleaseProfile_1"
)

# ---- Generated vectors. ----

PROFILE = (
    "arn:aws:signer:us-east-2:111122223333:/signing-profiles/TestProfile_1"
)
PROFILE_VERSION = PROFILE + "/AbCdEfGhIj"
JOB = "arn:aws:signer:us-east-2:111122223333:/signing-jobs/0b4e6f3c-1a2b-4c5d-8e9f-001122334455"
SIGNING_TIME = "2026-11-05T12:00:00.123456789Z"
SIGNING_DT = datetime(2026, 11, 5, 12, 0, 0, 123456, tzinfo=timezone.utc)
EXPIRY = "2038-01-01T00:00:00Z"
NOW = datetime(2026, 11, 6, tzinfo=timezone.utc)
TARGET_INDEX = b'{"schemaVersion":2,"mediaType":"application/vnd.oci.image.index.v1+json","manifests":[]}'
digest_of = _registry.digest_of
TARGET_DIGEST = digest_of(TARGET_INDEX)
TARGET_SIZE = len(TARGET_INDEX)
TARGET_MEDIA_TYPE = _registry.OCI_INDEX

CODE_SIGNING = "1.3.6.1.5.5.7.3.3"
SERVER_AUTH = "1.3.6.1.5.5.7.3.1"
ANY_EKU = "2.5.29.37.0"
KU_DIGITAL_SIGNATURE, KU_NON_REPUDIATION, KU_KEY_CERT_SIGN, KU_CRL_SIGN = (
    0,
    1,
    5,
    6,
)

_KEYS = {}


def key(name, curve=ECType.P_384):
    """One key per name and curve, made once per run."""
    if (name, curve) not in _KEYS:
        _KEYS[name, curve] = EC.new_generate(curve)
    return _KEYS[name, curve]


# ---- A small DER writer: just what a certificate needs. ----


def _length(n):
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def tlv(tag, value):
    return bytes([tag]) + _length(len(value)) + value


def seq(*parts):
    return tlv(0x30, b"".join(parts))


def integer(n):
    return tlv(0x02, n.to_bytes(n.bit_length() // 8 + 1, "big"))


def boolean(value):
    return tlv(0x01, b"\xff" if value else b"\x00")


def oid(dotted):
    parts = [int(p) for p in dotted.split(".")]
    body = bytearray([40 * parts[0] + parts[1]])
    for p in parts[2:]:
        chunk = [p & 0x7F]
        p >>= 7
        while p:
            chunk.insert(0, 0x80 | (p & 0x7F))
            p >>= 7
        body += bytes(chunk)
    return tlv(0x06, bytes(body))


def bit_string(bits):
    data = bytearray((max(bits) // 8 + 1) if bits else 1)
    for b in bits:
        data[b // 8] |= 0x80 >> (b % 8)
    return tlv(0x03, b"\x00" + bytes(data))


def name(common_name):
    return seq(tlv(0x31, seq(oid("2.5.4.3"), tlv(0x0C, common_name.encode()))))


def _time(dt):
    if dt.year < 2050:
        return tlv(0x17, dt.strftime("%y%m%d%H%M%SZ").encode())
    return tlv(0x18, dt.strftime("%Y%m%d%H%M%SZ").encode())


def extension(ext_oid, value, critical):
    return seq(
        oid(ext_oid), boolean(True) if critical else b"", tlv(0x04, value)
    )


def basic_constraints(ca, path_len=None, critical=True):
    body = (boolean(True) if ca else b"") + (
        integer(path_len) if path_len is not None else b""
    )
    return extension("2.5.29.19", seq(body), critical)


def key_usage(bits, critical=True):
    return extension("2.5.29.15", bit_string(bits), critical)


def extended_key_usage(oids, critical=True):
    return extension("2.5.29.37", seq(*(oid(o) for o in oids)), critical)


_ECDSA = {"sha256": "1.2.840.10045.4.3.2", "sha384": "1.2.840.10045.4.3.3"}


_CERTS = {}


def certificate(
    subject,
    issuer,
    subject_key,
    issuer_key,
    extensions,
    not_before,
    not_after,
    hash_name="sha384",
    serial=1,
    inner_hash_name=None,
    signature_unused_bits=0,
):
    """A DER certificate. ECDSA signatures are randomized, so each distinct
    certificate is made once per run: a chain's root is the same bytes in
    every chain built from it."""
    spec = (
        subject,
        issuer,
        subject_key,
        issuer_key,
        tuple(extensions),
        not_before,
        not_after,
        hash_name,
        serial,
        inner_hash_name,
        signature_unused_bits,
    )
    if spec not in _CERTS:
        _CERTS[spec] = _certificate(*spec)
    return _CERTS[spec]


def _certificate(
    subject,
    issuer,
    subject_key,
    issuer_key,
    extensions,
    not_before,
    not_after,
    hash_name,
    serial,
    inner_hash_name,
    signature_unused_bits,
):
    subject_key, issuer_key = key(*subject_key), key(*issuer_key)
    alg = seq(oid(_ECDSA[hash_name]))
    inner_alg = seq(oid(_ECDSA[inner_hash_name or hash_name]))
    spki = subject_key.export_key(ECExportFormat.SPKI)
    tbs = seq(
        tlv(0xA0, integer(2)),
        integer(serial),
        inner_alg,
        name(issuer),
        seq(_time(not_before), _time(not_after)),
        name(subject),
        spki,
        tlv(0xA3, seq(*extensions)),
    )
    signature = issuer_key.sign(getattr(hashlib, hash_name)(tbs).digest())
    return seq(tbs, alg, tlv(0x03, bytes([signature_unused_bits]) + signature))


def _utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


ROOT_DEFAULTS = dict(
    subject="Test Signer Root",
    issuer="Test Signer Root",
    extensions=[
        basic_constraints(True),
        key_usage({KU_DIGITAL_SIGNATURE, KU_KEY_CERT_SIGN, KU_CRL_SIGN}),
    ],
    not_before=_utc(2022, 1, 1),
    not_after=_utc(2122, 1, 1),
)
CA_DEFAULTS = dict(
    subject="Test Signer CA",
    issuer="Test Signer Root",
    extensions=[
        basic_constraints(True, 0),
        key_usage({KU_DIGITAL_SIGNATURE, KU_KEY_CERT_SIGN, KU_CRL_SIGN}),
    ],
    not_before=_utc(2026, 1, 1),
    not_after=_utc(2027, 1, 1),
)
LEAF_DEFAULTS = dict(
    subject="Test Signer",
    issuer="Test Signer CA",
    extensions=[
        basic_constraints(False, critical=False),
        key_usage({KU_DIGITAL_SIGNATURE}),
        extended_key_usage([CODE_SIGNING]),
    ],
    not_before=_utc(2026, 11, 4),
    not_after=_utc(2026, 11, 6),
)


def chain(
    root=None,
    ca=None,
    leaf=None,
    leaf_curve=ECType.P_384,
    ca_signs_leaf_with="ca",
):
    """[leaf, CA, root] DER certificates, each spec the defaults updated by
    the given dict. `ca_signs_leaf_with` names the key that signs the leaf."""
    r = dict(ROOT_DEFAULTS, **(root or {}))
    c = dict(CA_DEFAULTS, **(ca or {}))
    lf = dict(LEAF_DEFAULTS, **(leaf or {}))
    root_der = certificate(subject_key=("root",), issuer_key=("root",), **r)
    ca_der = certificate(
        subject_key=("ca",), issuer_key=(c.pop("issuer_key", "root"),), **c
    )
    leaf_der = certificate(
        subject_key=("leaf", leaf_curve),
        issuer_key=(ca_signs_leaf_with,),
        **lf,
    )
    return [leaf_der, ca_der, root_der]


def root_der():
    return chain()[2]


def protected_header(**changes):
    """AWS Signer's protected header for the generated signature; a change to
    None removes that header."""
    header = {
        "alg": "ES384",
        "cty": sig.PAYLOAD_MEDIA_TYPE,
        "crit": [
            "io.cncf.notary.expiry",
            "io.cncf.notary.authenticSigningTime",
            "io.cncf.notary.verificationPlugin",
            sig.PROFILE_VERSION,
            sig.SIGNING_JOB,
            "io.cncf.notary.signingScheme",
        ],
        "io.cncf.notary.expiry": EXPIRY,
        "io.cncf.notary.authenticSigningTime": SIGNING_TIME,
        "io.cncf.notary.verificationPlugin": sig.VERIFICATION_PLUGIN,
        sig.PROFILE_VERSION: PROFILE_VERSION,
        sig.SIGNING_JOB: JOB,
        "io.cncf.notary.signingScheme": sig.SIGNING_SCHEME,
    }
    for k, v in changes.items():
        k = {
            "expiry": "io.cncf.notary.expiry",
            "signing_time": "io.cncf.notary.authenticSigningTime",
            "scheme": "io.cncf.notary.signingScheme",
            "plugin": "io.cncf.notary.verificationPlugin",
            "profile_version": sig.PROFILE_VERSION,
            "job": sig.SIGNING_JOB,
        }.get(k, k)
        if v is None:
            header.pop(k, None)
        else:
            header[k] = v
    return header


def payload(
    digest=TARGET_DIGEST, size=TARGET_SIZE, media_type=TARGET_MEDIA_TYPE
):
    return {
        "targetArtifact": {
            "digest": digest,
            "size": size,
            "mediaType": media_type,
        }
    }


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def envelope(
    protected=None,
    body=None,
    certs=None,
    signing_key=None,
    unprotected=None,
    raw_signature=None,
):
    """A JWS envelope (bytes) signed by the leaf key (or `signing_key`)."""
    protected_b64 = b64url(
        json.dumps(protected or protected_header()).encode()
    )
    payload_b64 = b64url(json.dumps(body or payload()).encode())
    if raw_signature is None:
        der = (signing_key or key("leaf")).sign(
            hashlib.sha384(f"{protected_b64}.{payload_b64}".encode()).digest()
        )
        raw_signature = EC.decode_der_signature_to_padded_pair(der, 48)
    header = {
        "x5c": [base64.b64encode(c).decode() for c in (certs or chain())]
    }
    header.update(unprotected or {})
    return json.dumps(
        {
            "payload": payload_b64,
            "protected": protected_b64,
            "header": header,
            "signature": b64url(raw_signature),
        }
    ).encode()


def jws_parts(envelope_bytes):
    return json.loads(envelope_bytes)


def decode(part):
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


class FakeRegistry:
    """A registry holding signatures as OCI referrers of one subject, and
    recording which manifests and blobs were read."""

    def __init__(self):
        self.signatures = {}
        self.read = []
        self.fail_blob = set()

    def add(
        self,
        subject,
        envelope_bytes,
        annotated_profile_version="from-envelope",
        layers=None,
    ):
        blob_digest = _registry.digest_of(envelope_bytes)
        manifest = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": _registry.OCI_MANIFEST,
                "layers": layers
                if layers is not None
                else [
                    {
                        "mediaType": sig.JWS_MEDIA_TYPE,
                        "digest": blob_digest,
                        "size": len(envelope_bytes),
                    }
                ],
            }
        ).encode()
        digest = _registry.digest_of(manifest)
        if annotated_profile_version == "from-envelope":
            annotated_profile_version = decode(
                jws_parts(envelope_bytes)["protected"]
            ).get(sig.PROFILE_VERSION)
        annotations = (
            {sig.PROFILE_VERSION: annotated_profile_version}
            if annotated_profile_version
            else {}
        )
        self.signatures.setdefault(subject, []).append(
            (
                {
                    "mediaType": _registry.OCI_MANIFEST,
                    "digest": digest,
                    "artifactType": _registry.NOTARY_SIGNATURE_ARTIFACT_TYPE,
                    "annotations": annotations,
                },
                manifest,
                blob_digest,
                envelope_bytes,
            )
        )
        return digest

    def referrers(self, repository, digest):
        return [entry[0] for entry in self.signatures.get(digest, [])]

    def manifest(self, repository, reference):
        self.read.append(reference)
        for entries in self.signatures.values():
            for descriptor, manifest, _, _ in entries:
                if descriptor["digest"] == reference:
                    return manifest, _registry.OCI_MANIFEST
        raise _registry.NotFound(reference)

    def blob(self, repository, digest):
        self.read.append(digest)
        if digest in self.fail_blob:
            raise _registry.RegistryError("blob read refused")
        for entries in self.signatures.values():
            for _, _, blob_digest, body in entries:
                if blob_digest == digest:
                    return body
        raise _registry.NotFound(digest)


# The baseline: a signature shaped like AWS Signer's, verifying under `root_der`.
ENVELOPE = envelope()
