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
"""Read manifests, blobs and OCI referrers from an image registry over its
HTTP API (the OCI distribution spec): a private Amazon ECR registry, with the
ECR login ``local run`` already has, or ECR Public, anonymously.

Every manifest and blob is returned as the bytes the registry sent, and its
digest is the SHA-256 of those bytes (``digest_of``), never a header the
registry sends: a caller that hashes, verifies and then pulls by that digest
runs exactly what it checked.
"""

import base64
import functools
import hashlib
import http.client
import json
import random
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

from awscli.botocore.httpsession import get_cert_path
from awscli.customizations.amplifygen3 import _localfs

PUBLIC_REGISTRY = "public.ecr.aws"
NOTARY_SIGNATURE_ARTIFACT_TYPE = "application/vnd.cncf.notary.signature"
OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
DOCKER_LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
MANIFEST_TYPES = (OCI_INDEX, DOCKER_LIST, OCI_MANIFEST, DOCKER_MANIFEST)

REQUEST_TIMEOUT_SECS = 30
# Far above any manifest or Notary signature envelope a release publishes; a
# larger answer is refused rather than read into memory.
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_BLOB_BYTES = 1024 * 1024
REFERRERS_MAX_PAGES = 20

# Answers that say nothing about the image, and may differ on the next try:
# ECR Public throttles anonymous reads per IP (429, which it also answers for
# its anonymous token), and a 5xx is a gateway or storage failure in front of
# the registry. Every other status is the registry's own answer -- a 403 with
# these credentials stays a 403 -- and is returned as it is.
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
# Tries per request, and the delay before the second one (doubling for each
# further try). A registry that only answers 429 then takes RETRY_DELAY_SECS *
# (REQUEST_ATTEMPTS - 1) longer to fail than it did before.
REQUEST_ATTEMPTS = 3
RETRY_DELAY_SECS = 1.0
# The longest a `Retry-After` may hold one request up; a `local run` waits for
# several of them.
MAX_RETRY_DELAY_SECS = 5.0
# How much of a backoff delay is random (`jittered`): a delay of d waits
# between d * (1 - RETRY_JITTER) and d. ECR Public throttles per IP, so the
# runs behind one NAT (a CI fleet, an office) that were throttled together
# would otherwise all come back at the same moment and be throttled again.
RETRY_JITTER = 0.5
# The random source, in [0, 1). A test replaces it to make delays exact.
_random = random.random


def jittered(seconds):
    """`seconds` less a random part of up to `RETRY_JITTER` of it: the delay to
    wait before a retry, so callers that failed together do not retry together."""
    return seconds * (1 - RETRY_JITTER * _random())


_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_NEXT_LINK = re.compile(r'<([^>]+)>\s*;\s*rel="?next"?')


class RegistryError(Exception):
    """The registry could not be read: unreachable, refused, or an answer
    that is not what was asked for."""


class NotFound(RegistryError):
    """The registry has no such manifest, tag or blob."""


def digest_of(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # A redirect is followed by hand, so the registry's credentials never go
    # to the storage host ECR sends blobs from.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def tls_context(ca_bundle=None):
    """What a registry read trusts.

    That is `ca_bundle` (the CLI's ``ca_bundle`` setting, from
    ``AWS_CA_BUNDLE`` or the config file), else the CA file the CLI ships
    (botocore's ``get_cert_path``). Never Python's default store alone: the
    AWS CLI installer's own Python finds none there, so every read would fail
    with CERTIFICATE_VERIFY_FAILED. A `ca_bundle` that cannot be loaded falls
    back to the shipped file, as ``deploy/readiness.py`` ``opener_for`` does.
    Like botocore's own context, it leaves ``VERIFY_X509_STRICT`` off (Python
    3.13 and later turn it on by default), so a root botocore accepts from the
    same file, a TLS-inspecting proxy's for one, is accepted here too.
    """
    for cafile in (ca_bundle, get_cert_path(True)):
        if not cafile:
            continue
        try:
            # Checked hand-off: OpenSSL opens the CA file. A file the
            # file-system policy refuses falls back like an unloadable one.
            cafile = _localfs.localfs().for_native(cafile, consumer='OpenSSL')
            context = ssl.create_default_context(cafile=cafile)
        except (OSError, _localfs.PolicyViolation):  # ssl.SSLError included
            continue
        break
    else:
        context = ssl.create_default_context()
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return context


@functools.cache
def https_opener(ca_bundle=None):
    """An opener for registry reads that trusts ``tls_context(ca_bundle)`` and
    follows no redirect itself (``_NoRedirect``). One per `ca_bundle`, built
    on first use, so a command that reads no registry never loads a CA file."""
    return urllib.request.build_opener(
        _NoRedirect(),
        urllib.request.HTTPSHandler(context=tls_context(ca_bundle)),
    )


class Registry:
    """One registry host and the ``Authorization`` value it takes (or None)."""

    def __init__(self, host, authorization=None, opener=None):
        self.host = host
        self._authorization = authorization
        self._open = (opener or https_opener()).open

    @classmethod
    def with_login(cls, host, username, password, opener=None):
        """A private ECR registry, with the docker login ``local run`` uses."""
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        return cls(host, f"Basic {token}", opener)

    @classmethod
    def public(cls, repository, opener=None):
        """ECR Public, anonymously: a pull token for `repository` from its
        token endpoint."""
        url = (
            f"https://{PUBLIC_REGISTRY}/token/?scope="
            + urllib.parse.quote(f"repository:{repository}:pull", safe="")
            + f"&service={PUBLIC_REGISTRY}"
        )
        status, _, body = _request(
            (opener or https_opener()).open, url, {}, 64 * 1024
        )
        if status != 200:
            raise RegistryError(
                f"{PUBLIC_REGISTRY} refused an anonymous token: HTTP {status}"
            )
        try:
            token = json.loads(body)["token"]
        except (ValueError, KeyError, TypeError) as e:
            raise RegistryError(
                f"unreadable {PUBLIC_REGISTRY} token: {e}"
            ) from e
        return cls(PUBLIC_REGISTRY, f"Bearer {token}", opener)

    def _get(self, path, accept, limit):
        headers = {"Accept": accept}
        if self._authorization:
            headers["Authorization"] = self._authorization
        url = (
            path
            if path.startswith("https://")
            else f"https://{self.host}{path}"
        )
        status, response_headers, body = _request(
            self._open, url, headers, limit
        )
        if status in (301, 302, 303, 307, 308):
            location = response_headers.get("Location")
            if not location:
                raise RegistryError(f"{url}: HTTP {status} with no Location")
            # The redirect target (a presigned storage URL) takes no registry credentials.
            status, response_headers, body = _request(
                self._open, urllib.parse.urljoin(url, location), {}, limit
            )
        if status == 404:
            raise NotFound(f"{url}: not found")
        if status != 200:
            raise RegistryError(f"{url}: HTTP {status}")
        return response_headers, body

    def manifest(self, repository, reference):
        """(bytes, media type) of the manifest `reference` (a tag or digest)
        names. A digest reference must match the bytes."""
        headers, body = self._get(
            f"/v2/{repository}/manifests/{reference}",
            ", ".join(MANIFEST_TYPES),
            MAX_MANIFEST_BYTES,
        )
        if _DIGEST.match(reference) and digest_of(body) != reference:
            raise RegistryError(
                f"{repository}@{reference}: the registry sent other bytes"
            )
        media_type = (headers.get("Content-Type") or "").split(";")[0].strip()
        try:
            media_type = json.loads(body).get("mediaType") or media_type
        except (ValueError, AttributeError) as e:
            raise RegistryError(
                f"{repository}:{reference} is not a JSON manifest: {e}"
            ) from e
        return body, media_type

    def blob(self, repository, digest, limit=MAX_BLOB_BYTES):
        """The blob's bytes, which must hash to `digest`."""
        if not _DIGEST.match(digest):
            raise RegistryError(f"not a sha256 digest: {digest!r}")
        _, body = self._get(f"/v2/{repository}/blobs/{digest}", "*/*", limit)
        if digest_of(body) != digest:
            raise RegistryError(
                f"{repository} blob {digest}: the registry sent other bytes"
            )
        return body

    def referrers(
        self, repository, digest, artifact_type=NOTARY_SIGNATURE_ARTIFACT_TYPE
    ):
        """The descriptors of the manifests referring to `digest` with
        `artifact_type`: every page of the OCI referrers API, or, when the
        registry lists none there, the referrers tag schema (`sha256-<hex>`)."""
        if not _DIGEST.match(digest):
            raise RegistryError(f"not a sha256 digest: {digest!r}")
        found = []
        url = (
            f"/v2/{repository}/referrers/{digest}?artifactType="
            + urllib.parse.quote(artifact_type, safe="")
        )
        try:
            for _ in range(REFERRERS_MAX_PAGES):
                headers, body = self._get(url, OCI_INDEX, MAX_MANIFEST_BYTES)
                found.extend(_manifests_of(body, artifact_type))
                nxt = _NEXT_LINK.search(headers.get("Link") or "")
                if not nxt:
                    break
                url = urllib.parse.urljoin(
                    f"https://{self.host}", nxt.group(1)
                )
                if urllib.parse.urlsplit(url)[:2] != ("https", self.host):
                    raise RegistryError(
                        f"referrers of {digest}: next page on another host"
                    )
            else:
                raise RegistryError(
                    f"referrers of {digest}: more than {REFERRERS_MAX_PAGES} pages"
                )
        except NotFound:
            pass
        if found:
            return found
        try:
            body, _ = self.manifest(repository, digest.replace(":", "-"))
        except NotFound:
            return []
        return _manifests_of(body, artifact_type)


def _manifests_of(index_bytes, artifact_type):
    try:
        manifests = json.loads(index_bytes).get("manifests") or []
    except (ValueError, AttributeError) as e:
        raise RegistryError(f"unreadable referrers index: {e}") from e
    return [
        m
        for m in manifests
        if isinstance(m, dict)
        and m.get("artifactType") == artifact_type
        and isinstance(m.get("digest"), str)
        and _DIGEST.match(m["digest"])
    ]


def _no_answer_is_final(error):
    """Whether a request that got no answer would get none on the next try either:
    the name does not resolve or nothing listens (offline, a firewall), the full
    `REQUEST_TIMEOUT_SECS` ran out, or the certificate does not verify (an
    intercepting proxy, a missing CA bundle). The caller's fallback then runs at once."""
    reason = getattr(
        error, "reason", error
    )  # a URLError wraps the socket's error
    return isinstance(
        reason,
        (
            socket.gaierror,
            ConnectionRefusedError,
            TimeoutError,
            socket.timeout,
            ssl.SSLCertVerificationError,
        ),
    )


def _retry_delay(headers, attempt):
    """How long to wait before try `attempt` + 1: the doubling backoff from
    `RETRY_DELAY_SECS`, `jittered`, or the answer's `Retry-After` when it asks
    for longer (in seconds; an HTTP-date one, which ECR does not send, is not
    read). Either way at most `MAX_RETRY_DELAY_SECS`."""
    backoff = jittered(RETRY_DELAY_SECS * 2 ** (attempt - 1))
    try:
        asked = float((headers or {}).get("Retry-After"))
    except (TypeError, ValueError):
        asked = 0.0
    return min(max(backoff, asked), MAX_RETRY_DELAY_SECS)


def _request(open_, url, headers, limit):
    """(status, headers, body) of an https GET, reading at most `limit` bytes.

    An answer that says nothing about the image is tried again, up to
    `REQUEST_ATTEMPTS` times: a throttled or failed status
    (`RETRYABLE_STATUSES`), or a connection that carried no answer at all.
    Only the last try's outcome is reported, so a throttled registry (ECR
    Public answers anonymous reads at a low rate per IP) does not fail a
    `local run` that would succeed a second later.
    """
    if urllib.parse.urlsplit(url).scheme != "https":
        raise RegistryError(f"{url}: not https")
    req = urllib.request.Request(url, headers=headers, method="GET")
    attempt = 1
    while True:
        last = attempt == REQUEST_ATTEMPTS
        answer_headers = None
        try:
            resp = open_(req, timeout=REQUEST_TIMEOUT_SECS)
        except urllib.error.HTTPError as e:
            with e:
                if last or e.code not in RETRYABLE_STATUSES:
                    return e.code, e.headers, b""
                answer_headers = e.headers
        except ValueError as e:
            raise RegistryError(
                f"{urllib.parse.urlsplit(url).netloc}: {e}"
            ) from e
        except (OSError, http.client.HTTPException) as e:
            # urllib.error.URLError too, and a malformed status line or a response
            # cut short before its headers (http.client.BadStatusLine,
            # IncompleteRead, which are not OSErrors): no answer, so the next try
            # may get one.
            if last or _no_answer_is_final(e):
                raise RegistryError(
                    f"{urllib.parse.urlsplit(url).netloc}: {e}"
                ) from e
        else:
            with resp:
                try:
                    body = resp.read(limit + 1)
                except ValueError as e:
                    # A response that cannot be read at all: no try will read it.
                    raise RegistryError(
                        f"{urllib.parse.urlsplit(url).netloc}: {e}"
                    ) from e
                except (OSError, http.client.HTTPException) as e:
                    # A stall, a reset or a body cut short after the headers: no whole
                    # answer, so the next try may get one, as for one that carried none.
                    if last or _no_answer_is_final(e):
                        raise RegistryError(
                            f"{urllib.parse.urlsplit(url).netloc}: {e}"
                        ) from e
                    time.sleep(_retry_delay(None, attempt))
                    attempt += 1
                    continue
                if last or resp.status not in RETRYABLE_STATUSES:
                    # Only an answer that is returned is held to `limit`: a
                    # retried one (a gateway's error page) may be larger, and is dropped.
                    if len(body) > limit:
                        raise RegistryError(
                            f"{url}: answer over {limit} bytes"
                        )
                    return resp.status, resp.headers, body
                answer_headers = resp.headers
        time.sleep(_retry_delay(answer_headers, attempt))
        attempt += 1
