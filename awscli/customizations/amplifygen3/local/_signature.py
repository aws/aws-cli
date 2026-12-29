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
"""Verify an image's Notary Project signatures from AWS Signer in-process,
with the standard library and awscrt: no ``notation`` install.

It applies the Notary Project signature specification's rules for the
``notary.x509.signingAuthority`` scheme and refuses anything it does not
process: the JWS envelope and its critical headers, the certificate chain up
to the pinned AWS Signer root, the payload naming the image, the signing
profile in the signed header, and, through ``signer:GetRevocationStatus``,
revocation.

``verify_image_signatures`` refuses a digest none of whose signatures from a
trusted profile verifies, and one where any such signature is revoked.
"""

import binascii
import collections
import hashlib
import json
import re
from datetime import datetime, timezone

from awscrt.crypto import EC, ECRawSignature
from botocore.exceptions import BotoCoreError, ClientError

from awscli.customizations.amplifygen3.local._registry import digest_of

# AWS Signer Code Signing Root CA G1 (aws partition), the root every AWS Signer
# Notation signature chains to. Published at
# https://d2hvyiie56hcat.cloudfront.net/aws-signer-notation-root.cert; SHA-256
# fingerprint 90a87d0543c3f094dbff9589b6649affe2f3d6e0f308799be2258461c686473f,
# valid until 2122.
AWS_SIGNER_ROOT_PEM = b"""-----BEGIN CERTIFICATE-----
MIICWTCCAd6gAwIBAgIRAMq5Lmt4rqnUdi8qM4eIGbYwCgYIKoZIzj0EAwMwbDEL
MAkGA1UEBhMCVVMxDDAKBgNVBAoMA0FXUzEVMBMGA1UECwwMQ3J5cHRvZ3JhcGh5
MQswCQYDVQQIDAJXQTErMCkGA1UEAwwiQVdTIFNpZ25lciBDb2RlIFNpZ25pbmcg
Um9vdCBDQSBHMTAgFw0yMjEwMjcyMTMzMjJaGA8yMTIyMTAyNzIyMzMyMlowbDEL
MAkGA1UEBhMCVVMxDDAKBgNVBAoMA0FXUzEVMBMGA1UECwwMQ3J5cHRvZ3JhcGh5
MQswCQYDVQQIDAJXQTErMCkGA1UEAwwiQVdTIFNpZ25lciBDb2RlIFNpZ25pbmcg
Um9vdCBDQSBHMTB2MBAGByqGSM49AgEGBSuBBAAiA2IABM9+dM9WXbVyNOIP08oN
IQW8DKKdBxP5nYNegFPLfGP0f7+0jweP8LUv1vlFZqVDep5ONus9IxwtIYBJLd36
5Q3Z44Xnm4PY/wSI5xRvB/m+/B2PHc7Smh0P5s3Dt25oVKNCMEAwDwYDVR0TAQH/
BAUwAwEB/zAdBgNVHQ4EFgQUONhd3abPX87l4YWKxjysv28QwAYwDgYDVR0PAQH/
BAQDAgGGMAoGCCqGSM49BAMDA2kAMGYCMQCd32GnYU2qFCtKjZiveGfs+gCBlPi2
Hw0zU52LXIFC2GlcvwcekbiM6w0Azlr9qvMCMQDl4+Os0yd+fVlYMuovvxh8xpjQ
NPJ9zRGyYa7+GNs64ty/Z6bzPHOKbGo4In3KKJo=
-----END CERTIFICATE-----
"""

# The release signing profile, the one profile a released local backend image is
# trusted from, pinned by its SHA-256 (`profile_sha256`).
TRUSTED_SIGNING_PROFILE_SHA256 = (
    "db26f27f7b92231e45ae38a357a389fb0ddc8e3919f94b5630d91f8c8b7c1c72"
)
PLATFORM_ID = "Notation-OCI-SHA384-ECDSA"

JWS_MEDIA_TYPE = "application/jose+json"
PAYLOAD_MEDIA_TYPE = "application/vnd.cncf.notary.payload.v1+json"
SIGNING_SCHEME = "notary.x509.signingAuthority"
VERIFICATION_PLUGIN = "com.amazonaws.signer.notation.plugin"
PROFILE_VERSION = "com.amazonaws.signer.signingProfileVersion"
SIGNING_JOB = "com.amazonaws.signer.signingJob"
_SCHEME = "io.cncf.notary.signingScheme"
_AUTHENTIC_TIME = "io.cncf.notary.authenticSigningTime"
_EXPIRY = "io.cncf.notary.expiry"
_PLUGIN = "io.cncf.notary.verificationPlugin"
_PLUGIN_MIN = "io.cncf.notary.verificationPluginMinVersion"
# Every protected header this verifier understands. Any other is refused.
_KNOWN_PROTECTED = {
    "alg",
    "cty",
    "crit",
    _SCHEME,
    _AUTHENTIC_TIME,
    _EXPIRY,
    _PLUGIN,
    _PLUGIN_MIN,
    PROFILE_VERSION,
    SIGNING_JOB,
}
_KNOWN_UNPROTECTED = {"x5c", "io.cncf.notary.signingAgent"}
_MAX_SIGNATURES = 20

_PROFILE_VERSION_ARN = re.compile(
    r"^(arn:([a-z-]+):signer:([a-z0-9-]+):(\d{12}):/signing-profiles/[A-Za-z0-9_]{2,64})/[A-Za-z0-9]{10}$"
)
_JOB_ARN = re.compile(
    r"^arn:([a-z-]+):signer:([a-z0-9-]+):(\d{12}):/signing-jobs/[0-9a-f-]{36}$"
)

Verified = collections.namedtuple(
    "Verified", "digest profile_version job signing_time revocation_checked"
)


class SignatureError(Exception):
    """No trusted signature verifies for the image: it must not run."""


class Revoked(SignatureError):
    """A trusted signature on the image is revoked in AWS Signer."""


class RevocationUnavailable(Exception):
    """AWS Signer could not be asked (no credentials, access denied,
    unreachable). Not a verdict on the image."""


def trust_profile(profile_arn):
    """Trust signatures from `profile_arn` (any version) alone: a profile a
    caller names, such as the release copy's `--verify-with` check."""
    return lambda profile: profile == profile_arn


def profile_sha256(profile_arn):
    """The SHA-256, in hex, of a signing profile, without its version."""
    return hashlib.sha256(profile_arn.encode("utf-8")).hexdigest()


def trust_profile_sha256(sha256):
    """Trust signatures from the profile (any version) whose ARN hashes to
    `sha256` alone."""
    return lambda profile: profile_sha256(profile) == sha256


def trust_registry_account(account, region):
    """Trust any signing profile in `account` and `region`: an image in that
    account's own ECR repository, signed by its own profile."""

    def trusts(profile):
        m = _PROFILE_VERSION_ARN.match(profile + "/0000000000")
        return bool(m) and m.group(3) == region and m.group(4) == account

    return trusts


def verify_image_signatures(
    registry,
    repository,
    digest,
    manifest,
    media_type,
    trusts,
    revocation=None,
    now=None,
    root_der=None,
):
    """Verify the Notary Project signatures referring to `digest` (whose
    manifest is the bytes `manifest`, of `media_type`) in `registry`'s
    `repository`, and return a ``Verified``.

    `trusts(profile_arn)` says which signing profiles may sign it. At least one
    signature from such a profile must verify. `revocation(signature)` (see
    ``signer_revocation``) is asked about each one that does: any revoked
    entity raises ``Revoked``; when it cannot be asked for one of them, the
    result says `revocation_checked` False. With no `revocation`, nothing is
    asked. Raises ``SignatureError``. A failure to list the referrers, or to
    read any one of them, raises the registry's ``RegistryError``: a signature
    that cannot be read may be a revoked one, so the others do not vouch for
    the image.

    This is the authoritative check on what runs. The release's own gate
    before it moves a tag is a different, looser one: it reads signing-job status and verifies no
    signature, so the two are not held to one rule.
    """
    if digest_of(manifest) != digest:
        raise SignatureError(f"the manifest is not {digest}")
    now = now or datetime.now(timezone.utc)
    root = root_der or _pem_to_der(AWS_SIGNER_ROOT_PEM)
    # Every signature is read, whatever its (unsigned) annotations say, and
    # checked, since any revoked one refuses the image: too many is refused
    # rather than truncated.
    descriptors = registry.referrers(repository, digest)
    if len(descriptors) > _MAX_SIGNATURES:
        raise SignatureError(
            f"{digest}: more than {_MAX_SIGNATURES} signatures to check"
        )
    good, failures = [], []
    for descriptor in descriptors:
        # A RegistryError here propagates (see the docstring).
        try:
            envelope = _envelope(registry, repository, descriptor)
            good.append(
                verify_envelope(
                    envelope,
                    digest,
                    len(manifest),
                    media_type,
                    trusts,
                    now,
                    root,
                )
            )
        except SignatureError as e:
            failures.append(str(e))
    if not good:
        detail = (
            "; ".join(failures)
            if failures
            else "no signature from a trusted signing profile"
        )
        raise SignatureError(f"{digest}: {detail}")
    checked = revocation is not None
    for signature in good:
        if revocation is None:
            break
        try:
            revoked = revocation(signature)
        except RevocationUnavailable:
            checked = False
            continue
        if revoked:
            raise Revoked(
                f"{digest}: signature by {signature.job} is revoked ({', '.join(revoked)})"
            )
    first = good[0]
    return Verified(
        digest, first.profile_version, first.job, first.signing_time, checked
    )


# The parts of a verified signature the revocation check needs.
Signature = collections.namedtuple(
    "Signature", "profile_version job signing_time certificate_hashes"
)


def verify_envelope(envelope, digest, size, media_type, trusts, now, root_der):
    """Verify one JWS envelope (bytes) as a signature over the manifest
    `digest` (`size` bytes, `media_type`) and return its ``Signature``."""
    try:
        jws = json.loads(envelope)
        protected_b64, payload_b64, signature_b64 = (
            jws["protected"],
            jws["payload"],
            jws["signature"],
        )
        unprotected = jws.get("header") or {}
        protected = json.loads(_b64url(protected_b64))
        payload = json.loads(_b64url(payload_b64))
        x5c = [binascii.a2b_base64(c) for c in unprotected["x5c"]]
    except (ValueError, KeyError, TypeError, binascii.Error) as e:
        raise SignatureError(f"unreadable signature envelope: {e}") from e
    if not isinstance(protected, dict) or not isinstance(unprotected, dict):
        raise SignatureError("malformed JWS headers")
    if set(jws) - {"protected", "payload", "signature", "header"}:
        raise SignatureError("unexpected members in the JWS")
    signing_time, profile_version, job = _check_protected(protected, now)
    if set(unprotected) - _KNOWN_UNPROTECTED:
        raise SignatureError(
            f"unknown unprotected headers: {sorted(set(unprotected) - _KNOWN_UNPROTECTED)}"
        )

    certs = [_Cert(der) for der in x5c]
    try:
        _check_chain(certs, root_der, signing_time)
        leaf_key = certs[0].public_key(require_p384=True)
    except (IndexError, ValueError) as e:  # a malformed extension
        raise SignatureError(f"unreadable certificate: {e}") from e
    try:
        raw = _b64url(signature_b64)
    except (ValueError, binascii.Error) as e:
        raise SignatureError(f"unreadable JWS signature: {e}") from e
    if len(raw) != 96:
        raise SignatureError("not an ES384 signature")
    der_signature = EC.encode_raw_signature(
        ECRawSignature(r=raw[:48], s=raw[48:])
    )
    signed = (protected_b64 + "." + payload_b64).encode("ascii")
    if not leaf_key.verify(hashlib.sha384(signed).digest(), der_signature):
        raise SignatureError(
            "the JWS signature does not verify with the signing certificate"
        )

    target = (
        payload.get("targetArtifact") if isinstance(payload, dict) else None
    )
    if not isinstance(target, dict):
        raise SignatureError("the payload names no target artifact")
    if (
        target.get("digest") != digest
        or target.get("size") != size
        or target.get("mediaType") != media_type
    ):
        raise SignatureError(
            f"the signature is for {target.get('digest')}, not {digest}"
        )

    profile = profile_version.rsplit("/", 1)[0]
    if not trusts(profile):
        raise SignatureError(
            f"signed by {profile}, which is not trusted for this image"
        )
    hashes = [
        certs[i].tbs_hash + certs[min(i + 1, len(certs) - 1)].tbs_hash
        for i in range(len(certs))
    ]
    return Signature(profile_version, job, signing_time, hashes)


def signer_revocation(session):
    """A `revocation` for ``verify_image_signatures``: asks AWS Signer,
    with the botocore `session`'s credentials, which of a signature's
    profile, job and certificates are revoked, with the request the AWS
    Signer Notation plugin sends (the tests pin it to one AWS Signer
    accepted). Raises ``RevocationUnavailable`` when it cannot ask."""
    clients = {}

    def check(signature):
        region = _PROFILE_VERSION_ARN.match(signature.profile_version).group(3)
        try:
            if region not in clients:
                clients[region] = session.create_client(
                    "signer", region_name=region
                )
            answer = clients[region].get_revocation_status(
                signatureTimestamp=signature.signing_time,
                platformId=PLATFORM_ID,
                profileVersionArn=signature.profile_version,
                jobArn=signature.job,
                certificateHashes=signature.certificate_hashes,
            )
        except (BotoCoreError, ClientError, OSError) as e:
            # No credentials, access denied, throttled, unreachable.
            raise RevocationUnavailable(str(e)) from e
        return [str(entity) for entity in answer.get("revokedEntities") or []]

    return check


def _envelope(registry, repository, descriptor):
    manifest, _ = registry.manifest(repository, descriptor["digest"])
    try:
        layers = json.loads(manifest).get("layers") or []
    except ValueError as e:
        raise SignatureError(f"unreadable signature manifest: {e}") from e
    envelopes = [
        x
        for x in layers
        if isinstance(x, dict) and x.get("mediaType") == JWS_MEDIA_TYPE
    ]
    if len(envelopes) != 1 or not isinstance(envelopes[0].get("digest"), str):
        raise SignatureError(
            "the signature manifest has no single JWS envelope"
        )
    return registry.blob(repository, envelopes[0]["digest"])


def _check_protected(protected, now):
    unknown = set(protected) - _KNOWN_PROTECTED
    if unknown:
        raise SignatureError(f"unknown protected headers: {sorted(unknown)}")
    if protected.get("alg") != "ES384":
        raise SignatureError(
            f"signature algorithm {protected.get('alg')!r} is not ES384"
        )
    if protected.get("cty") != PAYLOAD_MEDIA_TYPE:
        raise SignatureError("not a Notary Project payload")
    if protected.get(_SCHEME) != SIGNING_SCHEME:
        raise SignatureError(
            f"signing scheme {protected.get(_SCHEME)!r} is not {SIGNING_SCHEME}"
        )
    crit = protected.get("crit")
    if not isinstance(crit, list) or not crit or len(set(crit)) != len(crit):
        raise SignatureError("no critical header list")
    required = {_SCHEME, _AUTHENTIC_TIME} | (
        {_EXPIRY} if _EXPIRY in protected else set()
    )
    if not required <= set(crit):
        raise SignatureError(
            f"headers {sorted(required - set(crit))} are not marked critical"
        )
    for name in crit:
        if (
            name not in protected
            or name not in _KNOWN_PROTECTED
            or name in ("alg", "cty", "crit")
        ):
            raise SignatureError(
                f"critical header {name!r} cannot be processed"
            )
    if protected.get(_PLUGIN, VERIFICATION_PLUGIN) != VERIFICATION_PLUGIN:
        raise SignatureError(
            f"signature needs verification plugin {protected.get(_PLUGIN)!r}"
        )
    signing_time = _rfc3339(protected.get(_AUTHENTIC_TIME), "signing time")
    if _EXPIRY in protected:
        expiry = _rfc3339(protected[_EXPIRY], "expiry")
        if expiry <= signing_time:
            raise SignatureError("the signature expires before it was made")
        if now >= expiry:
            raise SignatureError("the signature has expired")
    profile_version, job = (
        protected.get(PROFILE_VERSION),
        protected.get(SIGNING_JOB),
    )
    profile_m = (
        _PROFILE_VERSION_ARN.match(profile_version)
        if isinstance(profile_version, str)
        else None
    )
    job_m = _JOB_ARN.match(job) if isinstance(job, str) else None
    if not profile_m or not job_m:
        raise SignatureError(
            "the signed header names no AWS Signer signing profile version and job"
        )
    if profile_m.group(2, 3, 4) != job_m.group(1, 2, 3):
        raise SignatureError(
            "the signing job is not in the signing profile's account and Region"
        )
    return signing_time, profile_version, job


def _rfc3339(value, what):
    m = isinstance(value, str) and re.fullmatch(
        r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:\d{2})",
        value,
    )
    if not m:
        raise SignatureError(f"unreadable {what}: {value!r}")
    fraction = (m.group(2) or ".0")[1:7].ljust(6, "0")
    zone = "+00:00" if m.group(3) == "Z" else m.group(3)
    try:
        return datetime.fromisoformat(f"{m.group(1)}.{fraction}{zone}")
    except ValueError as e:
        raise SignatureError(f"unreadable {what}: {value!r}") from e


def _b64url(text):
    if not isinstance(text, str):
        raise ValueError("not a string")
    return binascii.a2b_base64(
        (text + "=" * (-len(text) % 4)).replace("-", "+").replace("_", "/")
    )


def _pem_to_der(pem):
    body = b"".join(
        line
        for line in pem.splitlines()
        if line and not line.startswith(b"-----")
    )
    return binascii.a2b_base64(body)


# ---- A minimal X.509 reader: what the chain check needs, nothing more. ----

_OID_ECDSA_HASH = {
    "1.2.840.10045.4.3.2": hashlib.sha256,
    "1.2.840.10045.4.3.3": hashlib.sha384,
}
_OID_EC_KEY = "1.2.840.10045.2.1"
_OID_P256, _OID_P384 = "1.2.840.10045.3.1.7", "1.3.132.0.34"
_OID_BASIC_CONSTRAINTS, _OID_KEY_USAGE, _OID_EKU = (
    "2.5.29.19",
    "2.5.29.15",
    "2.5.29.37",
)
# serverAuth, clientAuth, emailProtection, timeStamping, OCSPSigning, anyExtendedKeyUsage
_FORBIDDEN_EKU = {
    "1.3.6.1.5.5.7.3.1",
    "1.3.6.1.5.5.7.3.2",
    "1.3.6.1.5.5.7.3.4",
    "1.3.6.1.5.5.7.3.8",
    "1.3.6.1.5.5.7.3.9",
    "2.5.29.37.0",
}
#: ``(p, b)`` of each accepted curve, for the point check in
#: :func:`_ec_point_on_curve`. Both NIST curves use ``a = -3``, so the
#: equation is ``y^2 = x^3 - 3x + b (mod p)``. ``p`` is written as the
#: expression from FIPS 186-4 rather than a literal, so it reads as the
#: curve it is instead of a hex string to be trusted.
_CURVE_PARAMS = {
    _OID_P256: (
        2**256 - 2**224 + 2**192 + 2**96 - 1,
        0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B,
    ),
    _OID_P384: (
        2**384 - 2**128 - 2**96 + 2**32 - 1,
        0xB3312FA7E23EE7E4988E056BE3F82D19181D9C6EFE8141120314088F5013875AC656398D8A2ED19D2A85C8EDD3EC2AEF,  # noqa: E501
    ),
}

_KU_DIGITAL_SIGNATURE, _KU_KEY_CERT_SIGN = 0, 5
# keyEncipherment, dataEncipherment, keyAgreement, keyCertSign, cRLSign,
# encipherOnly, decipherOnly: refused on a signing certificate.
_KU_NOT_FOR_SIGNING = {2, 3, 4, 5, 6, 7, 8}


def _tlv(buf, i):
    """(tag, start of value, length, end) of the DER element at `i`."""
    if i + 2 > len(buf):
        raise SignatureError("truncated certificate")
    tag, length, j = buf[i], buf[i + 1], i + 2
    if length & 0x80:
        n = length & 0x7F
        if n == 0 or n > 4 or j + n > len(buf):
            raise SignatureError("bad certificate length")
        length, j = int.from_bytes(buf[j : j + n], "big"), j + n
    if j + length > len(buf):
        raise SignatureError("truncated certificate")
    return tag, j, length, j + length


def _children(buf, start, end):
    out, i = [], start
    while i < end:
        tag, vs, ln, nxt = _tlv(buf, i)
        out.append((tag, i, vs, nxt))
        i = nxt
    return out


def _ec_point_on_curve(spki, curve):
    """Whether the SPKI's EC public key point satisfies ``curve``.

    Runs before :meth:`Certificate.public_key` hands the key to awscrt,
    which **aborts the process** -- a native abort, not an exception --
    for an uncompressed point that is not on the curve. No ``except``
    can catch that, so the only way to refuse such a key is to not pass
    it on.

    Accepts only a well-formed uncompressed point (``0x04`` then X and Y
    at the curve's field size). A compressed or truncated one returns
    False rather than being decoded: this is a gate in front of a crash,
    not a second key parser, and the certificates in question come from
    AWS Signer, which emits uncompressed points.
    """
    p, b = _CURVE_PARAMS[curve]
    size = (p.bit_length() + 7) // 8
    try:
        _, vs, _, end = _tlv(spki, 0)
        bit_string = next(c for c in _children(spki, vs, end) if c[0] == 0x03)
    except (SignatureError, StopIteration):
        return False
    # A BIT STRING's content is the unused-bit count, then the point.
    value = spki[bit_string[2] : bit_string[3]]
    if len(value) != 2 + 2 * size or value[0] != 0x00 or value[1] != 0x04:
        return False
    x = int.from_bytes(value[2 : 2 + size], "big")
    y = int.from_bytes(value[2 + size :], "big")
    if x >= p or y >= p:
        return False
    return (y * y - (x * x * x - 3 * x + b)) % p == 0


def _oid(value):
    first = value[0]
    parts, n = [first // 40, first % 40] if first < 80 else [2, first - 80], 0
    for b in value[1:]:
        n = (n << 7) | (b & 0x7F)
        if not b & 0x80:
            parts.append(n)
            n = 0
    return ".".join(map(str, parts))


def _time(buf, node):
    tag, _, vs, end = node
    text = buf[vs:end].decode("ascii")
    if tag == 0x17 and re.fullmatch(r"\d{12}Z", text):
        # RFC 5280: a UTCTime year YY is 19YY from 50, else 20YY.
        text = ("19" if text[:2] >= "50" else "20") + text
    elif tag != 0x18 or not re.fullmatch(r"\d{14}Z", text):
        raise SignatureError("bad certificate validity")
    return datetime.strptime(text, "%Y%m%d%H%M%SZ").replace(
        tzinfo=timezone.utc
    )


class _Cert:
    def __init__(self, der):
        self.der = der
        try:
            tag, vs, _, end = _tlv(der, 0)
            if tag != 0x30 or end != len(der):
                raise SignatureError("not a certificate")
            tbs, alg, sig = _children(der, vs, end)
            self.tbs = der[tbs[1] : tbs[3]]
            self.tbs_hash = hashlib.sha384(self.tbs).hexdigest()
            alg_oid = _children(der, alg[2], alg[3])[0]
            self.hash = _OID_ECDSA_HASH.get(_oid(der[alg_oid[2] : alg_oid[3]]))
            if not self.hash:
                raise SignatureError(
                    "certificate not signed with ECDSA SHA-256 or SHA-384"
                )
            if der[sig[2]] != 0:
                raise SignatureError("bad certificate signature")
            self.signature = der[sig[2] + 1 : sig[3]]
            fields = _children(der, tbs[2], tbs[3])
            if fields[0][0] == 0xA0:
                fields = fields[1:]
            _, inner_alg, issuer, validity, subject, spki = fields[:6]
            if der[inner_alg[1] : inner_alg[3]] != der[alg[1] : alg[3]]:
                raise SignatureError(
                    "certificate signature algorithms disagree"
                )
            self.issuer, self.subject = (
                der[issuer[1] : issuer[3]],
                der[subject[1] : subject[3]],
            )
            self.not_before, self.not_after = (
                _time(der, n) for n in _children(der, validity[2], validity[3])
            )
            self.spki = der[spki[1] : spki[3]]
            self.key_curve = self._curve(spki)
            self.extensions = {}
            for tag, _, evs, _eend in fields[6:]:
                if tag != 0xA3:
                    continue
                _, seq_vs, _, seq_end = _tlv(der, evs)
                for _, _, xvs, xend in _children(der, seq_vs, seq_end):
                    parts = _children(der, xvs, xend)
                    oid = _oid(der[parts[0][2] : parts[0][3]])
                    critical = (
                        len(parts) == 3
                        and der[parts[1][2] : parts[1][3]] == b"\xff"
                    )
                    value = der[parts[-1][2] : parts[-1][3]]
                    if oid in self.extensions:
                        raise SignatureError("duplicate certificate extension")
                    self.extensions[oid] = (critical, value)
        except (IndexError, ValueError) as e:
            raise SignatureError(f"unreadable certificate: {e}") from e

    def _curve(self, spki):
        alg = _children(self.der, spki[2], spki[3])[0]
        ids = [
            _oid(self.der[vs:end])
            for t, _, vs, end in _children(self.der, alg[2], alg[3])
            if t == 0x06
        ]
        if (
            not ids
            or ids[0] != _OID_EC_KEY
            or len(ids) < 2
            or ids[1] not in (_OID_P256, _OID_P384)
        ):
            raise SignatureError("certificate key is not ECDSA P-256 or P-384")
        return ids[1]

    def public_key(self, require_p384=False):
        if require_p384 and self.key_curve != _OID_P384:
            raise SignatureError("signing certificate key is not P-384")
        # Must precede new_key_from_der_data: awscrt aborts the process
        # for a point that is not on the curve, so the check cannot be an
        # except clause around the call. See _ec_point_on_curve.
        if not _ec_point_on_curve(self.spki, self.key_curve):
            raise SignatureError(
                "unreadable certificate key: the public key point is not on "
                "the curve it names"
            )
        try:
            return EC.new_key_from_der_data(self.spki)
        except RuntimeError as e:  # awscrt's error for a key it cannot load
            raise SignatureError(f"unreadable certificate key: {e}") from e

    def signed_by(self, parent):
        return parent.public_key().verify(
            self.hash(self.tbs).digest(), self.signature
        )

    def basic_constraints(self):
        """(present, cA, pathLen or None)."""
        if _OID_BASIC_CONSTRAINTS not in self.extensions:
            return False, False, None
        value = self.extensions[_OID_BASIC_CONSTRAINTS][1]
        _, vs, _, end = _tlv(value, 0)
        ca, path_len = False, None
        for tag, _, ivs, iend in _children(value, vs, end):
            if tag == 0x01:
                ca = value[ivs:iend] == b"\xff"
            elif tag == 0x02:
                path_len = int.from_bytes(value[ivs:iend], "big")
        return True, ca, path_len

    def key_usage(self):
        """(critical, set of bit numbers), or None when absent."""
        if _OID_KEY_USAGE not in self.extensions:
            return None
        critical, value = self.extensions[_OID_KEY_USAGE]
        _, vs, _, end = _tlv(value, 0)
        bits = value[vs + 1 : end]
        return critical, {
            i for i in range(len(bits) * 8) if bits[i // 8] & (0x80 >> (i % 8))
        }

    def ekus(self):
        if _OID_EKU not in self.extensions:
            return set()
        value = self.extensions[_OID_EKU][1]
        _, vs, _, end = _tlv(value, 0)
        return {
            _oid(value[ivs:iend])
            for _, _, ivs, iend in _children(value, vs, end)
        }


def _check_chain(certs, root_der, signing_time):
    if len(certs) < 2:
        raise SignatureError("the certificate chain has no CA")
    if certs[-1].der != root_der:
        raise SignatureError(
            "the certificate chain does not end at the AWS Signer root"
        )
    known = {_OID_BASIC_CONSTRAINTS, _OID_KEY_USAGE, _OID_EKU}
    for i, cert in enumerate(certs):
        unknown = [
            oid
            for oid, (critical, _) in cert.extensions.items()
            if critical and oid not in known
        ]
        if unknown:
            raise SignatureError(
                f"certificate {i} has unknown critical extensions {unknown}"
            )
        if not cert.not_before <= signing_time <= cert.not_after:
            raise SignatureError(
                f"certificate {i} was not valid at the signing time"
            )
        last = i == len(certs) - 1
        parent = cert if last else certs[i + 1]
        if (cert.issuer == cert.subject) != last:
            raise SignatureError(
                f"certificate {i} is self-issued but not the root, or the root is not"
            )
        if cert.issuer != parent.subject or not cert.signed_by(parent):
            raise SignatureError(
                f"certificate {i} is not signed by the next one"
            )
        present, ca, path_len = cert.basic_constraints()
        usage = cert.key_usage()
        if i == 0:
            if present and ca:
                raise SignatureError("the signing certificate is a CA")
            if (
                not usage
                or not usage[0]
                or _KU_DIGITAL_SIGNATURE not in usage[1]
                or usage[1] & _KU_NOT_FOR_SIGNING
            ):
                raise SignatureError(
                    "the signing certificate's key usage is not for signing"
                )
            if cert.ekus() & _FORBIDDEN_EKU:
                raise SignatureError(
                    "the signing certificate is not for code signing"
                )
        else:
            if not present or not ca:
                raise SignatureError(f"certificate {i} is not a CA")
            if path_len is not None and path_len < i - 1:
                raise SignatureError(
                    f"certificate {i}'s path length is too short"
                )
            if not usage or not usage[0] or _KU_KEY_CERT_SIGN not in usage[1]:
                raise SignatureError(
                    f"certificate {i} may not sign certificates"
                )
