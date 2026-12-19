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
"""What ``deploy`` reports once its deployment has succeeded.

``SUCCEEDED`` says the build and the migrations finished. It does not say
which migrations ran, and a new host can answer errors for a while after it
(the edge lags the deployment status). So a waited deploy ends with:

* for an app with a backend, one line: the backend's status (one
  ``GetApp``), the branch the deployment ran against
  (``GetDeployment.Branch``, which names the branch Amplify picked when
  ``deploy`` named none), the migrations this deployment applied, and whether
  ``<AMPLIFY_BACKEND_URL>/health`` answers. The migrations come from the
  migration step (``Steps.Migration``) the final ``GetDeployment`` already
  carries, the field ``migration list`` reads the applied set from;
* one line saying whether the URL ``deploy`` told the user to visit answers,
  probed for up to :data:`READINESS_TIMEOUT_SECONDS`.

The probe is a report, never a gate: the deployment already succeeded, so
nothing here changes the exit code, and an answer only says what this
machine's edge location serves.
"""

import http.client
import shlex
import ssl
import sys
import time
import urllib.error
import urllib.request

import colorama
from botocore.exceptions import BotoCoreError

from awscli.botocore.httpsession import get_cert_path
from awscli.customizations.amplifygen3 import migration_core
from awscli.customizations.amplifygen3.app.utils import stored_backend_status
from awscli.customizations.amplifygen3.constants import BACKEND_URL_ENV
from awscli.customizations.amplifygen3.deploy._migration_step import (
    migration_step,
)
from awscli.customizations.amplifygen3.display import (
    SUCCESS_STYLE,
    StatusStyler,
)
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.multi_env import (
    CHECK_MARK,
    IN_PROGRESS_MARK,
    PENDING_MARK,
)

#: Bound on the whole probe, every URL together. A new host has been seen
#: answering errors for about half a minute after its deployment succeeded;
#: still failing after a minute is not that lag.
READINESS_TIMEOUT_SECONDS = 60
READINESS_POLL_SECONDS = 2
#: One request's limit, cut to what is left of the bound.
READINESS_REQUEST_TIMEOUT_SECONDS = 5

#: Probe outcomes, as ``--output json`` reports them. REFUSED (401/403) is
#: an answer, so it is not retried: access control or a firewall rule
#: refuses this request, and no wait changes that.
SERVING = 'SERVING'
REFUSED = 'REFUSED'
NOT_SERVING = 'NOT_SERVING'

_REFUSED_CODES = (401, 403)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Report a redirect instead of following it.

    Access control redirects a request without sign-in to the identity
    provider, whose 200 would say nothing about the app. A redirect is
    already the host answering.
    """

    def redirect_request(self, *args, **kwargs):
        return None


def opener_for(ca_bundle):
    """An opener trusting what the CLI's own requests trust: the CLI's
    ``ca_bundle`` setting, else the CLI's bundled CAs (``get_cert_path``),
    never only the interpreter's default store, which can be empty.

    A ``ca_bundle`` that cannot be loaded falls back to the bundled CAs: the
    deployment already succeeded, so the check must not fail on it.
    """
    context = None
    for cafile in (ca_bundle, get_cert_path(True)):
        if not cafile:
            continue
        try:
            context = ssl.create_default_context(cafile=cafile)
            break
        except OSError:
            continue
    return urllib.request.build_opener(
        _NoRedirect,
        urllib.request.HTTPSHandler(context=context),
    )


def probe_status(url, timeout, opener):
    """The HTTP status ``GET url`` answers, or ``None`` with no answer."""
    try:
        with opener.open(url, timeout=timeout) as response:
            return response.status
    except urllib.error.HTTPError as e:
        e.close()
        return e.code
    except (http.client.HTTPException, OSError, ValueError):
        return None


def probe_state(code):
    if code is None:
        return NOT_SERVING
    if code in _REFUSED_CODES:
        return REFUSED
    if 200 <= code < 400:
        return SERVING
    return NOT_SERVING


def wait_until_answering(
    urls,
    probe,
    *,
    on_wait=None,
    _sleep=time.sleep,
    _now=time.monotonic,
):
    """Probe ``urls`` with ``probe(url, timeout)`` until each answers, or
    the bound passes.

    Returns ``{url: {'Url', 'Status', 'HttpStatus', 'WaitedSeconds'}}``,
    each from that URL's last probe. ``on_wait(results)`` is called once,
    before the first wait, with the URLs still not answering.
    """
    started = _now()
    deadline = started + READINESS_TIMEOUT_SECONDS
    results = {}
    pending = list(urls)
    while pending:
        for url in list(pending):
            remaining = deadline - _now()
            if remaining <= 0 and url in results:
                continue
            code = probe(
                url,
                max(
                    0.1,
                    min(READINESS_REQUEST_TIMEOUT_SECONDS, remaining),
                ),
            )
            results[url] = {
                'Url': url,
                'Status': probe_state(code),
                'HttpStatus': code,
                'WaitedSeconds': round(_now() - started),
            }
            if results[url]['Status'] != NOT_SERVING:
                pending.remove(url)
        remaining = deadline - _now()
        if not pending or remaining <= 0:
            break
        if on_wait is not None:
            on_wait([results[url] for url in pending])
            on_wait = None
        _sleep(min(READINESS_POLL_SECONDS, remaining))
    return results


def backend_url(deployment):
    """``AMPLIFY_BACKEND_URL`` as the deployment injected it, or ``None``.

    ``None`` too for a SENSITIVE value, which ``GetDeployment`` returns
    without its value.
    """
    for variable in deployment.get('EnvironmentVariables') or []:
        if variable.get('Key') == BACKEND_URL_ENV:
            return variable.get('Value') or None
    return None


def migrations_summary(execution):
    """The deployment's migrations in words, from its migration step."""
    if not execution:
        return 'no migration run reported'
    applied = [
        migration_core.migration_id(name)
        for name in execution.get('AppliedMigrationNames') or []
    ]
    skipped = len(execution.get('SkippedMigrationNames') or [])
    if len(applied) == 1:
        text = f'1 migration applied ({applied[0]})'
    elif applied:
        # Migrations apply in file name order, so the greatest is newest.
        text = f'{len(applied)} migrations applied (newest {max(applied)})'
    elif skipped:
        text = 'no new migrations'
    else:
        text = 'no migrations to apply'
    if skipped:
        text += f', {skipped} already applied'
    status = (execution.get('Status') or '').upper()
    if status != 'SUCCEEDED':
        text += f' (migration run {status or "status unknown"})'
    return text


def _answer(result, label=None):
    """``"<label> answers 200 after 12s"`` / ``"... did not answer"``."""
    label = label or result['Url']
    code = result['HttpStatus']
    if result['Status'] == NOT_SERVING:
        last = f'HTTP {code}' if code is not None else 'no answer'
        return (
            f'{label} did not answer within {READINESS_TIMEOUT_SECONDS}s '
            f'(last: {last})'
        )
    after = (
        f' after {result["WaitedSeconds"]}s' if result['WaitedSeconds'] else ''
    )
    return f'{label} answers {code}{after}'


def _site_line(result, app_name, environment, status_style):
    text = _answer(result)
    if result['Status'] == NOT_SERVING and result['HttpStatus'] is None:
        # No status came back, so there is no error to look up in the app's
        # logs: check the URL by hand.
        return (
            f'{PENDING_MARK} {text}. The deployment succeeded; check the URL '
            'yourself before you share it, in a browser or with: '
            f"curl -I {shlex.quote(result['Url'])}"
        )
    if result['Status'] == NOT_SERVING:
        mark = status_style.style(PENDING_MARK, colorama.Fore.YELLOW)
        return (
            f'{mark} {text}. The deployment succeeded; check the URL '
            "before you share it. The app's own errors: 'aws amplifygen3 logs "
            f"get --app {shlex.quote(app_name)} "
            f"--env {shlex.quote(environment)}'"
        )
    if result['Status'] == REFUSED:
        text += ' (refused: access control or a firewall rule)'
    elif 300 <= result['HttpStatus'] < 400:
        text += ' (redirect)'
    mark = status_style.style(CHECK_MARK, SUCCESS_STYLE)
    return f'{mark} {text}'


def deployment_branch(deployment):
    """The name of the branch the deployment ran against, or ``None``.

    ``GetDeployment.Branch`` is present once the deployment's branch
    exists, so a frontend-only deployment has none.
    """
    branch = (deployment or {}).get('Branch')
    if not isinstance(branch, dict):
        return None
    return branch.get('BranchName') or None


def _backend_line(status, error, execution, health, branch, status_style):
    if status is None and error is None:
        # ``GetApp`` answered, and reported no backend. This line is only
        # reached when a backend was asked for, so the service did not make
        # one -- where cloud backends are off, for instance. Say that:
        # "status unknown" is for a read that failed, and it sends the
        # reader hunting for a backend that was never created.
        mark = status_style.style(PENDING_MARK, colorama.Fore.YELLOW)
        return (
            f'{mark} This app has no backend, though amplify.jsonc '
            'declares one: the deployment is frontend only.'
        )
    if status is None:
        reason = f' ({error})' if error else ''
        head = f'Backend status unknown{reason}'
    else:
        head = f'Backend {status}'
    if branch:
        head += f' on branch {branch}'
    text = f'{head}: {migrations_summary(execution)}'
    if health is not None:
        text += f'; {_answer(health, "/health")}'
    healthy = health is None or health['Status'] == SERVING
    if status == 'READY' and healthy:
        mark = status_style.style(CHECK_MARK, SUCCESS_STYLE)
    else:
        mark = status_style.style(PENDING_MARK, colorama.Fore.YELLOW)
    return f'{mark} {text}'


def report_readiness(
    api,
    app_name,
    environment,
    deployment,
    *,
    visit_url,
    has_backend,
    ca_bundle=None,
    status_style=None,
    _probe=None,
    _sleep=time.sleep,
    _now=time.monotonic,
):
    """Print the readiness lines and return the ``Readiness`` JSON block.

    ``visit_url`` is the URL the deploy summary showed (``None`` for no
    URL); ``has_backend`` whether the app has a backend.
    Ctrl-C, or anything the check did not expect, stops the check, not the
    command: the deployment already succeeded, so the block is then
    ``None`` and the reason is printed.
    """
    status_style = status_style or StatusStyler()
    if _probe is None:
        opener = opener_for(ca_bundle)

        def _probe(url, timeout):
            return probe_status(url, timeout, opener)

    try:
        return _report(
            api,
            app_name,
            environment,
            deployment,
            visit_url,
            has_backend,
            status_style,
            _probe,
            _sleep,
            _now,
        )
    except KeyboardInterrupt:
        stopped = 'Readiness check stopped'
    except Exception as e:
        stopped = f'Readiness check failed ({e})'
    mark = status_style.style(PENDING_MARK, colorama.Fore.YELLOW)
    status_style.write(f'\n{mark} {stopped}. The deployment succeeded.\n')
    return None


def _report(
    api,
    app_name,
    environment,
    deployment,
    visit_url,
    has_backend,
    status_style,
    _probe,
    _sleep,
    _now,
):
    # Imported here: domain.utils imports ci_wait, which reaches this
    # package (app -> deploy) at module scope.
    from awscli.customizations.amplifygen3.domain.utils import with_scheme

    if visit_url:
        visit_url = with_scheme(visit_url)
    status = error = None
    health_url = None
    if has_backend:
        try:
            status = stored_backend_status(api.get_app(app_name))
        except (AmplifyError, BotoCoreError) as e:
            error = str(e)
        url = backend_url(deployment)
        if url:
            health_url = with_scheme(url.rstrip('/') + '/health')

    def announce_wait(pending):
        names = ', '.join(result['Url'] for result in pending)
        sys.stdout.write(
            f'{IN_PROGRESS_MARK} Waiting up to {READINESS_TIMEOUT_SECONDS}s '
            f'for {names} to answer\n'
        )
        sys.stdout.flush()

    results = wait_until_answering(
        [url for url in (health_url, visit_url) if url],
        _probe,
        on_wait=announce_wait,
        _sleep=_sleep,
        _now=_now,
    )
    health = results.get(health_url)
    site = results.get(visit_url)
    execution = migration_step(deployment)
    lines = []
    if has_backend:
        lines.append(
            _backend_line(
                status,
                error,
                execution,
                health,
                deployment_branch(deployment),
                status_style,
            )
        )
    if site is not None:
        lines.append(_site_line(site, app_name, environment, status_style))
    status_style.write(''.join(f'{line}\n' for line in lines))
    return {
        'Backend': (
            {'Status': status, 'Health': health} if has_backend else None
        ),
        'Site': site,
    }
