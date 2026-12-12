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
"""``aws amplifygen3 local run`` -- start the local development stack.

Starts the backend and/or the frontend for local development, driven by which
blocks are active in ``amplify.jsonc`` (the same ``deploy`` / ``backend`` mask
``local init --type`` writes):

* an active ``backend`` block boots the all-in-one local backend container
  (gateway + Postgres + auth) plus a Mailpit mail-catcher
  sidecar: it resolves the image, waits for health, and records
  the local endpoint / db URL into amplify.local.json;
* an active ``deploy`` block starts the frontend dev server (the framework's
  ``dev`` script via the detected package manager) in the foreground.

When both are active the backend boots first (detached, health-checked) and then
the frontend dev server runs in the foreground. Without an ``amplify.jsonc``, ``run`` fails:
``aws amplifygen3 local init`` writes one.

The ``--region`` and ``--endpoint-url`` values come from the standard aws-cli
globals (see :meth:`LocalRunCommand._run`, which copies them onto the parsed
args the ported command body reads).
"""

import base64
import collections
import http.client
import json
import logging
import os
import platform
import random
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from awscli.customizations.amplifygen3._progress import (
    TICK_INTERVAL_SECONDS,
    Ticker,
    progress_enabled,
)
from awscli.customizations.amplifygen3.constants import (
    BACKEND_PUBLISHABLE_KEY_ENV,
    BACKEND_URL_ENV,
)
from awscli.customizations.amplifygen3.local._config import (
    GATEWAY_PORT,
    LOCAL_PUBLISHABLE_KEY,
    LOCAL_RESTART_HINT,
    STACK_DB_PORT,
    access_next_steps,
    load_config,
)
from awscli.customizations.amplifygen3.local import _health as _health_mod
from awscli.customizations.amplifygen3.local._db import (
    STACK_ADMIN_LOGIN,
    stack_db_url,
)
from awscli.customizations.amplifygen3.local.migration import apply as _apply
from awscli.customizations.amplifygen3.output import (
    NextStep,
    json_only,
    plural,
)
from awscli.customizations.amplifygen3.migration_core import MIGRATIONS_DIR
from awscli.customizations.amplifygen3.email_templates import TEMPLATES_DIRNAME
from awscli.customizations.amplifygen3.local._auth_config import (
    email_sign_in_settings,
)
from awscli.customizations.amplifygen3.local import _dev_server
from awscli.customizations.amplifygen3.local import _image
from awscli.customizations.amplifygen3.local import _shared as _shared_mod
from awscli.customizations.amplifygen3.local._registry import (
    PUBLIC_REGISTRY,
    NotFound,
    Registry,
    RegistryError,
    https_opener,
    jittered,
)
from awscli.customizations.amplifygen3.local._signature import (
    Revoked,
    SignatureError,
)
from awscli.customizations.amplifygen3.local._output import (
    Output,
)
from awscli.customizations.amplifygen3.multi_env import CHECK_MARK
from awscli.customizations.amplifygen3.framework import (
    DevServer,
    detect_package_manager,
    dev_command_argv,
    dev_script,
    host_is_loopback,
    spawnable_argv,
)
from awscli.customizations.amplifygen3.local._shared import (
    CLIENT_SECRETS_ENV_FILENAME,
    PROJECT_AUTH_CONFIG,
    project_auth_config,
    FRONTEND_ORIGINS_KEY,
    MAIL_NOT_RUNNING,
    MAIL_RESTART_STEPS,
    MAIL_PORT_KEY,
    MAIL_URL_KEY,
    MAILPIT_SMTP_PORT,
    MAILPIT_UI_PORT,
    _pull_refused,
    _runtime_error,
    _secret_ref_regex,
    changed_config_files,
    describe_changed_config,
    check_auth_config,
    check_client_secrets,
    config_check_name,
    config_fingerprint,
    config_labels,
    PORT_RELEASE_WAIT_SECONDS,
    await_port_release,
    container_exists,
    container_running,
    container_trusted_origins,
    ensure_db_password,
    ensure_local_config_gitignored,
    ensure_project_scaffold,
    forget_stopped_logs,
    MailpitPortInUse,
    MailpitStartError,
    NetworkCreateError,
    mail_not_running,
    mail_running,
    mail_status,
    mailpit_container_name,
    mailpit_image,
    PAUSED_STATE,
    container_status,
    mailpit_network_name,
    published_host_port,
    find_free_port,
    port_free as _port_free,
    port_number as _port_number,
    taken_port as _taken_port,
    remove_config_check,
    read_json_object,
    remove_mailpit,
    amplify_app_name,
    container_env,
    local_stack_name,
    recorded_stack_name,
    stack_container_name,
    ensure_mailpit_network,
    network_create_resolution,
    start_mailpit,
    warn_recorded_port_moved,
    warn_undeployable_app_name,
    write_json_object,
)
from awscli.customizations.amplifygen3.local._runtime import (
    NETWORK_CREATE_FAILED,
    PORT_IN_USE,
    require_runtime_answers,
    RUNTIME_RUN_FAILED,
    runtime_cli,
    runtime_name,
    ports_outlive_containers,
    stale_port_hint,
)
from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3.error_category import (
    CLI_ERROR,
    CUSTOMER_ERROR,
    SERVICE_ERROR,
)
from awscli.customizations.amplifygen3.error_kinds import category_for_kind
from awscli.customizations.amplifygen3.exceptions import ReportedFailure

__all__ = ['LocalRunCommand']

LOG = logging.getLogger(__name__)

#: The telemetry ``exitReason`` of a frontend dev server that exited non-zero.
DEV_SERVER_EXITED_REASON = 'DevServerExited'

# The one next step a terminal prints once the backend is up. A stack that was
# already running never had it in JSON, so there it is a terminal's only.
_STATUS = "aws amplifygen3 local status"
_CHECK_STATUS = NextStep("Check the local stack", _STATUS)
_CHECK_STATUS_TERMINAL = NextStep(
    "Check the local stack", _STATUS, in_json=False
)

_ECR_REGION = os.environ.get(
    "AWS_REGION", os.environ.get("AWS_DEFAULT_REGION", "us-east-1")
)
# `run` pulls the release (`_image.release_repository`, ECR Public unless
# `_image.RELEASE_REPOSITORY_ENV` names another copy), its `current` tag or the
# version --image-version pins, run by the digest its signature verifies for.
# Full image URI override, bypassing the release entirely. Set by a test runner
# that already knows the exact image under test. Same env-override convention as
# AWS_AMPLIFY_MAILPIT_IMAGE in _shared.py, under the CLI's AWS_AMPLIFY_* prefix
# (AWS_AMPLIFY_TELEMETRY).
LOCAL_IMAGE_OVERRIDE = os.environ.get("AWS_AMPLIFY_LOCAL_IMAGE")
# The project config `run` reads to decide what to start. This is the JSONC file
# `local init` authors (carrying the active/commented `deploy` + `backend` mask),
# distinct from the plain-JSON amplify.local.json the backend records ports into.
AMPLIFY_CONFIG_FILENAME = "amplify.jsonc"
# The port `run` plans for the frontend dev server, passed to it as PORT. Next.js,
# Create React App and Nuxt read PORT; the servers that ignore it (Vite and the
# frameworks built on it, Astro, Angular) also get a port flag
# (framework.DevServer.port_args), unless their own config file sets one. Planning it matters because a
# project recorded before DEFAULT_GATEWAY_PORT may hold its gateway on 3000: see
# `_shared.py` `LOOPBACK_PROBES` for why both can bind it at once.
FRONTEND_PORT_ENV = "PORT"
DEFAULT_FRONTEND_PORT = 3000
# The host `run` gives a dev server that listens on every network interface unless
# given one (framework.DevServer.host_args, host_env: `next dev` and Create React App),
# so other devices cannot reach it, nor through its server routes the backend. Node
# binds the first address localhost resolves to, one loopback address (::1 first on
# macOS). Not 127.0.0.1: the server names its own origin from it (its banner, Next's
# request.url, the page CRA opens), and on localhost that origin stays on the backend
# URL's host, which keeps the client SDK in cookie mode, and stays the one
# backend.auth lists.
FRONTEND_HOST = "localhost"
# The extra origins the local backend image's gateway and auth server trust on a
# local stack, comma-separated: the dev server's, so a browser app on it can sign
# in and call the Data API without its origin in amplify.jsonc, a file that
# also deploys. Every release `run` starts reads it (MINIMUM_IMAGE_VERSION);
# _warn_untrusted_origins says when it did not take.
TRUSTED_ORIGINS_ENV = "AWS_AMPLIFY_LOCAL_TRUSTED_ORIGINS"
# Where the image finds the project's migrations and email templates.
MIGRATIONS_DIR_ENV = "AWS_AMPLIFY_MIGRATIONS_DIR"
EMAIL_TEMPLATES_PATH_ENV = "AWS_AMPLIFY_EMAIL_TEMPLATES_PATH"
# The amplify.local.json `local` key holding the dev-server port `run` planned for
# this project, so the port, and with it the origin the backend trusts, stays put
# between runs. The file is gitignored (_shared.py GITIGNORE_LOCAL_CONFIG_LINE), so
# each clone and worktree keeps its own.
FRONTEND_PORT_KEY = "frontend_port"
# Container port the local GUI listens on inside the local backend
# image; `run` publishes it to host loopback so a browser can reach
# it. Matches the runtime's LOCAL_GUI_PORT default.
LOCAL_GUI_PORT = 54323
# How long `run` waits for a container it started to come up.
STARTUP_TIMEOUT_SECONDS = 60
# Marks the auth server's boot failure in the container log: one line, its newlines escaped, that names the config
# member and the rule it breaks.
AUTH_FATAL_MARKER = "[Boot] FATAL:"
# The longest log line `run` quotes. A FATAL line is allowed more: the rule it
# reports comes at its end.
LOG_LINE_MAX = 500
FATAL_LINE_MAX = 4000


def _host_arch_tag():
    """ECR image tag for this host's CPU architecture.

    The local backend image is published once per architecture: `latest-amd64` for x86_64
    and `latest-arm64` for aarch64/Graviton. A single-arch image run on the other
    arch fails to boot with `exec format error`, so `run` must pull the tag
    matching the host.
    """
    machine = platform.machine().lower()
    if machine in ("aarch64", "arm64"):
        return "latest-arm64"
    # x86_64 / amd64 -- and any unrecognized arch falls back to amd64.
    return "latest-amd64"


def _image_exists(image):
    """Check if a container image exists locally."""
    result = subprocess.run(
        [runtime_cli(), "images", "-q", image],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0 and result.stdout.strip() != ""


def _pinned_version(args, out):
    """The release --image-version (else AWS_AMPLIFY_LOCAL_IMAGE_VERSION) pins,
    or None for `current`. Errors on a value that is not a release's version tag."""
    flag = getattr(args, "image_version", None)
    value = (
        flag
        if flag is not None
        else os.environ.get(_image.IMAGE_VERSION_ENV, "")
    ).strip()
    if not value:
        return None
    source = (
        "--image-version" if flag is not None else _image.IMAGE_VERSION_ENV
    )
    if not _image.is_version(value):
        out.error(
            "invalid_image_version",
            f"{source} {value!r} is not a release version of the local backend image.",
            resolution=f"Pass a release version such as 1.1.0, or unset {source} to run the current release.",
        )
    return value


def _image_override(args):
    """The setting that makes this run's image other than the released one, as the
    user names it (AWS_AMPLIFY_LOCAL_IMAGE), or None for the released image."""
    if LOCAL_IMAGE_OVERRIDE:
        return "AWS_AMPLIFY_LOCAL_IMAGE"
    return None


def _release_pin(args, out):
    """The version `_pinned_version` pins, or None. Errors when one is pinned for any
    image but the released one, whether or not the stack is already running."""
    version = _pinned_version(args, out)
    override = _image_override(args)
    if version and override:
        out.error(
            "invalid_arguments",
            "A pinned image version applies only to the released local backend image, not to "
            f"the image {override} names.",
            resolution=f"Drop --image-version and {_image.IMAGE_VERSION_ENV}, or {override}.",
        )
    return version


def _resolve_image_uri(args, out):
    """Resolve the image URI. No network pull.

    The release (`_image.release_repository`), its `current` tag or the
    version `_pinned_version` names. AWS_AMPLIFY_LOCAL_IMAGE, when set, wins.
    A pinned version applies to the release alone.
    """
    version = _release_pin(args, out)
    if LOCAL_IMAGE_OVERRIDE:
        return LOCAL_IMAGE_OVERRIDE
    repository = _image.release_repository()
    if not _image.is_release_repository(repository):
        out.error(
            "invalid_arguments",
            f"{_image.RELEASE_REPOSITORY_ENV}={repository!r} does not name a repository "
            "on Amazon ECR or ECR Public.",
            resolution="Name one as <registry>/<repository> on Amazon ECR or ECR Public, "
            "with no scheme, tag or digest, or unset it.",
        )
    return f"{repository}:{version or _image.CURRENT_TAG}"


def _age_text(seconds):
    """`seconds` as a short age: minutes under two hours, hours under two days, else days."""
    if seconds < 7200:
        return f"{int(seconds // 60)} minutes"
    if seconds < 172800:
        return f"{int(seconds // 3600)} hours"
    return f"{int(seconds // 86400)} days"


def _image_tag(image):
    """The tag or digest of an image reference, without the registry (an ECR registry names the account)."""
    if "@" in image:
        return image.rsplit("@", 1)[1]
    last = image.rsplit("/", 1)[-1]
    return last.split(":", 1)[1] if ":" in last else "latest"


def _registry_region(registry):
    """Extract the region from `<account>.dkr.ecr.<region>.amazonaws.com`.

    Falls back to the ambient region for hosts that don't match that shape.
    """
    parts = registry.split(".")
    if len(parts) >= 4 and parts[1] == "dkr" and parts[2] == "ecr":
        return parts[3]
    return _ECR_REGION


# A registry's docker login; `username` None for an anonymous one (ECR Public).
RegistryAuth = collections.namedtuple(
    "RegistryAuth", "registry username password"
)


def _ecr_registry_auth(registry, session, out=None):
    """ECR credentials for `registry` from the command's botocore session, or
    None (offline, no credentials), warning on `out` with the cause."""
    # The in-process session reuses the command's resolved credentials, unlike
    # a PATH-dependent `aws ecr get-login-password`. Use the region in the image
    # URI, not the ambient AWS_REGION.
    try:
        ecr = session.create_client(
            "ecr", region_name=_registry_region(registry)
        )
        auth_data = ecr.get_authorization_token()["authorizationData"][0]
        # authorizationToken is base64("AWS:<password>").
        decoded = base64.b64decode(auth_data["authorizationToken"]).decode(
            "utf-8"
        )
        username, password = decoded.split(":", 1)
    except Exception as e:
        if out is not None:
            out.warn(f"Failed to authenticate with ECR: {e}")
        return None
    return RegistryAuth(registry, username, password)


def _registry_auth(image, session, out=None):
    """Credentials for the registry `image` is in, or None when none can be had
    (offline, no credentials). ECR Public is read anonymously: no credentials,
    no login."""
    registry = image.split("/")[0]
    if registry == PUBLIC_REGISTRY:
        return RegistryAuth(registry, None, None)
    return _ecr_registry_auth(registry, session, out)


def _ca_bundle(session):
    """The CLI's ``ca_bundle`` setting (``AWS_CA_BUNDLE``, the config file, or
    ``--ca-bundle``, which `LocalRunCommand._run_main` sets on the session), or
    None when unset or unreadable. The global option that turns certificate
    checks off does not reach registry reads: docker's own pull ignores it, and
    an image is trusted for its signature, not for the connection it came over.

    TODO: the cloud ``db`` commands pull the image through ``pg_container``
    with their own session, on which nothing sets ``--ca-bundle``."""
    try:
        return (
            session.get_config_variable("ca_bundle")
            if session is not None
            else None
        )
    except Exception:
        return None


def _registry_client(auth, repository, session=None):
    """The `_registry.Registry` that reads `repository` with `auth`, trusting
    `session`'s ``ca_bundle`` setting (`_registry.tls_context`)."""
    opener = https_opener(_ca_bundle(session))
    if auth.username is None:
        return Registry.public(repository, opener=opener)
    return Registry.with_login(
        auth.registry, auth.username, auth.password, opener=opener
    )


def _split_image(image):
    """`<registry>/<repository>(:<tag>|@<digest>)` -> (registry, repository,
    reference)."""
    registry, _, rest = image.partition("/")
    if "@" in rest:
        repository, _, reference = rest.partition("@")
    else:
        repository, sep, reference = rest.rpartition(":")
        if not sep:
            repository, reference = rest, "latest"
    return registry, repository, reference


# A login the macOS keychain refused because a concurrent login stored the same
# registry's item first (errSecDuplicateItem), and the longest random wait before
# it is tried again.
_KEYCHAIN_RACE = re.compile(r"already exists in the keychain|\(-25299\)")
LOGIN_RETRY_DELAY_SECONDS = 1.0
# How long a runtime login may take. It only hands a password to the runtime,
# but a credential helper (the OS keychain behind Docker Desktop) can wait on
# a prompt nobody sees.
LOGIN_TIMEOUT_SECONDS = 60


def _login_once(auth):
    """One runtime login with `auth`: None on success, else the runtime's error."""
    try:
        login = subprocess.run(
            [
                runtime_cli(),
                "login",
                "--username",
                auth.username,
                "--password-stdin",
                auth.registry,
            ],
            input=auth.password,
            capture_output=True,
            text=True,
            timeout=LOGIN_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return (
            f"no answer in {LOGIN_TIMEOUT_SECONDS} seconds (a credential helper waiting on "
            f"a prompt? check {runtime_name()}'s credsStore setting)"
        )
    return None if login.returncode == 0 else login.stderr.strip()


def _runtime_login(auth):
    """Log the container runtime in with `auth` (not for an anonymous one).
    Returns None on success, else the runtime's error.

    Tried once more when it lost a race in the macOS keychain helper, which stores
    by deleting the item and then adding it: of two `local run`s logging in to one
    registry at once, the second add can find the first one's item (-25299)."""
    if auth.username is None:
        return None
    error = _login_once(auth)
    if error is not None and _KEYCHAIN_RACE.search(error):
        time.sleep(random.uniform(0, LOGIN_RETRY_DELAY_SECONDS))
        error = _login_once(auth)
    return error


# Attempts at pulling an image, and the delay before the second one (doubling
# for each further one, `jittered`). A pull fails transiently often enough to
# retry: ECR Public answers anonymous pulls at a low rate per IP, and the
# runtime's own download can be cut short by a reset connection or a timed-out
# handshake. A pull the registry refuses is not retried (`_pull_refused`): the
# same credentials get the same answer.
PULL_ATTEMPTS = 3
PULL_RETRY_DELAY_SECONDS = 2.0
# What to do about a pull the registry refused: the same credentials get the
# same answer, so retrying, or a better connection, will not fix it.
PULL_REFUSED_RESOLUTION = (
    "The registry refused the pull, so trying again will not fix it: the "
    "credentials have no access to this image, or the image does not exist."
)


class PullAttempt(collections.namedtuple("PullAttempt", "ok refused")):
    """How `_pull_image` ended: true when the image was pulled; `refused` when
    the registry refused it (`_pull_refused`), which no retry fixes."""

    __slots__ = ()

    def __bool__(self):
        return self.ok


def _pull_image(out, image, auth):
    """Log the container runtime in with `auth` (not for an anonymous one) and
    pull `image`, trying a failed pull again (`PULL_ATTEMPTS` in all) unless the
    registry refused it. Returns a ``PullAttempt``, true on success; on failure it
    warns once, with the last attempt's error, and says when the registry refused it.

    On a terminal the runtime's own output is left alone, so the per-layer
    progress Docker and Finch already print is what the user sees. This is
    the longest wait in a cold `local run` -- a multi-hundred-megabyte image
    -- and the runtime renders its progress better than the CLI could, so
    the CLI gets out of the way rather than wrapping it in a spinner. Its
    error output (stderr: both print progress on stdout) is captured either way,
    so a refusal is told apart and the warning quotes the error.

    Output is captured in JSON mode (stdout carries the events) and off a
    terminal (layer progress redraws in place, which in a file or a CI log is a
    trail of half-erased lines).

    A login that lost the keychain race twice (`_runtime_login`) still pulls: the
    item it found is another run's login to this registry, stored moments ago. A
    pull that then fails names the login error too, which is how an item stuck in
    the keychain, refusing every login the same way, shows.
    """
    out.info("Pulling the local backend image...")
    login_error = _runtime_login(auth)
    if login_error is not None and not _KEYCHAIN_RACE.search(login_error):
        out.warn(f"{runtime_name()} ECR login failed: {login_error}")
        return PullAttempt(False, False)
    show_progress = not out.json_mode and progress_enabled()
    for attempt in range(1, PULL_ATTEMPTS + 1):
        result = subprocess.run(
            [runtime_cli(), "pull", image],
            stdout=None if show_progress else subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if result.returncode == 0:
            return PullAttempt(True, False)
        refused = _pull_refused(result.stderr or "")
        # After a race lost twice the pull used the keychain's login as it is, and
        # another try would use it again.
        if refused or login_error is not None or attempt == PULL_ATTEMPTS:
            break
        delay = jittered(PULL_RETRY_DELAY_SECONDS * 2 ** (attempt - 1))
        out.info(
            f"The image pull failed ({_runtime_error(result).splitlines()[-1]}); "
            f"trying again in {delay:.0f}s (attempt {attempt + 1} of {PULL_ATTEMPTS})...",
            json_event=False,
        )
        time.sleep(delay)
    if login_error is not None:
        out.warn(f"{runtime_name()} ECR login failed: {login_error}")
    out.warn(
        (
            "The registry refused the image pull"
            if refused
            else "Image pull failed"
        )
        + f":\n{_runtime_error(result)}"
    )
    return PullAttempt(False, refused)


_read_json_object = read_json_object


def _write_json_object(out, path, doc, what):
    """Write `doc` to `path`. A failure only warns that `what` was not recorded."""
    try:
        write_json_object(path, doc)
    except OSError as e:
        out.warn(f"Could not record {what} in {path}: {e}")


def _cached_verified_image(tag, repository_uri):
    """(reference, age in seconds) of the digest `tag` of `repository_uri` named
    when an earlier run last verified it online, while that was within
    `_image.OFFLINE_MAX_AGE_SECS` and the local image store still has it, or
    None."""
    return _image.cached(tag, _image_exists, repository_uri)


def verify_signatures(args, out, image):
    """Whether `run` verifies `image`'s signature: always for the released
    image; otherwise unless --no-verify-image-signature is given."""
    if not getattr(args, "no_verify_image_signature", False):
        return True
    if getattr(args, "verify_image_signature", False):
        out.error(
            "invalid_arguments",
            "--verify-image-signature and --no-verify-image-signature conflict.",
        )
    if image is not None and _image.is_released(*_split_image(image)[:2]):
        out.error(
            "invalid_arguments",
            "--no-verify-image-signature does not apply to the released local backend "
            "image, which always runs verified.",
            resolution=(
                "Drop the flag. It applies only to an image named by AWS_AMPLIFY_LOCAL_IMAGE."
            ),
        )
    out.warn(
        "Not verifying the local backend image's signature (--no-verify-image-signature)."
    )
    return False


def _pinned_digest(image):
    """The repository digest the local image store records for `image`, or None."""
    result = subprocess.run(
        [
            runtime_cli(),
            "image",
            "inspect",
            "--format",
            "{{json .RepoDigests}}",
            image,
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    try:
        digests = json.loads(result.stdout or "null") or []
    except ValueError:
        return None
    repository = _split_image(image)[1]
    for entry in digests:
        name, _, digest = str(entry).partition("@")
        if name.endswith("/" + repository) and digest.startswith("sha256:"):
            return digest
    return None


Pulled = collections.namedtuple("Pulled", "ref label")


def _verified_pull(out, image, session, verify=True):
    """Pull `image` pinned to a digest, and return it as a ``Pulled`` (`label`
    names it for the local GUI: its signed version, else its tag). With
    `verify`, the digest is the one its tag names once that digest's signature
    verifies, and it is recorded for offline runs; without, the digest the pull
    resolved. Returns None when the registry cannot be read (the caller may
    then run the digest this tag named when last verified). A signature that
    fails or cannot be read, a revoked image, a missing one, or a failed pull
    of a verified digest is an error, never a fallback. The release named by
    digest (AWS_AMPLIFY_LOCAL_IMAGE) is pinned as a version is, less the
    version-name check: the digest fixes its bytes."""
    auth = _registry_auth(image, session, out)
    if auth is None:
        out.warn(
            "Could not get credentials for the local backend image's registry."
        )
        return None
    registry, repository, reference = _split_image(image)
    if not verify:
        if not _pull_image(out, image, auth):
            return None
        digest = (
            reference
            if reference.startswith("sha256:")
            else _pinned_digest(image)
        )
        if not digest:
            # The stack runs, and the DB commands find their client, by digest only.
            out.warn(
                f"Could not read the digest {runtime_name()} pulled for {image}."
            )
            return None
        return Pulled(f"{registry}/{repository}@{digest}", reference)
    trusts = _image.trusts_for(registry, repository)
    if trusts is None:
        out.error(
            "signature_unverifiable",
            f"Cannot verify the signature of {image}: {registry} is not an Amazon ECR registry.",
            resolution="Pass --no-verify-image-signature to run it unverified.",
        )
    released = _image.is_released(registry, repository)
    by_digest = reference.startswith("sha256:")
    pinned_version = (
        reference
        if released and reference != _image.CURRENT_TAG and not by_digest
        else None
    )
    # Not `current`, which is never a revoked version, so it may be one.
    pinned = pinned_version or (reference if released and by_digest else None)
    try:
        # Inside the try: on ECR Public this fetches the anonymous token, so a failure
        # here is an unreadable registry like any other.
        client = _registry_client(auth, repository, session)
        checked = _image.check(client, repository, reference, trusts, session)
    except NotFound:
        out.error(
            "image_not_found",
            f"The local backend image has no release {pinned_version}."
            if pinned_version
            else f"The current release of the local backend image is not on {registry}/{repository}."
            if released and reference == _image.CURRENT_TAG
            else f"{image} does not exist.",
            resolution=(
                f"Check the version, or unset --image-version and {_image.IMAGE_VERSION_ENV} "
                "to run the current release."
                if pinned_version
                else "Retry in a few minutes, or pin a release with --image-version."
                if released and reference == _image.CURRENT_TAG
                else "Check the image name, or update the AWS CLI."
            ),
            # The release the CLI runs by default missing is the service's; a
            # version or an image the customer named, theirs.
            category=(
                SERVICE_ERROR
                if released and reference == _image.CURRENT_TAG
                else CUSTOMER_ERROR
            ),
        )
    except Revoked as e:
        out.error(
            "image_revoked",
            f"The local backend image is revoked and must not run: {e}",
            resolution=(
                "The current release is being rolled back. Try again in a few minutes, or pin "
                "an earlier version with --image-version."
                if reference == _image.CURRENT_TAG
                else "Run the current release (drop --image-version), or pin another version."
                if pinned_version
                else "Run the current release (unset AWS_AMPLIFY_LOCAL_IMAGE), or pin another version."
                if pinned
                else "Do not run this image."
            ),
            # The current release revoked is the service rolling it back.
            category=(
                SERVICE_ERROR
                if released and reference == _image.CURRENT_TAG
                else CUSTOMER_ERROR
            ),
        )
    except SignatureError as e:
        out.error(
            "signature_invalid",
            f"The local backend image's signature did not verify: {e}",
            resolution="Do not run this image. Contact AWS Support if it persists.",
        )
    except _image.SignaturesUnreadable as e:
        out.error(
            "registry_unavailable",
            f"The registry named {e.digest} for {reference}, but the image's signatures could "
            f"not be read: {e.__cause__}",
            resolution="Retry in a few minutes. Nothing else runs once the registry has named a digest.",
        )
    except RegistryError as e:
        out.warn(f"Could not read the local backend image's registry: {e}")
        return None
    if pinned_version and checked.version != pinned_version:
        # A version tag on ECR Public can be moved; the version the release
        # signed into its index cannot.
        out.error(
            "signature_invalid",
            f"Local backend image {pinned_version} names a release signed as "
            f"{checked.version or 'no version'}, so it must not run.",
            resolution="Pin another version, or run the current release.",
        )
    if not checked.revocation_checked:
        if pinned:
            out.error(
                "revocation_unchecked",
                f"Could not ask AWS Signer whether local backend image {pinned} is revoked "
                f"({checked.revocation_error}), so the pinned version does not run.",
                resolution=(
                    "Use AWS credentials allowed signer:GetRevocationStatus, or run the current "
                    "release, which runs once its signature verifies."
                ),
            )
        # Expected on every anonymous pull: GetRevocationStatus needs credentials. The
        # image data says `revocation_checked`; `--debug` shows why.
        LOG.debug(
            "Could not ask AWS Signer whether this image is revoked (%s); running it, since "
            "its signature verifies.",
            checked.revocation_error,
        )
    by_ref = f"{registry}/{repository}@{checked.digest}"
    # A pull by digest gets exactly these bytes, cached or not, so even
    # --rebuild keeps the cached copy an offline run may need. Once the registry
    # has answered, only this digest may run.
    pulled = _pull_image(out, by_ref, auth)
    if not pulled and not _image_exists(by_ref):
        # The refusal that ended the last pull tried names the fix: a retry
        # cannot get past a registry that refused these credentials.
        out.error(
            "pull_failed",
            f"Verified {by_ref}, but could not pull it.",
            resolution=(
                PULL_REFUSED_RESOLUTION
                if pulled.refused
                else "Check network connectivity, then retry."
            ),
        )
    try:
        # Under the repository it was pulled from, which an offline run looks for.
        _image.record(
            by_ref.split("@", 1)[0],
            reference,
            checked.digest,
            version=checked.version,
        )
    except OSError as e:
        out.warn(
            f"Could not record the verified image in {_image.VERIFIED_TAGS_FILE}: {e}"
        )
    label = checked.version or reference
    if pinned_version:
        out.warn(
            f"Running local backend image {pinned_version}, pinned with --image-version or "
            f"{_image.IMAGE_VERSION_ENV}, instead of the current release."
        )
    elif pinned:
        out.warn(
            f"Running local backend image {pinned}, pinned by digest with AWS_AMPLIFY_LOCAL_IMAGE, "
            "instead of the current release."
        )
    out.info(
        f"Verified the local backend image {label} ({checked.digest})",
        show_data=False,
        data={
            "image": {
                "reference": image,
                "digest": checked.digest,
                "version": checked.version,
                "revocation_checked": checked.revocation_checked,
                # The repository the bytes came from, kept for --output json readers.
                "source": by_ref.split("@", 1)[0],
            }
        },
    )
    return Pulled(by_ref, label)


def pull_backend_image(args, out):
    """Resolve, verify and pull the local backend image `run` starts, as `run` does.

    Returns ``(image, label, pulled)``: the reference to run, pinned to a digest;
    the name the local GUI shows for it; and the ``Pulled`` from the registry, or
    None when the image came from the offline record. Every failure is an
    ``out.error``. The cloud ``db`` commands call it too, through
    :mod:`amplifygen3.pg_container`, to run their Postgres client in this image.
    """
    session = getattr(args, "session", None)
    rebuild = getattr(args, "rebuild", False)
    resolved = _resolve_image_uri(args, out)
    verify = verify_signatures(args, out, resolved)
    # The image runs by digest, never by tag: with verification, the digest its
    # tag names once that digest's signature verifies (when the registry cannot be
    # read, the one the tag named when last verified, if recently enough); without,
    # the digest the pull resolved.
    pulled = _verified_pull(out, resolved, session, verify)
    image, image_tag = (pulled.ref, pulled.label) if pulled else (None, None)
    if image is None and rebuild:
        # --rebuild asks for the current image; an older cached one is not it.
        out.error(
            "pull_failed",
            "Could not pull and verify the local backend image, so it was not rebuilt.",
            resolution=_pull_failure_resolution(resolved),
        )
        return None, None, None
    if (
        image is None
        and not verify
        and "@sha256:" in resolved
        and _image_exists(resolved)
    ):
        # Unverified, only a reference pinned by digest may run from the cache:
        # whatever is cached under a tag is not that tag's current image.
        image = resolved
        out.info(
            "Using the cached local backend image (offline, not verified)"
        )
    if image is None:
        registry, repository, tag = _split_image(resolved)
        repository_uri = f"{registry}/{repository}"
        found = _cached_verified_image(tag, repository_uri)
        if not found:
            resolution = _pull_failure_resolution(resolved)
            if not verify and "@sha256:" not in resolved:
                resolution = resolution.rstrip(".") + (
                    ". To run offline from the cache, set AWS_AMPLIFY_LOCAL_IMAGE to the "
                    "image pinned by digest (<repository>@sha256:...)."
                )
            out.error(
                "pull_failed",
                "Could not pull and verify the local backend image, and no copy of it was "
                f"verified in the last {_image.OFFLINE_MAX_AGE_SECS // 86400} days.",
                resolution=resolution,
            )
            return None, None, None
        image, age = found
        release_version = None
        if repository_uri == _image.release_repository():
            # Checked against MINIMUM_IMAGE_VERSION as an online run is: a release older
            # than it boots on the default auth config, reading neither mount.
            release_version = _image.recorded_version(image)
            if release_version is None:
                out.error(
                    "pull_failed",
                    "Could not pull and verify the local backend image, and the copy of "
                    f"{tag} last verified here records no release version, so it may be "
                    "older than this CLI can start.",
                    resolution="Connect to the network and run again.",
                )
                return None, None, None
        out.warn(
            f"Running {image}, the image {tag} named when it was last verified, "
            f"{_age_text(age)} ago: the registry could not be read. It runs this way for "
            f"up to {_image.OFFLINE_MAX_AGE_SECS // 86400} days after that check."
        )
        image_tag = release_version or tag
    image_tag = image_tag or _image_tag(resolved or image)
    return image, image_tag, pulled


def _mailpit_for(image, session, architecture, offline=False):
    """The Mailpit image to start beside the backend `image`. Beside the
    release, the digest the release repository's `mailpit-current` names once
    its signature verifies (when the registry cannot be read, or the backend
    found it `offline`, the one it named when last verified, if recently
    enough). Beside any other image, `mailpit_image`'s. Raises
    MailpitStartError when the release has no `mailpit-current`, its signature
    does not verify, cannot be read or is revoked, or nothing recent was
    verified here."""
    registry, repository, _ = _split_image(image)
    if _shared_mod.MAILPIT_IMAGE_OVERRIDE or not _image.is_released(
        registry, repository
    ):
        return mailpit_image(image, architecture)
    tag = _image.MAILPIT_CURRENT_TAG
    repository_uri = f"{registry}/{repository}"
    try:
        auth = (
            None
            if offline
            else _registry_auth(f"{repository_uri}:{tag}", session)
        )
        if auth is None:
            raise RegistryError("the registry could not be read")
        # Inside the try: on ECR Public this fetches the anonymous token.
        checked = _image.check(
            _registry_client(auth, repository, session),
            repository,
            tag,
            _image.trusts_for(registry, repository),
            session,
        )
    except NotFound:
        raise MailpitStartError(f"{repository_uri} has no {tag}")
    except SignatureError as e:
        raise MailpitStartError(f"its signature did not verify: {e}")
    except _image.SignaturesUnreadable as e:
        # The registry named a digest: no other one runs in its place.
        raise MailpitStartError(f"its signatures could not be read: {e}")
    except RegistryError as e:
        found = _image.cached(tag, _image_exists, repository_uri)
        if found is None:
            raise MailpitStartError(
                f"{e}, and no Mailpit was verified here in the last "
                f"{_image.OFFLINE_MAX_AGE_SECS // 86400} days"
            )
        return found[0]
    try:
        _image.record(repository_uri, tag, checked.digest)
    except OSError:
        pass  # Only a later offline run loses it; the backend's record already warned.
    return f"{repository_uri}@{checked.digest}"


def _pull_failure_resolution(image):
    """Resolution hint for a failed pull of `image`, tailored to which image was
    targeted."""
    registry, repository, _ = _split_image(image)
    if registry == PUBLIC_REGISTRY:
        return (
            f"The image is pulled from {registry}/{repository}, with no login. "
            "Check network connectivity, then retry."
        )
    return (
        f"The image is pulled from {registry} with your own AWS credentials. "
        "Refresh your AWS credentials, check that your account is allowed to "
        "pull from that registry, or check network connectivity."
    )


def _find_free_port(preferred, avoid=()):
    """Return preferred port if free, otherwise scan upward, skipping `avoid`."""
    return find_free_port(preferred, avoid, is_free=_port_free)


# A new project's gateway host port: next to the dev server's DEFAULT_FRONTEND_PORT
# (3000, where Next.js and most servers that read PORT start), not on it.
DEFAULT_GATEWAY_PORT = 3001
# The host ports the stack publishes, in (gateway, Postgres, GUI) order: the
# amplify.local.json `local` key that records each, the flag that sets it, what it
# is called in messages, and where the scan for a free one starts.
_BACKEND_PORTS = (
    ("port", "--port", "gateway", DEFAULT_GATEWAY_PORT),
    ("db_port", "--db-port", "Postgres", 5432),
    ("gui_port", "--gui-port", "local console", LOCAL_GUI_PORT),
)
# The mail catcher's web UI port, in the shape of a _BACKEND_PORTS entry. Kept out of
# that table, which publishes the stack container's ports: Mailpit is its own
# container and starts first (`start_mailpit`).
_MAIL_PORT = (MAIL_PORT_KEY, "--mail-port", "mail catcher", MAILPIT_UI_PORT)
# Starts of the stack container. Two `local run` started together probe the same
# free ports and only the first start gets them, so a start refused for a port
# `run` picked itself is retried: the refused port is skipped from then on, and
# the probe sees the ports the first stack now holds. One start per published port
# plus one, so each picked port can move once even when the probe does not see a
# port another container holds (Docker without its userland proxy, before the
# container listens).
RUN_ATTEMPTS = len(_BACKEND_PORTS) + 1
# How to choose the stack's ports by hand, for a message.
_CHOOSE_PORTS = "choose free ports with --port, --db-port and --gui-port"
# The container port each of the stack's host ports (_BACKEND_PORTS keys) publishes.
_CONTAINER_PORTS = {
    "port": GATEWAY_PORT,
    "db_port": STACK_DB_PORT,
    "gui_port": LOCAL_GUI_PORT,
}


# Host-side facts passed to the stack container. Every release `run` starts reads
# these six under these names (MINIMUM_IMAGE_VERSION).
APP_NAME_ENV = "AWS_AMPLIFY_APP_NAME"
CONTAINER_NAME_ENV = "AWS_AMPLIFY_CONTAINER_NAME"
HOST_APP_DIR_ENV = "AWS_AMPLIFY_HOST_APP_DIR"
LOCAL_IMAGE_TAG_ENV = "AWS_AMPLIFY_LOCAL_IMAGE_TAG"
HOST_DB_PORT_ENV = "AWS_AMPLIFY_HOST_DB_PORT"
MAILPIT_URL_ENV = "AWS_AMPLIFY_MAILPIT_URL"
# A host-side fact newer than MINIMUM_IMAGE_VERSION: the app URL the local console
# links to (FrontendPlan.app_url). A release that does not read it shows no link.
APP_URL_ENV = "AWS_AMPLIFY_APP_URL"


def _host_fact_args(name, value):
    """`-e NAME=value` for a host-side fact."""
    return ["-e", f"{name}={value}"]


def _port_args(gateway_port, db_port, gui_port):
    """The `run` arguments that carry the stack's host ports: the publishes, and the
    env that tells the stack where it is reached from the host."""
    return [
        # Bind to loopback only: this is a local dev stack and the Postgres port
        # uses a fixed user + a password in .secrets/db_password, so
        # publishing on 0.0.0.0 would expose it to the whole LAN. Matches
        # start_mailpit in _shared.py.
        "-p",
        f"127.0.0.1:{gateway_port}:{GATEWAY_PORT}",
        "-p",
        f"127.0.0.1:{db_port}:{STACK_DB_PORT}",
        # The local GUI serves unauthenticated arbitrary SQL (/mgmt/query), so
        # publish it to host loopback ONLY -- never 0.0.0.0. The container binds
        # it on 0.0.0.0 so Docker can forward in; the off-host guarantee rides on
        # this 127.0.0.1 publish.
        "-p",
        f"127.0.0.1:{gui_port}:{LOCAL_GUI_PORT}",
        # An image binds its GUI on container loopback unless told otherwise, and
        # Docker forwards the publish above only to an address it can reach.
        "-e",
        "LOCAL_GUI_BIND=0.0.0.0",
        "-e",
        f"AUTH_BASE_URL=http://localhost:{gateway_port}",
        # A host-side fact the local GUI shows (/mgmt/stack).
        *_host_fact_args(HOST_DB_PORT_ENV, db_port),
    ]


def _port_in_use_resolution(port, key, flag, role, from_flag):
    """How to free or move a port a flag or amplify.local.json sets."""
    if from_flag:
        source = f"You set this app's {role} port with {flag} {port}"
        move = f"pass another {flag}"
    else:
        source = f"Port {port} is this app's {role} port, recorded as local.{key} in amplify.local.json"
        move = f"pass {flag} <port> to move the stack there"
    return (
        f"{source}. Stop the process that holds it ('{runtime_cli()} ps' lists other "
        f"local stacks), or {move}.{stale_port_hint(port)}"
    )


def _pinned_ports(out, args, local_cfg, ports=_BACKEND_PORTS):
    """The host ports a flag or amplify.local.json sets, as {local key: (port,
    from_flag)}, or None after reporting one that is not a port number. `ports`:
    the entries to read, _BACKEND_PORTS's, or (_MAIL_PORT,) for the mail catcher.

    The flags' integer type does not bound them, and amplify.local.json may be
    hand-edited, so each set value is checked here, before the image pull and the
    Mailpit start: a flag's value is never replaced by a picked one, a recorded one
    only when something else holds it (_start_stack), and recorded text of digits
    is a port. An unset or empty one is picked.
    """
    pinned = {}
    for key, flag, _, _ in ports:
        from_flag = bool(flag and getattr(args, key, None))
        value = getattr(args, key) if from_flag else local_cfg.get(key)
        if not value:
            continue
        port = _port_number(value)
        if port is None:
            if from_flag:
                message = f"{flag} {value} is not a port number."
                resolution = (
                    f"Pass {flag} a whole number from 1 to 65535, or leave it out so "
                    "'aws amplifygen3 local run' picks a free port"
                )
            else:
                message = f"local.{key} in amplify.local.json is {json.dumps(value)}, not a port number."
                resolution = (
                    f"Set local.{key} to a whole number from 1 to 65535, or delete it so "
                    "'aws amplifygen3 local run' picks a free port"
                )
            out.error("invalid_port", message, resolution=resolution)
            return None  # unreachable: out.error raises
        pinned[key] = (port, from_flag)
    return pinned


def _running_port(container_name, local, key):
    """The host port the running stack publishes for `key` (a _BACKEND_PORTS key):
    read from the container, else as amplify.local.json (`local`) records it, else None."""
    port = published_host_port(container_name, _CONTAINER_PORTS[key])
    return port if port is not None else _port_number(local.get(key))


# What `_fail_on_port_flags_it_keeps` compares a --mail-port with when no sidecar runs.
NOT_RUNNING = object()


def _fail_if_paused(out, container_name):
    """Fail a `run` that would keep or recreate a paused stack container: it counts as
    running, answers nothing, and only `local stop` then `local run` brings it back."""
    if container_status(container_name) == PAUSED_STATE:
        out.error(
            "connection_error",
            "The local backend container is paused, so it does not answer.",
            resolution=LOCAL_RESTART_HINT,
        )


def _fail_unless_running_stack_answers(out, container_name, local, data):
    """Fail a `run` that keeps the running stack as it is when the stack does not pass
    the health poll a cold start waits for (`_poll_stack`).

    A hung gateway answers nothing, yet `run` would report the stack running: only a
    migration to apply reached the gateway. It gets as long to answer as a cold start
    does, since another `run` may have just started it. `data` (the stack's endpoint
    and the rest) rides beside the error.
    """
    gateway_port = _running_port(container_name, local, "port")
    if gateway_port is None:
        gateway_port = urlsplit(data["endpoint"]).port
    state = _poll_stack(
        gateway_port,
        None,
        out,
        STARTUP_TIMEOUT_SECONDS,
        container_name,
        label="Checking",
    )
    if state == _EXITED:
        _fail_stack_exited(out, container_name, "while it was checked")
    elif state == _TIMED_OUT:
        out.error(
            "connection_error",
            f"The local backend at http://localhost:{gateway_port} is running but did not "
            f"pass its health check within {STARTUP_TIMEOUT_SECONDS} s.",
            resolution=LOCAL_RESTART_HINT,
            data=data,
            # The local backend image running but never healthy is the CLI's.
            category=CLI_ERROR,
        )


def _fail_on_port_flags_it_keeps(
    out, args, container_name, local, mail_container
):
    """Fail a `run` that keeps the running stack as it is when a port flag names
    another port than the one the stack (or its mail catcher, `mail_container`)
    publishes. Its ports change only when its container is recreated, so exiting 0
    on the old ones read as if the flag had applied. The running port is read from
    the container, else from what amplify.local.json (`local`) records. A flag that
    is not a port number fails as on a cold run.
    """
    ports = (*_BACKEND_PORTS, _MAIL_PORT)
    # With no recorded ports to read, every port _pinned_ports returns is a flag's.
    flags = {
        key: port
        for key, (port, _) in (
            _pinned_ports(out, args, {}, ports) or {}
        ).items()
    }
    differs = []
    for key, flag, role, _ in ports:
        if key not in flags:
            continue
        if key == MAIL_PORT_KEY:
            # A sidecar that is not running is a difference too: the run keeps it down.
            running = (
                published_host_port(mail_container, MAILPIT_UI_PORT)
                or NOT_RUNNING
            )
        else:
            running = _running_port(container_name, local, key)
        if running is not None and running != flags[key]:
            differs.append((flag, flags[key], role, running))
    if not differs:
        return
    running_ports = " and ".join(
        f"the {role} not running"
        if running is NOT_RUNNING
        else f"{role} port {running}"
        for _, _, role, running in differs
    )
    asked = " and ".join(f"{flag} {port}" for flag, port, _, _ in differs)
    out.error(
        "ports_differ",
        f"The local backend is already running with {running_ports}, so {asked} "
        f"{'is' if len(differs) == 1 else 'are'} not applied.",
        resolution=(
            "To move it, run 'aws amplifygen3 local stop', then this command again. "
            "To keep it where it is, leave out "
            + " and ".join(flag for flag, _, _, _ in differs)
            + "."
        ),
    )


def _fail_on_claimed_mail_port(out, pinned, port):
    """Fail with PORT_IN_USE when --mail-port sets a port this run also gives the
    stack (`pinned`) or the dev server: as with two port flags on one port, neither
    moves. Before the image pull."""
    other = next(
        (
            f"{flag} {port}"
            if from_flag
            else f"local.{key} in amplify.local.json"
            for key, flag, _, _ in _BACKEND_PORTS
            for held, from_flag in [pinned.get(key, (None, False))]
            if held == port
        ),
        "your dev server's port",
    )
    out.error(
        PORT_IN_USE,
        f"Port {port} is set for the mail catcher with --mail-port {port}, and also by "
        f"{other}, so the local backend did not start.",
        resolution="Pass another --mail-port, or move the other port.",
    )


def _backend_ports(pinned, avoid=()):
    """The backend's host ports, (gateway, db, gui), as a start now would take them:
    each port in `pinned` (_pinned_ports), else the first free one from its default,
    skipping `avoid`."""
    return tuple(
        pinned[key][0] if key in pinned else _find_free_port(start, avoid)
        for key, _, _, start in _BACKEND_PORTS
    )


def _move_recorded_port(out, pinned, key, role):
    """Drop the port amplify.local.json records as local.`key` from `pinned`, so
    `run` picks a free one, and say so: something other than this project's stack
    holds it, and reusing it would reach that instead."""
    warn_recorded_port_moved(out, pinned.pop(key)[0], role, key)


def _await_port_release(out, pinned):
    """`await_port_release` for the ports in `pinned`; called once this project's
    previous stack container is removed, whose ports those may still be."""
    await_port_release(out, [port for port, _ in pinned.values()], _port_free)


def _remove_failed_start(container_name, project_name):
    """Remove what a start that failed leaves behind: the stack container (the
    runtime creates it before it publishes the ports), then the Mailpit sidecar and
    the network they share, which `remove_mailpit` keeps while the stack container
    is still there."""
    subprocess.run(
        [runtime_cli(), "rm", "-f", container_name], capture_output=True
    )
    remove_mailpit(project_name)


def _start_stack(
    out,
    cmd,
    env,
    container_name,
    project_name,
    pinned,
    keep_off=(),
    replaced=False,
):
    """Start the stack container; return the (gateway, db, gui) host ports it
    publishes, or None after reporting why it did not start.

    `cmd` is the `run` argv without its port arguments (`_port_args`), the image
    last. Every port is probed here, right before the start. A port a flag sets
    (`_pinned_ports`) that something holds fails the start with PORT_IN_USE, before
    the runtime is asked (Finch starts the container anyway and leaves the host port
    to whatever holds it). A port amplify.local.json records is reused while it is
    free; when something else holds it, `run` moves it to a free one, which
    amplify.local.json then records. Every other port is picked, and when one is
    taken anyway (another `local run` started first), the start is retried, up to
    RUN_ATTEMPTS. A picked port is never one in `keep_off`, the dev server's
    planned port. When a stack container of this project was there before the
    start (`replaced`: the caller removed it), its pinned ports may still look held
    where the runtime forwards them late (`ports_outlive_containers`): they get
    PORT_RELEASE_WAIT_SECONDS to free before either rule applies.
    """
    pinned = dict(pinned)
    # Each pinned port to how a message names it.
    named = {}
    for key, flag, role, _ in _BACKEND_PORTS:
        if key in pinned:
            port, from_flag = pinned[key]
            named[port] = (key, flag, role, from_flag)
    avoid = set(named) | set(keep_off)
    # A stopped container from an earlier stack may still hold the name. No stack
    # runs by now (`run` returned or removed it) and the data lives in named volumes,
    # so remove it before the start rather than read a refusal each runtime words
    # its own way. Its network is there (start_mailpit), so the runtime also
    # releases its ports.
    previous = replaced or container_exists(container_name) is not False
    subprocess.run(
        [runtime_cli(), "rm", "-f", container_name], capture_output=True
    )
    # The output an earlier `local stop` kept of the container it removed.
    forget_stopped_logs(container_name)
    if previous and ports_outlive_containers():
        _await_port_release(out, pinned)
    for attempt in range(1, RUN_ATTEMPTS + 1):
        for key, flag, role, _ in _BACKEND_PORTS:
            if key not in pinned or _port_free(pinned[key][0]):
                continue
            port, from_flag = pinned[key]
            if from_flag:
                _remove_failed_start(container_name, project_name)
                out.error(
                    PORT_IN_USE,
                    f"Port {port} is already in use, so the local backend did not start.",
                    resolution=_port_in_use_resolution(
                        port, key, flag, role, from_flag
                    ),
                )
                return None
            _move_recorded_port(out, pinned, key, role)
            named.pop(port, None)
        try:
            ports = _backend_ports(pinned, avoid)
        except RuntimeError as e:
            _remove_failed_start(container_name, project_name)
            out.error(
                PORT_IN_USE,
                f"{e}, so the local backend did not start.",
                resolution=f"Stop some of the processes that hold those ports, or {_CHOOSE_PORTS}.",
            )
            return None
        argv = [*cmd[:-1], *_port_args(*ports), cmd[-1]]
        result = subprocess.run(argv, capture_output=True, text=True, env=env)
        if result.returncode == 0:
            return ports
        taken = _taken_port(result.stderr)
        if taken is None:
            # The runtime container never started, so tear down the Mailpit sidecar +
            # network brought up before it rather than leave them orphaned.
            _remove_failed_start(container_name, project_name)
            out.error(
                RUNTIME_RUN_FAILED,
                result.stderr.strip(),
                resolution=f"Check '{runtime_cli()} ps -a' for conflicts",
            )
            return None
        # The runtime creates the container before it publishes the ports, so the
        # refused one is left behind, and its name would block the next start.
        subprocess.run(
            [runtime_cli(), "rm", "-f", container_name], capture_output=True
        )
        avoid.add(taken)
        held = named.get(taken)
        if held and not held[3] and attempt < RUN_ATTEMPTS:
            # A recorded port the probe saw free (a container published without a
            # userland proxy, or a port taken since): moved like a busy one.
            _move_recorded_port(out, pinned, held[0], held[2])
            named.pop(taken, None)
            continue
        if held is None and attempt < RUN_ATTEMPTS:
            out.info(
                f"Port {taken} was taken while the local backend started; retrying on other ports..."
            )
            continue
        # The refused container is removed above.
        remove_mailpit(project_name)
        if held:
            resolution = _port_in_use_resolution(taken, *held)
        else:
            resolution = (
                "The ports 'aws amplifygen3 local run' picked were taken while it "
                "started, likely by another 'aws amplifygen3 local run' starting at the "
                "same time. Run 'aws amplifygen3 "
                f"local run' again, or {_CHOOSE_PORTS}.{stale_port_hint(taken)}"
            )
        out.error(
            PORT_IN_USE,
            f"Port {taken} is already in use, so the local backend did not start: "
            f"{result.stderr.strip()}",
            resolution=resolution,
        )
        return None


def _first_error_line(container_name):
    """The auth server's FATAL line, else the stack's first log line that reads as an
    error, else its last line, else "".

    `docker logs` returns stdout and stderr separately, so their relative order is
    lost: the FATAL line is looked for first, wherever it is.
    """
    try:
        result = subprocess.run(
            [runtime_cli(), "logs", "--tail", "200", container_name],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    lines = [
        l.strip()
        for l in (result.stdout + result.stderr).splitlines()
        if l.strip()
    ]
    for line in lines:
        if AUTH_FATAL_MARKER in line:
            return line[:FATAL_LINE_MAX]
    for line in lines:
        if any(
            w in line.lower() for w in ("error", "invalid", "failed", "panic")
        ):
            return line[:LOG_LINE_MAX]
    return lines[-1][:LOG_LINE_MAX] if lines else ""


_HEALTHY = "healthy"
_EXITED = "exited"
_TIMED_OUT = "timed_out"


def _boot_label(label, gateway_up, db_up):
    """The spinner's label while a stack boots: `label` and which parts are up,
    in words (`db_up` is None when the database is not polled)."""
    parts = [f"gateway {'ready' if gateway_up else 'waiting'}"]
    if db_up is not None:
        parts.append(f"database {'ready' if db_up else 'waiting'}")
    return f"{label} ({', '.join(parts)})"


def _poll_stack(
    gateway_port, db_port, out, timeout, container_name, label="Starting"
):
    """Poll a starting container until its gateway's /health returns 200, the auth
    server answers /auth/health (or is disabled) and, unless `db_port` is None,
    postgres accepts connections on it.

    Returns _HEALTHY, _EXITED as soon as the container stops, or _TIMED_OUT.
    """
    start = time.time()
    # Animate only where an in-place redraw belongs. `out.json_mode` alone is
    # not enough: it follows the TTY but says nothing about CI, and a CI
    # runner can have a TTY whose output still ends up in a log. The ticker's
    # own clock is monotonic (the number on screen cannot jump or run backwards
    # on an NTP step), while `start` drives the timeout on time.time().
    animate = not out.json_mode and progress_enabled()
    ticker = Ticker(enabled=animate)
    check_interval = 3  # seconds between health checks
    last_check = 0.0
    db_ok = db_port is None
    gw_ok = False
    state = _TIMED_OUT
    while time.time() - start < timeout:
        now = time.time()
        if now - last_check >= check_interval or last_check == 0.0:
            last_check = now
            if container_name and not container_running(container_name):
                state = _EXITED
                break
            if db_port is not None:
                db_ok = not _port_free(db_port)
            gw_ok = False
            if db_ok:
                try:
                    # 127.0.0.1, not localhost: the gateway is published on the
                    # IPv4 loopback only, so an unqualified localhost can
                    # resolve to ::1 and reach whatever else holds the port.
                    resp = urllib.request.urlopen(
                        f"http://127.0.0.1:{gateway_port}/health", timeout=2
                    )
                    gw_ok = resp.status == 200
                except (OSError, http.client.HTTPException):
                    pass
                # The gateway answers before the auth server finishes booting, and an auth
                # server that fails at boot (an invalid backend.auth) takes the stack down
                # after it. A disabled auth server (404) is healthy.
                if gw_ok:
                    auth = _health_mod.probe_http(
                        f"http://127.0.0.1:{gateway_port}/auth/health",
                        timeout=2,
                    )
                    gw_ok = _health_mod._classify_proxied(auth) in (
                        _health_mod.HEALTHY,
                        _health_mod.DISABLED,
                    )
            if gw_ok and db_ok:
                state = _HEALTHY
                break
        # The label names which parts of the stack are up, and the clock tells a
        # slow boot from a stuck one: the parts can sit unchanged for a while,
        # and without a number moving there is no way to see the wait progressing.
        ticker.tick(
            _boot_label(label, gw_ok, db_ok if db_port is not None else None)
        )
        time.sleep(TICK_INTERVAL_SECONDS if animate else 0.15)
    ticker.clear()
    return state


LOGS_RESOLUTION = "Run 'aws amplifygen3 local logs' for the full output"


def _fail_stack_exited(out, container_name, when="while starting"):
    """Fail the command on a stack that stopped while it was polled, naming its first
    error line."""
    first = _first_error_line(container_name)
    out.error(
        "stack_exited",
        f"The local stack stopped {when}" + (f": {first}" if first else "."),
        resolution=LOGS_RESOLUTION,
    )


def _wait_healthy(
    gateway_port,
    db_port,
    out,
    timeout=STARTUP_TIMEOUT_SECONDS,
    container_name=None,
):
    """Wait for the stack to come up (`_poll_stack`). Fails as soon as the container
    stops, naming its first error line, rather than reporting a stack that is not
    running."""
    state = _poll_stack(gateway_port, db_port, out, timeout, container_name)
    if state == _HEALTHY:
        return True
    if state == _EXITED:
        _fail_stack_exited(out, container_name)
    else:
        out.error(
            "timeout",
            f"Services did not become healthy within {timeout}s",
            resolution=LOGS_RESOLUTION,
        )
    return False


def _check_changed_config_boots(
    out, project_name, image, config_args, run_env, changed, gateway_port
):
    """Boot `image` with the changed config in a throwaway container while the
    running stack keeps serving; fail the command if it does not come up.

    `check_auth_config` checks backend.auth in amplify.jsonc against the CLI's copy of the
    schema, but the auth server in the image enforces its own copy, and the two can
    differ. This restart is implicit, so a file the image refuses must not cost the
    developer the stack that is running.

    The throwaway container holds the stack's secrets and database password, so it
    joins a network of its own, not the default bridge that every container started
    without --network shares. It publishes only its gateway, on another loopback
    port, runs without the local GUI, and keeps its database in an anonymous volume
    that is removed with it. Returning means the files still hold what was checked;
    the caller replaces the stack right away, which leaves a gap of a second or two.
    `gateway_port` is the stack's: the check boots with the stack's base URL, and
    scans for its own port above it.
    """
    name = config_check_name(project_name)
    # What a run that was killed mid-check left behind.
    remove_config_check(project_name)
    checked = config_fingerprint()
    files = ", ".join(
        "frontend origin"
        if c == FRONTEND_ORIGINS_KEY
        else describe_changed_config(c)
        for c in changed
    )
    fixable = files or PROJECT_AUTH_CONFIG
    out.info(
        f"Checking that the local backend starts with the changed {files}..."
    )
    refused = None
    network_error = None
    # Who telemetry blames for `reason`: the customer (their container runtime,
    # their files, no free port), unless the image crashed or never got healthy.
    reason_category = CUSTOMER_ERROR
    try:
        port = _find_free_port(gateway_port + 1)
        ensure_mailpit_network(name)
        result = subprocess.run(
            [
                runtime_cli(),
                "run",
                "-d",
                "--pull",
                "never",
                "--name",
                name,
                "--network",
                name,
                "-p",
                f"127.0.0.1:{port}:{GATEWAY_PORT}",
                "-e",
                f"AUTH_BASE_URL=http://localhost:{gateway_port}",
                "-e",
                "LOCAL_GUI_ENABLED=false",
                *config_args,
                image,
            ],
            capture_output=True,
            text=True,
            env=run_env,
        )
        if result.returncode != 0:
            reason = _runtime_error(result)
        else:
            state = _poll_stack(
                port,
                None,
                out,
                STARTUP_TIMEOUT_SECONDS,
                name,
                label="Checking the changed config",
            )
            if state == _HEALTHY:
                edited = sorted(
                    f
                    for f, digest in config_fingerprint().items()
                    if checked.get(f) != digest
                )
                if not edited:
                    return
                reason = (
                    f"{', '.join(edited)} changed again while it was checked"
                )
            elif state == _EXITED:
                reason = _first_error_line(name) or "it stopped while starting"
                if AUTH_FATAL_MARKER in reason:
                    refused = reason
                else:
                    reason_category = CLI_ERROR
            else:
                reason = f"it did not become healthy within {STARTUP_TIMEOUT_SECONDS}s"
                reason_category = CLI_ERROR
    except NetworkCreateError as e:
        network_error = e
    except RuntimeError as e:  # _find_free_port found no port
        reason = str(e)
    finally:
        remove_config_check(project_name)
    kept = "so the running stack was kept and still serves the previous config"
    if network_error is not None:
        out.error(
            NETWORK_CREATE_FAILED,
            f"Could not check that the local backend starts with the changed {files}, "
            f"{kept}: {network_error}",
            resolution=network_create_resolution(network_error),
        )
    if refused:
        out.error(
            "config_not_applied",
            f"The auth server refused the changed {files}, {kept}: {refused}",
            resolution=f"Fix {fixable}, then run 'aws amplifygen3 local run' again",
        )
    out.error(
        "config_not_applied",
        f"Could not confirm that the local backend starts with the changed {files}, "
        f"{kept}: {reason}",
        resolution=(
            "Run 'aws amplifygen3 local run' again. To restart with the changed files "
            "without this check, run 'aws amplifygen3 local stop' first"
        ),
        category=reason_category,
    )


def _read_config():
    """Read amplify.local.json from current directory."""
    return load_config()


def _write_local_config(
    gateway_port, db_port, gui_port, image, db_url, mail_port=None
):
    """Write the `local` section to amplify.local.json, merging into any existing config.
    `db_url`: `_db.stack_db_url`'s. `mail_port`: the Mailpit web UI's host port, None
    when the sidecar did not start, which records no mail port or URL: one would
    reach whatever takes that port next."""
    from awscli.customizations.amplifygen3.local._config import CONFIG_FILENAME

    path = Path.cwd() / CONFIG_FILENAME
    doc = json.loads(path.read_text()) if path.exists() else {}
    previous = doc.get("local") if isinstance(doc.get("local"), dict) else {}
    doc["local"] = {
        # The dev server's port, which _record_frontend_port keeps beside these.
        **(
            {FRONTEND_PORT_KEY: previous[FRONTEND_PORT_KEY]}
            if FRONTEND_PORT_KEY in previous
            else {}
        ),
        "endpoint": f"http://localhost:{gateway_port}",
        "db_url": db_url,
        "gui_url": f"http://localhost:{gui_port}",
        "port": gateway_port,
        "db_port": db_port,
        "gui_port": gui_port,
        **(
            {
                MAIL_PORT_KEY: mail_port,
                MAIL_URL_KEY: mail_running(mail_port)["ui"],
            }
            if mail_port is not None
            else {}
        ),
        # The verified digest the stack runs; the cloud DB commands run psql from it.
        "image": image,
    }
    path.write_text(json.dumps(doc, indent=2) + "\n")
    # A project made before amplify.local.json was gitignored gets the line now.
    try:
        ensure_local_config_gitignored(path.parent)
    except OSError:
        pass


def _container_running(container_name):
    """Check if container is already running."""
    return container_running(container_name)


def _sync_migrations(args, out, endpoint, data=None):
    """Bring the running stack's schema up to date with migrations/*.sql.

    After a clone, ``git pull`` or ``local destroy`` the stack otherwise boots
    with an empty (or stale) schema and every Data API call fails until the user
    separately runs ``local migration apply``. So ``run`` applies pending
    migrations itself -- the same ``/mgmt/apply`` path ``migration apply`` uses,
    so the two can't drift. With ``--skip-migrations`` it only counts them.

    A migration that fails to apply fails ``run`` (``migration_failed``, exit 255)
    with the failing file and the database's error: an agent that checks only
    ``ok`` or the exit code must not carry on with a half-built schema. The
    stack stays up -- the error's ``data`` is the run's ``data`` (endpoint and
    the rest) -- so fixing the file and running ``migration apply`` is enough.
    A stack that does not answer fails it with ``connection_error``, as it fails
    ``migration apply``.
    With ``--skip-migrations`` nothing is applied, so failing to count them is
    only a warning. Otherwise returns ``(data, next_steps)`` to fold into the
    run's success output.
    """
    skip = getattr(args, "skip_migrations", False)
    apply_hint = "aws amplifygen3 local migration apply"
    try:
        if skip:
            _, pending = _apply.pending_migrations(endpoint)
            if not pending:
                return {}, []
            n = len(pending)
            out.warn(f"{plural(n, 'pending migration')} -- run '{apply_hint}'")
            return {"migrations_pending": n}, [
                NextStep(
                    f"Apply the {plural(n, 'pending migration')}",
                    apply_hint,
                    json_text=f"{apply_hint}   # {n} pending",
                )
            ]
        result = _apply.apply_pending(endpoint)
    except _apply.MigrationError as e:
        if skip:
            detail = f" ({e.resolution})" if e.resolution else ""
            out.warn(
                f"Could not check pending migrations: {e.message}{detail}"
            )
            return {"migrations_error": e.kind}, [
                NextStep(
                    "Apply the pending migrations once the error is fixed",
                    apply_hint,
                    json_text=f"{apply_hint}   # retry after fixing",
                )
            ]
        if e.kind == "connection_error":
            # The stack did not answer, so no migration is at fault and "still
            # running" may be false: say what the other local commands say.
            out.error(
                e.kind,
                f"Could not apply migrations: {e.message}",
                resolution=e.resolution,
                data={
                    **(data or {}),
                    **(
                        {"migration": f"{MIGRATIONS_DIR}/{e.migration}"}
                        if e.migration
                        else {}
                    ),
                    "migrations_error": e.kind,
                },
            )
        _migration_failed(out, e, endpoint, data, apply_hint)
    elsewhere = result.get("not_in_folder") or []
    if elsewhere:
        # A branch switch in this checkout leaves the other branch's schema in place.
        out.warn(
            f"{plural(len(elsewhere), 'applied migration')} not in {MIGRATIONS_DIR}/ "
            f"({', '.join(elsewhere[:3])}{', ...' if len(elsewhere) > 3 else ''}), applied from "
            "another branch? See 'aws amplifygen3 local migration list', or rebuild the "
            "database from this branch's files with 'aws amplifygen3 local reset' "
            "(it deletes local data)."
        )
    # Report only what this run applied: a "migrations_applied: 0" on every
    # re-run reads as if pending migrations were skipped.
    if not result["applied"]:
        return {}, []
    out.info(f"Applied {plural(result['applied'], 'pending migration')}")
    _apply.warn_security_findings(out)
    return {"migrations_applied": result["applied"]}, []


def _migration_failed(out, e, endpoint, data, apply_hint):
    """Fail ``run`` on the :class:`_apply.MigrationError` ``e`` from applying migrations.

    The message names the failing file, and the line in it when the stack
    reported one, and carries the database's own error text (``DDL failed:
    relation "public.b" does not exist``); the resolution
    says how far the apply got (``e.resolution`` counts the files applied) and
    that the stack is still running. ``data`` (``migration``, the file,
    ``line`` and ``statement`` when known, and ``migrations_error``, the
    apply's own error kind) rides beside the error.
    """
    path = f"{MIGRATIONS_DIR}/{e.migration}" if e.migration else None
    at = f" at line {e.line}" if path and e.line else ""
    message = (
        f"Migration {path} failed{at}: {e.message}"
        if path
        else f"Applying migrations failed: {e.message}"
    )
    fix = f"Fix {path}" if path else "Fix the cause"
    resolution = " ".join(
        part
        for part in (
            e.resolution,
            f"The local backend is still running at {endpoint}.",
            f"{fix}, then run '{apply_hint}'.",
        )
        if part
    )
    out.error(
        "migration_failed",
        message,
        resolution=resolution,
        data={
            **(data or {}),
            **({"migration": path} if path else {}),
            **({"line": e.line} if e.line else {}),
            **({"statement": e.statement} if e.statement else {}),
            "migrations_error": e.kind,
        },
        # Who is at fault is the apply's own error kind's: a migration's SQL
        # is the customer's, an apply the local backend failed is the CLI's.
        category=category_for_kind(e.kind),
    )


def _local_section(config):
    """amplify.local.json's ``local`` section, or {} when it is absent or not an object."""
    local = config.get("local") if isinstance(config, dict) else None
    return local if isinstance(local, dict) else {}


# The oldest local image release `run` starts: the first that reads the host-side
# facts (all but APP_URL_ENV), trusted origins, migrations and email templates only
# under the AWS_AMPLIFY_* names `run` passes, writes its telemetry under
# /var/log/amplify, and starts with the developer login and database amplify, handing
# an existing stack's over at start. A release below it boots without the names `run`
# passes.
MINIMUM_IMAGE_VERSION = (1, 1, 0)


def _fail_if_image_too_old(out, label):
    """Fail `run` when the image it is about to start is a release older than
    MINIMUM_IMAGE_VERSION. `label` is the release's version, or another name (a tag
    or a digest) for an image that names none, which is let through."""
    parts = label.split(".") if isinstance(label, str) else []
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return
    if tuple(int(p) for p in parts) >= MINIMUM_IMAGE_VERSION:
        return
    minimum = ".".join(str(n) for n in MINIMUM_IMAGE_VERSION)
    out.error(
        "image_too_old",
        f"Local backend image {label} is older than {minimum}, the oldest release this CLI starts.",
        resolution=(
            f"Run the current release (drop --image-version and {_image.IMAGE_VERSION_ENV}), "
            f"or pin {minimum} or later"
        ),
    )


# Where the stack mounts the project's files, and the names the local backend image reads
# them by: the whole amplify.jsonc, whose auth config is backend.auth, and the
# env-variables file. MINIMUM_IMAGE_VERSION reads all of these.
AMPLIFY_CONFIG_MOUNT = "/app/amplify.jsonc"
AUTH_CONFIG_POINTER = "/backend/auth"
ENV_VARIABLES_MOUNT = "/app/env_variables.env"
EMAIL_TEMPLATES_MOUNT = "/app/email-templates"


def _console_app_name():
    """The app's name the local console shows: the one `deploy` gives the app
    (`app/utils.py` `resolve_app_name`), not the stack's, which ends in its
    checkout's hash. A name `deploy` would refuse is shown as the directory's."""
    from awscli.customizations.amplifygen3.app.utils import resolve_app_name
    from awscli.customizations.amplifygen3.exceptions import AmplifyError

    try:
        name = resolve_app_name(
            config_path=str(Path.cwd() / AMPLIFY_CONFIG_FILENAME),
            project_dir=str(Path.cwd()),
        )
    except (AmplifyError, OSError, ValueError):
        name = None
    return name if isinstance(name, str) and name.strip() else Path.cwd().name


# The database a stack's volume gets (the image's entrypoint reads POSTGRES_DB).
STACK_DB_NAME = "amplify"
# The local auth server's secrets, BetterAuth's versioned list: entry 0 signs and seals,
# and every listed version still opens what it sealed. Well known on purpose: a local stack
# protects nothing (it publishes only on loopback). Rows a stack sealed under a version
# that is not listed do not open, and the app signs in again.
LOCAL_AUTH_SECRETS = '{"secrets":[{"version":2,"value":"amplify-local-dev-secret-do-not-use-in-prod"}]}'


def _stack_config_args(
    project_name,
    container_name,
    mount_client_secrets,
    image_tag,
    mailpit_ui_port,
    origins,
    app_url=None,
):
    """The config mounts and environment a local backend container boots with.

    The stack and the check of a changed config (`_check_changed_config_boots`)
    both start with these, so the check boots exactly the config the stack will.
    The host ports and the env that names them are not among them: each container
    adds its own (the stack's per start attempt, `_port_args`).
    """
    amplify_config = Path.cwd() / AMPLIFY_CONFIG_FILENAME
    # The local GUI lists pending migration files from this mount. The folder is
    # mounted, not its files, so ones `local migration create` adds later show up; it
    # is created first because a running stack is never recreated just to pick up
    # a new mount.
    migrations_dir = Path.cwd() / MIGRATIONS_DIR
    if not migrations_dir.exists():
        migrations_dir.mkdir()
    email_templates_dir = Path.cwd() / TEMPLATES_DIRNAME
    return [
        # The project's whole amplify.jsonc, read-only. The auth server reads its
        # backend.auth (AUTH_CONFIG_POINTER) once, at boot; with no backend.auth, or an
        # empty one, it runs the default auth config.
        *(
            [
                "-v",
                f"{amplify_config}:{AMPLIFY_CONFIG_MOUNT}:ro",
                "-e",
                f"AMPLIFY_CONFIG_PATH={AMPLIFY_CONFIG_MOUNT}",
                "-e",
                f"AUTH_CONFIG_POINTER={AUTH_CONFIG_POINTER}",
            ]
            if amplify_config.is_file()
            else []
        ),
        # Bind-mount the gitignored client-secrets file (read-only) so the auth
        # server resolves the config's ${env:NAME} references against it at boot.
        # Mounted -- not passed as -e NAME=value -- so a secret never lands on the
        # command line.
        *(
            [
                "-v",
                f"{Path.cwd() / CLIENT_SECRETS_ENV_FILENAME}:{ENV_VARIABLES_MOUNT}:ro",
                "-e",
                f"ENV_VARIABLES_PATH={ENV_VARIABLES_MOUNT}",
            ]
            if mount_client_secrets
            else []
        ),
        *(
            [
                "-v",
                f"{migrations_dir}:/app/migrations:ro",
                *_host_fact_args(MIGRATIONS_DIR_ENV, "/app/migrations"),
            ]
            if migrations_dir.is_dir()
            else []
        ),
        # The project's email templates, read-only, only when the folder exists (a
        # missing bind source would be created on the host). The auth server reads
        # them at boot and uses them only with platform.customEmail.smtp, as a
        # deployed backend does; a folder without templates sends the built-in emails.
        *(
            [
                "-v",
                f"{email_templates_dir}:{EMAIL_TEMPLATES_MOUNT}:ro",
                *_host_fact_args(
                    EMAIL_TEMPLATES_PATH_ENV, EMAIL_TEMPLATES_MOUNT
                ),
            ]
            if email_templates_dir.is_dir()
            else []
        ),
        # Pass POSTGRES_PASSWORD by NAME only: an inline "-e NAME=value" puts the
        # credential in the container's argv (visible via `ps` / `docker
        # inspect`). The caller supplies the value through the child env instead
        # (`run_env` in `_boot_backend`), matching gen_types.py's PGPASSWORD handling.
        "-e",
        "POSTGRES_PASSWORD",
        "-e",
        f"POSTGRES_DB={STACK_DB_NAME}",
        "-e",
        f"AUTH_SECRETS={LOCAL_AUTH_SECRETS}",
        *(
            _host_fact_args(TRUSTED_ORIGINS_ENV, ",".join(origins))
            if origins
            else []
        ),
        # Local auth-email profile: route mail to the Mailpit sidecar, reached by
        # container name over the shared network. MAILPIT_SMTP_PORT is Mailpit's
        # INTERNAL port (1025).
        "-e",
        "EMAIL_PROVIDER=local",
        "-e",
        f"MAILPIT_SMTP_HOST={mailpit_container_name(project_name)}",
        "-e",
        f"MAILPIT_SMTP_PORT={MAILPIT_SMTP_PORT}",
        # Host-side facts the local GUI shows (/mgmt/stack). Kept out of the config
        # fingerprint, so a CLI upgrade alone does not recreate a running container.
        *_host_fact_args(APP_NAME_ENV, _console_app_name()),
        *_host_fact_args(CONTAINER_NAME_ENV, container_name),
        *_host_fact_args(HOST_APP_DIR_ENV, Path.cwd()),
        *_host_fact_args(LOCAL_IMAGE_TAG_ENV, image_tag),
        *(
            _host_fact_args(
                MAILPIT_URL_ENV, f"http://localhost:{mailpit_ui_port}"
            )
            if mailpit_ui_port
            else []
        ),
        # A new dev-server port recreates the container through the origins; an app
        # URL that changes alone waits for its next recreate.
        *(_host_fact_args(APP_URL_ENV, app_url) if app_url else []),
    ]


def _mail_not_running(out, reason):
    """`data["mail"]` when the Mailpit sidecar did not start (`reason`).

    Mailpit stays non-fatal: most projects sign in without email. When
    backend.auth makes signing up or signing in wait on an email, which now
    goes nowhere, it warns what breaks, setting by setting.
    """
    needs = email_sign_in_settings(project_auth_config())
    if needs:
        out.warn(
            f"Without the mail catcher, {PROJECT_AUTH_CONFIG} makes local sign-up or "
            "sign-in wait on an email that is never delivered. "
            + " ".join(f"{member}: {effect}." for member, effect in needs)
        )
    return mail_not_running(needs, reason)


def _warn_if_another_checkouts_stack(out, container_name, project_name):
    """Warn when the stack this checkout names was started from another checkout,
    as when amplify.local.json was copied with the folder. The database password and
    the recorded ports are each checkout's own, so `local db` here can be refused and
    a cold start in either checkout resets the other's password. A warning, not a
    refusal: a folder that was moved reads the same until its next cold start."""
    owner = container_env(container_name, HOST_APP_DIR_ENV)
    if owner is None:
        return
    here = os.path.normcase(os.path.realpath(Path.cwd()))
    if os.path.normcase(os.path.realpath(owner)) == here:
        return
    out.warn(
        f"The local backend {project_name} was started from {owner}, not this checkout, so the "
        "two share its database, and 'aws amplifygen3 local db' is refused in the one whose password "
        "differs. "
        "To give this checkout a backend of its own, remove its amplify.local.json and "
        ".secrets/db_password, then run 'aws amplifygen3 local run' again."
    )


def _boot_backend(args, out, defer_success=False, frontend=None):
    """Boot the local backend stack (local backend container + Mailpit sidecar).

    Returns the endpoint/db data dict on success (both a cold start and an
    already-running stack); backend failures raise ``LocalCommandExit`` via
    ``out.error``. When ``defer_success`` is True the frontend dev server will
    run next, so the terminal "Local backend is running" success + next-steps are
    downgraded to an info line -- the frontend hand-off owns the final output.
    ``frontend`` is the dev server's ``FrontendPlan`` when one runs next: the
    backend trusts its origins, the local console links to its app URL, and the
    backend keeps off its port. Without one, a running container's origins and app
    URL are kept, also when it is recreated.
    """
    origins = frontend.origins if frontend else None
    app_url = frontend.app_url if frontend else None
    config = _read_config()
    # Guard the shape (not just truthiness): load_config returns raw json.load
    # output, so a non-object top level, or a non-dict "project", must be treated
    # as "no project" (scaffold below) rather than raising a raw
    # AttributeError/TypeError.
    if recorded_stack_name(config) is None:
        # amplify.jsonc exists (_resolve_run_targets checked) but amplify.local.json
        # is missing or names no stack, as on a fresh clone: scaffold the minimum
        # a local stack needs (a project name + DB password) and carry on, under the
        # name `local init` gives a new stack.
        project_name = local_stack_name(amplify_app_name())
        out.info(
            f"No amplify.local.json found; this checkout's local backend is '{project_name}'."
        )
        ensure_project_scaffold(project_name)
        config = _read_config()

    # Before Docker: the container mounts backend.auth from amplify.jsonc and the
    # auth server would only reject it minutes later, mid-boot.
    check_auth_config(out)
    warn_undeployable_app_name(out)

    # Validate the ${env:NAME} references in backend.auth against
    # .secrets/client_secrets.env, and decide whether to mount that file into the
    # container. Fails fast here -- before the Docker pull -- if a referenced
    # secret is missing.
    mount_client_secrets = check_client_secrets(out)

    # Re-guard after the scaffold + re-read: ensure_project_scaffold only writes
    # the config when the file is ABSENT, so a malformed-but-existing
    # amplify.local.json is left as-is and re-reads as {} (load_config swallows
    # the parse error). Surface a structured error instead of a raw KeyError.
    project_name = recorded_stack_name(config)
    if project_name is None:
        out.error(
            "not_initialized",
            "amplify.local.json is missing or malformed.",
            resolution="Fix or delete amplify.local.json, then re-run 'aws amplifygen3 local run', or run 'aws amplifygen3 local init'",
        )
        return

    out.info(
        f"Starting the local backend ({project_name})...",
        style="group",
        json_event=False,
    )

    # The configured runtime must answer `info`.
    require_runtime_answers(out, for_stack=False)

    container_name = stack_container_name(project_name)

    # Already running?
    rebuild = getattr(args, "rebuild", False)
    restarted_for = []
    # Whether this run removed the running stack container itself.
    replaced = False
    if _container_running(container_name):
        if origins is None:
            # No dev server this run (a static site): the one the container
            # trusts may still be running against it, so a recreated container
            # trusts it too, and links to it. Read before any removal below.
            origins = container_trusted_origins(container_name)
            app_url = container_env(container_name, APP_URL_ENV)
        if not rebuild:
            _fail_if_paused(out, container_name)
            # The config files are bind-mounted, but the auth server reads them
            # once at boot, so editing one while the stack runs has no effect
            # until the container comes back. Reconcile it here. This is NOT
            # --rebuild (which re-pulls the image); it recreates the container to
            # re-read the mount. Recreated rather than restarted because labels
            # are immutable. Data lives in named volumes that outlive the
            # container.
            changed = changed_config_files(container_name, origins=origins)
            if not changed:
                local = _local_section(config)
                _fail_on_port_flags_it_keeps(
                    out,
                    args,
                    container_name,
                    local,
                    mailpit_container_name(project_name),
                )
                _warn_if_another_checkouts_stack(
                    out, container_name, project_name
                )
                version = _release_pin(args, out)
                if version:
                    running = (
                        f" ({local['image']})" if local.get("image") else ""
                    )
                    out.warn(
                        f"The local backend is already running, so this run leaves its image as it "
                        f"is{running}. To start version {version}, run 'aws amplifygen3 local stop', "
                        "then 'aws amplifygen3 local run' again."
                    )
                # TODO: start a Mailpit sidecar that is not running here, from the
                # cached image or after the registry login this branch skips, so the
                # next step is `local run` alone rather than MAIL_RESTART_STEPS.
                mail = mail_status(project_name)
                data = {
                    "endpoint": local.get("endpoint", "http://localhost:3000"),
                    "publishable_key": LOCAL_PUBLISHABLE_KEY,
                    "db_url": local.get(
                        "db_url",
                        f"postgresql://{STACK_ADMIN_LOGIN}@localhost:5432/"
                        f"{STACK_DB_NAME}",
                    ),
                    # Absent for a stack recorded before the GUI was published.
                    **(
                        {"gui_url": local["gui_url"]}
                        if local.get("gui_url")
                        else {}
                    ),
                    **(
                        {"image": local["image"]} if local.get("image") else {}
                    ),
                    "mail": mail,
                }
                _fail_unless_running_stack_answers(
                    out, container_name, local, data
                )
                mig_data, mig_steps = _sync_migrations(
                    args, out, data["endpoint"], data
                )
                data.update(mig_data)
                _backend_ready(
                    out,
                    "Local backend is already running",
                    data,
                    defer_success,
                    frontend=frontend,
                    # As a cold start's: `local status` in a terminal (JSON never
                    # had it here), and the Data API calls in JSON only.
                    next_steps=mig_steps
                    + list(map(json_only, access_next_steps(data["endpoint"])))
                    + (
                        MAIL_RESTART_STEPS
                        if mail["status"] == MAIL_NOT_RUNNING
                        else []
                    )
                    + [_CHECK_STATUS_TERMINAL],
                )
                return data
            # Note what needs restarting but do NOT tear the container down yet:
            # this restart is implicit, so it must never cost the customer a
            # working stack if the start path later fails. The teardown happens
            # below, once an image is actually in hand.
            restarted_for = changed
            names = [describe_changed_config(c) for c in changed]
            out.info(
                f"{', '.join(names)} changed, restarting the local backend..."
            )
        else:
            # Stop container so rebuild can proceed. Removed up front because
            # --rebuild drops the cached image and `docker rmi` cannot reclaim
            # layers a running container still holds.
            # Before it goes: the start below can no longer read whose it was.
            _warn_if_another_checkouts_stack(out, container_name, project_name)
            out.info("Stopping running container for rebuild...")
            subprocess.run(
                [runtime_cli(), "rm", "-f", container_name],
                capture_output=True,
            )
            replaced = True

    # Ports: CLI args > config file > auto-detect. The auto-detected ones are probed
    # in _start_stack, right before the start, not here: the image pull in between
    # can take a minute, long enough for another `local run` to take them.
    pinned = _pinned_ports(out, args, _local_section(config))
    if pinned is None:
        return
    # The mail catcher's, by the same rules: its flag forces it, its recorded value is reused.
    mail_pinned = _pinned_ports(
        out, args, _local_section(config), (_MAIL_PORT,)
    )
    if mail_pinned is None:
        return
    mail_port, mail_flag = mail_pinned.get(MAIL_PORT_KEY, (None, False))
    # The stack's and the dev server's ports, which start after Mailpit.
    mail_avoid = {port for port, _ in pinned.values()} | (
        {frontend.port} if frontend else set()
    )
    if mail_flag and mail_port in mail_avoid:
        _fail_on_claimed_mail_port(out, pinned, mail_port)
        return
    # A stack container still here (stopped, or running with a changed config) is
    # started again on this checkout's password: say so when it was another's.
    # --rebuild said so before it removed the container.
    if not replaced:
        _warn_if_another_checkouts_stack(out, container_name, project_name)

    # Read the DB password, generating it if absent (secrets are gitignored, so a
    # project cloned from source has none).
    db_password = ensure_db_password()

    # Determine the image and pull it.
    session = getattr(args, "session", None)
    image, image_tag, pulled = pull_backend_image(args, out)
    if image is None:
        return
    _fail_if_image_too_old(out, image_tag)
    pull_policy = "never"
    # POSTGRES_PASSWORD is referenced by name in the run args; supply its value via
    # the child env so it stays off the argv (see the "-e POSTGRES_PASSWORD" note).
    run_env = {**os.environ, "POSTGRES_PASSWORD": db_password}

    # Now that an image is in hand, and the changed config is known to boot in it,
    # it is safe to drop the old container.
    if restarted_for:
        # A running stack's ports are recorded in amplify.local.json, so pinned.
        gateway_port = (
            pinned["port"][0] if "port" in pinned else _BACKEND_PORTS[0][3]
        )
        _check_changed_config_boots(
            out,
            project_name,
            image,
            _stack_config_args(
                project_name,
                container_name,
                mount_client_secrets,
                image_tag,
                mailpit_ui_port=None,
                origins=origins,
                app_url=app_url,
            ),
            run_env,
            restarted_for,
            gateway_port,
        )
        subprocess.run(
            [runtime_cli(), "rm", "-f", container_name], capture_output=True
        )
        replaced = True

    # Start the Mailpit mail-catcher sidecar on a shared network so the runtime
    # can reach it by container name for local auth email. Non-fatal if it fails:
    # the runtime still joins the network, created first below.
    architecture = _host_arch_tag().removeprefix("latest-")
    network = mailpit_network_name(project_name)
    # The stack joins this network whether or not Mailpit starts, so a network the
    # runtime cannot create stops `run` here, with the runtime's reason.
    try:
        ensure_mailpit_network(network)
    except NetworkCreateError as e:
        out.error(
            NETWORK_CREATE_FAILED,
            f"The local backend cannot start: {e}",
            resolution=network_create_resolution(e),
        )
    try:
        mailpit_ui_port = start_mailpit(
            project_name,
            _mailpit_for(image, session, architecture, offline=pulled is None),
            rebuild=rebuild,
            out=out,
            port=mail_port,
            from_flag=mail_flag,
            # The port the sidecar had, which a removed one may still look to hold.
            previous=_port_number(_local_section(config).get(MAIL_PORT_KEY)),
            # It starts first, so on one of these it would move the stack's or take
            # the dev server's.
            avoid=mail_avoid,
        )[1]
    except MailpitPortInUse as e:
        _remove_failed_start(container_name, project_name)
        key, flag, role, _ = _MAIL_PORT
        if e.claimed:
            message = (
                f"Port {e.port} is set for the {role} with {flag} {e.port}, and is also one "
                "of this run's backend or dev server ports, so the local backend did not start."
            )
            resolution = f"Pass another {flag}, or move the other port."
        else:
            message = f"Port {e.port} is already in use, so the local backend did not start."
            resolution = _port_in_use_resolution(e.port, key, flag, role, True)
        out.error(PORT_IN_USE, message, resolution=resolution)
        return
    except MailpitStartError as e:
        mailpit_ui_port = None
        if e.pull_refused:
            next_step = PULL_REFUSED_RESOLUTION
        else:
            next_step = "To retry, run 'aws amplifygen3 local stop', then 'aws amplifygen3 local run'."
        out.warn(
            f"Mailpit mail-catcher did not start ({e}); local auth email will not be "
            f"captured. {next_step}"
        )
        mail = _mail_not_running(out, str(e))
    else:
        mail = mail_running(mailpit_ui_port)

    # Start container
    out.info(f"Starting the local backend ({project_name})...", human=False)
    cmd = [
        runtime_cli(),
        "run",
        "-d",
        "--pull",
        pull_policy,
        "--name",
        container_name,
        # Join the shared network so the runtime can resolve Mailpit by name.
        "--network",
        network,
        # The published ports and the env naming them are added per attempt by
        # _start_stack (_port_args).
        "-v",
        f"{container_name}_data:/var/lib/postgresql/data",
        # Fingerprint of the config this container is serving, and of the
        # frontend origins it trusts, so a later `run` can tell whether either
        # has changed since.
        *config_labels(config_fingerprint(origins=origins)),
        *_stack_config_args(
            project_name,
            container_name,
            mount_client_secrets,
            image_tag,
            mailpit_ui_port,
            origins,
            app_url,
        ),
        image,
    ]
    ports = _start_stack(
        out,
        cmd,
        run_env,
        container_name,
        project_name,
        pinned,
        keep_off={frontend.port} if frontend else (),
        replaced=replaced,
    )
    if ports is None:
        return
    gateway_port, db_port, gui_port = ports

    # Health check
    if not _wait_healthy(
        gateway_port, db_port, out, container_name=container_name
    ):
        return

    # Write ports to amplify.local.json, with the login the stack hands out.
    db_url = stack_db_url(gateway_port, db_port, db_password, STACK_DB_NAME)
    _write_local_config(
        gateway_port,
        db_port,
        gui_port,
        image,
        db_url,
        mail_port=mailpit_ui_port,
    )

    data = {
        "endpoint": f"http://localhost:{gateway_port}",
        "publishable_key": LOCAL_PUBLISHABLE_KEY,
        "db_url": db_url,
        "gui_url": f"http://localhost:{gui_port}",
        "container": container_name,
        # The image the stack runs, by the digest that was verified and pulled.
        "image": image,
        # Present when the Mailpit sidecar started: the local mail catcher's
        # web UI, where auth email sent by the stack is captured. The same
        # URL as `mail.ui`, for callers that read it here.
        **({"mailpit_ui": mail["ui"]} if "ui" in mail else {}),
        # The mail catcher's state: running with its `ui`, or not running with the
        # `reason` and the backend.auth members that need it (`required_by`).
        "mail": mail,
        # Present only on a config-triggered restart, so --json consumers can
        # tell a reconcile from a cold start.
        **({"config_changed": restarted_for} if restarted_for else {}),
    }
    mig_data, mig_steps = _sync_migrations(args, out, data["endpoint"], data)
    data.update(mig_data)
    message = (
        "Local backend is running with the updated config"
        if restarted_for
        else "Local backend is running"
    )
    _backend_ready(
        out,
        message,
        data,
        defer_success,
        frontend=frontend,
        # A terminal prints one next step, `local status` (and the pending
        # migrations, when they were skipped): the links block above already
        # has the GUI, the endpoint and the database. JSON keeps every step.
        next_steps=mig_steps
        + [
            json_only(f"open http://localhost:{gui_port}  # local console"),
            *map(json_only, access_next_steps(data["endpoint"])),
            _CHECK_STATUS,
            json_only(
                "aws amplifygen3 local db connect"
                "  # psql shell on the local database"
            ),
        ],
    )
    return data


def _backend_ready(
    out, message, data, defer_success, next_steps, frontend=None
):
    """Say the backend is up. When the frontend dev server runs next
    (`defer_success`) it is an info line: the links follow once the dev server
    answers (`_run_frontend`). Otherwise it is the command's success, which in a
    terminal also prints the links. JSON events are unchanged either way: in
    JSON mode the dev server's origin check runs after this event (`cmd_run`),
    in a terminal before the result line it explains."""
    if defer_success:
        if (
            not getattr(out, "json_mode", True)
            and frontend
            and frontend.origins
        ):
            out.info(message, data=data, human=False)
            _warn_untrusted_origins(out, data["endpoint"], frontend.origins[0])
            out.info(message, style="done", json_event=False)
            return
        out.info(message, data=data, show_data=False, style="done")
        return
    if getattr(out, "json_mode", True):
        out.success(message, data=data, next_steps=next_steps)
        return
    out.info(message, style="done", json_event=False)
    out.end_group()
    print_links(data)
    out.success(
        message,
        data=data,
        next_steps=next_steps,
        show_message=False,
        show_data=False,
    )


def _resolve_run_targets(out):
    """Decide whether to start the backend, the frontend, or both.

    Reads ``amplify.jsonc``: an active ``backend`` block means the local backend
    stack should boot; an active ``deploy`` block means the frontend dev server
    should start. (The reader strips comments, so a commented-out block -- what
    ``local init`` writes for an inactive type -- does not count as present,
    matching init's ``--type`` mask.)

    No ``amplify.jsonc`` is an error: it is the app's only config, and
    ``local init`` writes it.

    Returns ``(run_backend, run_frontend)``.
    """
    from awscli.customizations.amplifygen3.config import AmplifyConfigWriter
    from awscli.customizations.amplifygen3.exceptions import ConfigError

    path = Path.cwd() / AMPLIFY_CONFIG_FILENAME
    if not path.exists():
        out.error(
            "not_initialized",
            f"No {AMPLIFY_CONFIG_FILENAME} found in {Path.cwd()}.",
            resolution=(
                "Run 'aws amplifygen3 local init' to create it (with --type fullstack for a "
                "local backend), then run 'aws amplifygen3 local run' again"
            ),
        )
        return False, False  # unreachable: out.error raises
    try:
        cfg = AmplifyConfigWriter(str(path)).read()
    except ConfigError as e:
        out.error(
            "invalid_config",
            str(e),
            resolution="Fix amplify.jsonc, then re-run 'aws amplifygen3 local run'",
        )
        return False, False  # unreachable: out.error raises
    run_backend = isinstance(cfg, dict) and "backend" in cfg
    run_frontend = isinstance(cfg, dict) and "deploy" in cfg
    if run_frontend and _is_static_site():
        # A static site's frontend is its files: there is no dev server to start.
        # Said only beside a backend that starts; with none, cmd_run's
        # nothing_to_run error is the one message.
        run_frontend = False
        if run_backend:
            out.info(
                "This is a static site, so there is no dev server: open its index.html in a browser."
            )
    return run_backend, run_frontend


def _parse_port_env(out, value):
    """Return a customer-supplied PORT as an int, or error out.

    The value is arbitrary customer input, so a non-numeric or out-of-range
    one is reported through ``out.error`` like every other bad input in this
    module rather than surfacing as a raw traceback. 0 is allowed: it is the
    conventional "pick an ephemeral port" value and the dev server, not us,
    owns what it means.
    """
    try:
        port = int(value.strip())
    except (AttributeError, ValueError):
        port = None
    if port is None or not 0 <= port <= 65535:
        out.error(
            "invalid_port",
            f"{FRONTEND_PORT_ENV}={value!r} is not a TCP port number.",
            resolution=(
                f"Set {FRONTEND_PORT_ENV} to a whole number from 0 to 65535, "
                f"or unset it to let 'aws amplifygen3 local run' pick a free port"
            ),
        )
    return port


# The frontend dev server `run` starts: the port it listens on, the arguments that
# put it there and give it a host (framework.DevServer.port_args, host_args), the
# origins a browser on it presents, the variables that give it a host
# (DevServer.host_env), the host it listens on as `run` reports it (None when `run`
# gives none and reads none), (warn, message): who can reach it, and the URL the
# local console links to (`_console_app_url`, None for none).
FrontendPlan = collections.namedtuple(
    "FrontendPlan",
    "port args origins env host host_note app_url",
    defaults=(None, None, None, None),
)


def _loopback_origins(port):
    """The origins of a dev server on `port`: the localhost one `run` prints, and
    the 127.0.0.1 one, a different origin, for an app opened there, each over http
    and over https (a dev script can serve either, from a flag or its config).
    Only that server can listen on `port`, so the https forms trust nothing more.
    Written as a browser sends them, so a scheme's default port is left out; the
    backend trusts an origin only in that exact form."""
    origins = []
    for scheme, default_port in (("http", 80), ("https", 443)):
        suffix = "" if port == default_port else f":{port}"
        origins += [
            f"{scheme}://localhost{suffix}",
            f"{scheme}://127.0.0.1{suffix}",
        ]
    return origins


def _recorded_frontend_port(project_dir):
    """The dev-server port amplify.local.json in `project_dir` records, or None."""
    from awscli.customizations.amplifygen3.local._config import CONFIG_FILENAME

    local = _read_json_object(Path(project_dir) / CONFIG_FILENAME).get("local")
    port = local.get(FRONTEND_PORT_KEY) if isinstance(local, dict) else None
    valid = (
        isinstance(port, int)
        and not isinstance(port, bool)
        and 0 < port <= 65535
    )
    return port if valid else None


def _update_local_section(out, project_dir, update):
    """Apply `update` to the `local` section of amplify.local.json in `project_dir`
    and write the file back, creating it (gitignored) when absent. A file that is
    not a JSON object is left as it is: the dev-server port is then not recorded."""
    from awscli.customizations.amplifygen3.local._config import CONFIG_FILENAME

    path = Path(project_dir) / CONFIG_FILENAME
    if path.exists():
        try:
            doc = json.loads(path.read_text())
        except (OSError, ValueError):
            doc = None
        if not isinstance(doc, dict):
            out.warn(
                f"{CONFIG_FILENAME} is not valid JSON, so the dev server's port is not recorded"
            )
            return
    else:
        doc = {}
    local = doc.get("local") if isinstance(doc.get("local"), dict) else {}
    if not update(local):
        return
    doc["local"] = local
    _write_json_object(out, path, doc, "the frontend port")
    try:
        ensure_local_config_gitignored(Path(project_dir))
    except OSError as e:
        out.warn(f"Could not add {CONFIG_FILENAME} to .gitignore: {e}")


def _record_frontend_port(out, project_dir, port):
    """Record `port` as this project's dev-server port in amplify.local.json."""

    def update(local):
        if local.get(FRONTEND_PORT_KEY) == port:
            return False
        local[FRONTEND_PORT_KEY] = port
        return True

    _update_local_section(out, project_dir, update)


def _frontend_host(server, host_args, host_env):
    """The host the dev server listens on as `run` reports it, and (warn, message):
    who can reach it. `host_args` and `host_env` are what `run` gives it; a host the
    customer set is kept, with a warning when it is not loopback."""
    given = " ".join(host_args) or " ".join(
        f"{k}={v}" for k, v in host_env.items()
    )
    if given:
        return FRONTEND_HOST, (
            False,
            (
                f"run gives the dev server the host {FRONTEND_HOST} ({given}), so only this "
                "machine can reach it. To reach it from another device, set a host in your "
                "dev script."
            ),
        )
    if server.proxy_blocks_host:
        return None, (
            True,
            (
                "run gives the dev server no host, so it listens on every network interface "
                "and other devices on your network can reach it: Create React App 5 does not "
                "start with a HOST while package.json sets a proxy. To keep it on this "
                "machine, move the proxy to src/setupProxy.js."
            ),
        )
    if server.host is None:
        return None, (
            False,
            (
                "run gives the dev server no host, so it listens where its own config or "
                "default puts it."
            ),
        )
    said = f"The dev server's host is {server.host}, from {server.host_set_by}"
    loopback = host_is_loopback(server.host)
    if loopback is True:
        return server.host, (
            False,
            f"{said}, so only this machine can reach it.",
        )
    if loopback is None:
        return server.host, (
            False,
            f"{said}; run cannot tell whether other devices can reach it.",
        )
    return server.host, (
        True,
        (
            f"{said}, so other devices on your network can reach it. To keep it on this "
            f"machine, remove that host and run gives it {FRONTEND_HOST}."
        ),
    )


def forget_frontend_port(out, project_dir):
    """Drop the dev-server port amplify.local.json in `project_dir` records, so the
    next `run` there plans from DEFAULT_FRONTEND_PORT. `local init` calls it when it
    starts a new project: one made where another was must not inherit its port."""
    from awscli.customizations.amplifygen3.local._config import CONFIG_FILENAME

    if not (Path(project_dir) / CONFIG_FILENAME).exists():
        return
    _update_local_section(
        out,
        project_dir,
        lambda local: local.pop(FRONTEND_PORT_KEY, None) is not None,
    )


# How a message names each backend port's service, by its amplify.local.json key.
_BACKEND_NAMES = {
    "port": "the local backend",
    "db_port": "the local database",
    "gui_port": "the local console",
}


def _fail_on_backend_port(out, pinned, port, source, change, mail=None):
    """Fail with PORT_IN_USE when the dev server's pinned `port` (set by `source`,
    moved by `change`) is one the backend has (`pinned`: a flag or
    amplify.local.json, which a running stack's ports are) or would start from by
    default. Before any container work, and nothing is moved. The default is the
    fixed one, not a probed pick, so the answer does not depend on what is running."""
    if mail and mail[1] and mail[0] == port:
        # Only a flag: a recorded or default mail catcher port moves off the dev server's.
        out.error(
            PORT_IN_USE,
            f"Port {port} is used by both your dev server ({source}) and the mail catcher "
            f"(--mail-port {port}).",
            resolution=f"Use a different port: {change}, or pass another --mail-port.",
        )
    for key, flag, _, default in _BACKEND_PORTS:
        if pinned.get(key, (default,))[0] != port:
            continue
        backend = _BACKEND_NAMES[key]
        held, from_flag = pinned.get(key, (None, False))
        by = (
            f"{flag} {port}"
            if from_flag
            else "its default port"
            if held is None
            else f"local.{key} in amplify.local.json"
        )
        move = (
            f"pass another {flag}"
            if from_flag
            else f"pass {flag} to move {backend}"
            if flag
            else f"set local.{key} in amplify.local.json to another port"
        )
        out.error(
            PORT_IN_USE,
            f"Port {port} is used by both your dev server ({source}) and {backend} ({by}).",
            resolution=f"Use a different port: {change}, or {move}.",
        )


def _plan_frontend(args, out, run_backend):
    """Decide the dev server's port before the backend boots, so the backend can
    trust its origin. None without a package.json (_run_frontend reports it).

    The port is the one the dev script, or the server's own config file, pins,
    else the customer's PORT, else the one recorded for this project while it is
    free, else the first free one from the server's own default
    (framework.DevServer.default_port: Vite's 5173, Astro's 4321) or from
    DEFAULT_FRONTEND_PORT. A planned port skips the ports the backend holds or
    will take, so the gateway keeps its default; a pinned one that is one of them
    fails with PORT_IN_USE before the backend boots. A server that listens on every
    interface unless given a host gets FRONTEND_HOST when nothing sets one.
    """
    project_dir = Path.cwd()
    if not (project_dir / "package.json").exists():
        return None
    server = DevServer(dev_script(str(project_dir)), str(project_dir))
    local = _local_section(_read_config()) if run_backend else {}
    pinned = _pinned_ports(out, args, local) if run_backend else {}
    mail = (
        _pinned_ports(out, args, local, (_MAIL_PORT,)).get(MAIL_PORT_KEY)
        if run_backend
        else None
    )
    if server.pinned_port is not None:
        port = server.pinned_port
        source, change = (
            server.pinned_by,
            f"change the port {server.pinned_by} sets",
        )
        out.info(f"Using port {port} from {source}")
    elif FRONTEND_PORT_ENV in os.environ:
        port = _parse_port_env(out, os.environ[FRONTEND_PORT_ENV])
        source, change = (
            f"{FRONTEND_PORT_ENV}={port}",
            f"set {FRONTEND_PORT_ENV} to another port",
        )
        out.info(f"Using {source} from your environment")
    else:
        source = None
        # The backend's ports, and the mail catcher's set one, which it moves off a
        # dev server's port.
        reserved = set(_backend_ports(pinned)) if run_backend else set()
        if mail:
            reserved.add(mail[0])
        recorded = port = _recorded_frontend_port(project_dir)
        if port is None or port in reserved or not _port_free(port):
            port = _find_free_port(
                server.default_port or DEFAULT_FRONTEND_PORT, reserved
            )
        _record_frontend_port(out, project_dir, port)
        default = server.default_port
        # Print the note only when a dev server started by hand on the default port would be
        # refused. That needs a local backend (a frontend-only project has none), a port that run
        # passes to the dev server (otherwise the planned port is not where the server listens),
        # and a default port that the backend does not use itself.
        if (
            run_backend
            and server.knows_port
            and default is not None
            and port != default
            and default not in reserved
        ):
            _note_off_default_port(out, default, port, reused=port == recorded)
    host_args, host_env = (
        server.host_args(FRONTEND_HOST),
        server.host_env(FRONTEND_HOST),
    )
    host, host_note = _frontend_host(server, host_args, host_env)
    if port == 0:
        out.warn(
            "Port 0 lets the dev server pick its own port, so the local backend "
            "is not told to trust its origin."
        )
        return FrontendPlan(0, host_args, [], host_env, host, host_note)
    # A port run cannot read is left as the server's config sets it, so PORT is not where it listens.
    if source and run_backend and not server.port_unread_in:
        _fail_on_backend_port(out, pinned, port, source, change, mail)
    if server.port_unread_in:
        out.info(
            f"{server.port_unread_in} sets the dev server's port in a way run cannot "
            f"read, so the port is left as it sets it. The local backend trusts port "
            f"{port}; to match, set that port as a number there or pass --port in "
            "your dev script."
        )
    elif not server.knows_port:
        out.info(
            f"Passing {FRONTEND_PORT_ENV}={port} to your dev script. If its server "
            "listens on another port, the local backend does not trust that origin."
        )
    return FrontendPlan(
        port,
        server.port_args(port) + host_args,
        _loopback_origins(port),
        host_env,
        host,
        host_note,
        _console_app_url(server, port, host),
    )


def _note_off_default_port(out, default_port, port, reused):
    """Say that the dev server is not on its usual port, and how to trust one started by hand.

    A dev server started from an editor or a terminal uses `default_port`. The local backend
    does not trust it unless trustedOrigins lists it, and the browser shows only a CORS error.
    """
    if reused:
        lead = (
            f"The dev server runs on port {port}, the port this project used last time, "
            f"not on {default_port}."
        )
    else:
        lead = f"Port {default_port} is in use, so the dev server runs on port {port}."
    out.info(
        f"{lead} The local backend trusts port {port}: open the app at http://localhost:{port}. "
        f"A dev server you start yourself on {default_port} (from an editor or another terminal) is "
        f"trusted only if trustedOrigins in {PROJECT_AUTH_CONFIG} lists it. If it does not, stop "
        f'that server, or add "http://localhost:{default_port}" there (and '
        f'"http://127.0.0.1:{default_port}" if you open the app at 127.0.0.1).'
    )


# The calls a browser app makes first, the session check and the Data API. The
# gateway answers their CORS preflights from the origins it trusts.
CORS_PREFLIGHT_PATHS = ("/auth/get-session", "/rest/")


def _warn_untrusted_origins(out, endpoint, origin):
    """Warn, naming the fix, when the backend at `endpoint` does not let a browser
    on `origin` call it, and in a terminal say so when every preflight shows it
    does. A preflight that gets no answer is not counted: the stack is up, so that
    says nothing about its trust."""
    try:
        port = urlsplit(endpoint).port
    except ValueError:
        port = None
    if not port:
        return
    base = f"http://127.0.0.1:{port}"
    allowed = [
        _health_mod.cors_allows(base + path, origin)
        for path in CORS_PREFLIGHT_PATHS
    ]
    if False not in allowed:
        if all(allowed):
            out.info(
                f"Trusts the dev server's origin {origin} (and https, 127.0.0.1)",
                json_event=False,
            )
        return
    out.warn(
        f"The local backend does not trust the dev server's origin {origin}, so the "
        "app's browser calls to it (sign-in, the Data API) fail. To trust it, add "
        f'"{origin}" to trustedOrigins in {PROJECT_AUTH_CONFIG} next to your '
        "deployed app's origins (amplify.jsonc also deploys), then run "
        "'aws amplifygen3 local run' again."
    )


#: The prefixes a frontend build tool exposes to browser code: Vite's
#: ``import.meta.env.VITE_*`` and Next.js's ``process.env.NEXT_PUBLIC_*``. The
#: backend URL and publishable key are public, so each is also set under both.
PUBLIC_ENV_PREFIXES = ("VITE_", "NEXT_PUBLIC_")


def _frontend_env(out, backend_data, port, host_env=None):
    """The dev server's env: the caller's env, PORT, the variable that gives it a
    host when nothing sets one (`host_env`, framework.DevServer.host_env), and the
    local backend's variables, each also under the PUBLIC_ENV_PREFIXES names so
    browser code can read them without a mapping of its own.

    A backend variable the customer already set wins, so they can point the
    frontend elsewhere; a prefixed copy the customer did not set takes the value
    of its unprefixed name. With no booted backend only PORT is added.
    """
    env = dict(os.environ)
    env[FRONTEND_PORT_ENV] = str(port)
    env.update(host_env or {})
    endpoint = (backend_data or {}).get("endpoint")
    if not endpoint:
        return env
    injected = {
        BACKEND_URL_ENV: endpoint,
        BACKEND_PUBLISHABLE_KEY_ENV: LOCAL_PUBLISHABLE_KEY,
    }
    for name, value in injected.items():
        if name in env:
            out.info(
                f"Using {name} from your environment instead of the local backend's"
            )
        else:
            env[name] = value
        for prefix in PUBLIC_ENV_PREFIXES:
            env.setdefault(prefix + name, env[name])
    return env


def _run_frontend(args, out, backend_data=None, frontend=None):
    """Start the frontend dev server in the foreground.

    Resolves the framework's ``dev`` command (``npm run dev`` / ``yarn dev`` /
    ...) from the project's package manager and runs it in the project root, on
    the port ``frontend`` planned (planned here when not given), inheriting stdio
    so its output streams live and Ctrl-C stops it. When a
    backend was also booted it keeps running in its container (stop it later with
    ``aws amplifygen3 local stop``), and its endpoint + the local publishable key
    are passed to the dev server as ``AMPLIFY_BACKEND_URL`` /
    ``AMPLIFY_BACKEND_PUBLISHABLE_KEY``, and as their ``VITE_`` and
    ``NEXT_PUBLIC_`` copies. Returns the dev server's exit code.

    The dev server is its own process group, recorded (PID and port) in
    amplify.local.json while it runs, so ``local stop`` can end it and everything
    it spawned, from another terminal or after this process is gone. Being outside
    the terminal's group it no longer gets Ctrl-C or a hang-up with this process,
    so those are passed on to the group here (:mod:`._dev_server`). A dev server
    that ``local stop`` ended is a stop, not a failure: 0.
    """
    project_root = Path.cwd()
    if not (project_root / "package.json").exists():
        if backend_data and not getattr(out, "json_mode", True):
            print_links(backend_data)
        out.error(
            "no_frontend",
            "No package.json found; cannot start a frontend dev server.",
            resolution="Add your web app (a package.json with a dev script) to this directory, then run 'aws amplifygen3 local run' again",
        )
        return 1  # unreachable: out.error raises
    if frontend is None:
        # A backend booted by now holds its ports, so a free-port scan skips them.
        frontend = _plan_frontend(args, out, run_backend=False)
    # One of the fixed DEV_COMMANDS plus the port and host arguments: no shell,
    # nothing the customer wrote is interpolated.
    argv = dev_command_argv(
        detect_package_manager(str(project_root)), frontend.args
    )
    dev_cmd = " ".join(argv)
    out.info(
        "Starting the frontend dev server...", style="group", json_event=False
    )
    if isinstance(out, Output):
        out.release()
    out.info(f"{dev_cmd} (port {frontend.port})", json_event=False)
    env = _frontend_env(out, backend_data, frontend.port, frontend.env)
    data = {"command": dev_cmd, "port": frontend.port, "host": frontend.host}
    if backend_data and backend_data.get("endpoint"):
        data["backend_endpoint"] = backend_data["endpoint"]
        data["backend_env"] = [
            prefix + name
            for name in (BACKEND_URL_ENV, BACKEND_PUBLISHABLE_KEY_ENV)
            for prefix in ("",) + PUBLIC_ENV_PREFIXES
        ]
        if frontend.origins:
            data["trusted_origins"] = frontend.origins
    if frontend.host_note:
        warn, message = frontend.host_note
        (out.warn if warn else out.info)(message)
    out.info(
        f"Starting frontend dev server on port {frontend.port}: {dev_cmd}",
        data=data,
        human=False,
    )
    if hasattr(out, "end_group"):
        out.end_group()
    stopped = threading.Event()
    terminal = not getattr(out, "json_mode", True)
    if terminal and not frontend.port:
        # Port 0: the dev server picks its own port, so there is none to wait on.
        if backend_data:
            print_links(backend_data)
    elif terminal:
        threading.Thread(
            target=_print_links_when_serving,
            args=(backend_data, frontend, stopped),
            daemon=True,
        ).start()
    proc = None
    recorded = ended_by_stop = False
    # The handlers stay installed while the dev server is ended, so a second
    # signal during that does not end `run` and leave the group behind.
    with _dev_server.forwards_termination():
        try:
            proc = subprocess.Popen(
                spawnable_argv(argv),
                cwd=str(project_root),
                env=env,
                **_dev_server.spawn_options(),
            )
            recorded = _dev_server.record(
                project_root, proc.pid, frontend.port
            )
            if not recorded and isinstance(proc.pid, int):
                out.warn(
                    f"Could not record the dev server in {_dev_server.CONFIG_FILENAME}, "
                    "so 'aws amplifygen3 local stop' cannot stop it."
                )
            returncode = proc.wait()
        except FileNotFoundError:
            out.error(
                "dev_server_failed",
                f"Could not run '{dev_cmd}': the package manager was not found.",
                resolution="Install Node.js and the app's package manager, then retry",
            )
            return 1  # unreachable: out.error raises
        except KeyboardInterrupt:
            # Ctrl-C (and a hang-up or SIGTERM, which are turned into it) is the
            # normal way to stop a foreground dev server; the dev server is in its
            # own process group, so it is ended here. Exit cleanly.
            _dev_server.end_started(proc)
            return 0
        finally:
            stopped.set()
            if proc is not None:
                # `stop` removes the record before it signals the group, so a
                # record that is gone means `local stop` ended this dev server.
                ended_by_stop = recorded and not _dev_server.is_recorded(
                    project_root, proc.pid
                )
                _dev_server.forget(project_root, proc.pid)
    if ended_by_stop:
        out.info("The dev server was stopped by 'aws amplifygen3 local stop'.")
        return 0
    return returncode


# How long the links wait for the dev server to answer, and, once it does, for
# its start-up banner to finish.
DEV_SERVER_ANSWER_TIMEOUT_SECONDS = 60
DEV_SERVER_SETTLE_SECONDS = 1.0
_LINK_RULE = "  " + "─" * 45
# The longest label and two spaces before its value.
_LINK_LABEL_WIDTH = len("Publishable key") + 2
# A host that means every interface, so not one to link to or probe.
_WILDCARD_HOSTS = ("", "0.0.0.0", "::")
# The hosts the local backend image takes an app URL on (APP_URL_ENV): the
# loopback names a browser's origin carries for a local dev server.
_APP_URL_HOSTS = ("localhost", "127.0.0.1", "::1")


def _app_host(host):
    """The host `run` links the app at: the dev server's (FrontendPlan.host), or
    localhost when it names none or every interface."""
    return host if host and host not in _WILDCARD_HOSTS else "localhost"


def _app_url(host, port):
    """The app's URL: the App row `print_links` prints, and the URL the local
    console links to (`_console_app_url`)."""
    host = _app_host(host)
    return f"http://{f'[{host}]' if ':' in host else host}:{port}"


def _console_app_url(server, port, host):
    """The app URL `run` gives the local console (APP_URL_ENV), or None when run
    cannot tell the dev server serves the app there.

    It needs a server run recognizes (`server.recognized`): for another, run does
    not know how its port, host or https are set, even when it sets a port. It
    needs a port the server is known to listen on (`server.knows_port`), not one
    Nuxt reads from NUXT_PORT or NITRO_PORT instead (`server.port_overridden_by`),
    and one the image takes as an exact origin: within 65535 and not http's
    default 80. Port 0 never gets here (`_plan_frontend`). It needs http, and run
    sees only the https a dev script or the environment turns on, not one a
    config file does (`server.serves_https`). For a server that reads its host or
    https from variables, it needs those variables to be the ones run reads, not
    ones a wrapper loads (`server.env_unread`). And it needs a host the link
    reaches: one of _APP_URL_HOSTS as run reads it (`host`), and, for a server
    whose host run leaves alone, a host it is given (`server.listen_host`) that is
    every interface or one of _APP_URL_HOSTS. The link then names localhost, which
    reaches no other loopback address (127.0.0.2, ::ffff:127.0.0.1).
    """
    if not server.recognized or not server.knows_port:
        return None
    if server.port_overridden_by or port > 65535 or port == 80:
        return None
    if server.serves_https or server.env_unread:
        return None
    listen_host = server.listen_host
    if (
        listen_host is not None
        and listen_host not in _WILDCARD_HOSTS
        and listen_host.strip("[]").lower() not in _APP_URL_HOSTS
    ):
        return None
    if _app_host(host) not in _APP_URL_HOSTS:
        return None
    return _app_url(host, port)


def _dev_server_answers(port, host=None):
    """Whether something accepts connections on `port` on this machine's
    loopback, IPv4 or IPv6 (Node may bind localhost to either), or on `host`,
    the address the dev server was given, when it names one."""
    hosts = ["127.0.0.1", "::1"]
    if host and host not in _WILDCARD_HOSTS and host not in hosts:
        hosts.append(host)
    for host in hosts:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            continue
    return False


def _print_links_when_serving(
    backend_data,
    frontend,
    stopped,
    answers=_dev_server_answers,
    timeout=DEV_SERVER_ANSWER_TIMEOUT_SECONDS,
    settle=DEV_SERVER_SETTLE_SECONDS,
    interval=0.5,
):
    """Print the links once the dev server answers on its port, after its own
    start-up output, or after `timeout` without an answer. Prints nothing once
    `stopped` is set: the dev server has exited."""
    deadline = time.monotonic() + timeout
    serving = False
    while not stopped.is_set() and time.monotonic() < deadline:
        if answers(frontend.port, frontend.host):
            serving = True
            break
        stopped.wait(interval)
    if serving:
        stopped.wait(settle)
    if stopped.is_set():
        return
    print_links(backend_data, frontend, serving=serving)


def _noted(value, *notes):
    """`value` with `notes` beside it in parentheses, or None when there is no value."""
    return f"{value}  ({', '.join(notes)})" if value else None


def print_links(backend_data, frontend=None, serving=True):
    """The block `local run` ends with in a terminal: every URL and name the app
    and its developer need, in one place, in the order they are opened: the app,
    the local console and the mail a sign-up sends, then the values the app's
    code is given."""
    rows = []
    if frontend is not None and not serving:
        title = (
            f"Warning: The dev server is not answering on port {frontend.port}"
        )
    elif not backend_data:
        title = f"{CHECK_MARK} Dev server is ready"
    elif frontend is not None:
        title = f"{CHECK_MARK} Your app is running locally"
    else:
        title = f"{CHECK_MARK} Local backend is ready"
    if frontend is not None:
        app = _app_url(frontend.host, frontend.port)
        if not serving:
            app += " (not answering yet)"
        rows.append(("App", app))
    if backend_data:
        mail_ui = (backend_data.get("mail") or {}).get("ui")
        rows += [
            ("Local console", backend_data.get("gui_url")),
            ("Mail (auth)", mail_ui),
            ("Backend", _noted(backend_data.get("endpoint"), BACKEND_URL_ENV)),
            (
                "Publishable key",
                _noted(
                    backend_data.get("publishable_key"),
                    BACKEND_PUBLISHABLE_KEY_ENV,
                    "safe in browser code",
                ),
            ),
            ("Database", backend_data.get("db_url")),
        ]
    lines = ["", f"  {title}", _LINK_RULE]
    lines += [
        f"  {label:<{_LINK_LABEL_WIDTH}}{value}"
        for label, value in rows
        if value
    ]
    lines.append(_LINK_RULE)
    if frontend is not None:
        lines.append(
            "  Ctrl-C stops the dev server"
            + (
                " · 'aws amplifygen3 local stop' stops the backend"
                if backend_data
                else ""
            )
        )
    print("\n".join(lines), flush=True)


def _is_static_site():
    """Whether the project in the current directory is a static site, which has
    no dev server to start (``framework.is_static_site``)."""
    from awscli.customizations.amplifygen3.framework import is_static_site

    return is_static_site(str(Path.cwd()))


def cmd_run(args, out):
    """Start the local backend and/or frontend, driven by amplify.jsonc.

    Returns the process exit code (0 on success; the frontend dev server's exit
    code when it runs and exits non-zero). Backend/config failures raise
    ``LocalCommandExit`` via ``out.error``.
    """
    run_backend, run_frontend = _resolve_run_targets(out)
    if not run_backend and not run_frontend and _is_static_site():
        out.error(
            "nothing_to_run",
            "This is a static site (an index.html and no package.json): it has no "
            "dev server, and amplify.jsonc has no backend block to start.",
            resolution="Open the site's index.html in a browser. To add a backend, run "
            "'aws amplifygen3 local init --type fullstack'",
        )
        return 1  # unreachable: out.error raises
    if not run_backend and not run_frontend:
        out.error(
            "nothing_to_run",
            "amplify.jsonc has no active backend or deploy (frontend) block to start.",
            resolution="Enable a block with 'aws amplifygen3 local init --type <fullstack|frontend-only>'",
        )
        return 1  # unreachable: out.error raises

    # Before the backend boots: the backend is told the dev server's origins. In a
    # terminal the plan's notes print with the dev server, under its own heading.
    if run_frontend and run_backend and isinstance(out, Output):
        out.hold()
    frontend = _plan_frontend(args, out, run_backend) if run_frontend else None
    if isinstance(out, Output):
        out.stop_holding()
    backend_data = None
    if run_backend:
        backend_data = _boot_backend(
            args, out, defer_success=run_frontend, frontend=frontend
        )
        endpoint = (backend_data or {}).get("endpoint")
        # In a terminal _backend_ready ran it, before the backend's result line.
        if (
            frontend
            and frontend.origins
            and endpoint
            and getattr(out, "json_mode", True)
        ):
            _warn_untrusted_origins(out, endpoint, frontend.origins[0])
    if run_frontend:
        return _run_frontend(args, out, backend_data, frontend)
    return 0


class LocalRunCommand(LocalBaseCommand):
    NAME = 'run'
    DESCRIPTION = (
        'Start your app locally. What starts depends on which blocks are active '
        'in amplify.jsonc:\n'
        '\n'
        '- ``backend``: the local backend (gateway, Postgres database and auth) '
        'in a container, plus a Mailpit container that catches the email the '
        'backend sends.\n'
        '- ``deploy``: your frontend dev server (the ``dev`` script in '
        'package.json), in the foreground, given the local backend URL and '
        'publishable key as AMPLIFY_BACKEND_URL and '
        'AMPLIFY_BACKEND_PUBLISHABLE_KEY, and as their VITE_ and NEXT_PUBLIC_ '
        'copies (VITE_AMPLIFY_BACKEND_URL, NEXT_PUBLIC_AMPLIFY_BACKEND_URL, ...) '
        'that browser code can read. A variable already set in your '
        'environment is kept.\n'
        '\n'
        'With both, the backend starts first. With no amplify.jsonc, '
        '``aws amplifygen3 local run`` fails: ``aws amplifygen3 local init`` '
        'writes it. Ctrl+C stops the dev server; '
        '``aws amplifygen3 local stop`` stops the backend and the dev server '
        'too, with everything the dev server started, even from another '
        'terminal or after this command has gone.\n'
        '\n'
        '**What the command does**\n'
        '\n'
        '1. Checks ``backend.auth`` in amplify.jsonc against the auth config '
        'schema, before anything starts.\n'
        '2. Pulls the local backend image, verifies its signature and runs it by '
        'digest. The image comes from {public}, with no login. '
        '--image-version pins a release. Offline, the command starts the image '
        'it last verified, for up to 7 days.\n'
        '3. Starts the backend and waits until it is healthy. A backend that is '
        'already running is kept as it is, unless amplify.jsonc (any part of '
        'it), .secrets/client_secrets.env, email-templates/ or the dev server\'s '
        'origin changed since it started: then it is '
        'recreated, once the new config is shown to boot.\n'
        '\n'
        '   Email templates in email-templates/ apply only when backend.auth names '
        'a real SMTP server reachable over TLS (STARTTLS, or implicit TLS on '
        '465); the local Mailpit can\'t serve as that server.\n'
        '4. Applies pending ``migrations/*.sql`` (--skip-migrations only reports '
        'them). A migration that fails fails the command and leaves the backend '
        'running.\n'
        '5. Starts the frontend dev server and prints the app, backend, database, '
        'local console and mail URLs.\n'
        '\n'
        '**Files the command reads and writes**\n'
        '\n'
        'In the project directory:\n'
        '\n'
        '- ``amplify.jsonc`` (read): which blocks to start, the app name and '
        '``backend.auth``. The command never changes it.\n'
        '- ``amplify.local.json`` (read and written, gitignored): this machine\'s '
        'local state for the project. The command records the URLs and ports '
        'the backend got, the image it runs and the dev server\'s port in its '
        '``local`` section; the other ``aws amplifygen3 local`` commands read '
        'them to reach the backend. When the file is missing, the command '
        'creates it and adds it to .gitignore.\n'
        '- ``.secrets/db_password`` (read; created when missing, gitignored): '
        'the local database password.\n'
        '- ``.secrets/client_secrets.env`` (read): the values of the '
        '``${{env:NAME}}`` secrets ``backend.auth`` names.\n'
        '- ``migrations/*.sql`` (read): applied to the local database.\n'
        '\n'
        'In your home directory, per user:\n'
        '\n'
        '- ``~/.aws/amplifygen3/verified-image-tags.json``: the image digests '
        'the command last verified, so it can start offline.\n'
        '\n'
        '**Ports**\n'
        '\n'
        '- The backend URL is {backend_url}, the database listens '
        'on localhost:5432 and the local console (a browser UI, on localhost '
        'only) is {gui_url}; each moves to the next free port '
        'when taken.\n'
        '- A port recorded in amplify.local.json is reused, and moves only when '
        'another process holds it.\n'
        '- The mail catcher\'s (Mailpit\'s) web UI and API are on {mail_url}, '
        'and move and are recorded the same way; ``aws amplifygen3 local status`` '
        'shows where.\n'
        '- A port set with --port, --db-port, --gui-port or --mail-port never '
        'moves: the command fails when it is busy.\n'
        '- The dev server keeps its port between runs; PORT, or a port your dev '
        'script or dev server config sets, wins. The command fails before '
        'starting anything when the dev server and the backend would share a '
        'port.\n'
        '\n'
        '**Notes**\n'
        '\n'
        "- Each checkout gets a local backend of its own (a clone or a worktree "
        "included), named after amplify.jsonc's ``name`` and a hash of the "
        "checkout's path. ``aws amplifygen3 local destroy`` in a checkout "
        "removes its backend.\n"
        "- A branch switch in one checkout keeps its backend and database: for "
        "data per branch, use one worktree per branch. The command warns when "
        "the backend was started from another checkout, and when the database "
        "holds migrations no file in migrations/ has.\n"
        '- The backend trusts the dev server\'s origin, and the command warns '
        'when it does not. The local console links to the app when the command '
        'can tell where the dev server serves it, unless the local backend image '
        'predates the link. A backend that is already running keeps the link it '
        'started with until it is recreated.\n'
        '- Next.js and Create React App dev servers are given localhost as their '
        'host, so other devices cannot reach them, unless you set a host '
        '(the command warns when yours is not a loopback address).\n'
        '- When Mailpit does not start, the command warns and goes on; it warns '
        'again when ``backend.auth`` sends sign-up or sign-in email and sets '
        'no '
        '``platform.customEmail.smtp`` server.'
    ).format(
        public=_image.PUBLIC_IMAGE_REPOSITORY,
        backend_url=f'http://localhost:{DEFAULT_GATEWAY_PORT}',
        gui_url=f'http://localhost:{LOCAL_GUI_PORT}',
        mail_url=f'http://localhost:{MAILPIT_UI_PORT}',
    )
    EXAMPLES = (
        'Start the app (backend and frontend, as amplify.jsonc says)::\n'
        '\n'
        '    $ aws amplifygen3 local run\n'
        '\n'
        'Start the app with the backend on a chosen gateway port::\n'
        '\n'
        '    $ aws amplifygen3 local run --port 4000\n'
        '\n'
        'Pull the backend image again and recreate the backend::\n'
        '\n'
        '    $ aws amplifygen3 local run --rebuild\n'
    )
    ARG_TABLE = [
        {
            'name': 'port',
            'cli_type_name': 'integer',
            'required': False,
            'help_text': (
                f'Backend gateway port. Defaults to {DEFAULT_GATEWAY_PORT}, '
                'or the next free port.'
            ),
        },
        {
            'name': 'db-port',
            'cli_type_name': 'integer',
            'required': False,
            'help_text': (
                'Backend Postgres port. Defaults to 5432, or the next free '
                'port.'
            ),
        },
        {
            'name': 'gui-port',
            'cli_type_name': 'integer',
            'required': False,
            'help_text': (
                f'Local console port. Defaults to {LOCAL_GUI_PORT}, or the '
                'next free port.'
            ),
        },
        {
            'name': 'mail-port',
            'cli_type_name': 'integer',
            'required': False,
            'help_text': (
                f'Mail catcher (Mailpit) web UI and API port. Defaults to '
                f'{MAILPIT_UI_PORT}, or the next free port.'
            ),
        },
        {
            'name': 'rebuild',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': 'Force re-pull of the backend runtime image.',
        },
        {
            'name': 'image-version',
            'required': False,
            'help_text': (
                'Run this release of the local backend image (for example 1.1.0) '
                'instead of the current one, also set by '
                'AWS_AMPLIFY_LOCAL_IMAGE_VERSION. Online it runs only once AWS '
                'Signer confirms it is not revoked, so it needs AWS credentials; '
                'when the registry cannot be read it runs, like the current '
                'release, the digest it named when last verified, for up to 7 days. '
                'The command warns on every start that it is pinned. A running '
                'stack keeps its image until ``aws amplifygen3 local stop``.'
            ),
        },
        {
            'name': 'verify-image-signature',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                "Verify the local backend image's signature before running it. "
                'Always on: kept so existing scripts still work.'
            ),
        },
        {
            'name': 'no-verify-image-signature',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                "Run the local backend image without verifying its signature. "
                'It applies only to an image named by AWS_AMPLIFY_LOCAL_IMAGE: '
                'the released image always runs verified.'
            ),
        },
        {
            'name': 'skip-migrations',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'Do not apply pending ``migrations/*.sql`` after the backend '
                'boots; '
                'just report how many are pending '
                '(``aws amplifygen3 local migration apply`` applies them).'
            ),
        },
    ]

    OUTPUT_OPTIONS = {'grouped': True}
    REQUIRES_RUNTIME = True

    def _build_arg_table(self):
        arg_table = super()._build_arg_table()
        # Verification is always on: the flag is accepted for existing scripts
        # and left out of help (the help renderer skips _UNDOCUMENTED).
        arg_table['verify-image-signature']._UNDOCUMENTED = True
        return arg_table

    def _run(self, parsed_args, parsed_globals, out):
        # The ported command body reads --region / --endpoint-url off the args
        # namespace; in the AWS CLI those are globals, so bridge them across.
        parsed_args.region = getattr(parsed_globals, 'region', None)
        parsed_args.endpoint_url = getattr(
            parsed_globals, 'endpoint_url', None
        )
        # Thread the in-process botocore session so the STS/ECR calls reuse this
        # command's resolved credentials/profile/region (no `aws` subprocess).
        parsed_args.session = self._session
        # --ca-bundle reaches botocore clients through `verify=`, which this command's
        # clients and registry reads do not take: give it to them as the session's setting.
        ca_bundle = getattr(parsed_globals, 'verify_ssl', None)
        if isinstance(ca_bundle, str) and ca_bundle:
            self._session.set_config_variable('ca_bundle', ca_bundle)
        # cmd_run returns the process exit code -- 0, or the frontend dev
        # server's own exit code when it ran and exited non-zero. The dev
        # server is the customer's app, and it said why it stopped.
        code = cmd_run(parsed_args, out)
        if code:
            raise ReportedFailure(
                code,
                reason=DEV_SERVER_EXITED_REASON,
                category=CUSTOMER_ERROR,
            )
        return 0
