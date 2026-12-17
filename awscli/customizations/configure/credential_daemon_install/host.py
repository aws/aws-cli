# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The host ``install``, ``uninstall`` and ``link`` run on, and its seams."""

import math
import os
import re
import stat
import subprocess
import sys
import time

from botocore.credential_daemon.client import CredentialDaemonClient
from botocore.credential_daemon.text import strip_control_characters
from botocore.exceptions import (
    CredentialDaemonConnectionError,
    CredentialDaemonError,
    CredentialDaemonProtocolError,
    CredentialDaemonUntrustedSocketError,
)

from awscli.customizations.configure.credential_daemon_install.links import (
    LINK_COMMAND,
    link_as_user,
    unlink_as_user,
)
from awscli.customizations.configure.credential_daemon_install.release import (
    CREDENTIAL_DAEMON_PRODUCT,
    format_version,
    parse_version,
    printable_lines,
)
from awscli.customizations.credential_daemon.messages import (
    without_start_remedy,
)
from awscli.customizations.credential_daemon.platform import (
    host_machine,
    user_child_environ,
)
from awscli.customizations.exceptions import ConfigurationError
from awscli.customizations.utils import uni_print
from awscli.utils import is_stdin_a_tty

# os.ST_NOEXEC exists only on Linux; 8 is its value there.
ST_NOEXEC = getattr(os, 'ST_NOEXEC', 8)

_SOCKET_WAIT_SECONDS = 30


_HEALTH_POLL_SECONDS = 0.5


_HEALTH_CALL_SECONDS = 5


# Where the Linux install runs the installer from: the first not mounted
# noexec. The folder must be sticky and world-writable, as these are.
LINUX_TEMP_ROOTS = ('/tmp', '/var/tmp')


def _macos_root_refusal(subcommand):
    return (
        f'On macOS {CREDENTIAL_DAEMON_PRODUCT} installs for one user. Run this '
        f'without sudo: aws configure credential-daemon {subcommand}'
    )


class _HealthClient(CredentialDaemonClient):
    def health(self):
        return self._call('system/health')


def check_daemon_health(path, timeout):
    """Send ``system/health`` to ``path`` with a secret-sending command's checks."""
    return _HealthClient(socket_path=path, timeout=timeout).health()


def _not_answering(error):
    """Whether a system/health error means the daemon isn't answering yet."""
    if isinstance(error, CredentialDaemonUntrustedSocketError):
        return False
    return isinstance(
        error, (CredentialDaemonConnectionError, CredentialDaemonProtocolError)
    )


def wait_until_running(host, target, install, version):
    """Wait for ``version`` to answer system/health on ``target``, else raise."""
    # An answer counts only from protocol 1 and this version: the installer's
    # restart is best-effort, so after an upgrade the old daemon can answer.
    deadline = host.clock() + host.socket_wait
    error = None
    # The last reply that wasn't the release, if the last try got one.
    answered = _NO_REPLY
    while True:
        remaining = max(deadline - host.clock(), 0)
        try:
            # Whole seconds, rounded up, so the error shows no fraction; at
            # least 1, since 0 would fail before connecting.
            timeout = min(_HEALTH_CALL_SECONDS, math.ceil(remaining)) or 1
            reply = host.health(target, timeout=timeout)
        except CredentialDaemonError as e:
            if not _not_answering(e):
                return
            # The remedy below says what to do; botocore's own isn't kept.
            shown_error = str(without_start_remedy(e))
            error, answered = strip_control_characters(shown_error), _NO_REPLY
        else:
            if _is_release(reply, version):
                return
            error, answered = None, reply
        if host.clock() >= deadline:
            break
        host.sleep(_HEALTH_POLL_SECONDS)
    shown = strip_control_characters(target)
    expected = f'{CREDENTIAL_DAEMON_PRODUCT} {format_version(version)}'
    if answered is not _NO_REPLY:
        raise ConfigurationError(
            f'{expected} was installed, but for {host.socket_wait} seconds '
            f'{shown} answered as {_shown_reply(answered)}.\n'
            f'{_wrong_daemon_remedy(host, answered)}'
        )
    raise ConfigurationError(
        f'{CREDENTIAL_DAEMON_PRODUCT} was installed but isn\'t running: '
        f'{shown} didn\'t answer as {expected} within {host.socket_wait} '
        f'seconds (last error: {error}).\n{_not_running_remedy(host, install)}'
    )


_NO_REPLY = object()


def _is_release(reply, version):
    """Whether a system/health reply is from the release just installed."""
    if not isinstance(reply, dict):
        return False
    answered = reply.get('version')
    return (
        reply.get('protocol') == 1
        and isinstance(answered, str)
        and parse_version(answered) == version
    )


def _shown_reply(reply):
    """A system/health reply that isn't the release, as words."""
    if not isinstance(reply, dict):
        return 'something that isn\'t a system/health reply'
    answered = reply.get('version')
    if isinstance(answered, str):
        who = (
            f'{CREDENTIAL_DAEMON_PRODUCT} {strip_control_characters(answered)}'
        )
    else:
        who = f'an unknown version of {CREDENTIAL_DAEMON_PRODUCT}'
    protocol = strip_control_characters(str(reply.get('protocol')))
    return f'{who} (protocol {protocol})'


def _wrong_daemon_remedy(host, reply):
    """What to do when a daemon answers, but not the release installed."""
    if isinstance(reply, dict) and reply.get('protocol') not in (1, None):
        return (
            'This AWS CLI supports only protocol 1. Update the AWS CLI, then '
            f'run: {LINK_COMMAND}'
        )
    if host.system == 'darwin':
        # The earlier daemon may still be running after an upgrade.
        return (
            'Restart it with: launchctl kickstart -k '
            f'gui/{os.getuid()}/com.amazon.aws.credsd.daemon\n'
            f'Then run: {LINK_COMMAND}'
        )
    # credsd's installer restarts the service only on a best-effort basis,
    # so after an upgrade the earlier daemon can still be the one running.
    return (
        'Restart it with: sudo systemctl restart credsd.service\n'
        'Then run again:\n'
        f'  {sudo_command("install")}'
    )


def _not_running_remedy(host, install):
    """What to do when the installed daemon doesn't answer."""
    if host.system == 'darwin' and not install.is_installed():
        # The package's postinstall logs this and exits 0.
        return (
            'Its LaunchAgent wasn\'t registered. In a terminal, run: '
            f'~/.local/bin/credsd install --user\nThen run: {LINK_COMMAND}'
        )
    if host.system == 'darwin':
        return (
            'For details, run: launchctl print '
            f'gui/{os.getuid()}/com.amazon.aws.credsd.daemon\n'
            f'Once it answers, run: {LINK_COMMAND}'
        )
    # The unit is written at install, so a fix (such as the tss group) takes
    # effect only when install runs again.
    return (
        'Fix what journalctl -u credsd or sudo tail '
        '/var/log/credsd/credsd.log shows, then run again:\n'
        f'  {sudo_command("install")}'
    )


# Linux children run as root with nothing from the caller's environment: sudo
# -E could pass CREDSD_DATA_DIR, LD_LIBRARY_PATH or a user PATH.
_LINUX_CHILD_PATH = '/usr/sbin:/usr/bin:/sbin:/bin'


def _run(command, check=True, timeout=None, env=None):
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=check,
        timeout=timeout,
        env=env,
    )


def _not_run(command, error):
    """The error for a program the install couldn't start."""
    program = strip_control_characters(command[0])
    reason = strip_control_characters(error.strerror or str(error))
    return ConfigurationError(
        f'Couldn\'t run {program} ({reason}), so '
        f'{CREDENTIAL_DAEMON_PRODUCT} wasn\'t installed.'
    )


def error_detail(e):
    """A failed command's stderr, else stdout, else exit code, printable."""
    for detail in (
        getattr(e, 'stderr', None),
        getattr(e, 'stdout', None),
        getattr(e, 'strerror', None),
    ):
        shown = printable_lines(detail if isinstance(detail, str) else '')
        if shown:
            return shown
    returncode = getattr(e, 'returncode', None)
    if returncode is not None:
        return f'exit {returncode}'
    return strip_control_characters(str(e))


def _passwd_entry(name):
    """``pwd.getpwnam(name)``, imported here as ``pwd`` is missing on Windows."""
    import pwd

    return pwd.getpwnam(name)


def root_passwd_home():
    """Root's home folder from its passwd entry."""
    import pwd

    return pwd.getpwuid(0).pw_dir


def refuse_platform_or_user(command, host):
    """Refuse an unsupported platform or user before anything happens."""
    if host.system not in ('linux', 'darwin'):
        raise ConfigurationError(
            f'{CREDENTIAL_DAEMON_PRODUCT} doesn\'t run on this platform.'
        )
    is_root = host.runs_as_root()
    if host.system == 'darwin' and is_root:
        # The signed .pkg installs for one user; under sudo, ~ can be the
        # user's, so their changeable `credsd` would run as root.
        raise ConfigurationError(_macos_root_refusal(command))
    if host.system == 'linux' and not is_root:
        # The CLI never runs itself as root: a self-run sudo would run an aws
        # the user may be able to change.
        if command == 'install':
            needs_root = (
                f'Installing {CREDENTIAL_DAEMON_PRODUCT} as a system service '
                'requires root, so nothing was downloaded or changed.'
            )
        else:
            needs_root = (
                f'Uninstalling {CREDENTIAL_DAEMON_PRODUCT}\'s system service '
                'requires root, so nothing was changed.'
            )
        raise ConfigurationError(
            f'{needs_root} Run:\n  {sudo_command(command)}'
        )


def sudo_command(subcommand):
    """The "needs root" command, always plain ``aws``."""
    return f'sudo aws configure credential-daemon {subcommand}'


# sudo drops the proxy's settings and CA bundle (env_reset) unless kept.
_PROXY_SUDO_INSTALL = (
    'sudo --preserve-env=HTTPS_PROXY,https_proxy,NO_PROXY,no_proxy,'
    'AWS_CA_BUNDLE aws configure credential-daemon install'
)


def root_only_problem(path, root='/', trusted_uid=0, trusted_gids=(0,)):
    """(kind, checked path, detail) if non-root could have written path or a parent."""
    try:
        st = os.lstat(path)
    except OSError as e:
        return 'error', path, e.strerror
    if not stat.S_ISREG(st.st_mode):
        return 'not-regular', path, None
    if st.st_uid != trusted_uid or st.st_mode & 0o022:
        return 'writable', path, None
    root = os.path.normpath(root)
    folder = os.path.dirname(os.path.normpath(path))
    while True:
        try:
            st = os.lstat(folder)
        except OSError as e:
            return 'error', folder, e.strerror
        if stat.S_ISLNK(st.st_mode):
            return 'symlink', folder, None
        if (
            st.st_uid != trusted_uid
            or st.st_mode & 0o002
            or (st.st_mode & 0o020 and st.st_gid not in trusted_gids)
        ):
            return 'writable', folder, None
        parent = os.path.dirname(folder)
        if folder == root or parent == folder:
            return None
        folder = parent


def _temp_root_problem(path):
    """Why the installer can't run from a folder under path, or None."""
    try:
        if os.statvfs(path).f_flag & ST_NOEXEC:
            return 'noexec'
        st = os.stat(path)
    except OSError:
        return 'missing'
    # Sticky and world-writable, as LINUX_TEMP_ROOTS requires.
    if not (
        stat.S_ISDIR(st.st_mode)
        and st.st_mode & stat.S_ISVTX
        and st.st_mode & 0o002
    ):
        return 'not-shared'
    return None


# credsd's warning that it staged a root-owned copy; install always stages,
# so it would print every time.
_STAGING_WARNING = re.compile(
    r'warning: .* can be modified by a non-root user\b', re.IGNORECASE
)


_NAMES_CREDSD_INSTALL = '`credsd install`'


def installer_warnings(stderr):
    """The installer's ``warning:`` lines and continuations, minus the staging one."""
    kept = []
    keep = False
    for raw in (stderr or '').split('\n'):
        line = strip_control_characters(raw).rstrip()
        if line.lower().startswith('warning:'):
            keep = not _STAGING_WARNING.match(line)
            if keep:
                kept.append(line)
        elif keep and line[:1].isspace() and line.strip():
            kept.append(line)
        else:
            keep = False
    return kept


class InstallHost:
    """The platform, environment and test seams the three commands share."""

    def __init__(
        self,
        system=None,
        machine=None,
        is_root=None,
        http_session=None,
        run=None,
        root='/',
        temp_root=None,
        home=None,
        trusted_uid=0,
        trusted_gids=None,
        environ=None,
        is_tty=None,
        root_home=None,
        own_socket=None,
        socket_wait=_SOCKET_WAIT_SECONDS,
        sleep=None,
        clock=None,
        health=None,
        user_entry=None,
        link_as=None,
        unlink_as=None,
    ):
        self.system = system or sys.platform
        self._given_machine = machine
        self._found_machine = None
        self.is_root = is_root
        self.http_session = http_session
        self.run = run or self._run
        self.root = root
        # Overrides LINUX_TEMP_ROOTS (tests).
        self.temp_root = temp_root
        self.home = home
        self.trusted_uid = trusted_uid
        # Groups that may write a folder on the way to a root program.
        if trusted_gids is None:
            trusted_gids = (0,)
        self.trusted_gids = frozenset(trusted_gids)
        self.environ = os.environ if environ is None else environ
        self.is_tty = is_tty or is_stdin_a_tty
        self.root_home = root_home
        # Overrides aws-credential-daemon's own socket (tests).
        self.own_socket = own_socket
        self.socket_wait = socket_wait
        self.sleep = sleep or time.sleep
        self.clock = clock or time.monotonic
        # How to ask the daemon for system/health (tests).
        self.health = health or check_daemon_health
        # pwd.getpwnam, and how to link or unlink as another user (tests).
        self.user_entry = user_entry or _passwd_entry
        self.link_as = link_as or link_as_user
        self.unlink_as = unlink_as or unlink_as_user

    def _run(self, command, check=True, timeout=None):
        return _run(
            command, check=check, timeout=timeout, env=self.child_environ()
        )

    def child_environ(self):
        """Fixed on Linux, where children run as root; the user's on macOS."""
        if self.system == 'linux':
            return {
                'PATH': _LINUX_CHILD_PATH,
                'LC_ALL': 'C',
                'HOME': self.root_home or root_passwd_home(),
            }
        return user_child_environ(self.environ)

    def proxy_hint(self):
        """How to keep a proxy's settings and CA bundle under sudo."""
        command = _PROXY_SUDO_INSTALL
        return (
            f'Behind a proxy, keep its settings under sudo:\n  {command}\n'
            'If the proxy inspects TLS, also pass --ca-bundle with its CA '
            'file.'
        )

    @property
    def machine(self):
        if self._given_machine:
            return self._given_machine
        if self._found_machine is None:
            self._found_machine = host_machine(self.system)
        return self._found_machine

    def runs_as_root(self):
        if self.is_root is None:
            return os.geteuid() == 0
        return self.is_root

    def path(self, relative):
        return os.path.join(self.root, relative)

    def home_path(self, relative, home=None):
        home = home or self.home or os.path.expanduser('~')
        return os.path.join(home, relative)

    def linux_temp_root(self):
        """The folder to run the installer from; refuses if none can run programs."""
        if self.temp_root is not None:
            return self.temp_root
        for path in LINUX_TEMP_ROOTS:
            if _temp_root_problem(path) is None:
                return path
        # The installer needs a world-writable folder, so a root-only one
        # isn't a fallback.
        roots = ' and '.join(LINUX_TEMP_ROOTS)
        raise ConfigurationError(
            f'{roots} are mounted noexec or aren\'t shared temporary folders, '
            f'so {CREDENTIAL_DAEMON_PRODUCT}\'s installer can\'t run from '
            'them. Nothing was downloaded.'
        )

    def run_installer(self, command):
        """Run aws-credential-daemon's installer and print its warnings."""
        try:
            result = self.run(command)
        except subprocess.CalledProcessError as e:
            # macOS's installer writes its failure to stdout.
            detail = printable_lines(e.stderr) or printable_lines(e.stdout)
            if detail:
                message = f'{CREDENTIAL_DAEMON_PRODUCT}\'s installer failed:\n{detail}'
            else:
                message = (
                    f'{CREDENTIAL_DAEMON_PRODUCT}\'s installer failed '
                    f'(exit {e.returncode}).'
                )
            if self.system == 'darwin':
                message += '\nFor details, see /var/log/install.log'
            raise ConfigurationError(message) from e
        except OSError as e:
            raise _not_run(command, e) from e
        warnings = installer_warnings(getattr(result, 'stderr', ''))
        if warnings:
            uni_print(''.join(f'{line}\n' for line in warnings), sys.stderr)
            if self.system == 'linux' and any(
                _NAMES_CREDSD_INSTALL in line for line in warnings
            ):
                # credsd's own `credsd install` isn't on PATH; this
                # command runs it, and links too.
                uni_print(f'Then run: {sudo_command("install")}\n', sys.stderr)

    def run_tool(self, command):
        """Run a checking tool, whose exit code the caller reads."""
        try:
            return self.run(command, check=False)
        except OSError as e:
            raise _not_run(command, e) from e

    def run_uninstaller(self, command, still_there):
        """Run aws-credential-daemon's uninstaller."""
        try:
            self.run(command)
        except (OSError, subprocess.CalledProcessError) as e:
            raise ConfigurationError(
                f'{CREDENTIAL_DAEMON_PRODUCT}\'s uninstaller failed:\n'
                f'{error_detail(e)}\nNothing else was removed; '
                f'{CREDENTIAL_DAEMON_PRODUCT} is still installed at '
                f'{still_there}.'
            ) from e
