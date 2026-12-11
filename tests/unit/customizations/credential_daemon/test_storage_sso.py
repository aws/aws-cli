# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import hashlib
import os
from dataclasses import replace

import botocore.session
import pytest
from botocore.credentials import JSONFileCache
from botocore.utils import SSOTokenLoader

from awscli.customizations.credential_daemon.storage import decide as st
from awscli.customizations.credential_daemon.storage import profiles, sso_cache
from awscli.customizations.credential_daemon.storage.ask import (
    Choice,
    CredentialStorage,
)
from awscli.customizations.credential_daemon.storage.profiles import (
    ShadowedWriteError,
    refuse_shadowed_sections,
)
from awscli.customizations.credential_daemon.storage.values import (
    UNSET,
    Kind,
    Mode,
    Refusal,
    RefusalCode,
    Section,
    SectionKind,
    Source,
    Storage,
    WritePlan,
)
from awscli.customizations.sso.facts import (
    SessionGroup,
    SSOFacts,
    SSOSessionProfiles,
    StartUrlGroup,
    _broken_signer,
    read_sso_target,
    sso_group,
    sso_session_profiles,
    with_new_profile,
)
from awscli.customizations.sso.rules import SSO_RULES
from tests import mock
from tests.utils.credential_daemon.skips import (
    skip_if_header_ends_at_first_bracket,
)

SSO = Mode(Kind.SSO)
SESSION = Mode(Kind.SESSION)
KEYS = Mode(Kind.STATIC_KEYS)


def read_target(session, profile, environ, mode, **facts):
    # The target each command kind reads: an SSO sign-in's, with its
    # group, or the profile's own.
    if mode.kind is Kind.SSO:
        return read_sso_target(session, profile, environ, **facts)
    return profiles.read_target(session, profile, environ)


def decide(target, mode=Mode()):
    # With the rules each command kind decides with.
    rules = SSO_RULES if mode.kind is Kind.SSO else st.NO_RULES
    return st.decide(target, mode, rules)


def decide_profile(session, profile, environ=None, mode=Mode(), **facts):
    return decide(read_target(session, profile, environ, mode, **facts), mode)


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
        (LEGACY, StartUrlGroup('https://acme.awsapps.com/start')),
        ({**LEGACY, 'sso_start_url': ' '}, None),
        ({**LEGACY, 'sso_session': ''}, None),
        ({}, None),
        ({'sso_session': ''}, None),
        ({'sso_session': ' '}, None),
        ({'sso_session': {'x': 'y'}}, None),
    ],
)
def test_sso_group(config, group):
    assert sso_group(config) == group


@pytest.mark.parametrize(
    'kind, config, section',
    [
        (Kind.SESSION, ON_ACME, DEV),
        (Kind.STATIC_KEYS, ON_ACME, DEV),
        (Kind.SESSION, {}, DEV),
        (Kind.SSO, ON_ACME, ACME),
        (Kind.SSO, {'sso_session': 'acme'}, ACME),
        (Kind.SSO, LEGACY, DEV),
        (Kind.SSO, {}, DEV),
    ],
)
def test_answer_section(kind, config, section):
    session = mock.Mock(full_config={'profiles': {'dev': config}})
    target = read_target(session, 'dev', {}, Mode(kind))
    assert target.answer_section == section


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
        assert target.sso.group == SessionGroup('acme')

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
        assert read_target(session, 'dev', {}, SESSION).sso is None

    def test_a_profile_in_no_group_has_none(self, files):
        session = session_for(files, '[profile dev]\nregion = us-west-2\n')
        assert read_target(session, 'dev', {}, SSO).sso is None


# (profile's extra lines, session's extra lines, environment) -> decision.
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
        id='a signer that names another credential is asked',
    ),
    pytest.param(
        'credential_daemon = sso.acme\n',
        '',
        {},
        (Storage.DAEMON, Source.PROFILE),
        id='a group already in the credential daemon signs in there',
    ),
    pytest.param(
        'credential_daemon = sso.acme\n',
        'credential_storage = file\n',
        {},
        (Storage.FILE, Source.SAVED),
        id='a saved answer wins over the pointers',
    ),
    pytest.param(
        'credential_daemon = sso.acme\n',
        '',
        {'AWS_CREDENTIAL_STORAGE': 'file'},
        (Storage.FILE, Source.ENV),
        id='the variable wins over the pointers',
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


def test_a_role_arn_signer_follows_the_session(files):
    session = session_for(
        files,
        DEV_ON_ACME + '[profile admin]\nsso_session = acme\n'
        'role_arn = arn:aws:iam::222222222222:role/Admin\n'
        'source_profile = dev\n'
        + ACME_SECTION
        + 'credential_storage = daemon\n',
    )
    decision = decide_profile(session, 'admin', {}, SSO)
    assert (decision.storage, decision.source) == (
        Storage.DAEMON,
        Source.SAVED,
    )
    assert decision.target.sso.session_profiles.eligible == ('dev',)


@pytest.mark.parametrize('value', ['daemon', 'deamon'])
def test_a_token_only_signer_keeps_files(files, value):
    session = session_for(
        files,
        DEV_ON_ACME
        + 'credential_daemon = sso.acme\n'
        + '[profile ci]\nsso_session = acme\n'
        + ACME_SECTION
        + f'credential_storage = {value}\n',
    )
    for mode, source in (
        (SSO, Source.TOKEN_READER),
        (SESSION, Source.SSO_WITHOUT_ROLE),
    ):
        decision = decide_profile(session, 'ci', {}, mode)
        assert (decision.storage, decision.source) == (Storage.FILE, source)


@pytest.mark.parametrize('mode', [SESSION, KEYS])
def test_other_commands_decide_as_before_on_an_sso_profile(files, mode):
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


ACME_CONFIG = {
    'sso_start_url': 'https://acme.awsapps.com/start',
    'sso_region': 'us-east-1',
}


def loaded(profiles):
    return {'profiles': profiles, 'sso_sessions': {'acme': ACME_CONFIG}}


def acme_profile(**keys):
    return {**ON_ACME, **keys}


ADMIN = {
    'sso_session': 'acme',
    'role_arn': 'arn:aws:iam::222222222222:role/Admin',
    'source_profile': 'dev',
}

# (profiles, signer) -> SSOSessionProfiles fields and broken_signer.
SESSION_PROFILES = [
    pytest.param(
        {'dev': acme_profile(), 'prod': acme_profile()},
        'dev',
        {'eligible': ('dev', 'prod')},
        id='every profile with an account and a role',
    ),
    pytest.param(
        {
            'dev': acme_profile(credential_daemon='sso.acme'),
            'prod': acme_profile(),
        },
        'dev',
        {'eligible': ('dev', 'prod'), 'in_daemon': ('dev',)},
        id='one already points at the group',
    ),
    pytest.param(
        {
            'dev': acme_profile(credential_daemon='login.dev'),
            'prod': acme_profile(),
        },
        'prod',
        {'eligible': ('prod',)},
        id='one names another credential',
    ),
    pytest.param(
        {
            'dev': acme_profile(credential_daemon='login.dev'),
            'prod': acme_profile(),
        },
        'dev',
        {'eligible': ('dev', 'prod'), 'signer_replaces': 'login.dev'},
        id='the signer naming another credential replaces it',
    ),
    pytest.param(
        {
            'dev': acme_profile(credential_daemon='login.dev'),
            'prod': acme_profile(),
        },
        None,
        {'eligible': ('prod',)},
        id='with no signer, nothing is replaced',
    ),
    pytest.param(
        {'dev': acme_profile(), 'admin': ADMIN},
        'admin',
        {'eligible': ('dev',)},
        id="a role_arn profile is never a session profile",
    ),
    pytest.param(
        {'admin': ADMIN},
        'admin',
        {},
        id='no profile can get a pointer',
    ),
    pytest.param(
        {
            'dev': acme_profile(),
            'wi': acme_profile(web_identity_token_file='/t'),
        },
        'dev',
        {'eligible': ('dev',)},
        id='nor a web identity profile',
    ),
    pytest.param(
        {
            'dev': acme_profile(),
            'half': {'sso_session': 'acme', 'sso_account_id': '1'},
            'ci': {'sso_session': 'acme'},
        },
        'dev',
        {'eligible': ('dev',), 'token_readers': ('ci',)},
        id='nor one without both an account and a role',
    ),
    pytest.param(
        {
            'dev': acme_profile(),
            'other': {**ON_ACME, 'sso_session': 'other'},
            'legacy': LEGACY,
            'plain': {'region': 'us-west-2'},
        },
        'dev',
        {'eligible': ('dev',)},
        id='only the group',
    ),
    pytest.param(
        {
            'dev': acme_profile(credential_daemon='my keys'),
            'prod': acme_profile(),
        },
        'dev',
        {'eligible': ('prod',), 'broken_signer': ('dev', 'my keys')},
        id='a signer whose pointer is not a name gets a note, no pointer',
    ),
    pytest.param(
        {'dev': acme_profile(), 'admin': {**ADMIN, 'credential_daemon': 'x'}},
        'admin',
        {'eligible': ('dev',)},
        id="a role-less signer's pointer is ignored, as tools ignore it",
    ),
    pytest.param(
        {
            'dev': acme_profile(),
            'both': acme_profile(
                role_arn='arn:aws:iam::1:role/R', credential_daemon='x'
            ),
        },
        'both',
        {'eligible': ('dev',), 'broken_signer': ('both', 'x')},
        id='a pointer next to role_arn, which tools refuse, gets the note',
    ),
    pytest.param(
        {
            'dev': acme_profile(),
            'half': {
                'sso_session': 'acme',
                'sso_account_id': '1',
                'credential_daemon': 'sso.acme',
            },
        },
        'dev',
        {'eligible': ('dev',)},
        id='a pointer on a profile without both an account and a role is '
        'left alone',
    ),
    pytest.param(
        {
            'dev': acme_profile(),
            'prod': acme_profile(credential_daemon='my keys'),
        },
        'dev',
        {'eligible': ('dev',)},
        id="a profile whose pointer is not a name is left out quietly",
    ),
    pytest.param(
        {
            'dev': acme_profile(),
            'bad': acme_profile(
                sso_account_id='2222', credential_daemon='sso.acme'
            ),
        },
        'dev',
        {'eligible': ('dev',), 'refused_pointed': ('bad',)},
        id='a pointed profile whose pair the daemon refuses still moves',
    ),
    pytest.param(
        {'dev': acme_profile(), 'prod': acme_profile()},
        None,
        {'eligible': ('dev', 'prod')},
        id='no signer',
    ),
]


@pytest.mark.parametrize('profiles, signer, fields', SESSION_PROFILES)
def test_sso_session_profiles(profiles, signer, fields):
    config = loaded(profiles)
    fields = dict(fields)
    want_broken = fields.pop('broken_signer', None)
    session_profiles = sso_session_profiles(
        config, SessionGroup('acme'), signer
    )
    assert replace(session_profiles, member_storage=()) == SSOSessionProfiles(
        **fields
    )
    broken = _broken_signer(signer, config) if signer else None
    if broken is not None:
        assert broken[1].message
        broken = (broken[0], broken[1].text)
    assert broken == want_broken


def test_a_profile_the_provider_refuses_is_left_out():
    config = {
        'profiles': {'dev': acme_profile(credential_daemon='sso.acme')},
        'sso_sessions': {},
    }
    assert sso_session_profiles(config, SessionGroup('acme')).eligible == ()
    broken = _broken_signer('dev', config)
    assert broken[0] == 'dev'
    assert 'does not exist' in broken[1].message


def test_read_target_fills_the_session_profiles(files):
    session = session_for(
        files,
        config_text() + '[profile prod]\nsso_session = acme\n'
        'sso_account_id = 222222222222\nsso_role_name = Admin\n',
    )
    target = read_target(session, 'dev', {}, SSO)
    assert target.sso.session_profiles == SSOSessionProfiles(
        eligible=('dev', 'prod'),
        member_storage=(('dev', UNSET), ('prod', UNSET)),
    )


def test_read_target_has_no_session_profiles_outside_a_group(files):
    session = session_for(files, '[profile dev]\nregion = us-west-2\n')
    assert read_target(session, 'dev', {}, SSO).sso is None


def test_another_profile_in_the_daemon_decides_for_the_group(files):
    # prod has no pointer of its own; dev's decides for the session.
    session = session_for(
        files,
        config_text(dev='credential_daemon = sso.acme\n')
        + '[profile prod]\nsso_session = acme\n'
        'sso_account_id = 222222222222\nsso_role_name = Admin\n',
    )
    for mode, expected in [
        (SSO, (Storage.DAEMON, Source.PROFILE)),
        (SESSION, (None, None)),
    ]:
        decision = decide_profile(session, 'prod', {}, mode)
        assert (decision.storage, decision.source) == expected


def test_a_pointed_profile_the_daemon_refuses_doesnt_decide(files):
    session = session_for(
        files,
        config_text() + '[profile bad]\nsso_session = acme\n'
        'sso_account_id = 2222\nsso_role_name = Admin\n'
        'credential_daemon = sso.acme\n',
    )
    decision = decide_profile(session, 'dev', {}, SSO)
    assert (decision.storage, decision.source) == (None, None)


def test_a_pointer_to_another_credential_doesnt_decide(files):
    session = session_for(
        files,
        config_text(dev='credential_daemon = login.dev\n')
        + '[profile prod]\nsso_session = acme\n'
        'sso_account_id = 222222222222\nsso_role_name = Admin\n',
    )
    decision = decide_profile(session, 'dev', {}, SSO)
    assert (decision.storage, decision.source) == (None, None)
    assert decision.target.sso.session_profiles.signer_replaces == 'login.dev'
    assert decision.target.sso.session_profiles.eligible == ('dev', 'prod')
    decision = decide_profile(session, 'prod', {}, SSO)
    assert (decision.storage, decision.source) == (None, None)
    assert decision.target.sso.session_profiles.signer_replaces is None
    assert decision.target.sso.session_profiles.eligible == ('prod',)


class TestSessionTarget:
    """aws sso login --sso-session acme."""

    def test_no_profile_signs(self, files):
        session = session_for(
            files,
            config_text(
                dev='credential_storage = file\n',
                acme='credential_storage = daemon\n',
            )
            + '[profile prod]\nsso_session = acme\n'
            'sso_account_id = 222222222222\nsso_role_name = Admin\n',
        )
        target = read_target(session, 'dev', {}, SSO, sso_session='acme')
        assert target.profile is None
        assert target.sso.group == SessionGroup('acme')
        assert target.answer_section == ACME
        assert target.saved_raw == 'daemon'
        assert target.sso.session_profiles.eligible == ('dev', 'prod')
        assert target.sso.ignored_profile_raw is None
        assert target.own_key is False

    def test_a_session_no_profile_uses(self, files):
        session = session_for(files, ACME_SECTION)
        target = read_target(session, None, {}, SSO, sso_session='acme')
        assert target.sso.session_profiles.eligible == ()
        decision = decide_profile(session, None, {}, SSO, sso_session='acme')
        assert (decision.storage, decision.source) == (
            Storage.FILE,
            Source.NO_SESSION_PROFILES,
        )


@pytest.mark.parametrize(
    'dev, ignored',
    [
        ('credential_storage = file\n', 'file'),
        ('', None),
    ],
)
def test_the_profiles_own_answer_is_kept_for_the_warning(files, dev, ignored):
    session = session_for(files, config_text(dev=dev))
    assert (
        read_target(session, 'dev', {}, SSO).sso.ignored_profile_raw == ignored
    )
    assert read_target(session, 'dev', {}, SESSION).sso is None


class TestRefuseShadowedSections:
    def test_checks_profile_sections(self, files):
        session = session_for(
            files,
            config_text(),
            credentials='[dev]\ncredential_daemon = login.dev\n',
        )
        sections = {
            ACME: {'credential_storage': 'daemon'},
            DEV: {'credential_daemon': 'sso.acme'},
        }
        with pytest.raises(ShadowedWriteError):
            refuse_shadowed_sections(session, sections)

    def test_an_sso_session_alone_is_never_shadowed(self, files):
        # In the credentials file, [acme] is a profile, not the session.
        session = session_for(
            files,
            config_text(),
            credentials='[acme]\ncredential_storage = file\n',
        )
        refuse_shadowed_sections(
            session, {ACME: {'credential_storage': 'daemon'}}
        )

    def test_a_removal_is_checked_too(self, files):
        session = session_for(
            files,
            config_text(),
            credentials='[dev]\ncredential_daemon = sso.acme\n',
        )
        with pytest.raises(ShadowedWriteError):
            refuse_shadowed_sections(
                session, {DEV: {'credential_daemon': None}}
            )


class TestTokenFile:
    def test_named_as_upstream_names_it(self, tmp_path):
        cache = JSONFileCache(str(tmp_path))
        SSOTokenLoader(cache=cache).save_token(
            'https://acme.awsapps.com/start', {'a': 'b'}, session_name='acme'
        )
        directory = str(tmp_path)
        assert os.path.isfile(
            sso_cache.token_file(SessionGroup('acme'), directory)
        )
        assert not os.path.lexists(
            sso_cache.token_file(SessionGroup('other'), directory)
        )


@pytest.mark.parametrize(
    'names, eligible',
    [
        # A "]" in the name hides its section from the writer.
        (('dev]q', 'prod'), ('prod',)),
        (('dev]q', 'dev'), ('dev',)),
        (('dev', 'prod'), ('dev', 'prod')),
    ],
)
def test_profiles_the_writer_cant_address_are_left_out(names, eligible):
    profiles = {name: dict(ON_ACME) for name in names}
    session_profiles = sso_session_profiles(
        loaded(profiles), SessionGroup('acme')
    )
    assert session_profiles.eligible == eligible


SCOPES = 'sso_registration_scopes = sso:account:access, codewhisperer:x\n'
ADMIN_ON_ACME = (
    '[profile admin]\nsso_session = acme\n'
    'role_arn = arn:aws:iam::222222222222:role/Admin\nsource_profile = x\n'
)

CI_ON_ACME = '[profile ci]\nsso_session = acme\n'

# (config, environment) -> (storage, source).
FILES_DECISIONS = [
    pytest.param(
        config_text(acme=SCOPES),
        {},
        (Storage.FILE, Source.SCOPES),
        id='scopes, no answer: files, not asked',
    ),
    pytest.param(
        config_text(acme=SCOPES + 'credential_storage = daemon\n'),
        {},
        (Storage.FILE, Source.SCOPES),
        id='scopes win over a saved daemon',
    ),
    pytest.param(
        config_text(acme=SCOPES),
        {'AWS_CREDENTIAL_STORAGE': 'daemon'},
        (Storage.FILE, Source.SCOPES),
        id='scopes win over the variable',
    ),
    pytest.param(
        config_text(acme=SCOPES + 'credential_storage = deamon\n'),
        {},
        (Storage.FILE, Source.SCOPES),
        id='an invalid saved answer is not read',
    ),
    pytest.param(
        config_text(
            dev='credential_daemon = sso.acme\n',
            acme=SCOPES,
        ),
        {},
        (Storage.FILE, Source.SCOPES),
        id='scopes win over profiles in the daemon',
    ),
    pytest.param(
        config_text(acme='sso_registration_scopes = sso:account:access\n'),
        {},
        (None, None),
        id='only sso:account:access is no extra scope',
    ),
    pytest.param(
        config_text() + CI_ON_ACME,
        {},
        (Storage.FILE, Source.TOKEN_READER),
        id='a token reader, no answer: files, not asked',
    ),
    pytest.param(
        config_text(acme='credential_storage = daemon\n') + CI_ON_ACME,
        {},
        (Storage.FILE, Source.TOKEN_READER),
        id='a token reader wins over a saved daemon',
    ),
    pytest.param(
        config_text() + CI_ON_ACME,
        {'AWS_CREDENTIAL_STORAGE': 'daemon'},
        (Storage.FILE, Source.TOKEN_READER),
        id='a token reader wins over the variable',
    ),
    pytest.param(
        config_text(dev='credential_daemon = sso.acme\n') + CI_ON_ACME,
        {},
        (Storage.FILE, Source.TOKEN_READER),
        id='a token reader wins over profiles in the daemon',
    ),
    pytest.param(
        config_text(acme=SCOPES) + CI_ON_ACME,
        {},
        (Storage.FILE, Source.SCOPES),
        id='scopes and a token reader: the scopes decide',
    ),
    pytest.param(
        config_text() + ADMIN_ON_ACME,
        {},
        (None, None),
        id='a role_arn profile reads no token',
    ),
    pytest.param(
        config_text() + '[profile half]\nsso_session = acme\n'
        'sso_account_id = 111111111111\n',
        {},
        (None, None),
        id='a profile with an account and no role reads no token',
    ),
    pytest.param(
        ADMIN_ON_ACME + ACME_SECTION,
        {},
        (Storage.FILE, Source.NO_SESSION_PROFILES),
        id='no profile could use the daemon: files, not asked',
    ),
    pytest.param(
        ADMIN_ON_ACME + ACME_SECTION + 'credential_storage = daemon\n',
        {},
        (Storage.DAEMON, Source.SAVED),
        id='a saved daemon wins with no eligible profile',
    ),
    pytest.param(
        ADMIN_ON_ACME + ACME_SECTION,
        {'AWS_CREDENTIAL_STORAGE': 'daemon'},
        (Storage.DAEMON, Source.ENV),
        id='the variable wins with no eligible profile',
    ),
]


@pytest.mark.parametrize('config, environ, expected', FILES_DECISIONS)
def test_sessions_that_stay_on_files(files, config, environ, expected):
    session = session_for(files, config)
    profile = 'admin' if config.startswith('[profile admin]') else 'dev'
    decision = decide_profile(session, profile, environ, SSO)
    assert decision.refusal is None
    assert (decision.storage, decision.source) == expected


def test_an_invalid_variable_is_still_refused_for_scopes(files):
    session = session_for(files, config_text(acme=SCOPES))
    decision = decide_profile(
        session, 'dev', {'AWS_CREDENTIAL_STORAGE': 'deamon'}, SSO
    )
    assert decision.refusal is not None


def test_extra_scopes(files):
    session = session_for(files, config_text(acme=SCOPES))
    assert read_target(session, 'dev', {}, SSO).sso.extra_scopes == (
        'codewhisperer:x',
    )
    assert read_target(session, 'dev', {}, SESSION).sso is None


@pytest.mark.parametrize('mode', [SESSION, KEYS])
def test_other_commands_ignore_scopes_and_session_profiles(files, mode):
    session = session_for(files, ADMIN_ON_ACME + ACME_SECTION + SCOPES)
    decision = decide_profile(session, 'admin', {}, mode)
    assert decision.source not in (Source.SCOPES, Source.NO_SESSION_PROFILES)


def test_a_token_only_signer_on_a_scopes_session_gets_the_scopes_row(files):
    session = session_for(
        files,
        '[profile ci]\nsso_session = acme\n'
        + ACME_SECTION
        + SCOPES
        + 'credential_storage = daemon\n',
    )
    decision = decide_profile(session, 'ci', {}, SSO)
    assert decision.source is Source.SCOPES
    decision = decide_profile(
        session, 'ci', {'AWS_CREDENTIAL_STORAGE': 'daemon'}, SSO
    )
    assert decision.refusal is None
    assert (decision.storage, decision.source) == (Storage.FILE, Source.SCOPES)


def test_scopes_for_a_session_target(files):
    session = session_for(files, config_text(acme=SCOPES))
    decision = decide_profile(session, None, {}, SSO, sso_session='acme')
    assert decision.target.sso.extra_scopes == ('codewhisperer:x',)
    assert decision.source is Source.SCOPES


def test_token_readers(files):
    session = session_for(
        files,
        config_text()
        + CI_ON_ACME
        + ADMIN_ON_ACME
        + '[profile ci2]\nsso_session = acme\ncredential_daemon = sso.acme\n'
        + '[profile other]\nsso_session = other\n',
    )
    session_profiles = read_target(
        session, 'dev', {}, SSO
    ).sso.session_profiles
    assert session_profiles.token_readers == ('ci', 'ci2')
    assert session_profiles.eligible == ('dev',)


def test_a_token_reader_decides_for_a_session_target(files):
    session = session_for(files, config_text() + CI_ON_ACME)
    decision = decide_profile(session, None, {}, SSO, sso_session='acme')
    assert decision.source is Source.TOKEN_READER


def test_the_token_reader_signing_in_gets_the_token_reader_row(files):
    session = session_for(
        files,
        config_text(acme='credential_storage = daemon\n') + CI_ON_ACME,
    )
    for environ in ({}, {'AWS_CREDENTIAL_STORAGE': 'daemon'}):
        decision = decide_profile(session, 'ci', environ, SSO)
        assert decision.refusal is None
        assert (decision.storage, decision.source) == (
            Storage.FILE,
            Source.TOKEN_READER,
        )


def test_a_token_reader_signer_with_a_broken_pointer_gets_the_note(files):
    session = session_for(
        files,
        config_text() + CI_ON_ACME + 'credential_daemon = my keys\n',
    )
    target = read_target(session, 'ci', {}, SSO)
    assert target.sso.session_profiles.token_readers == ('ci',)
    assert target.sso.broken_signer[0] == 'ci'
    assert target.sso.broken_signer[1].text == 'my keys'
    assert read_target(session, 'dev', {}, SSO).sso.broken_signer is None


def test_a_profile_with_only_a_role_reads_no_token(files):
    session = session_for(
        files,
        config_text() + '[profile half]\nsso_session = acme\n'
        'sso_role_name = Dev\n',
    )
    assert (
        read_target(session, 'dev', {}, SSO).sso.session_profiles.token_readers
        == ()
    )


@pytest.mark.parametrize('mode', [SESSION, KEYS])
def test_other_commands_ignore_token_readers(files, mode):
    session = session_for(files, config_text() + CI_ON_ACME)
    decision = decide_profile(session, 'dev', {}, mode)
    assert decision.source is not Source.TOKEN_READER


@skip_if_header_ends_at_first_bracket
def test_a_peer_the_writer_cant_find_holds_no_answer(files):
    session = session_for(
        files,
        DEV_ON_ACME + '[profile prod]q]\nsso_session = acme\n'
        'sso_account_id = 222222222222\nsso_role_name = Admin\n'
        + ACME_SECTION,
    )
    session_profiles = read_target(
        session, 'dev', {}, SSO
    ).sso.session_profiles
    assert session_profiles.eligible == ('dev',)
    assert session_profiles.kept_on_files == ('prod]q',)
    assert [name for name, _ in session_profiles.member_storage] == ['dev']


def test_the_targets_session_settings(files):
    session = session_for(
        files,
        config_text(acme='sso_registration_scopes = sso:account:access, x\n'),
    )
    target = read_target(session, 'dev', {}, SSO)
    assert target.sso.start_url == 'https://acme.awsapps.com/start'
    assert target.sso.region == 'us-east-1'
    assert target.sso.registration_scopes == ('sso:account:access', 'x')
    session = session_for(files, config_text())
    assert read_target(session, 'dev', {}, SSO).sso.registration_scopes is None
    assert read_target(session, 'dev', {}, SESSION).sso is None
    target = read_target(session, None, {}, SSO, sso_session='acme')
    assert target.sso.region == 'us-east-1'


def test_profiles_left_on_files(files):
    profiles = {
        'dev]q': dict(ON_ACME),
        'prod]x': dict(ON_ACME, credential_daemon='sso.acme'),
        'ok': dict(ON_ACME),
    }
    session_profiles = sso_session_profiles(
        loaded(profiles), SessionGroup('acme')
    )
    assert session_profiles.kept_on_files == ('dev]q',)
    assert session_profiles.eligible == ('ok',)


class TestAddsProfile:

    ROLE_ARN_ONLY = (
        '[profile ra]\nsso_session = acme\n'
        'role_arn = arn:aws:iam::1:role/R\nsource_profile = x\n'
    )

    def test_a_session_with_no_reader_is_asked(self, files):
        session = session_for(files, self.ROLE_ARN_ONLY + ACME_SECTION)
        for adds_profile, expected in [
            (False, (Storage.FILE, Source.NO_SESSION_PROFILES)),
            (True, (None, None)),
        ]:
            decision = decide_profile(
                session,
                None,
                {},
                SSO,
                sso_session='acme',
                adds_profile=adds_profile,
            )
            assert (decision.storage, decision.source) == expected
            assert (
                decision.target.sso.session_profiles.adds_profile
                is adds_profile
            )

    def test_a_new_session_reads_the_settings_just_entered(self, files):
        session = session_for(files, '')
        target = read_target(
            session,
            None,
            {},
            SSO,
            sso_session='acme',
            adds_profile=True,
            session_config={
                'sso_start_url': 'https://acme.awsapps.com/start',
                'sso_region': 'us-east-1',
                'sso_registration_scopes': 'sso:account:access,x:y',
            },
        )
        assert target.sso.extra_scopes == ('x:y',)
        assert target.sso.start_url == 'https://acme.awsapps.com/start'
        assert target.sso.registration_scopes == ('sso:account:access', 'x:y')
        assert decide(target, SSO).source is Source.SCOPES

    def test_with_new_profile_reads_the_peers_for_the_new_profile(self, files):
        session = session_for(
            files,
            config_text()
            + '[profile admin]\ncredential_daemon = login.admin\n',
        )
        target = read_target(
            session, None, {}, SSO, sso_session='acme', adds_profile=True
        )
        assert target.sso.session_profiles.eligible == ('dev',)
        new = with_new_profile(
            target,
            session.full_config,
            'admin',
            {
                'sso_session': 'acme',
                'sso_account_id': '222222222222',
                'sso_role_name': 'Admin',
            },
        )
        assert new.profile == 'admin'
        assert new.sso.session_profiles.eligible == ('dev', 'admin')
        assert new.sso.session_profiles.signer_replaces == 'login.admin'
        assert not new.sso.session_profiles.adds_profile
        assert (
            replace(
                new,
                profile=None,
                sso=replace(
                    new.sso, session_profiles=target.sso.session_profiles
                ),
            )
            == target
        )

    def test_with_new_profile_on_a_session_not_written_yet(self, files):
        # dev's SSO check reads acme as the command will write it.
        session = session_for(
            files, '[profile dev]\ncredential_daemon = login.dev\n'
        )
        target = read_target(
            session,
            None,
            {},
            SSO,
            sso_session='acme',
            adds_profile=True,
            session_config={
                'sso_start_url': 'https://acme.awsapps.com/start',
                'sso_region': 'us-east-1',
            },
        )
        new = with_new_profile(target, session.full_config, 'dev', ON_ACME)
        assert new.sso.session_profiles.eligible == ('dev',)
        assert new.sso.session_profiles.signer_replaces == 'login.dev'
        assert new.sso.broken_signer is None

    def test_a_session_not_written_yet_keeps_its_profiles_in_the_daemon(
        self, files
    ):
        session = session_for(
            files,
            '[profile dev]\nsso_session = acme\n'
            'sso_account_id = 111111111111\nsso_role_name = Dev\n'
            'credential_daemon = sso.acme\n',
        )
        target = read_target(
            session,
            None,
            {},
            SSO,
            sso_session='acme',
            adds_profile=True,
            session_config={
                'sso_start_url': 'https://acme.awsapps.com/start',
                'sso_region': 'us-east-1',
            },
        )
        assert target.sso.session_profiles.in_daemon == ('dev',)
        assert decide(target, SSO).source is Source.PROFILE
        new = with_new_profile(target, session.full_config, 'prod', ON_ACME)
        assert new.sso.session_profiles.in_daemon == ('dev',)

    def test_with_new_profile_gives_a_role_arn_profile_no_pointer(self, files):
        session = session_for(files, config_text())
        target = read_target(
            session, None, {}, SSO, sso_session='acme', adds_profile=True
        )
        new = with_new_profile(
            target,
            session.full_config,
            'ra',
            {'sso_session': 'acme', 'role_arn': 'arn:aws:iam::1:role/R'},
        )
        assert new.sso.session_profiles.eligible == ('dev',)


class TestStartUrlGroup:

    URL = 'https://acme.awsapps.com/start'

    def test_its_attributes(self):
        group = StartUrlGroup(self.URL)
        assert (
            group.cache_key()
            == hashlib.sha1(self.URL.encode('utf-8')).hexdigest()
        )
        assert group.credential_name() == (
            'sso.acme.awsapps.com-start-66ae158b'
        )
        assert group.label() == f'the SSO sign-in for {self.URL}'
        assert group.answer_section('old') == Section(
            SectionKind.PROFILE, 'old'
        )
        assert group.members_hold_answer
        assert group.device_code_only
        assert group.session_name is None

    @pytest.mark.parametrize(
        'url, name',
        [
            ('http://acme.awsapps.com/start', 'sso.acme.awsapps.com-start-'),
            (
                'https://acme.awsapps.com/start/',
                'sso.acme.awsapps.com-start--',
            ),
            ('https://' + 'a' * 80 + '.com', 'sso.' + 'a' * 51 + '-'),
        ],
    )
    def test_names(self, url, name):
        made = StartUrlGroup(url).credential_name()
        assert made.startswith(name)
        assert len(made) <= 64
        assert made != StartUrlGroup(self.URL).credential_name()

    def test_a_session_and_a_legacy_group_on_one_url_are_two(self):
        assert StartUrlGroup(self.URL) != SessionGroup(self.URL)

    def test_peers_and_what_each_member_says(self):
        profiles = {
            'old': {**LEGACY, 'credential_storage': 'daemon'},
            'old2': {
                **LEGACY,
                'sso_account_id': '222222222222',
                'credential_storage': 'deamon',
            },
            'other': {**LEGACY, 'sso_start_url': self.URL + '/'},
            'tok': {'sso_start_url': self.URL, 'sso_region': 'us-east-1'},
            'dev': acme_profile(),
        }
        session_profiles = sso_session_profiles(
            loaded(profiles), StartUrlGroup(self.URL), 'old'
        )
        assert session_profiles.eligible == ('old', 'old2')
        assert session_profiles.token_readers == ('tok',)
        assert StartUrlGroup(self.URL).credential_name() == (
            'sso.acme.awsapps.com-start-66ae158b'
        )
        assert [
            (name, setting.raw, setting.storage)
            for name, setting in session_profiles.member_storage
        ] == [
            ('old', 'daemon', Storage.DAEMON),
            ('old2', 'deamon', None),
            ('tok', None, None),
        ]

    def test_a_signers_answer_is_its_own(self, files):
        session = session_for(
            files,
            '[profile old]\nsso_start_url = https://acme.awsapps.com/start\n'
            'sso_region = us-west-2\nsso_account_id = 111111111111\n'
            'sso_role_name = Dev\ncredential_storage = file\n',
        )
        target = read_target(session, 'old', {}, SSO)
        assert target.sso.group == StartUrlGroup(self.URL)
        assert target.answer_section == Section(SectionKind.PROFILE, 'old')
        assert target.saved_raw == 'file'
        assert target.sso.ignored_profile_raw is None
        assert target.sso.extra_scopes == ()
        assert (
            target.sso.start_url,
            target.sso.region,
            target.sso.registration_scopes,
        ) == (self.URL, 'us-west-2', None)
        assert decide(target, SSO).source is Source.SAVED

    def test_configures_first_target(self, files):
        session = session_for(
            files,
            '[profile old]\nsso_start_url = https://acme.awsapps.com/start\n'
            'sso_region = us-east-1\nsso_account_id = 111111111111\n'
            'sso_role_name = Dev\ncredential_storage = daemon\n',
        )
        overlay = {'sso_start_url': self.URL, 'sso_region': 'us-east-1'}
        target = read_target(
            session,
            None,
            {},
            SSO,
            start_url=self.URL,
            adds_profile=True,
            session_config=overlay,
        )
        assert (target.saved_raw, target.sso.session_profiles.eligible) == (
            None,
            ('old',),
        )
        assert target.sso.region == 'us-east-1'
        target = read_target(
            session,
            'old',
            {},
            SSO,
            start_url=self.URL,
            adds_profile=True,
            session_config=overlay,
        )
        assert target.saved_raw == 'daemon'
        assert target.profile is None
        new = with_new_profile(target, session.full_config, 'new', LEGACY)
        assert new.answer_section == Section(SectionKind.PROFILE, 'new')
        assert new.sso.session_profiles.eligible == ('old', 'new')


@pytest.mark.parametrize(
    'sso, source',
    [
        ({'extra_scopes': ('codewhisperer:x',)}, Source.SCOPES),
        (
            {'session_profiles': SSOSessionProfiles(token_readers=('ci',))},
            Source.TOKEN_READER,
        ),
        ({}, None),
    ],
)
def test_the_rules_that_force_files_say_so(sso, source):
    facts = SSOFacts(
        group=SessionGroup('acme'),
        session_profiles=sso.get(
            'session_profiles', SSOSessionProfiles(eligible=('dev',))
        ),
        extra_scopes=sso.get('extra_scopes', ()),
    )
    target = st.StorageTarget(
        profile='dev',
        answer_section=ACME,
        env_raw='daemon',
        saved_raw=None,
        where='sso-session "acme"',
        own_key=False,
        sso=facts,
    )
    assert decide(target, SSO).forced_by is source
