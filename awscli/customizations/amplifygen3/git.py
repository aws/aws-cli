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
import os
import re
import subprocess
import sys
import webbrowser
from urllib.parse import urlparse

from botocore.exceptions import BotoCoreError

from awscli.customizations.amplifygen3.api import (
    GIT_ACCOUNT_NOT_CONNECTED,
    GIT_REPOSITORY_ACCESS_DENIED,
    git_authorization_redirect_url,
    git_connect_url,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    GitConnectionError,
    GitLabConnectionError,
    ValidationError,
)

_GITLAB_HOST_RE = re.compile(
    r'^https?://(?:[^/]*\.)?gitlab\.com(?:/|$)', re.IGNORECASE
)

_GITHUB_HOST_RE = re.compile(
    r'^https?://(?:www\.)?github\.com(?:/|$)', re.IGNORECASE
)


def _connect_message(provider, headline, intro, steps, ci_mode):
    """Format a "how to connect a git account" message.

    An optional one-line *headline*, a blank line, *intro*, then *steps*
    numbered and followed by "Run this command again."::

        No GitLab account is connected to Amplify.

        To connect one:
          1. Approve access on the page that just opened, or open this
             link (it expires in 10 minutes):
             https://gitlab.com/oauth/authorize?...
          2. Run this command again.

    In CI no browser is opened, so the intro says to connect from a
    desktop session instead.
    """
    if ci_mode:
        intro = (
            f"Connecting a {provider} account needs a browser, so it can't "
            'be done here (CI is set). From a desktop session:'
        )
    steps = [*steps, 'Run this command again.']
    lines = [headline, ''] if headline else []
    lines.append(intro)
    lines.extend(f'  {n}. {step}' for n, step in enumerate(steps, 1))
    return '\n'.join(lines)


def _gitlab_steps(api, url, opened, sign_in_as=None):
    """Return the steps for connecting a GitLab account through *url*.

    *sign_in_as* adds a first step that names the account to sign in as.
    GitLab authorizes whichever account is signed in to gitlab.com, and
    for an account that already approved Amplify it can skip its approval
    page, which reconnects that account instead of adding the new one.

    The StartAuthorizationFlow link expires; the console fallback page
    does not. The wording says a page opened only when one did.
    """
    if url == git_connect_url('gitlab', api.region_name):
        if opened:
            lead = (
                'Connect the account on the page that just opened, '
                'or open this link:'
            )
        else:
            lead = 'Open this link and connect the account:'
    elif opened:
        lead = (
            'Approve access on the page that just opened, or open '
            'this link (it expires in 10 minutes):'
        )
    else:
        lead = 'Open this link (it expires in 10 minutes) and approve access:'
    steps = [f'{lead}\n     {url}']
    if sign_in_as:
        steps.insert(
            0,
            (
                f'Sign in to gitlab.com as {sign_in_as}. GitLab connects '
                'whichever account is signed in.'
            ),
        )
    return steps


def is_gitlab_url(url):
    """Return True if *url* points to gitlab.com (any subpath)."""
    return bool(_GITLAB_HOST_RE.match(url))


def is_github_url(url):
    """Return True if *url* points to github.com (any subpath)."""
    return bool(_GITHUB_HOST_RE.match(url))


def normalize_git_url(url):
    """Convert SSH git URLs to HTTPS. HTTPS URLs pass through unchanged.

    Handles two SSH formats:
      git@github.com:org/repo.git  ->  https://github.com/org/repo.git
      ssh://git@github.com/org/... ->  https://github.com/org/...
    """
    ssh_proto = re.match(r'^ssh://(?:git@)?([^/:]+)(?::\d+)?/(.+)$', url)
    if ssh_proto:
        host, path = ssh_proto.group(1), ssh_proto.group(2)
        return f'https://{_https_host(host)}/{path}'

    scp_style = re.match(r'^git@([^:]+):(.+)$', url)
    if scp_style:
        host, path = scp_style.group(1), scp_style.group(2)
        return f'https://{_https_host(host)}/{path}'

    return url


def _https_host(ssh_host):
    """Return the host that serves an SSH host's repositories over HTTPS.

    altssh.gitlab.com is GitLab's SSH-over-port-443 host, and its
    repositories are on gitlab.com. Any other host serves both.
    """
    if ssh_host.lower() == 'altssh.gitlab.com':
        return 'gitlab.com'
    return ssh_host


def _run_git(*args):
    """Run a git command and return stdout. Raises AmplifyError on failure."""
    try:
        result = subprocess.run(
            ['git'] + list(args),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except OSError as e:
        raise AmplifyError(f'Unable to run git: {e}')
    except subprocess.TimeoutExpired:
        raise AmplifyError('git command timed out.')
    if result.returncode != 0:
        return None, result.returncode
    return result.stdout.strip(), 0


def working_tree_state():
    """The git working tree of the current directory, as ``(branch, changes)``.

    ``branch`` is the checked-out branch, or None on a detached HEAD.
    ``changes`` is how many entries ``git status`` lists: modified, deleted
    and untracked files, with those that .gitignore excludes left out.

    Returns None when that cannot be told: not a git repository, git missing
    or too slow. A caller treats None as "unknown", never as an error.
    """
    try:
        inside, rc = _run_git('rev-parse', '--is-inside-work-tree')
        if rc != 0 or inside != 'true':
            return None
        branch, branch_rc = _run_git('symbolic-ref', '--short', '-q', 'HEAD')
        status, status_rc = _run_git('status', '--porcelain')
    except AmplifyError:
        return None
    if status_rc != 0:
        return None
    changes = len((status or '').splitlines())
    return (branch if branch_rc == 0 else None), changes


def _arrow_key_menu(prompt, items):
    """Render a single-select menu and return the selected index.

    Thin wrapper over :func:`awscli.customizations.amplifygen3.prompts.select`
    so git selection reuses the shared ``prompt_toolkit`` selector instead of
    maintaining its own menu. Kept as a module-level indirection so the
    existing git tests can patch ``git._arrow_key_menu`` directly.

    Raises ``AmplifyError`` if no item can be selected (empty list, user
    cancels, or non-interactive CI environment).
    """
    # Imported lazily to avoid a circular import: ``prompts`` pulls in
    # ``app.utils``, which imports ``git``, so importing it at module
    # load time would create a cycle.
    from awscli.customizations.amplifygen3.prompts import select

    chosen = next(iter(select(prompt, items)))
    return items.index(chosen)


def resolve_git_remote(ci_mode=False):
    """Resolve a git remote URL from the current directory."""
    output, rc = _run_git('remote')
    if rc != 0:
        raise AmplifyError(
            'Not a git repository. Provide a URL explicitly: --git <url>'
        )

    remotes = [r for r in output.splitlines() if r] if output else []

    if not remotes:
        raise AmplifyError(
            'No git remotes found. Provide a URL explicitly: --git <url>'
        )

    if len(remotes) == 1:
        selected = remotes[0]
    elif ci_mode:
        raise AmplifyError(
            'Multiple git remotes found. Provide a URL explicitly: --git <url>'
        )
    else:
        remote_urls = {}
        for name in remotes:
            url, rc = _run_git('remote', 'get-url', name)
            if rc == 0:
                remote_urls[name] = url

        items = [
            f'{name}  {remote_urls.get(name, "<url unavailable>")}'
            for name in remotes
        ]
        idx = _arrow_key_menu('Multiple git remotes found:', items)
        selected = remotes[idx]

        if selected in remote_urls:
            return remote_urls[selected]

    url, rc = _run_git('remote', 'get-url', selected)
    if rc != 0:
        raise AmplifyError(
            f'Could not retrieve URL for remote {selected!r}. '
            'Provide a URL explicitly: --git <url>'
        )
    return url


def resolve_asset_source(git_flag, ci_mode=False):
    """Resolve the asset source from the --git flag.

    An SSH URL is converted to HTTPS (see normalize_git_url), and a
    github.com or gitlab.com URL is put in the form CreateApp and
    UpdateApp accept (see _service_git_url).
    """
    if git_flag is None:
        return {'type': 'local'}

    if git_flag == '.':
        url = resolve_git_remote(ci_mode=ci_mode)
    else:
        url = git_flag
    service_url, page_path = _service_git_url(normalize_git_url(url))
    if page_path:
        # A page path such as /tree/main can name a branch, and the
        # production branch doesn't follow it. The branch isn't read from
        # the URL: in .../tree/feature/login/src a branch name can't be
        # told apart from a folder path.
        sys.stderr.write(
            f"Warning: ignoring '{page_path}' in the --git URL and using "
            f'the repository {service_url}. To choose the production '
            'branch, use --git-branch.\n'
        )
    return {'type': 'git', 'git_url': service_url}


def _service_git_url(url):
    """Return a github.com or gitlab.com *url* in the form the service takes.

    Returns ``(service_url, page_path)``. *page_path* is the page path
    that was dropped, such as ``/tree/main`` or ``/-/tree/main``, or
    ``''`` when there was none.

    CreateApp and UpdateApp accept only ``https://github.com/<owner>/<repo>``
    and ``https://gitlab.com/<namespace>/<repo>``, each with an optional
    ``.git``, and reject any other form as "not a supported format". (A
    query string or fragment is not rejected but is read as part of the
    repository name.) A URL already in the service's form is returned
    unchanged. Any other URL on one of those hosts is rewritten to the
    form without ``.git``: ``http://``, ``www.``, the host's letter case,
    a user name or token before the host, a port, a query string, a
    fragment and a trailing slash are dropped, and so is a page path
    after the repository:

    * GitHub: everything after ``<owner>/<repo>``, as in
      ``https://github.com/acme/app/tree/main``.
    * GitLab: everything from the ``/-/`` that starts a page path, as in
      ``https://gitlab.com/grp/sub/app/-/tree/main``. A GitLab namespace
      can have any number of subgroups, so only ``/-/`` marks where the
      repository path ends.

    The hosts are the ones is_github_url and is_gitlab_url match. A URL
    on another host is returned unchanged.

    Raises ValidationError for a URL on those hosts that names no
    repository, such as ``https://github.com/acme``, or for a gitlab.com
    subdomain the service doesn't accept, such as ``docs.gitlab.com``.
    The URL in the message has no user name or token.
    """
    try:
        parsed = urlparse(url)
        host = parsed.hostname or ''
    except ValueError:
        return url, ''
    if parsed.scheme.lower() not in ('http', 'https'):
        return url, ''
    # Shown in errors without the user name or token, which a CI remote
    # such as https://gitlab-ci-token:<token>@gitlab.com/... carries.
    shown = parsed._replace(netloc=parsed.netloc.rpartition('@')[2]).geturl()
    # is_github_url and is_gitlab_url match the start of a URL, so they
    # get the host alone, without a user name, token or port.
    host_url = f'https://{host}/'
    segments = [s for s in parsed.path.split('/') if s]
    if is_github_url(host_url):
        provider, form = 'github', 'https://github.com/<owner>/<repo>'
        end = 2
    elif is_gitlab_url(host_url):
        # is_gitlab_url matches any gitlab.com subdomain, but the service
        # takes gitlab.com only. (normalize_git_url has already turned
        # altssh.gitlab.com, GitLab's SSH host, into gitlab.com.)
        if host not in ('gitlab.com', 'www.gitlab.com'):
            raise ValidationError(
                f"The repository URL '{shown}' isn't on gitlab.com, the "
                'only GitLab host Amplify connects to. Pass --git '
                'https://gitlab.com/<namespace>/<repo>.'
            )
        provider, form = 'gitlab', 'https://gitlab.com/<namespace>/<repo>'
        end = segments.index('-') if '-' in segments else len(segments)
    else:
        return url, ''
    segments, page = segments[:end], segments[end:]
    page_path = f'/{"/".join(page)}' if page else ''
    if segments and segments[-1].endswith('.git'):
        segments[-1] = segments[-1][: -len('.git')]
    if len(segments) < 2 or not segments[-1]:
        name = 'GitHub' if provider == 'github' else 'GitLab'
        raise ValidationError(
            f"The repository URL '{shown}' doesn't name a {name} "
            f'repository. Pass --git {form}.'
        )
    service_url = f'https://{provider}.com/{"/".join(segments)}'
    if url in (service_url, f'{service_url}.git'):
        return url, ''
    return service_url, page_path


def _url_path_segments(url):
    """Return the non-empty path segments of *url*.

    For https://gitlab.com/grp/sub/repo.git returns
    ``['grp', 'sub', 'repo.git']``. Returns ``[]`` for a URL that cannot
    be parsed.
    """
    try:
        path = urlparse(url).path
    except ValueError:
        return []
    return [s for s in path.split('/') if s]


def _gitlab_url_owner(git_url):
    """Return the first path segment of a GitLab URL, or None.

    For https://gitlab.com/sk9504624/repo.git returns 'sk9504624'. For
    group repos this is the group, not the account that holds the token,
    so it is only a hint for matching a connected account.
    """
    segments = _url_path_segments(git_url)
    return segments[0] if segments else None


def _gitlab_repository(git_url):
    """Return ``(name, path)`` for a gitlab.com repository URL, or None.

    For https://gitlab.com/grp/sub/app.git returns
    ``('app', 'grp/sub/app')``. The last path segment is the repository
    and the segments before it are its namespace, which is how CreateApp
    splits the URL. A URL with no namespace names no repository. A page
    path such as ``/-/tree/main`` would be read as part of the
    repository, so resolve_asset_source removes it before the URL gets
    here (see _service_git_url).
    """
    segments = _url_path_segments(git_url)
    if len(segments) < 2:
        return None
    name = segments[-1]
    if name.endswith('.git'):
        name = name[: -len('.git')]
    if not name:
        return None
    return name, '/'.join([*segments[:-1], name])


def _github_repository(git_url):
    """Return ``(owner, name)`` for a github.com repository URL, or None.

    For https://github.com/acme/app.git returns ``('acme', 'app')``. Only
    the first two segments count, because a GitHub repository path is
    always ``owner/name``, so ``.../app/tree/main`` returns the same. The
    service rejects such a URL, and resolve_asset_source rewrites it
    before it is sent (see _service_git_url).
    """
    segments = _url_path_segments(git_url)
    if len(segments) < 2:
        return None
    owner, name = segments[0], segments[1]
    if name.endswith('.git'):
        name = name[: -len('.git')]
    return (owner, name) if name else None


def check_github_access(api, git_url, ci_mode=False):
    """Fail early when the AWS Amplify GitHub App can't serve a repository.

    ``app create`` runs this before it creates IAM roles, and ``app edit``
    before UpdateApp when ``--git`` names a GitHub repository. It accepts
    only a repository in the installation's repository list
    (ListRepositories for the URL's owner), which is the list the console
    offers. CreateApp and UpdateApp only check that the repository can be
    read, so without this check they accept a public repository that the
    installation leaves out, and GitHub never sends Amplify its pushes.

    When the check cannot run (for example a missing
    ``amplifygen3:ListRepositories`` permission, or throttling), it
    returns and the service decides.

    Returns the repository's ListRepositories entry (a dict carrying
    ``DefaultBranch``), or None when the check could not run.

    Raises GitConnectionError when the owner has no connection or the
    installation leaves the repository out, after opening the console's
    GitHub page when not in ci_mode.
    """
    repository = _github_repository(normalize_git_url(git_url))
    if repository is None:
        return None
    owner, name = repository
    path = f'{owner}/{name}'
    try:
        return api.find_git_repository('github', owner, path)
    except GitConnectionError as e:
        failure = e.code
    except (AmplifyError, BotoCoreError):
        return None
    if failure == GIT_ACCOUNT_NOT_CONNECTED:
        message = _github_not_connected_message(api, owner, ci_mode)
    elif failure == GIT_REPOSITORY_ACCESS_DENIED:
        message = _github_access_denied_message(api, path, owner, ci_mode)
    else:
        return None
    raise GitConnectionError(message, code=failure)


def repository_default_branch(api, git_url, owner=None):
    """Return the default branch of a GitHub or GitLab repository, or None.

    Read from ListRepositories (``DefaultBranch``). For GitHub the owner
    is the one in the URL; for GitLab it is the connected account
    *owner*, whose accessible projects the list holds. Best-effort: None
    whenever the repository isn't found or the lookup fails, so a caller
    falls back to its own default.
    """
    url = normalize_git_url(git_url)
    if is_gitlab_url(url):
        repository = _gitlab_repository(url)
        if repository is None or not owner:
            return None
        provider, list_owner, path = 'gitlab', owner, repository[1]
    elif is_github_url(url):
        repository = _github_repository(url)
        if repository is None:
            return None
        provider, list_owner = 'github', repository[0]
        path = '/'.join(repository)
    else:
        return None
    try:
        entry = api.find_git_repository(provider, list_owner, path)
    except (AmplifyError, BotoCoreError):
        return None
    return default_branch_of(entry)


def default_branch_of(entry):
    """Return ``DefaultBranch`` from a ListRepositories entry, or None."""
    if not isinstance(entry, dict):
        return None
    branch = entry.get('DefaultBranch')
    return branch if isinstance(branch, str) and branch else None


# The production branch used when a repository's default branch can't be
# read.
FALLBACK_PRODUCTION_BRANCH = 'main'


def default_production_branch(api, git_url, *, owner=None, github_entry=None):
    """Pick the production branch for a repository connected without one.

    Returns ``(branch, found)``: the repository's default branch and True,
    or ``(FALLBACK_PRODUCTION_BRANCH, False)`` when it can't be read.
    ``app create`` and ``app edit`` use this when ``--git-branch`` is not
    passed, so a repository whose default branch is not ``main`` gets the
    right one.

    For GitHub, *github_entry* is the entry check_github_access returned,
    so no second ListRepositories call is made. None there means the
    check couldn't run, and a second lookup would fail the same way. For
    GitLab, ListRepositories is read for the connected account *owner*.
    """
    if is_github_url(git_url):
        branch = default_branch_of(github_entry)
    else:
        branch = repository_default_branch(api, git_url, owner=owner)
    if branch:
        return branch, True
    return FALLBACK_PRODUCTION_BRANCH, False


def _github_link(api, ci_mode):
    """Open the console's GitHub page and return the text that points at it.

    GitHub access comes from the AWS Amplify GitHub App installed on the
    repository owner, which that page manages. Nothing is opened in CI.
    """
    url = git_connect_url('github', api.region_name)
    opened = not ci_mode and _open_in_browser(url)
    where = (
        'Use the page that just opened, or open this link:'
        if opened
        else 'Open this link:'
    )
    return f'{where}\n     {url}'


def _github_owner_text(owner):
    if owner:
        return (
            f"'{owner}', the account or organization that owns the repository"
        )
    return 'the account or organization that owns the repository'


def _github_not_connected_message(api, owner, ci_mode):
    """The message for a repository owner with no GitHub connection."""
    headline = (
        f"GitHub account '{owner}' is not connected to Amplify."
        if owner
        else 'The GitHub account that owns the repository is not connected to '
        'Amplify.'
    )
    step = (
        f'Install the AWS Amplify GitHub App on {_github_owner_text(owner)}. '
        f'{_github_link(api, ci_mode)}'
    )
    return _connect_message(
        'GitHub', headline, 'To connect it:', [step], ci_mode
    )


def _github_access_denied_message(api, repository, owner, ci_mode):
    """The message for a connected owner whose repository Amplify can't reach.

    An AWS Amplify GitHub App installed with access to selected
    repositories only is the common cause, so the step covers it before
    the install.
    """
    if owner:
        installed = (
            f"If the AWS Amplify GitHub App is installed on '{owner}', give "
            'it access to this repository in the app\'s settings on GitHub. '
            f"If it isn't, install it on {_github_owner_text(owner)}. "
        )
    else:
        installed = (
            'If the AWS Amplify GitHub App is installed on the account or '
            'organization that owns the repository, give it access to this '
            "repository in the app's settings on GitHub. If it isn't, "
            'install it there. '
        )
    return _connect_message(
        'GitHub',
        f"Amplify can't access the GitHub repository '{repository}'. Check "
        'that the repository URL is correct.',
        'If it is, give Amplify access:',
        [installed + _github_link(api, ci_mode)],
        ci_mode,
    )


def _gitlab_access_denied_message(api, path, owner, ci_mode, owner_from_flag):
    """The message for a GitLab account that can't reach a repository.

    Opens the GitLab authorization page when not in ci_mode. With
    *owner_from_flag*, the steps also say to pass the newly connected
    account with ``--git-owner``, because running the command again with
    the same ``--git-owner`` would fail the same way.
    """
    opened, url = _open_gitlab_connect(api, ci_mode=ci_mode)
    # Named in full here rather than "that account": in CI the intro is
    # replaced, and the step has to stand on its own.
    steps = _gitlab_steps(
        api,
        url,
        opened,
        sign_in_as='an account that can access the repository',
    )
    if owner_from_flag:
        steps.append('Set --git-owner to the account you connected.')
    account = f"GitLab account '{owner}'" if owner else 'The GitLab account'
    return _connect_message(
        'GitLab',
        f"{account} can't access the repository '{path}'. Check that the "
        'repository URL is correct.',
        'If it is, connect a GitLab account that can:',
        steps,
        ci_mode,
    )


def _gitlab_not_connected_message(api, owner, ci_mode):
    """The message for a GitLab owner with no stored connection.

    The same wording as for a ``--git-owner`` that is not connected (see
    _check_explicit_owner). Opens the GitLab authorization page when not
    in ci_mode.
    """
    opened, url = _open_gitlab_connect(api, ci_mode=ci_mode)
    if owner:
        headline = f"GitLab account '{owner}' is not connected to Amplify."
        sign_in_as = f"'{owner}'"
    else:
        headline = (
            'The GitLab account for this repository is not connected to '
            'Amplify.'
        )
        sign_in_as = 'the account that owns the repository'
    return _connect_message(
        'GitLab',
        headline,
        'To connect it:',
        _gitlab_steps(api, url, opened, sign_in_as=sign_in_as),
        ci_mode,
    )


def git_access_error(
    api, git_url, error, *, owner=None, ci_mode=False, owner_from_flag=False
):
    """Return guidance for a git failure that CreateApp or UpdateApp reported.

    *error* is the GitConnectionError that api.create_app or api.update_app
    raised. Its ``code`` says which of the two failures the service
    reported (GIT_REPOSITORY_ACCESS_DENIED or GIT_ACCOUNT_NOT_CONNECTED),
    and the returned error words the guidance for that case and the
    repository's provider, the same way the pre-checks on app create do.
    A missing code is treated as GIT_REPOSITORY_ACCESS_DENIED, the broader
    case, whose message also covers a wrong URL.

    *owner* is the GitLab account sent as Owner (GitHub sends none, and
    the service uses the owner in the URL). *owner_from_flag* says
    it came from ``--git-owner``.

    Opens the page that fixes the problem when not in ci_mode, so call it
    only to raise the result. *error* is returned unchanged for a URL
    that is not on GitHub or GitLab.
    """
    if not git_url:
        return error
    url = normalize_git_url(git_url)
    not_connected = getattr(error, 'code', None) == GIT_ACCOUNT_NOT_CONNECTED
    if is_gitlab_url(url):
        repository = _gitlab_repository(url)
        path = repository[1] if repository else url
        if not_connected:
            message = _gitlab_not_connected_message(api, owner, ci_mode)
        else:
            message = _gitlab_access_denied_message(
                api,
                path,
                owner,
                ci_mode,
                owner_from_flag,
            )
        error_class = GitLabConnectionError
    elif is_github_url(url):
        repository = _github_repository(url)
        url_owner = repository[0] if repository else None
        if not_connected:
            message = _github_not_connected_message(api, url_owner, ci_mode)
        else:
            display = '/'.join(repository) if repository else url
            message = _github_access_denied_message(
                api,
                display,
                url_owner,
                ci_mode,
            )
        error_class = GitConnectionError
    else:
        return error
    return error_class(
        message,
        code=getattr(error, 'code', None),
        request_id=getattr(error, 'request_id', None),
    )


def check_gitlab_access(
    api, git_url, owner, ci_mode=False, owner_from_flag=False
):
    """Fail early when GitLab account *owner* cannot reach a repository.

    ``app create`` runs this before it creates IAM roles, after *owner* is
    resolved (from the menu, automatically, or from ``--git-owner``).
    CreateApp checks access with the token stored for the request's Owner
    and the repository path from the URL, and this check makes the same
    lookup through ListGitBranches, so it only rejects what CreateApp
    would reject. ``app edit`` runs no GitLab pre-check: UpdateApp checks
    access before it writes anything, and git_access_error words its
    answer the same way. (GitHub differs: see check_github_access.)

    When the check cannot run (for example a missing
    ``amplifygen3:ListGitBranches`` permission, or throttling), it
    returns and CreateApp decides.

    Raises GitLabConnectionError when there is no access, after opening
    the GitLab authorization page when not in ci_mode. With
    *owner_from_flag*, the steps also say to pass the newly connected
    account with ``--git-owner`` (see _gitlab_access_denied_message).
    """
    repository = _gitlab_repository(normalize_git_url(git_url))
    if repository is None:
        return
    name, path = repository
    try:
        if api.can_access_git_repository('gitlab', owner, name, path):
            return
    except (AmplifyError, BotoCoreError):
        return

    # The service gives the same answer when the account cannot see the
    # repository, the repository does not exist, or the token was
    # revoked, so the message covers a wrong URL first.
    raise GitLabConnectionError(
        _gitlab_access_denied_message(
            api,
            path,
            owner,
            ci_mode,
            owner_from_flag,
        )
    )


# Characters the production environment accepts in a tracked branch:
# the service's branch-pattern characters, without the wildcard
# (production rejects wildcards) and without the leading "!" of a
# negation.
_PRODUCTION_BRANCH_RE = re.compile(r'[A-Za-z0-9._/-]+')


def check_production_branch(branch, *, from_default=False):
    """Reject a branch the production environment can't track.

    The production environment tracks the app's production branch: CreateApp
    sets that up, and ``app edit`` does after UpdateApp. Neither CreateApp
    nor UpdateApp checks the branch's characters, so a branch outside them
    would be stored as a pattern UpdateEnvironment refuses. ``app create``
    and ``app edit`` run this before anything is written, for both an
    explicit ``--git-branch`` and a repository's default branch.

    *from_default* notes that the branch is the repository's default
    branch, which the user did not type.

    Raises :class:`~awscli.customizations.amplifygen3.exceptions.ValidationError`
    that says to pass ``--git-branch`` with a different branch.
    """
    if _PRODUCTION_BRANCH_RE.fullmatch(branch):
        return
    note = " (the repository's default branch)" if from_default else ''
    raise ValidationError(
        f"The production environment can't track the branch "
        f"'{branch}'{note}. Branch names can only include letters "
        f'(a-z, A-Z), numbers (0-9), hyphens (-), underscores (_), '
        f'dots (.) and slashes (/). Pass --git-branch with a '
        f'different branch.'
    )


def production_branch_from_patterns(patterns):
    """Return the production branch a production environment tracks.

    The app's production branch is not stored on the app: GetApp carries
    only the repository. CreateApp and ``app edit`` express it as the
    production environment's ``BranchMatchPatterns``, a single literal
    branch name. Returns that name, or None when the environment tracks
    no branch, several patterns, or a wildcard/negation pattern (set with
    ``env edit --git-branch``), none of which names one branch.
    """
    patterns = list(patterns or [])
    if len(patterns) == 1 and _PRODUCTION_BRANCH_RE.fullmatch(
        patterns[0] or ''
    ):
        return patterns[0]
    return None


def normalize_git_branch(value):
    """Validate and normalize an explicitly supplied ``--git-branch`` value.

    Returns the stripped branch name, or None when *value* is None (the
    flag was not passed). Surrounding whitespace is stripped because the
    value is stored verbatim as the app's production branch, and a padded
    name matches no real branch.

    Raises :class:`~awscli.customizations.amplifygen3.exceptions.ValidationError`
    when the flag is present but empty or whitespace-only.
    """
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        raise ValidationError('--git-branch must be a non-empty branch name.')
    return stripped


def normalize_git_owner(value):
    """Validate and normalize an explicitly supplied ``--git-owner`` value.

    Returns the stripped username, or None when *value* is None (the flag
    was not passed). Surrounding whitespace is stripped because the value
    is forwarded verbatim to the service as
    ``SourceConfig.GitSource.Owner``, where a stray space would fail the
    token lookup with no indication of why.

    Raises :class:`~awscli.customizations.amplifygen3.exceptions.ValidationError`
    when the flag is present but empty or whitespace-only: that is a
    misuse of the flag rather than an omission of it, and silently
    treating it as "not passed" would fall back to prompting -- the exact
    behaviour the caller passed the flag to avoid.
    """
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        raise ValidationError(
            '--git-owner must be a non-empty string naming the connected '
            'GitLab account that owns the repository.'
        )
    return stripped


def resolve_gitlab_owner(api, git_url, ci_mode=False, owner=None):
    """Resolve the GitLab account owner to use for *git_url*.

    When *owner* is supplied (``--git-owner``) no menu is ever shown,
    however many GitLab accounts are connected; that is the point of the
    flag. The owner is checked against the connected accounts (see
    _check_explicit_owner), so an account that is not connected fails
    here, before any IAM role is created, instead of at CreateApp.

    Otherwise the owner is resolved from the connected accounts:
      * 0 accounts → raise GitLabConnectionError, after opening a browser
        to connect when not in ci_mode (see _open_gitlab_connect).
      * 1 account and URL owner matches → return username automatically.
      * 1 account and URL owner doesn't match → show menu (account + connect new).
      * 2+ accounts, ci_mode=True → raise AmplifyError listing account names.
      * 2+ accounts, ci_mode=False → arrow-key menu with all accounts + connect new.

    Returns the username string of the selected account.
    """
    explicit = normalize_git_owner(owner)
    if explicit is not None:
        return _check_explicit_owner(api, explicit, ci_mode)

    accounts = api.list_git_accounts(provider='gitlab')

    if not accounts:
        opened, url = _open_gitlab_connect(api, ci_mode=ci_mode)
        raise GitLabConnectionError(
            _connect_message(
                'GitLab',
                'No GitLab account is connected to Amplify.',
                'To connect one:',
                _gitlab_steps(api, url, opened),
                ci_mode,
            )
        )

    if ci_mode:
        if len(accounts) == 1:
            return accounts[0]['Username']
        names = ', '.join(a['Username'] for a in accounts)
        raise AmplifyError(
            f'Multiple GitLab accounts are connected ({names}). '
            'Pass --git-owner <account> to choose one without prompting, '
            'or unset CI and re-run to select one interactively.'
        )

    # Auto-select only when the single connected account matches the URL owner.
    url_owner = _gitlab_url_owner(git_url)
    if len(accounts) == 1 and accounts[0]['Username'] == url_owner:
        return accounts[0]['Username']

    # Show the arrow-key menu: connected accounts + "Connect a new account".
    account_names = [a['Username'] for a in accounts]
    items = account_names + ['Connect a new GitLab account...']

    idx = _arrow_key_menu(
        '? Select the GitLab account to use for this repository:', items
    )

    if idx == len(account_names):
        # Only reachable with ci_mode False -- the CI branch above
        # returns or raises before the menu -- but the flag is passed
        # rather than hardcoded so the two call sites cannot diverge.
        opened, url = _open_gitlab_connect(api, ci_mode=ci_mode)
        raise GitLabConnectionError(
            _connect_message(
                'GitLab',
                '',
                'To connect another GitLab account:',
                _gitlab_steps(
                    api,
                    url,
                    opened,
                    sign_in_as='the account you want to connect',
                ),
                ci_mode,
            )
        )

    return account_names[idx]


def _check_explicit_owner(api, owner, ci_mode):
    """Confirm that a ``--git-owner`` value names a connected GitLab account.

    Returns the connected account's name. GitLab usernames are matched
    case-insensitively, and the connected spelling is returned, because
    that is the value the service stored the token under.

    When the account is not connected, raises GitLabConnectionError
    without a prompt, after opening the GitLab authorization page when
    not in ci_mode.

    When the accounts cannot be listed (for example a missing
    ``amplifygen3:ListGitConnections`` permission), the owner passes
    through unchanged and CreateApp decides.
    """
    try:
        accounts = api.list_git_accounts(provider='gitlab')
    except (AmplifyError, BotoCoreError):
        return owner

    names = [a['Username'] for a in accounts]
    for name in names:
        if name.lower() == owner.lower():
            return name

    headline = f"GitLab account '{owner}' is not connected to Amplify."
    if names:
        # Shown only when there are some: a typo is the likely cause.
        headline += f" Connected GitLab accounts: {', '.join(names)}."
    opened, url = _open_gitlab_connect(api, ci_mode=ci_mode)
    raise GitLabConnectionError(
        _connect_message(
            'GitLab',
            headline,
            'To connect it:',
            _gitlab_steps(api, url, opened, sign_in_as=f"'{owner}'"),
            ci_mode,
        )
    )


def _open_gitlab_connect(api, ci_mode=False):
    """Open a page for connecting a GitLab account. Returns ``(opened, url)``.

    Uses the gitlab.com authorization page from StartAuthorizationFlow,
    which is what the console's "connect a new account" button opens. It
    authorizes a new connection even when an account is already
    connected; the console's create page only does that when none is.
    Falls back to the console's GitLab page when the call fails (for
    example a missing ``amplifygen3:StartAuthorizationFlow`` permission).

    In CI nothing is opened and no authorization is started: completing
    it needs a person at a browser, and the authorization link expires
    after 10 minutes, so CI gets the console page, which does not.
    ``url`` is always printed by the caller.
    """
    region = api.region_name
    if ci_mode:
        return False, git_connect_url('gitlab', region)
    try:
        url = api.start_git_authorization(
            'gitlab',
            git_authorization_redirect_url(region),
        )
    except (AmplifyError, BotoCoreError):
        url = git_connect_url('gitlab', region)
    return _open_in_browser(url), url


def _open_in_browser(url):
    """Open *url* in the default browser. Returns True if one launched.

    Best-effort: no browser, no display, or a misconfigured ``BROWSER``
    returns False, and callers always print the URL as well.

    In VS Code-based remote terminals (including Kiro), ``BROWSER`` runs
    the editor's bundled Node.js, which prints a DEP0169 ``url.parse()``
    DeprecationWarning into the same terminal. ``NODE_NO_WARNINGS=1`` is
    set only while the launcher starts, then the previous value is
    restored.
    """
    previous = os.environ.get('NODE_NO_WARNINGS')
    os.environ['NODE_NO_WARNINGS'] = '1'
    try:
        return bool(webbrowser.open(url))
    except Exception:
        return False
    finally:
        if previous is None:
            os.environ.pop('NODE_NO_WARNINGS', None)
        else:
            os.environ['NODE_NO_WARNINGS'] = previous
