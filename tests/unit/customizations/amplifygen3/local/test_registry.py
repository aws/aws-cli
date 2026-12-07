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
import base64
import http.client
import io
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import unittest
import unittest.mock
import urllib.error
import urllib.parse
import urllib.request

import awscli
from awscli.customizations.amplifygen3.local import _registry as reg
from tests.unit.customizations.amplifygen3.local import signature_fixtures as f
from tests.unit.customizations.amplifygen3.loopback_http import (
    LoopbackServer,
    QuietHandler,
)

HOST = "111122223333.dkr.ecr.us-east-2.amazonaws.com"
REPO = "amplify-local"
SIG = reg.NOTARY_SIGNATURE_ARTIFACT_TYPE


def _headers(**values):
    msg = http.client.HTTPMessage()
    for k, v in values.items():
        msg[k.replace("_", "-")] = v
    return msg


class _Response(io.BytesIO):
    def __init__(self, status, headers, body):
        super().__init__(body)
        self.status, self.headers = status, headers


class FakeOpener:
    """Serves canned answers by URL and records each request's URL and headers."""

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.requests = []

    def route(self, url, status=200, body=b"", **headers):
        self.routes[url] = (status, _headers(**headers), body)

    def open(self, req, timeout):
        assert timeout == reg.REQUEST_TIMEOUT_SECS
        self.requests.append((req.full_url, dict(req.header_items())))
        if req.full_url not in self.routes:
            raise urllib.error.URLError("connection refused")
        status, headers, body = self.routes[req.full_url]
        if status >= 300:
            raise urllib.error.HTTPError(
                req.full_url, status, "error", headers, io.BytesIO(body)
            )
        return _Response(status, headers, body)


def _registry(opener):
    return reg.Registry.with_login(HOST, "AWS", "s3cret", opener=opener)


def _url(path):
    return f"https://{HOST}{path}"


def _referrers_url(digest):
    return _url(
        f"/v2/{REPO}/referrers/{digest}?artifactType="
        + urllib.parse.quote(SIG, safe="")
    )


def _descriptor(n, artifact_type=SIG):
    return {
        "mediaType": reg.OCI_MANIFEST,
        "digest": "sha256:" + f"{n:02x}" * 32,
        "artifactType": artifact_type,
        "size": 100,
    }


def _index(*descriptors):
    return json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": reg.OCI_INDEX,
            "manifests": list(descriptors),
        }
    ).encode()


class ManifestTest(unittest.TestCase):
    def test_reads_by_digest_with_the_login(self):
        opener = FakeOpener()
        opener.route(
            _url(f"/v2/{REPO}/manifests/{f.TARGET_DIGEST}"),
            body=f.TARGET_INDEX,
            Content_Type=reg.DOCKER_LIST,
        )
        body, media_type = _registry(opener).manifest(REPO, f.TARGET_DIGEST)
        self.assertEqual(body, f.TARGET_INDEX)
        # The manifest's own mediaType wins over the Content-Type header.
        self.assertEqual(media_type, reg.OCI_INDEX)
        _, headers = opener.requests[0]
        self.assertEqual(
            headers["Authorization"],
            "Basic " + base64.b64encode(b"AWS:s3cret").decode(),
        )
        self.assertEqual(
            headers["Accept"].split(", "), list(reg.MANIFEST_TYPES)
        )

    def test_refuses_other_bytes_for_a_digest(self):
        opener = FakeOpener()
        opener.route(
            _url(f"/v2/{REPO}/manifests/{f.TARGET_DIGEST}"),
            body=f.TARGET_INDEX + b"\n",
        )
        with self.assertRaisesRegex(reg.RegistryError, "other bytes"):
            _registry(opener).manifest(REPO, f.TARGET_DIGEST)

    def test_a_tag_is_resolved_by_hashing_the_bytes_not_a_header(self):
        # Anonymous ECR Public sends no Docker-Content-Digest; a wrong one
        # changes nothing either: the caller takes digest_of(bytes).
        for headers in ({}, {"Docker_Content_Digest": "sha256:" + "0" * 64}):
            with self.subTest(headers=headers):
                opener = FakeOpener()
                opener.route(
                    _url(f"/v2/{REPO}/manifests/current"),
                    body=f.TARGET_INDEX,
                    **headers,
                )
                body, _ = _registry(opener).manifest(REPO, "current")
                self.assertEqual(reg.digest_of(body), f.TARGET_DIGEST)

    def test_the_content_type_is_used_when_the_manifest_names_none(self):
        opener = FakeOpener()
        opener.route(
            _url(f"/v2/{REPO}/manifests/v1"),
            body=b'{"schemaVersion":2}',
            Content_Type=reg.OCI_MANIFEST + "; charset=utf-8",
        )
        self.assertEqual(
            _registry(opener).manifest(REPO, "v1")[1], reg.OCI_MANIFEST
        )

    def test_not_found_and_refused_are_told_apart(self):
        opener = FakeOpener()
        opener.route(_url(f"/v2/{REPO}/manifests/gone"), status=404)
        opener.route(_url(f"/v2/{REPO}/manifests/denied"), status=403)
        with self.assertRaises(reg.NotFound):
            _registry(opener).manifest(REPO, "gone")
        with self.assertRaises(reg.RegistryError) as raised:
            _registry(opener).manifest(REPO, "denied")
        self.assertNotIsInstance(raised.exception, reg.NotFound)
        self.assertIn("HTTP 403", str(raised.exception))

    def test_unreachable_is_a_registry_error(self):
        with self.assertRaisesRegex(reg.RegistryError, HOST):
            _registry(FakeOpener()).manifest(REPO, "current")

    def test_refuses_an_answer_over_the_limit_or_not_json(self):
        opener = FakeOpener()
        opener.route(
            _url(f"/v2/{REPO}/manifests/big"),
            body=b" " * (reg.MAX_MANIFEST_BYTES + 1),
        )
        opener.route(_url(f"/v2/{REPO}/manifests/html"), body=b"<html>")
        with self.assertRaisesRegex(reg.RegistryError, "over"):
            _registry(opener).manifest(REPO, "big")
        with self.assertRaisesRegex(reg.RegistryError, "not a JSON manifest"):
            _registry(opener).manifest(REPO, "html")


class BlobTest(unittest.TestCase):
    def test_follows_a_redirect_without_the_registry_login(self):
        digest = reg.digest_of(f.ENVELOPE)
        storage = "https://storage.example.com/blob?X-Amz-Signature=abc"
        opener = FakeOpener()
        opener.route(
            _url(f"/v2/{REPO}/blobs/{digest}"), status=307, Location=storage
        )
        opener.route(storage, body=f.ENVELOPE)
        self.assertEqual(_registry(opener).blob(REPO, digest), f.ENVELOPE)
        (first, first_headers), (second, second_headers) = opener.requests
        self.assertIn("Authorization", first_headers)
        self.assertEqual(second, storage)
        self.assertNotIn("Authorization", second_headers)

    def test_a_relative_redirect_resolves_against_the_registry(self):
        digest = reg.digest_of(b"x")
        opener = FakeOpener()
        opener.route(
            _url(f"/v2/{REPO}/blobs/{digest}"),
            status=302,
            Location="/storage/x",
        )
        opener.route(_url("/storage/x"), body=b"x")
        self.assertEqual(_registry(opener).blob(REPO, digest), b"x")

    def test_refuses_a_redirect_with_no_location_or_a_second_redirect(self):
        digest = reg.digest_of(b"x")
        opener = FakeOpener()
        opener.route(_url(f"/v2/{REPO}/blobs/{digest}"), status=307)
        with self.assertRaisesRegex(reg.RegistryError, "no Location"):
            _registry(opener).blob(REPO, digest)
        opener.route(
            _url(f"/v2/{REPO}/blobs/{digest}"),
            status=307,
            Location="https://a.example/x",
        )
        opener.route(
            "https://a.example/x", status=307, Location="https://b.example/x"
        )
        with self.assertRaisesRegex(reg.RegistryError, "HTTP 307"):
            _registry(opener).blob(REPO, digest)

    def test_refuses_a_redirect_that_is_not_https(self):
        digest = reg.digest_of(b"x")
        for location in (
            "http://storage.example.com/x",
            "file:///etc/passwd",
            "ftp://example.com/x",
        ):
            with self.subTest(location=location):
                opener = FakeOpener()
                opener.route(
                    _url(f"/v2/{REPO}/blobs/{digest}"),
                    status=307,
                    Location=location,
                )
                with self.assertRaisesRegex(reg.RegistryError, "not https"):
                    _registry(opener).blob(REPO, digest)
                self.assertEqual(len(opener.requests), 1)

    def test_refuses_other_bytes_a_bad_digest_or_too_many_bytes(self):
        digest = reg.digest_of(b"x")
        opener = FakeOpener()
        opener.route(_url(f"/v2/{REPO}/blobs/{digest}"), body=b"y")
        with self.assertRaisesRegex(reg.RegistryError, "other bytes"):
            _registry(opener).blob(REPO, digest)
        with self.assertRaisesRegex(reg.RegistryError, "not a sha256 digest"):
            _registry(opener).blob(REPO, "sha256:../../x")
        big = b"z" * (reg.MAX_BLOB_BYTES + 1)
        opener.route(_url(f"/v2/{REPO}/blobs/{reg.digest_of(big)}"), body=big)
        with self.assertRaisesRegex(reg.RegistryError, "over"):
            _registry(opener).blob(REPO, reg.digest_of(big))


class ReferrersTest(unittest.TestCase):
    def test_reads_every_page_and_keeps_only_signatures(self):
        opener = FakeOpener()
        page_two = (
            f"/v2/{REPO}/referrers/{f.TARGET_DIGEST}?artifactType=x&last=abc"
        )
        opener.route(
            _referrers_url(f.TARGET_DIGEST),
            body=_index(
                _descriptor(1),
                _descriptor(2, "application/vnd.example.sbom"),
                {"digest": "not-a-digest", "artifactType": SIG},
            ),
            Link=f'<{page_two}>; rel="next"',
        )
        opener.route(_url(page_two), body=_index(_descriptor(3)))
        found = _registry(opener).referrers(REPO, f.TARGET_DIGEST)
        self.assertEqual(
            [d["digest"] for d in found],
            [_descriptor(1)["digest"], _descriptor(3)["digest"]],
        )
        self.assertTrue(all("Authorization" in h for _, h in opener.requests))

    def test_refuses_a_next_page_on_another_host(self):
        opener = FakeOpener()
        opener.route(
            _referrers_url(f.TARGET_DIGEST),
            body=_index(_descriptor(1)),
            Link='<https://attacker.example/v2/x>; rel="next"',
        )
        with self.assertRaisesRegex(reg.RegistryError, "another host"):
            _registry(opener).referrers(REPO, f.TARGET_DIGEST)
        self.assertEqual(len(opener.requests), 1)

    def test_refuses_a_next_page_over_http(self):
        opener = FakeOpener()
        opener.route(
            _referrers_url(f.TARGET_DIGEST),
            body=_index(_descriptor(1)),
            Link=f'<http://{HOST}/v2/{REPO}/referrers/x>; rel="next"',
        )
        with self.assertRaisesRegex(reg.RegistryError, "another host"):
            _registry(opener).referrers(REPO, f.TARGET_DIGEST)
        self.assertEqual(len(opener.requests), 1)

    def test_refuses_more_pages_than_the_limit(self):
        opener = FakeOpener()
        opener.route(
            _referrers_url(f.TARGET_DIGEST),
            body=_index(_descriptor(1)),
            Link=f'<{_referrers_url(f.TARGET_DIGEST)}>; rel="next"',
        )
        with self.assertRaisesRegex(reg.RegistryError, "more than"):
            _registry(opener).referrers(REPO, f.TARGET_DIGEST)
        self.assertEqual(len(opener.requests), reg.REFERRERS_MAX_PAGES)

    def test_falls_back_to_the_tag_schema(self):
        tag = _url(
            f"/v2/{REPO}/manifests/" + f.TARGET_DIGEST.replace(":", "-")
        )
        for name, api in (
            ("no referrers API", (404, b"")),
            ("an empty list", (200, _index())),
        ):
            with self.subTest(name):
                opener = FakeOpener()
                opener.route(
                    _referrers_url(f.TARGET_DIGEST), status=api[0], body=api[1]
                )
                opener.route(tag, body=_index(_descriptor(7)))
                found = _registry(opener).referrers(REPO, f.TARGET_DIGEST)
                self.assertEqual(
                    [d["digest"] for d in found], [_descriptor(7)["digest"]]
                )

    def test_no_referrers_anywhere_is_none(self):
        opener = FakeOpener()
        opener.route(_referrers_url(f.TARGET_DIGEST), status=404)
        opener.route(
            _url(f"/v2/{REPO}/manifests/" + f.TARGET_DIGEST.replace(":", "-")),
            status=404,
        )
        self.assertEqual(
            _registry(opener).referrers(REPO, f.TARGET_DIGEST), []
        )

    def test_a_refused_referrers_call_is_an_error_not_an_empty_list(self):
        opener = FakeOpener()
        opener.route(_referrers_url(f.TARGET_DIGEST), status=401)
        with self.assertRaisesRegex(reg.RegistryError, "HTTP 401"):
            _registry(opener).referrers(REPO, f.TARGET_DIGEST)

    def test_refuses_a_bad_digest_or_an_unreadable_index(self):
        with self.assertRaisesRegex(reg.RegistryError, "not a sha256 digest"):
            _registry(FakeOpener()).referrers(REPO, "current")
        opener = FakeOpener()
        opener.route(_referrers_url(f.TARGET_DIGEST), body=b"[]")
        with self.assertRaisesRegex(
            reg.RegistryError, "unreadable referrers index"
        ):
            _registry(opener).referrers(REPO, f.TARGET_DIGEST)


class _FlakyOpener(FakeOpener):
    """Answers one URL with `answers` in turn: a status, a (status, headers)
    pair, a `_Response` to return as it is, or an exception to raise instead of
    answering."""

    BODY = (
        b'{"schemaVersion":2,"mediaType":"' + reg.OCI_MANIFEST.encode() + b'"}'
    )

    def __init__(self, answers):
        super().__init__()
        self.answers = list(answers)

    def open(self, req, timeout):
        self.requests.append((req.full_url, dict(req.header_items())))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, _Response):
            return answer
        status, headers = answer if isinstance(answer, tuple) else (answer, {})
        if status >= 300:
            raise urllib.error.HTTPError(
                req.full_url,
                status,
                "error",
                _headers(**headers),
                io.BytesIO(b""),
            )
        return _Response(status, _headers(**headers), self.BODY)


class _DroppedBody(_Response):
    """A 200 whose connection drops after the headers, before the body."""

    def __init__(self, error):
        super().__init__(200, _headers(), b"")
        self.error = error

    def read(self, *_):
        raise self.error


class FlakyReadTest(unittest.TestCase):
    """A throttled read and a dropped connection are a registry's passing
    trouble, not its answer about the image: the read that follows them gets
    the manifest. Only the opener is faked, so this holds whatever the retry
    loop looks like inside."""

    def _manifest(self, *answers):
        try:
            return _registry(_FlakyOpener(answers)).manifest(REPO, "current")[
                0
            ]
        except reg.RegistryError as e:
            self.fail(f"a flaky registry read failed the image read: {e}")

    def test_a_throttled_read_gets_the_manifest_on_the_next_try(self):
        # ECR Public answers anonymous reads at a low rate per IP.
        self.assertEqual(self._manifest(429, 200), _FlakyOpener.BODY)

    def test_a_dropped_connection_gets_the_manifest_on_the_next_try(self):
        self.assertEqual(
            self._manifest(urllib.error.URLError("connection reset"), 200),
            _FlakyOpener.BODY,
        )


class FinalNoAnswerTest(unittest.TestCase):
    """A read that cannot get an answer on another try either is a RegistryError at
    once, so `local run` falls back to the offline record without
    waiting out the retries: offline, a firewall, a timeout already waited out, a
    certificate that does not verify."""

    def test_each_is_tried_once(self):
        for name, error in (
            (
                "no name",
                urllib.error.URLError(
                    socket.gaierror(-2, "Name or service not known")
                ),
            ),
            (
                "refused",
                urllib.error.URLError(
                    ConnectionRefusedError(111, "Connection refused")
                ),
            ),
            ("timeout", socket.timeout("timed out")),
            (
                "certificate",
                urllib.error.URLError(
                    ssl.SSLCertVerificationError(
                        1,
                        "certificate verify failed: unable to get local issuer",
                    )
                ),
            ),
        ):
            with self.subTest(name):
                opener = _FlakyOpener([error, 200])
                with self.assertRaises(reg.RegistryError):
                    _registry(opener).manifest(REPO, "current")
                self.assertEqual(len(opener.requests), 1)


class RetryTest(unittest.TestCase):
    """An answer that says nothing about the image -- ECR Public throttling the
    read, a gateway failure, a connection that carried no answer -- is read
    again instead of failing the `local run` that asked."""

    def _read(self, *answers):
        """(result or raised error, requests made, delays slept) of a manifest
        read answered with `answers`."""
        opener = _FlakyOpener(answers)
        slept = []
        with unittest.mock.patch.object(
            reg.time, "sleep", side_effect=slept.append
        ):
            try:
                result = _registry(opener).manifest(REPO, "current")[0]
            except reg.RegistryError as e:
                result = e
        return result, len(opener.requests), slept

    def test_a_throttled_or_failed_answer_is_read_again_after_a_growing_delay(
        self,
    ):
        for status in sorted(reg.RETRYABLE_STATUSES):
            with self.subTest(status=status):
                body, requests, slept = self._read(status, status, 200)
                self.assertEqual(body, _FlakyOpener.BODY)
                self.assertEqual(requests, 3)
                self.assertEqual(
                    slept, [reg.RETRY_DELAY_SECS, reg.RETRY_DELAY_SECS * 2]
                )

    def test_a_connection_that_carried_no_answer_is_tried_again(self):
        body, requests, slept = self._read(
            urllib.error.URLError("connection reset"), 200
        )
        self.assertEqual(body, _FlakyOpener.BODY)
        self.assertEqual((requests, slept), (2, [reg.RETRY_DELAY_SECS]))

    def test_a_malformed_or_cut_short_response_before_its_headers_is_tried_again(
        self,
    ):
        # http.client errors that are not OSErrors, raised while the response is read.
        for error in (
            http.client.BadStatusLine("garbage"),
            http.client.IncompleteRead(b"HTTP/1.1"),
        ):
            with self.subTest(error=type(error).__name__):
                self.assertNotIsInstance(error, OSError)
                body, requests, slept = self._read(error, 200)
                self.assertEqual(body, _FlakyOpener.BODY)
                self.assertEqual(
                    (requests, slept), (2, [reg.RETRY_DELAY_SECS])
                )
                error_seen, requests, _ = self._read(
                    *[error] * reg.REQUEST_ATTEMPTS
                )
                self.assertIsInstance(error_seen, reg.RegistryError)
                self.assertEqual(requests, reg.REQUEST_ATTEMPTS)

    def test_a_connection_dropped_while_reading_the_body_is_tried_again(self):
        for error in (
            http.client.IncompleteRead(b"par"),
            ConnectionResetError("reset"),
        ):
            with self.subTest(error=type(error).__name__):
                body, requests, slept = self._read(_DroppedBody(error), 200)
                self.assertEqual(body, _FlakyOpener.BODY)
                self.assertEqual(
                    (requests, slept), (2, [reg.RETRY_DELAY_SECS])
                )
                # On the last try it is a RegistryError, as every read failure is.
                error_seen, requests, _ = self._read(
                    *[_DroppedBody(error) for _ in range(reg.REQUEST_ATTEMPTS)]
                )
                self.assertIsInstance(error_seen, reg.RegistryError)
                self.assertEqual(requests, reg.REQUEST_ATTEMPTS)

    def test_a_retried_answer_with_a_large_error_page_is_still_retried(self):
        big = _Response(
            503, _headers(), b"<html>" + b"x" * (reg.MAX_MANIFEST_BYTES + 10)
        )
        body, requests, slept = self._read(big, 200)
        self.assertEqual(body, _FlakyOpener.BODY)
        self.assertEqual((requests, slept), (2, [reg.RETRY_DELAY_SECS]))

    def test_a_backoff_delay_is_jittered_down_by_up_to_half(self):
        for draw, expected in (
            (0.0, 2.0),
            (0.5, 1.5),
            (0.999, 2.0 * (1 - 0.5 * 0.999)),
        ):
            with (
                self.subTest(draw=draw),
                unittest.mock.patch.object(reg, "_random", lambda d=draw: d),
            ):
                self.assertAlmostEqual(reg.jittered(2.0), expected)
        # The real source spreads delays over [d / 2, d].
        with unittest.mock.patch.object(reg, "_random", reg.random.random):
            delays = {reg.jittered(2.0) for _ in range(50)}
        self.assertTrue(all(1.0 <= d <= 2.0 for d in delays))
        self.assertGreater(len(delays), 1)

    def test_a_retry_after_is_never_shortened_by_the_jitter(self):
        with unittest.mock.patch.object(reg, "_random", lambda: 0.999):
            self.assertEqual(reg._retry_delay({"Retry-After": "3"}, 1), 3.0)
            self.assertLess(
                reg._retry_delay(None, 2), reg.RETRY_DELAY_SECS * 2
            )

    def test_the_last_answer_is_reported_once_every_try_is_used(self):
        error, requests, slept = self._read(*[429] * reg.REQUEST_ATTEMPTS)
        self.assertIsInstance(error, reg.RegistryError)
        self.assertIn("HTTP 429", str(error))
        self.assertEqual(requests, reg.REQUEST_ATTEMPTS)
        self.assertEqual(len(slept), reg.REQUEST_ATTEMPTS - 1)
        error, requests, _ = self._read(
            *[urllib.error.URLError("reset")] * reg.REQUEST_ATTEMPTS
        )
        self.assertIn("reset", str(error))
        self.assertEqual(requests, reg.REQUEST_ATTEMPTS)

    def test_the_registrys_own_answer_about_the_image_is_not_retried(self):
        # 403 (no grant), 404 (no such tag): the same credentials get it again.
        for status, expected in ((403, "HTTP 403"), (404, "not found")):
            with self.subTest(status=status):
                error, requests, slept = self._read(status, 200)
                self.assertIn(expected, str(error))
                self.assertEqual((requests, slept), (1, []))

    def test_a_retry_after_in_seconds_is_waited_out_up_to_the_cap(self):
        for after, delay in (
            ("3", 3.0),
            ("600", reg.MAX_RETRY_DELAY_SECS),
            ("0", reg.RETRY_DELAY_SECS),
            # An HTTP-date Retry-After, which ECR does not send.
            ("Wed, 21 Oct 2026 07:28:00 GMT", reg.RETRY_DELAY_SECS),
        ):
            with self.subTest(after=after):
                _, _, slept = self._read((429, {"Retry_After": after}), 200)
                self.assertEqual(slept, [delay])

    def test_a_throttled_answer_the_opener_returns_rather_than_raises_is_retried(
        self,
    ):
        body, requests, slept = self._read(
            _Response(503, _headers(Retry_After="2"), b""), 200
        )
        self.assertEqual(body, _FlakyOpener.BODY)
        self.assertEqual((requests, slept), (2, [2.0]))


class PublicRegistryTest(unittest.TestCase):
    TOKEN_URL = (
        "https://public.ecr.aws/token/?scope=repository%3Aexample%2Flocal%3Apull"
        "&service=public.ecr.aws"
    )

    def test_reads_anonymously_with_a_pull_token(self):
        opener = FakeOpener()
        opener.route(self.TOKEN_URL, body=b'{"token":"t0k"}')
        opener.route(
            f"https://public.ecr.aws/v2/example/local/manifests/{f.TARGET_DIGEST}",
            body=f.TARGET_INDEX,
        )
        registry = reg.Registry.public("example/local", opener=opener)
        self.assertEqual(
            registry.manifest("example/local", f.TARGET_DIGEST)[0],
            f.TARGET_INDEX,
        )
        (_, token_headers), (_, headers) = opener.requests
        self.assertNotIn("Authorization", token_headers)
        self.assertEqual(headers["Authorization"], "Bearer t0k")

    def test_a_refused_or_unreadable_token_is_a_registry_error(self):
        for name, route in (
            ("refused", {"status": 429}),
            ("not json", {"body": b"<html>"}),
            ("no token", {"body": b"{}"}),
        ):
            with self.subTest(name), self.assertRaises(reg.RegistryError):
                opener = FakeOpener()
                opener.route(self.TOKEN_URL, **route)
                reg.Registry.public("example/local", opener=opener)

    def test_a_registry_with_no_login_sends_no_authorization(self):
        opener = FakeOpener()
        opener.route(_url(f"/v2/{REPO}/manifests/v1"), body=b"{}")
        reg.Registry(HOST, opener=opener).manifest(REPO, "v1")
        self.assertNotIn("Authorization", opener.requests[0][1])


class _PlainOpener:
    """Sends each registry request to `base` over plain http on a real socket, with
    no proxy, waiting at most `timeout`: what a read raises is the standard library's
    own, not a fake's."""

    def __init__(self, base, timeout=0.5):
        self.base, self.timeout = base, timeout
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), reg._NoRedirect()
        )

    def open(self, req, timeout):
        path = urllib.parse.urlsplit(req.full_url).path
        plain = urllib.request.Request(
            self.base + path, headers=dict(req.header_items())
        )
        return self._opener.open(plain, timeout=self.timeout)


class TransportFailureTest(unittest.TestCase):
    """A read the network breaks once it has started (a stall after the headers, a
    reset, a body cut short, an answer that is not HTTP) is a RegistryError, as an
    unreachable registry is, so ``local run`` falls back instead of letting the
    standard library's own exception escape."""

    def setUp(self):
        release = threading.Event()

        class Broken(QuietHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                what = self.path.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
                if what == "garbage":
                    self.wfile.write(b"not http\r\n\r\n")
                    self.close_connection = True
                    return
                self.send_response(200)
                if what == "stall":
                    self.send_header("Content-Length", "10")
                    self.end_headers()
                    self.wfile.flush()
                    release.wait(10)
                else:  # "cut", and the token endpoint: 4 of the 10 bytes it announces
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    self.wfile.write(b"a\r\n0123")
                self.close_connection = True

        server = LoopbackServer(Broken)
        server.__enter__()
        self.addCleanup(server.__exit__)
        self.addCleanup(release.set)
        self.opener = _PlainOpener(server.base)

    def _manifest_error(self, reference):
        with self.assertRaises(reg.RegistryError) as raised:
            reg.Registry(HOST, opener=self.opener).manifest(REPO, reference)
        self.assertIn(HOST, str(raised.exception))
        return raised.exception.__cause__

    def test_a_stall_after_the_headers_is_a_registry_error(self):
        # socket.timeout: TimeoutError from Python 3.10, its own OSError on 3.9.
        self.assertIsInstance(self._manifest_error("stall"), socket.timeout)

    def test_a_body_cut_short_is_a_registry_error(self):
        self.assertIsInstance(
            self._manifest_error("cut"), http.client.IncompleteRead
        )

    def test_an_answer_that_is_not_http_is_a_registry_error(self):
        self.assertIsInstance(
            self._manifest_error("garbage"), http.client.BadStatusLine
        )

    def test_a_reset_mid_body_is_a_registry_error(self):
        class Reset(_Response):
            def read(self, *_):
                raise ConnectionResetError(104, "Connection reset by peer")

        opener = unittest.mock.Mock()
        # A new response per try, as urllib opens: a reset is retried before it is an error.
        opener.open.side_effect = lambda *_, **__: Reset(200, _headers(), b"")
        with self.assertRaisesRegex(reg.RegistryError, "reset"):
            reg.Registry(HOST, opener=opener).manifest(REPO, "current")
        self.assertEqual(opener.open.call_count, reg.REQUEST_ATTEMPTS)

    def test_a_body_read_that_raises_value_error_is_a_registry_error(self):
        # A response in a state it cannot be read in (closed under the read): not
        # an answer, so a RegistryError, and the fallbacks run.
        class Closed(_Response):
            def read(self, *_):
                raise ValueError("I/O operation on closed file.")

        opener = unittest.mock.Mock()
        opener.open.side_effect = lambda *_, **__: Closed(200, _headers(), b"")
        with self.assertRaisesRegex(reg.RegistryError, "closed file"):
            reg.Registry(HOST, opener=opener).manifest(REPO, "current")

    def test_the_anonymous_token_read_fails_the_same_way(self):
        with self.assertRaises(reg.RegistryError) as raised:
            reg.Registry.public("example/local", opener=self.opener)
        self.assertIsInstance(
            raised.exception.__cause__, http.client.IncompleteRead
        )


class TlsTest(unittest.TestCase):
    """Registry reads trust the CLI's ``ca_bundle`` setting or the CA file it
    ships, never Python's default store alone: the AWS CLI installer's Python
    finds no CA there, and every read failed with CERTIFICATE_VERIFY_FAILED."""

    def test_reads_verify_with_an_empty_default_store(self):
        # The installer build's store, in a fresh interpreter: the default context
        # loads nothing, the opener every Registry uses by default still trusts the
        # CA file the CLI ships. Before the fix both were empty.
        code = (
            "import ssl, urllib.request\n"
            "from awscli.customizations.amplifygen3.local import _registry as r\n"
            "h = [x for x in r.https_opener().handlers if isinstance(x, urllib.request.HTTPSHandler)][0]\n"
            "print(len(ssl.create_default_context().get_ca_certs()), len(h._context.get_ca_certs()))\n"
        )
        # The child imports this checkout's awscli, however the runner put it on sys.path.
        root = os.path.dirname(os.path.dirname(awscli.__file__))
        env = dict(
            os.environ,
            SSL_CERT_FILE=os.devnull + "-none",
            SSL_CERT_DIR=os.devnull + "-none",
            PYTHONPATH=os.pathsep.join(
                filter(None, (root, os.environ.get("PYTHONPATH")))
            ),
        )
        out = subprocess.run(
            [sys.executable, "-c", code],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        default, ours = map(int, out.stdout.split())
        if default:
            # Windows, or an OpenSSL wired to the OS store: the default store cannot be emptied here.
            self.skipTest(
                "the default store loads the OS's CAs whatever SSL_CERT_FILE says"
            )
        self.assertGreater(ours, 0)

    def test_a_configured_ca_bundle_wins(self):
        loaded = []
        real = ssl.create_default_context

        def record(cafile=None, **kw):
            loaded.append(cafile)
            return real(cafile=reg.get_cert_path(True))

        with unittest.mock.patch.object(
            reg.ssl, "create_default_context", side_effect=record
        ):
            reg.tls_context("/corp/ca.pem")
        self.assertEqual(loaded, ["/corp/ca.pem"])

    def test_an_unloadable_ca_bundle_falls_back_to_the_shipped_file(self):
        context = reg.tls_context(os.devnull + "-none")
        self.assertGreater(len(context.get_ca_certs()), 0)

    def test_strict_x509_checking_stays_off_as_in_botocore(self):
        # Python 3.13+ turns it on in create_default_context; botocore's context does not.
        self.assertFalse(
            reg.tls_context().verify_flags & ssl.VERIFY_X509_STRICT
        )

    def test_one_https_handler_and_redirects_still_followed_by_hand(self):
        handlers = reg.https_opener().handlers
        self.assertTrue(any(isinstance(h, reg._NoRedirect) for h in handlers))
        # Only ours: a default HTTPSHandler beside it would read with the default store.
        self.assertEqual(
            sum(isinstance(h, urllib.request.HTTPSHandler) for h in handlers),
            1,
        )
