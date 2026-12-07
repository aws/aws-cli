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
"""Which local backend image ``local run`` may start: a tag resolved to the
digest its signature verifies for, and the tags verified on earlier runs.
"""

import collections
import json
import os
import re
import time
from pathlib import Path

from awscli.customizations.amplifygen3.local._registry import (
    PUBLIC_REGISTRY,
    RegistryError,
    digest_of,
)
from awscli.customizations.amplifygen3.local._shared import (
    read_json_object,
    write_json_object,
)
from awscli.customizations.amplifygen3.local._signature import (
    TRUSTED_SIGNING_PROFILE_SHA256,
    RevocationUnavailable,
    Revoked,
    signer_revocation,
    trust_profile_sha256,
    trust_registry_account,
    verify_image_signatures,
)

PUBLIC_IMAGE_REPOSITORY = "public.ecr.aws/k2e6k2x7/local"
# Another repository holding the release's tags (`current`, its versions,
# `mailpit-current`), which `local run` then reads the release from in place of
# ECR Public, for a test runner or a canary. It must be on Amazon ECR or ECR
# Public, and its images are trusted as the release's: signed by the release
# signing profile alone (`trusts_for`).
RELEASE_REPOSITORY_ENV = "AWS_AMPLIFY_LOCAL_IMAGE_REPOSITORY"
CURRENT_TAG = "current"
# The Mailpit release `local run` starts beside the released backend, whatever
# version the backend is pinned to.
MAILPIT_CURRENT_TAG = "mailpit-current"
IMAGE_VERSION_ENV = "AWS_AMPLIFY_LOCAL_IMAGE_VERSION"
# A tag, by the OCI distribution spec's grammar, less the names the release
# repository keeps for its other tags. Looser than the versions a release may
# use, so every released version can be pinned.
_VERSION = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_NOT_A_VERSION = re.compile(r"^(current|mailpit|latest)", re.I)
# The version a release's index names, inside the signed bytes.
VERSION_ANNOTATION = "org.opencontainers.image.version"
# How long after its last check a tag's digest may run while the registry
# cannot be read.
OFFLINE_MAX_AGE_SECS = 7 * 24 * 3600
VERIFIED_TAGS_FILE = (
    Path.home() / ".aws" / "amplifygen3" / "verified-image-tags.json"
)

_ECR_HOST = re.compile(r"^(\d{12})\.dkr\.ecr\.([a-z0-9-]+)\.amazonaws\.com$")
# A repository path, by the OCI distribution spec's grammar.
_REPOSITORY_PATH = re.compile(
    r"^[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*$"
)

# `digest` verified for `reference`; `version` is the one its index names (None
# for a release before names were signed); `revocation_error` says why AWS Signer
# could not be asked, when it could not.
Checked = collections.namedtuple(
    "Checked", "digest version revocation_checked revocation_error"
)


class SignaturesUnreadable(Exception):
    """The registry named `digest` for a reference, but its signatures could
    not be read. Not a ``RegistryError``: once the registry has named a
    digest, no other digest may run in its place, offline record or not."""

    def __init__(self, digest, cause):
        super().__init__(f"{digest}: {cause}")
        self.digest = digest


def is_version(value):
    return bool(_VERSION.match(value)) and not _NOT_A_VERSION.match(value)


def release_repository():
    """The repository the release is read from: RELEASE_REPOSITORY_ENV when
    set, else PUBLIC_IMAGE_REPOSITORY."""
    return (
        os.environ.get(RELEASE_REPOSITORY_ENV, "").strip().rstrip("/")
        or PUBLIC_IMAGE_REPOSITORY
    )


def is_release_repository(uri):
    """Whether `uri` names a repository alone, on Amazon ECR or ECR Public: a
    registry and a repository path, with no scheme, tag or digest."""
    registry, _, path = uri.partition("/")
    return (
        registry == PUBLIC_REGISTRY or bool(_ECR_HOST.match(registry))
    ) and bool(_REPOSITORY_PATH.match(path))


def is_released(registry, repository):
    return f"{registry}/{repository}" == release_repository()


def trusts_for(registry, repository):
    """Which signing profiles may sign an image in `registry`, or None when no
    rule applies (not an Amazon ECR registry). The release, wherever it is
    read from, and anything on ECR Public (whose host names no account) trust
    the release signing profile alone; any other ECR repository, any profile
    in its own account and Region."""
    if registry == PUBLIC_REGISTRY or is_released(registry, repository):
        return trust_profile_sha256(TRUSTED_SIGNING_PROFILE_SHA256)
    m = _ECR_HOST.match(registry)
    return trust_registry_account(m.group(1), m.group(2)) if m else None


def check(
    registry, repository, reference, trusts, session, now=None, root_der=None
):
    """Resolve `reference` (a tag or digest) in `registry` (a
    ``_registry.Registry``) to its manifest's digest and verify its
    signatures, asking AWS Signer about revocation with `session`'s
    credentials. Returns a ``Checked``. A revoked digest is dropped from the
    verified tags before ``Revoked`` is raised; ``SignatureError``
    propagates, as do the registry's ``RegistryError`` / ``NotFound`` when the
    manifest cannot be read. Once it has been read, a registry failure is
    ``SignaturesUnreadable``. `now` and `root_der` are
    ``verify_image_signatures``' (tests)."""
    manifest, media_type = registry.manifest(repository, reference)
    digest = digest_of(manifest)
    errors = []
    revocation = None
    if session is not None:
        ask = signer_revocation(session)

        def revocation(signature):
            try:
                return ask(signature)
            except RevocationUnavailable as e:
                errors.append(str(e))
                raise

    try:
        verified = verify_image_signatures(
            registry,
            repository,
            digest,
            manifest,
            media_type,
            trusts,
            revocation=revocation,
            now=now,
            root_der=root_der,
        )
    except Revoked:
        forget(digest)
        raise
    except RegistryError as e:
        raise SignaturesUnreadable(digest, e) from e
    reason = (
        None
        if verified.revocation_checked
        else (errors[0] if errors else "no AWS session")
    )
    return Checked(
        digest, signed_version(manifest), verified.revocation_checked, reason
    )


def signed_version(manifest):
    try:
        annotations = json.loads(manifest).get("annotations")
    except (ValueError, AttributeError):
        return None
    version = (
        annotations.get(VERSION_ANNOTATION)
        if isinstance(annotations, dict)
        else None
    )
    return version if isinstance(version, str) and version else None


def _load():
    return read_json_object(VERIFIED_TAGS_FILE)


def _save(doc):
    write_json_object(VERIFIED_TAGS_FILE, doc)


def record(repository_uri, tag, digest, now=None, version=None):
    """Remember that `tag` of `repository_uri` named `digest` when it was last
    verified, and the release version its signed index names, if any (an offline
    run checks it as an online one does). Raises OSError when the file cannot be
    written."""
    doc = _load()
    tags = doc.get(repository_uri)
    if not isinstance(tags, dict):
        tags = doc[repository_uri] = {}
    entry = {
        "digest": digest,
        "verified_at": int(now if now is not None else time.time()),
    }
    if isinstance(version, str) and version:
        entry["version"] = version
    tags[tag] = entry
    _save(doc)


def recorded_version(reference):
    """The release version recorded with `reference` (``<repository>@sha256:...``)
    when it was verified, or None when none was recorded (an image that is not
    a release names none)."""
    repository_uri, sep, digest = reference.partition("@")
    tags = _load().get(repository_uri) if sep else None
    for entry in tags.values() if isinstance(tags, dict) else ():
        if (
            isinstance(entry, dict)
            and entry.get("digest") == digest
            and isinstance(entry.get("version"), str)
            and entry["version"]
        ):
            return entry["version"]
    return None


def forget(digest):
    """Drop every tag that names `digest` (it is revoked). Best effort: a
    revoked digest is refused online whether or not this is written."""
    doc = _load()
    changed = False
    for tags in doc.values():
        if not isinstance(tags, dict):
            continue
        for tag in [
            t
            for t, e in tags.items()
            if isinstance(e, dict) and e.get("digest") == digest
        ]:
            del tags[tag]
            changed = True
    if changed:
        try:
            _save(doc)
        except OSError:
            pass


def verified_here(reference, now=None):
    """Whether `reference` (``<repository>@sha256:...``) is a digest this machine
    verified for a tag of that repository at most ``OFFLINE_MAX_AGE_SECS`` ago.

    Read from this user's ``VERIFIED_TAGS_FILE``, which no project file can
    write, so a reference copied into amplify.local.json proves nothing on
    its own. The record keeps one digest per tag, so once a tag moves (or the
    check ages out), the digest it named before is no longer "verified here".
    """
    repository_uri, sep, digest = reference.partition("@")
    tags = _load().get(repository_uri) if sep else None
    if not isinstance(tags, dict):
        return False
    now = now if now is not None else time.time()
    for entry in tags.values():
        if (
            isinstance(entry, dict)
            and entry.get("digest") == digest
            and isinstance(entry.get("verified_at"), int)
            and 0 <= now - entry["verified_at"] <= OFFLINE_MAX_AGE_SECS
        ):
            return True
    return False


def cached(tag, exists, repository_uri, now=None):
    """(image reference, age in seconds) of the digest `tag` of `repository_uri`
    named when it was last verified, if that was at most
    ``OFFLINE_MAX_AGE_SECS`` ago and `exists(reference)` (the local image store
    has it); else None."""
    now = now if now is not None else time.time()
    best = None
    for uri, tags in _load().items():
        if uri != repository_uri:
            continue
        entry = tags.get(tag) if isinstance(tags, dict) else None
        if not isinstance(entry, dict) or not isinstance(
            entry.get("digest"), str
        ):
            continue
        age = (
            now - entry.get("verified_at", 0)
            if isinstance(entry.get("verified_at"), int)
            else None
        )
        if age is None or not 0 <= age <= OFFLINE_MAX_AGE_SECS:
            continue
        ref = f"{uri}@{entry['digest']}"
        if (best is None or age < best[1]) and exists(ref):
            best = (ref, age)
    return best
