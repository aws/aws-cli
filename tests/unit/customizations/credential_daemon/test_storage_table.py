# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Table tests that pin where credentials go: one test per case in
``storage_cases``, run through ``storage_adapter``.

Nothing here imports the storage code. A refactor that changes no
behavior replaces ``storage_adapter`` only, and these tests pass
unchanged.
"""

import contextlib
import os
import re
import shutil
import socket
import tempfile
from pathlib import Path

import pytest

from tests import mock
from tests.unit.customizations.credential_daemon import storage_adapter
from tests.unit.customizations.credential_daemon import storage_cases as c
from tests.utils.credential_daemon import (
    KIND_IAM_USER,
    KIND_LOGIN,
    FakeCredentialDaemon,
)
from tests.utils.credential_daemon.timeouts import scripted_client_timeouts

HAS_UNIX_SOCKETS = hasattr(socket, 'AF_UNIX')
# What a developer's shell could otherwise feed into a case.
CLEARED_ENV_VARS = (
    'AWS_PROFILE',
    'AWS_DEFAULT_PROFILE',
    'AWS_ACCESS_KEY_ID',
    'AWS_SECRET_ACCESS_KEY',
    'AWS_SESSION_TOKEN',
    'AWS_CREDENTIAL_STORAGE',
    'AWS_CREDENTIAL_DAEMON_SOCKET',
    'AWS_REGION',
    'AWS_DEFAULT_REGION',
    'AWS_LOGIN_CACHE_DIRECTORY',
    'AWS_ROLE_ARN',
    'AWS_WEB_IDENTITY_TOKEN_FILE',
    'AWS_CONTAINER_CREDENTIALS_RELATIVE_URI',
    'AWS_CONTAINER_CREDENTIALS_FULL_URI',
)
KINDS = {'login': KIND_LOGIN, 'iam-user': KIND_IAM_USER}
QUESTIONS = {
    c.SESSION_QUESTION: c.SESSION_QUESTION_TEXT,
    c.KEYS_QUESTION: c.KEYS_QUESTION_TEXT,
    c.KEYS_QUESTION_CUSTOM_FILE: c.KEYS_QUESTION_CUSTOM_FILE_TEXT,
    c.KEYS_QUESTION_MFA: c.KEYS_QUESTION_MFA_TEXT,
}
# The uid an untrusted socket's process runs as (UNTRUSTED).
OTHER_UID = os.geteuid() + 4242 if hasattr(os, 'geteuid') else None


class World:
    """HOME, ~/.aws and the credential daemon, as a case's inputs say."""

    def __init__(self, monkeypatch, stack):
        self._monkeypatch = monkeypatch
        self._stack = stack
        # A short folder: a socket path under pytest's tmp_path can pass
        # sun_path's limit (104 bytes on macOS, 108 on Linux).
        base = '/tmp' if os.path.isdir('/tmp') else None
        # Resolved, because on macOS /tmp is a link to /private/tmp and the
        # untrusted-socket note names the resolved path too.
        self.home = Path(tempfile.mkdtemp(dir=base, prefix='st')).resolve()
        stack.callback(shutil.rmtree, self.home, ignore_errors=True)
        self.aws = self.home / '.aws'
        self.aws.mkdir()
        self.socket = str(self.home / 'missing.sock')
        self.fake = None

    def set_up(self, inputs, daemon_matters=True):
        # Without Unix sockets, such as on Windows, every machine is one
        # the credential daemon doesn't run on (UNSUPPORTED).
        if (
            daemon_matters
            and not HAS_UNIX_SOCKETS
            and inputs.daemon != c.UNSUPPORTED
        ):
            pytest.skip('The credential daemon needs Unix sockets')
        patch = self._monkeypatch
        for name in CLEARED_ENV_VARS:
            patch.delenv(name, raising=False)
        patch.setenv('HOME', str(self.home))
        # Windows finds ~ from USERPROFILE, not HOME.
        patch.setenv('USERPROFILE', str(self.home))
        # As a customer writes them, so messages show ~.
        patch.setenv('AWS_CONFIG_FILE', '~/.aws/config')
        patch.setenv('AWS_SHARED_CREDENTIALS_FILE', '~/.aws/credentials')
        patch.setenv('AWS_EC2_METADATA_DISABLED', 'true')
        for name, value in inputs.env.items():
            patch.setenv(name, value)
        (self.aws / 'config').write_text(inputs.config)
        credentials = self.aws / 'credentials'
        credentials.write_text(inputs.credentials)
        # Not readable by others, so there's no permissions warning.
        credentials.chmod(0o600)
        self._daemon(inputs)

    def _daemon(self, inputs):
        patch = self._monkeypatch
        if inputs.daemon in (c.RUNNING, c.RUNNING_WITH_NOTE, c.UNTRUSTED):
            self.fake = self._stack.enter_context(
                FakeCredentialDaemon(socket_path=str(self.home / 'd.sock'))
            )
            # The fake answers at once; a stalled runner mustn't trip the
            # 5-second call timeout. NOT_ANSWERING keeps the real one.
            self._stack.enter_context(scripted_client_timeouts())
            for name, kind in inputs.seeded:
                self.fake.seed(name, kind=KINDS[kind])
        if inputs.daemon in (c.RUNNING, c.UNTRUSTED):
            patch.setenv('AWS_CREDENTIAL_DAEMON_SOCKET', self.fake.socket_path)
        if inputs.daemon == c.UNTRUSTED:
            # The process serving the socket runs as another user.
            self._stack.enter_context(
                mock.patch(
                    'botocore.credential_daemon.trust._peer_uid',
                    return_value=OTHER_UID,
                )
            )
        elif inputs.daemon == c.RUNNING_WITH_NOTE:
            # As aws configure credential-daemon link leaves it.
            os.symlink(
                self.fake.socket_path, self.aws / 'credential-daemon.sock'
            )
            patch.setenv('AWS_CREDENTIAL_DAEMON_SOCKET', 'relative/x.sock')
        elif inputs.daemon == c.STOPPED:
            # A socket nothing listens on: connections are refused.
            stale = socket.socket(socket.AF_UNIX)
            stale.bind(str(self.aws / 'credential-daemon.sock'))
            stale.close()
        elif inputs.daemon == c.DANGLING_LINK:
            os.symlink(
                self.home / 'gone.sock', self.aws / 'credential-daemon.sock'
            )
        elif inputs.daemon == c.NOT_ANSWERING:
            # Connections queue up, and nothing ever reads or answers.
            hung = socket.socket(socket.AF_UNIX)
            self._stack.callback(hung.close)
            hung.bind(str(self.aws / 'credential-daemon.sock'))
            hung.listen(8)
        elif inputs.daemon == c.SOCKET_VAR_FAILING:
            patch.setenv('AWS_CREDENTIAL_DAEMON_SOCKET', self.socket)
        elif inputs.daemon == c.SOCKET_VAR_RELATIVE:
            patch.setenv('AWS_CREDENTIAL_DAEMON_SOCKET', 'relative/x.sock')
        elif inputs.daemon == c.UNSUPPORTED:
            self._stack.enter_context(
                mock.patch(
                    'botocore.credential_daemon.host.Host.'
                    'runs_credential_daemon',
                    return_value=False,
                )
            )

    def files(self):
        return (
            (self.aws / 'config').read_bytes(),
            (self.aws / 'credentials').read_bytes(),
        )

    def fill(self, text):
        return (
            text.replace('{home}', str(self.home))
            .replace('{socket}', self.socket)
            .replace('{uid}', str(OTHER_UID))
        )

    def assert_text(self, actual, expected):
        assert actual == self.fill(expected)

    def daemon_credentials(self):
        """Name and source of each credential in the daemon, or None
        without one."""
        if self.fake is None:
            return None
        return [
            (row['credential'], row['source']) for row in self.fake.list_rows()
        ]

    def assert_daemon_called(self, expected):
        if expected is None:
            return
        assert self.fake is not None, 'daemon_called needs a running daemon'
        assert bool(self.fake.calls) is expected, self.fake.calls


@pytest.fixture
def world(monkeypatch):
    with contextlib.ExitStack() as stack:
        yield World(monkeypatch, stack)


def ids(cases):
    return [case.id for case in cases]


def assert_outcome(world, outcome, expected):
    assert (outcome.storage, outcome.source) == (
        expected.storage,
        expected.source,
    )
    if expected.refusal is None:
        assert outcome.refusal is None
    else:
        world.assert_text(outcome.refusal, expected.refusal)
    assert outcome.exit_code == expected.exit_code


@pytest.mark.parametrize('case', c.T1_CASES, ids=ids(c.T1_CASES))
def test_t1_where_credentials_go_without_asking(case, world, capsys):
    # No T1 row reads the credential daemon's state.
    world.set_up(case.inputs, daemon_matters=False)
    before = world.files()
    assert_outcome(world, storage_adapter.decide(case.inputs), case.expected)
    assert capsys.readouterr() == ('', '')
    assert world.files() == before


@pytest.mark.parametrize('case', c.PREPARE_CASES, ids=ids(c.PREPARE_CASES))
def test_command_up_to_the_sign_in(case, world, capsys):
    world.set_up(case.inputs)
    before = world.files()
    stored_before = world.daemon_credentials()
    seen = []

    def on_question(question):
        # What stderr held when the question was asked.
        seen.append(capsys.readouterr())

    outcome = storage_adapter.prepare(case.inputs, on_question)
    out, err = capsys.readouterr()
    expected = case.expected
    assert_outcome(world, outcome, expected)
    if expected.question is None:
        assert outcome.question is None
        assert seen == []
    else:
        assert outcome.question == QUESTIONS[expected.question]
        # Enter means yes.
        assert outcome.default is True
        [at_question] = seen
        # The preview notice is the last line before the question, and
        # nothing is printed after it.
        assert at_question.err.endswith(c.PREVIEW_LINE)
        assert at_question.out == ''
        out, err = at_question.out + out, at_question.err + err
    world.assert_text(err, expected.stderr)
    assert out == expected.stdout
    world.assert_daemon_called(expected.daemon_called)
    # Nothing is saved before the sign-in or store succeeds.
    assert world.files() == before
    if expected.refusal is not None:
        # A refusal leaves the daemon as it was: no credential added, and
        # none removed, such as the seeded keys.dev in T3-X8a.
        assert world.daemon_credentials() == stored_before


@pytest.mark.parametrize('case', c.T4_CASES, ids=ids(c.T4_CASES))
def test_t4_lines_after_the_decision(case, world, capsys):
    world.set_up(case.inputs)
    storage_adapter.after(case.inputs)
    out, err = capsys.readouterr()
    assert out == case.expected.stdout
    assert err == case.expected.stderr


@pytest.mark.parametrize('case', c.T5_CASES, ids=ids(c.T5_CASES))
def test_t5_install_hint(case, world, capsys):
    world.set_up(case.inputs)
    storage_adapter.install_hint(case.inputs)
    out, err = capsys.readouterr()
    assert err == case.expected.stderr
    # The hint is on stderr; stdout has only what aws configure prints
    # first for a profile with nothing set.
    assert out == case.expected.stdout


class TestTheTables:
    """The cases themselves: every table row has one, and IDs are
    stable."""

    # The rows of tables T1 to T5, each needing at least one case.
    ROWS = (
        [f'T1-{n}' for n in range(1, 9)]
        + ['T1-U']
        + [f'T2-{n}' for n in range(9, 15)]
        + [f'T3-X{n}' for n in range(1, 9)]
        + [f'T4-{n}' for n in range(1, 6)]
        + ['T5-1', 'T5-2', 'T5-3', 'T5-4', 'T5-5', 'T5-6']
    )

    def test_ids_are_unique(self):
        all_ids = ids(c.ALL_CASES)
        assert len(all_ids) == len(set(all_ids))

    def test_ids_name_a_row(self):
        # Room for the SSO rows: T1-D1, T1-MO, T1-MI, T1-PD, T1-FS, T1-RC.
        pattern = re.compile(r'T[1-5]-(X?\d+|U|D1|MO|MI|PD|FS|RC)[a-z]?$')
        for case_id in ids(c.ALL_CASES):
            assert pattern.match(case_id), case_id

    @pytest.mark.parametrize('row', ROWS)
    def test_every_row_has_a_case(self, row):
        pattern = re.compile(re.escape(row) + r'[a-z]?$')
        assert any(pattern.match(case_id) for case_id in ids(c.ALL_CASES))

    @pytest.mark.parametrize(
        'run',
        [
            storage_adapter.prepare,
            storage_adapter.after,
            storage_adapter.install_hint,
        ],
    )
    def test_an_unknown_command_fails_the_case(self, run):
        # Not run as aws login, or reported as a refusal.
        inputs = c.Inputs(command='aws nope', storage=c.FILE, source=c.DEFAULT)
        with pytest.raises(ValueError, match="aws nope"):
            run(inputs)


class TestConfigureGet:
    """aws configure get credential_storage shows the profile's value as
    written; it doesn't check it or read AWS_CREDENTIAL_STORAGE."""

    @pytest.mark.parametrize(
        'config, credentials, env, expected',
        [
            (
                c.section('dev', credential_storage='daemon'),
                '',
                {},
                'daemon\n',
            ),
            (
                c.section('dev', credential_storage=' Daemon '),
                '',
                {},
                'Daemon\n',
            ),
            (c.section('dev', credential_storage='bogus'), '', {}, 'bogus\n'),
            (
                c.section('dev', credential_storage='file'),
                '',
                {'AWS_CREDENTIAL_STORAGE': 'daemon'},
                'file\n',
            ),
            (
                c.section('dev', credential_storage='daemon'),
                c.credentials_section('dev', credential_storage='file'),
                {},
                'file\n',
            ),
        ],
    )
    def test_shows_the_value(
        self, world, capsys, config, credentials, env, expected
    ):
        world.set_up(c.Inputs(config=config, credentials=credentials, env=env))
        rc = storage_adapter.aws(
            'configure', 'get', 'credential_storage', '--profile', 'dev'
        )
        assert (rc, capsys.readouterr()) == (0, (expected, ''))

    def test_unset(self, world, capsys):
        world.set_up(
            c.Inputs(
                config=c.section('dev'),
                env={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            )
        )
        rc = storage_adapter.aws(
            'configure', 'get', 'credential_storage', '--profile', 'dev'
        )
        assert (rc, capsys.readouterr()) == (1, ('', ''))


class TestConfigureList:
    """aws configure list has no row for where credentials are stored, and
    an invalid setting doesn't break it."""

    EXPECTED = (
        'NAME       : VALUE                    : TYPE             : LOCATION\n'
        'profile    : dev                      : manual           : --profile\n'
        'access_key : <not set>                : None             : None\n'
        'secret_key : <not set>                : None             : None\n'
        'region     : us-west-2                : config-file      : ~/.aws/config\n'
    )

    @pytest.mark.parametrize(
        'storage, env',
        [
            ('daemon', {}),
            ('file', {}),
            ('bogus', {}),
            ('daemon', {'AWS_CREDENTIAL_STORAGE': 'keychain'}),
        ],
    )
    def test_output(self, world, capsys, storage, env):
        world.set_up(
            c.Inputs(
                config=c.section(
                    'dev', region='us-west-2', credential_storage=storage
                ),
                env=env,
            )
        )
        rc = storage_adapter.aws('configure', 'list', '--profile', 'dev')
        assert (rc, capsys.readouterr()) == (0, (self.EXPECTED, ''))


class TestRefusedDecisionSkips:
    """Two callers read the decision only to word a message, and a refused
    decision makes them skip, not fail."""

    @pytest.mark.parametrize(
        'config, env',
        [
            (c.section('dev', credential_storage='bogus', **c.ROLE), {}),
            (
                c.section('dev', **c.ROLE),
                {'AWS_CREDENTIAL_STORAGE': 'keychain'},
            ),
        ],
    )
    def test_configure_existing_profile_writes_keys_without_a_hint(
        self, world, capsys, config, env
    ):
        # End to end: aws configure on a role profile whose storage
        # setting is invalid writes the keys to files, as before, with no
        # install hint and no error: the keys don't read the setting for
        # a profile that gets its credentials another way.
        world.set_up(c.Inputs(config=config, env=env))
        assert storage_adapter.configure_keys('dev') == 0
        out, err = capsys.readouterr()
        assert err == ''
        assert 'credential daemon' not in out
        credentials = (world.aws / 'credentials').read_text()
        assert storage_adapter.ACCESS_KEY in credentials

    @pytest.mark.parametrize(
        'env, hint',
        [
            ({}, 'profile'),
            ({'AWS_CREDENTIAL_STORAGE': 'daemon'}, 'env'),
            ({'AWS_CREDENTIAL_STORAGE': ' Daemon '}, 'env'),
            ({'AWS_CREDENTIAL_STORAGE': 'file'}, 'profile'),
            # Invalid: not daemon, so explain_error gives the profile hint.
            ({'AWS_CREDENTIAL_STORAGE': 'keychain'}, 'profile'),
        ],
    )
    def test_unsupported_platform_advice(self, world, env, hint):
        world.set_up(
            c.Inputs(
                config=c.section('dev', credential_daemon='login.x'), env=env
            )
        )
        message = storage_adapter.unsupported_platform_advice('dev')
        expected = {'profile': c.USE_FILES_HERE, 'env': c.USE_FILES_HERE_ENV}
        assert message == expected[hint]
