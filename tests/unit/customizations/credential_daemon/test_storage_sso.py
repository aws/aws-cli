# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from dataclasses import replace

import botocore.session
import pytest
from botocore.utils import SSOTokenLoader

from awscli.customizations.credential_daemon.storage.ask import (
    Choice,
    CredentialStorage,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    answer_section,
    decide_profile,
    read_target,
    sso_group,
)
from awscli.customizations.credential_daemon.storage.values import (
    Kind,
    Mode,
    Refusal,
    RefusalCode,
    Section,
    SectionKind,
    SessionGroup,
    Source,
    Storage,
    WritePlan,
)
from tests import mock

SSO = Mode(Kind.SSO)
SESSION = Mode(Kind.SESSION)
KEYS = Mode(Kind.STATIC_KEYS)

ACME = Section(SectionKind.SSO_SESSION, 'acme')
DEV = Section(SectionKind.PROFILE, 'dev')

ON_ACME = {
    'sso_session': 'acme',
    'sso_account_id': '111111111111',
    'sso_role_name': 'Dev',
}
LEGACY = {
    'sso_start_url': 'https://acme.awsapps.com/start',
    'sso_region': 'us-east-1',
    'sso_account_id': '111111111111',
    'sso_role_name': 'Dev',
}


class TestSessionGroup:
    def test_its_names(self):
        group = SessionGroup('acme')
        assert group.credential_name() == 'sso.acme'
        assert group.label() == "sso-session 'acme'"
        assert group.answer_section('dev') == ACME
        assert group.members_hold_answer is False

    def test_cache_key_is_upstreams_token_file_name(self):
        cache = {}
        SSOTokenLoader(cache=cache).save_token(
            'https://acme.awsapps.com/start', {}, session_name='acme'
        )
        assert list(cache) == [SessionGroup('acme').cache_key()]

    def test_a_name_that_isnt_a_credential_name_is_converted(self):
        assert (
            SessionGroup('my team')
            .credential_name()
            .startswith('sso.my-team-')
        )


@pytest.mark.parametrize(
    'config, group',
    [
        (ON_ACME, SessionGroup('acme')),
        ({'sso_session': 'acme'}, SessionGroup('acme')),
        # A legacy profile, with sso_start_url and no sso_session.
        (LEGACY, None),
        ({}, None),
        ({'sso_session': ''}, None),
        ({'sso_session': ' '}, None),
        # An indented line after the key makes the value a dict.
        ({'sso_session': {'x': 'y'}}, None),
    ],
)
def test_sso_group(config, group):
    assert sso_group(config) == group


@pytest.mark.parametrize(
    'kind, config, section',
    [
        # aws login and aws configure keys: always the profile's own.
        (Kind.SESSION, ON_ACME, DEV),
        (Kind.STATIC_KEYS, ON_ACME, DEV),
        (Kind.SESSION, {}, DEV),
        # An SSO sign-in: the group's section.
        (Kind.SSO, ON_ACME, ACME),
        (Kind.SSO, {'sso_session': 'acme'}, ACME),
        # Not in a group: the profile's own.
        (Kind.SSO, LEGACY, DEV),
        (Kind.SSO, {}, DEV),
    ],
)
def test_answer_section(kind, config, section):
    assert answer_section('dev', config, kind) == section


@pytest.fixture
def files(tmp_path):
    config = tmp_path / 'config'
    credentials = tmp_path / 'credentials'
    environ = {
        'AWS_CONFIG_FILE': str(config),
        'AWS_SHARED_CREDENTIALS_FILE': str(credentials),
    }
    with mock.patch.dict('os.environ', environ, clear=True):
        yield config, credentials


def session_for(files, config, credentials=''):
    config_path, credentials_path = files
    config_path.write_text(config)
    credentials_path.write_text(credentials)
    return botocore.session.Session()


ACME_SECTION = (
    '[sso-session acme]\n'
    'sso_start_url = https://acme.awsapps.com/start\n'
    'sso_region = us-east-1\n'
)
DEV_ON_ACME = (
    '[profile dev]\nsso_session = acme\n'
    'sso_account_id = 111111111111\nsso_role_name = Dev\n'
)


def config_text(dev='', acme=''):
    return DEV_ON_ACME + dev + ACME_SECTION + acme


class TestReadTarget:
    def test_an_sso_sign_in_reads_the_session(self, files):
        session = session_for(
            files,
            config_text(
                dev='credential_storage = file\n',
                acme='credential_storage = daemon\n',
            ),
        )
        target = read_target(session, 'dev', {}, SSO)
        assert target.answer_section == ACME
        assert target.saved_raw == 'daemon'
        assert target.where == 'sso-session "acme"'
        assert target.group == SessionGroup('acme')

    def test_aws_login_reads_the_profile(self, files):
        session = session_for(
            files,
            config_text(
                dev='credential_storage = file\n',
                acme='credential_storage = daemon\n',
            ),
        )
        target = read_target(session, 'dev', {}, SESSION)
        assert target.answer_section == DEV
        assert target.saved_raw == 'file'
        assert target.where == 'profile "dev"'

    def test_the_variable_is_read_for_an_sso_sign_in(self, files):
        session = session_for(files, config_text())
        target = read_target(
            session, 'dev', {'AWS_CREDENTIAL_STORAGE': 'file'}, SSO
        )
        assert target.env_raw == 'file'
        assert target.saved_raw is None

    def test_a_session_not_in_the_config_has_no_answer(self, files):
        session = session_for(files, DEV_ON_ACME)
        target = read_target(session, 'dev', {}, SSO)
        assert target.answer_section == ACME
        assert target.saved_raw is None

    def test_other_commands_get_no_group(self, files):
        session = session_for(files, config_text())
        assert read_target(session, 'dev', {}, SESSION).group is None

    def test_a_profile_in_no_group_has_none(self, files):
        session = session_for(files, '[profile dev]\nregion = us-west-2\n')
        assert read_target(session, 'dev', {}, SSO).group is None


# The decision an SSO sign-in reads: (profile's extra lines, session's
# extra lines, environment) -> (storage, source), or a refusal.
SSO_DECISIONS = [
    pytest.param(
        '',
        'credential_storage = daemon\n',
        {},
        (Storage.DAEMON, Source.SAVED),
        id='the session says daemon',
    ),
    pytest.param(
        '',
        'credential_storage = file\n',
        {},
        (Storage.FILE, Source.SAVED),
        id='the session says file',
    ),
    pytest.param(
        '',
        '',
        {},
        (None, None),
        id='no answer: asked or files',
    ),
    pytest.param(
        'credential_storage = daemon\n',
        '',
        {},
        (None, None),
        id="the profile's own answer is not read",
    ),
    pytest.param(
        'credential_daemon = login.dev\n',
        '',
        {},
        (None, None),
        id='a profile that names another credential is still asked',
    ),
    pytest.param(
        'credential_daemon = sso.acme\n',
        '',
        {},
        (None, None),
        id='a profile already pointed at the session is still asked',
    ),
    pytest.param(
        '',
        'credential_storage = daemon\n',
        {'AWS_CREDENTIAL_STORAGE': 'file'},
        (Storage.FILE, Source.ENV),
        id='the variable wins',
    ),
]


@pytest.mark.parametrize('dev, acme, environ, expected', SSO_DECISIONS)
def test_sso_decision(files, dev, acme, environ, expected):
    session = session_for(files, config_text(dev=dev, acme=acme))
    decision = decide_profile(session, 'dev', environ, SSO)
    assert decision.refusal is None
    assert (decision.storage, decision.source) == expected


def test_an_invalid_session_answer_names_the_session(files):
    session = session_for(
        files, config_text(acme='credential_storage = deamon\n')
    )
    decision = decide_profile(session, 'dev', {}, SSO)
    assert decision.refusal == Refusal(
        RefusalCode.INVALID_VALUE,
        ('deamon', 'credential_storage in sso-session "acme"'),
    )


# The session's answer is its group's, not ci's: neither daemon nor a typo
# there refuses ci, as they would in [profile ci] for aws login.
@pytest.mark.parametrize('value', ['daemon', 'deamon'])
def test_an_sso_profile_without_a_role_uses_files(files, value):
    session = session_for(
        files,
        '[profile ci]\nsso_session = acme\n'
        + ACME_SECTION
        + f'credential_storage = {value}\n',
    )
    decision = decide_profile(session, 'ci', {}, SSO)
    assert (decision.storage, decision.source) == (
        Storage.FILE,
        Source.SSO_WITHOUT_ROLE,
    )


@pytest.mark.parametrize('mode', [SESSION, KEYS])
def test_other_commands_decide_as_before_on_an_sso_profile(files, mode):
    # The session's answer never decides aws login or aws configure keys.
    session = session_for(
        files,
        config_text(
            dev='credential_daemon = login.dev\n',
            acme='credential_storage = file\n',
        ),
    )
    decision = decide_profile(session, 'dev', {}, mode)
    assert (decision.storage, decision.source) == (
        Storage.DAEMON,
        Source.PROFILE,
    )


# Where a new answer is written: (section, new answer, storage) ->
# WritePlan.
WRITE_PLANS = [
    pytest.param(
        ACME,
        True,
        Storage.DAEMON,
        WritePlan('dev', {}, {ACME: {'credential_storage': 'daemon'}}),
        id='a session answer goes in the session',
    ),
    pytest.param(
        ACME,
        True,
        Storage.FILE,
        WritePlan('dev', {}, {ACME: {'credential_storage': 'file'}}),
        id='a session no too',
    ),
    pytest.param(
        ACME,
        False,
        Storage.DAEMON,
        WritePlan('dev', {}),
        id='nothing new: nothing to write',
    ),
    pytest.param(
        DEV,
        True,
        Storage.FILE,
        WritePlan('dev', {'credential_storage': 'file'}),
        id='a profile answer goes in the profile, as before',
    ),
]


@pytest.mark.parametrize('section, new_answer, storage, plan', WRITE_PLANS)
def test_values_for_write(files, section, new_answer, storage, plan):
    session = session_for(files, config_text())
    target = read_target(session, 'dev', {}, SSO)
    target = replace(target, answer_section=section)
    decision = replace(decide_profile(session, 'dev', {}, SSO), target=target)
    source = Source.NEW_ANSWER if new_answer else Source.SAVED
    choice = Choice(decision, storage, source)
    assert CredentialStorage(session).values_for_write(choice) == plan
