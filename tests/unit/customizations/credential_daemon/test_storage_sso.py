# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import hashlib
import os
from dataclasses import replace

import botocore.session
import pytest
from botocore.credentials import JSONFileCache
from botocore.utils import SSOTokenLoader

from awscli.customizations.credential_daemon.storage import sso_cache
from awscli.customizations.credential_daemon.storage.ask import (
    Choice,
    CredentialStorage,
)
from awscli.customizations.credential_daemon.storage.decide import decide
from awscli.customizations.credential_daemon.storage.profiles import (
    ShadowedWriteError,
    UnwritableSectionError,
    answer_section,
    config_headers,
    decide_profile,
    read_target,
    refuse_shadowed_sections,
    refuse_unwritable_sections,
    section_addressable,
    sso_group,
    sso_peers,
    with_new_profile,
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
    SsoPeers,
    StartUrlGroup,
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
        # A legacy profile, with sso_start_url and no sso_session: the
        # profiles on that start URL, as written.
        (LEGACY, StartUrlGroup('https://acme.awsapps.com/start')),
        ({**LEGACY, 'sso_start_url': ' '}, None),
        ({**LEGACY, 'sso_session': ''}, None),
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
        # The signer replaces login.dev with the session's credential, so
        # it's a reader: asked, not NO_PEERS.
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
    # The group decides an SSO sign-in through a role chain: the role reads
    # dev's credentials. The profile itself never gets a pointer.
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
    assert decision.target.peers.eligible == ('dev',)


# The session's answer is its group's, not ci's: neither daemon nor a typo
# there refuses ci, as they would in [profile ci] for aws login.
@pytest.mark.parametrize('value', ['daemon', 'deamon'])
def test_a_token_only_signer_keeps_files(files, value):
    # [profile ci] reads the session's access token from the files, so
    # its sign-in keeps refreshing them, whatever the session says.
    session = session_for(
        files,
        DEV_ON_ACME
        + 'credential_daemon = sso.acme\n'
        + '[profile ci]\nsso_session = acme\n'
        + ACME_SECTION
        + f'credential_storage = {value}\n',
    )
    # aws sso login --profile ci gets the token reader's row, as a sign-in
    # through dev does; aws login --profile ci its own.
    for mode, source in (
        (SSO, Source.TOKEN_READER),
        (SESSION, Source.SSO_WITHOUT_ROLE),
    ):
        decision = decide_profile(session, 'ci', {}, mode)
        assert (decision.storage, decision.source) == (Storage.FILE, source)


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


# [sso-session acme] as the session loads it, for the pointer reader's
# SSO check.
ACME_CONFIG = {
    'sso_start_url': 'https://acme.awsapps.com/start',
    'sso_region': 'us-east-1',
}


def loaded(profiles):
    # The full config sso_peers reads: these profiles, and acme.
    return {'profiles': profiles, 'sso_sessions': {'acme': ACME_CONFIG}}


def acme_profile(**keys):
    return {**ON_ACME, **keys}


ADMIN = {
    'sso_session': 'acme',
    'role_arn': 'arn:aws:iam::222222222222:role/Admin',
    'source_profile': 'dev',
}

# The peers of [sso-session acme]: (profiles, signer) -> SsoPeers fields.
PEERS = [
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
        {'eligible': ('prod',), 'other_credential': ('dev',)},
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
        {'eligible': ('prod',), 'other_credential': ('dev',)},
        id='with no signer, nothing is replaced',
    ),
    pytest.param(
        {'dev': acme_profile(), 'admin': ADMIN},
        'admin',
        {'eligible': ('dev',)},
        id='a role_arn profile is never a peer',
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
        # ci, with neither, reads the session's token itself.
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
        id='a peer whose pointer is not a name is left out quietly',
    ),
    pytest.param(
        {'dev': acme_profile(), 'prod': acme_profile()},
        None,
        {'eligible': ('dev', 'prod')},
        id='no signer',
    ),
]


@pytest.mark.parametrize('profiles, signer, fields', PEERS)
def test_sso_peers(profiles, signer, fields):
    peers = sso_peers(loaded(profiles), SessionGroup('acme'), signer)
    broken = peers.broken_signer
    if broken is not None:
        # The value as read, and the config error tools show for it.
        broken = (broken[0], broken[1].text)
        assert peers.broken_signer[1].message
    # member_storage has its own test.
    assert replace(peers, broken_signer=broken, member_storage=()) == SsoPeers(
        credential_name='sso.acme', **fields
    )


def test_a_peer_the_provider_refuses_is_left_out():
    # Tools refuse a profile whose sso-session isn't in the config, so its
    # pointer names nothing: the signer gets the note, as for my keys.
    config = {
        'profiles': {'dev': acme_profile(credential_daemon='sso.acme')},
        'sso_sessions': {},
    }
    peers = sso_peers(config, SessionGroup('acme'), 'dev')
    assert peers.eligible == ()
    assert peers.broken_signer[0] == 'dev'
    assert 'does not exist' in peers.broken_signer[1].message


def test_read_target_fills_the_peers(files):
    session = session_for(
        files,
        config_text() + '[profile prod]\nsso_session = acme\n'
        'sso_account_id = 222222222222\nsso_role_name = Admin\n',
    )
    target = read_target(session, 'dev', {}, SSO)
    assert target.peers == SsoPeers(
        eligible=('dev', 'prod'),
        credential_name='sso.acme',
        member_storage=(('dev', None), ('prod', None)),
    )


def test_read_target_has_no_peers_outside_a_group(files):
    session = session_for(files, '[profile dev]\nregion = us-west-2\n')
    assert read_target(session, 'dev', {}, SSO).peers is None


def test_another_profile_in_the_daemon_decides_for_the_group(files):
    # prod has no pointer of its own; dev's decides for the whole session.
    # aws login on prod decides on prod alone, as before.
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


def test_a_pointer_to_another_credential_doesnt_decide(files):
    # dev names login.dev, not the group's credential, so it doesn't put
    # the session in the credential daemon: the session is still asked.
    # Signing in through dev replaces login.dev (signer_replaces); through
    # prod, dev keeps its pointer (other_credential).
    session = session_for(
        files,
        config_text(dev='credential_daemon = login.dev\n')
        + '[profile prod]\nsso_session = acme\n'
        'sso_account_id = 222222222222\nsso_role_name = Admin\n',
    )
    decision = decide_profile(session, 'dev', {}, SSO)
    assert (decision.storage, decision.source) == (None, None)
    assert decision.target.peers.signer_replaces == 'login.dev'
    assert decision.target.peers.eligible == ('dev', 'prod')
    decision = decide_profile(session, 'prod', {}, SSO)
    assert (decision.storage, decision.source) == (None, None)
    assert decision.target.peers.other_credential == ('dev',)
    assert decision.target.peers.eligible == ('prod',)


class TestSessionTarget:
    """aws sso login --sso-session acme: the session, with no signing
    profile."""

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
        assert target.group == SessionGroup('acme')
        assert target.answer_section == ACME
        assert target.saved_raw == 'daemon'
        assert target.peers.eligible == ('dev', 'prod')
        assert target.ignored_profile_raw is None
        assert target.own_key is False

    def test_a_session_no_profile_uses(self, files):
        session = session_for(files, ACME_SECTION)
        target = read_target(session, None, {}, SSO, sso_session='acme')
        assert target.peers.eligible == ()
        decision = decide_profile(session, None, {}, SSO, sso_session='acme')
        assert (decision.storage, decision.source) == (
            Storage.FILE,
            Source.NO_PEERS,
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
    assert read_target(session, 'dev', {}, SSO).ignored_profile_raw == ignored
    # aws login reads it as its answer, never as ignored.
    assert read_target(session, 'dev', {}, SESSION).ignored_profile_raw is None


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
        # The credentials file has profiles only: [acme] there is a profile
        # named acme, not the session.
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
        assert sso_cache.token_file_exists(SessionGroup('acme'), directory)
        assert not sso_cache.token_file_exists(
            SessionGroup('other'), directory
        )
        assert os.path.isfile(
            sso_cache.token_file(SessionGroup('acme'), directory)
        )


@pytest.mark.parametrize(
    'names, eligible',
    [
        # A "]" in the name: the writer can't find its section.
        (('dev]q', 'prod'), ('prod',)),
        # dev's header would match [profile dev]q] above it.
        (('dev]q', 'dev'), ()),
        (('dev', 'prod'), ('dev', 'prod')),
    ],
)
def test_profiles_the_writer_cant_address_are_left_out(names, eligible):
    profiles = {name: dict(ON_ACME) for name in names}
    peers = sso_peers(loaded(profiles), SessionGroup('acme'))
    assert peers.eligible == eligible


SCOPES = 'sso_registration_scopes = sso:account:access, codewhisperer:x\n'
ADMIN_ON_ACME = (
    '[profile admin]\nsso_session = acme\n'
    'role_arn = arn:aws:iam::222222222222:role/Admin\nsource_profile = x\n'
)

CI_ON_ACME = '[profile ci]\nsso_session = acme\n'

# Sessions that stay on files: (config, environment) -> (storage, source).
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
        (Storage.FILE, Source.NO_PEERS),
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
    assert read_target(session, 'dev', {}, SSO).extra_scopes == (
        'codewhisperer:x',
    )
    assert read_target(session, 'dev', {}, SESSION).extra_scopes == ()


@pytest.mark.parametrize('mode', [SESSION, KEYS])
def test_other_commands_ignore_scopes_and_peers(files, mode):
    session = session_for(files, ADMIN_ON_ACME + ACME_SECTION + SCOPES)
    decision = decide_profile(session, 'admin', {}, mode)
    assert decision.source not in (Source.SCOPES, Source.NO_PEERS)


def test_a_token_only_signer_on_a_scopes_session_gets_the_scopes_row(files):
    # The session's rows come first for an SSO sign-in, so the scopes
    # decide, and the variable's daemon isn't refused.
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
    assert decision.target.extra_scopes == ('codewhisperer:x',)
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
    peers = read_target(session, 'dev', {}, SSO).peers
    # In file order, whatever their pointer says; not admin (role_arn),
    # not other's.
    assert peers.token_readers == ('ci', 'ci2')
    assert peers.eligible == ('dev',)


def test_a_token_reader_decides_for_a_session_target(files):
    session = session_for(files, config_text() + CI_ON_ACME)
    decision = decide_profile(session, None, {}, SSO, sso_session='acme')
    assert decision.source is Source.TOKEN_READER


def test_the_token_reader_signing_in_gets_the_token_reader_row(files):
    # aws sso login --profile ci: the session follows its token reader
    # whichever profile signs in, so it's files, the saved daemon is
    # rewritten, and the variable's daemon isn't refused.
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
    peers = read_target(session, 'ci', {}, SSO).peers
    assert peers.token_readers == ('ci',)
    assert peers.broken_signer[0] == 'ci'
    assert peers.broken_signer[1].text == 'my keys'
    # Only the signer's.
    assert read_target(session, 'dev', {}, SSO).peers.broken_signer is None


def test_a_profile_with_only_a_role_reads_no_token(files):
    session = session_for(
        files,
        config_text() + '[profile half]\nsso_session = acme\n'
        'sso_role_name = Dev\n',
    )
    assert read_target(session, 'dev', {}, SSO).peers.token_readers == ()


@pytest.mark.parametrize('mode', [SESSION, KEYS])
def test_other_commands_ignore_token_readers(files, mode):
    session = session_for(files, config_text() + CI_ON_ACME)
    decision = decide_profile(session, 'dev', {}, mode)
    assert decision.source is not Source.TOKEN_READER


def test_the_targets_session_settings(files):
    session = session_for(
        files,
        config_text(acme='sso_registration_scopes = sso:account:access, x\n'),
    )
    target = read_target(session, 'dev', {}, SSO)
    assert target.sso_start_url == 'https://acme.awsapps.com/start'
    assert target.sso_region == 'us-east-1'
    assert target.registration_scopes == ('sso:account:access', 'x')
    # No key: None, as upstream names that registration.
    session = session_for(files, config_text())
    assert read_target(session, 'dev', {}, SSO).registration_scopes is None
    assert read_target(session, 'dev', {}, SESSION).sso_start_url is None
    target = read_target(session, None, {}, SSO, sso_session='acme')
    assert target.sso_region == 'us-east-1'


def test_profiles_left_on_files(files):
    profiles = {
        'dev]q': dict(ON_ACME),
        'prod]x': dict(ON_ACME, credential_daemon='sso.acme'),
        'ok': dict(ON_ACME),
    }
    peers = sso_peers(loaded(profiles), SessionGroup('acme'))
    # Only the one still reading the token file; one with a pointer reads
    # the credential daemon.
    assert peers.kept_on_files == ('dev]q',)
    assert peers.eligible == ('ok',)


class TestAddsProfile:
    """aws configure sso: decided for the session before the profile it
    adds has a name, then read again for that profile."""

    ROLE_ARN_ONLY = (
        '[profile ra]\nsso_session = acme\n'
        'role_arn = arn:aws:iam::1:role/R\nsource_profile = x\n'
    )

    def test_a_session_with_no_reader_is_asked(self, files):
        session = session_for(files, self.ROLE_ARN_ONLY + ACME_SECTION)
        for adds_profile, expected in [
            (False, (Storage.FILE, Source.NO_PEERS)),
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
            assert decision.target.peers.adds_profile is adds_profile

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
        assert target.extra_scopes == ('x:y',)
        assert target.sso_start_url == 'https://acme.awsapps.com/start'
        assert target.registration_scopes == ('sso:account:access', 'x:y')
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
        assert target.peers.eligible == ('dev',)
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
        assert new.peers.eligible == ('dev', 'admin')
        assert new.peers.signer_replaces == 'login.admin'
        assert not new.peers.adds_profile
        # Every other fact is the first target's.
        assert replace(new, profile=None, peers=target.peers) == target

    def test_with_new_profile_on_a_session_not_written_yet(self, files):
        # aws configure sso --profile dev entering a new acme, where dev
        # has credential_daemon = login.dev: the reader's SSO check reads
        # acme as the command will write it.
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
        assert new.peers.eligible == ('dev',)
        assert new.peers.signer_replaces == 'login.dev'
        assert new.peers.broken_signer is None

    def test_a_session_not_written_yet_keeps_its_peers_in_the_daemon(
        self, files
    ):
        # dev already points at sso.acme, and aws configure sso writes acme
        # again: before the browser, dev counts as in the daemon, as it
        # does once the new profile has a name.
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
        assert target.peers.in_daemon == ('dev',)
        assert decide(target, SSO).source is Source.PROFILE
        new = with_new_profile(target, session.full_config, 'prod', ON_ACME)
        assert new.peers.in_daemon == ('dev',)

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
        assert new.peers.eligible == ('dev',)


class TestStartUrlGroup:
    """Legacy profiles: sso_start_url and no sso_session."""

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
            # The scheme and a trailing slash count, as for the token file.
            ('http://acme.awsapps.com/start', 'sso.acme.awsapps.com-start-'),
            (
                'https://acme.awsapps.com/start/',
                'sso.acme.awsapps.com-start--',
            ),
            # Cut to fit, with the hash kept.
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
        peers = sso_peers(loaded(profiles), StartUrlGroup(self.URL), 'old')
        assert peers.eligible == ('old', 'old2')
        assert peers.token_readers == ('tok',)
        assert peers.credential_name == 'sso.acme.awsapps.com-start-66ae158b'
        assert peers.member_storage == (
            ('old', 'daemon'),
            ('old2', 'deamon'),
            ('tok', None),
        )

    def test_a_signers_answer_is_its_own(self, files):
        session = session_for(
            files,
            '[profile old]\nsso_start_url = https://acme.awsapps.com/start\n'
            'sso_region = us-west-2\nsso_account_id = 111111111111\n'
            'sso_role_name = Dev\ncredential_storage = file\n',
        )
        target = read_target(session, 'old', {}, SSO)
        assert target.group == StartUrlGroup(self.URL)
        assert target.answer_section == Section(SectionKind.PROFILE, 'old')
        assert target.saved_raw == 'file'
        assert target.ignored_profile_raw is None
        assert target.extra_scopes == ()
        assert (
            target.sso_start_url,
            target.sso_region,
            target.registration_scopes,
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
        # Without --profile, nothing is saved for the profile being added.
        target = read_target(
            session,
            None,
            {},
            SSO,
            start_url=self.URL,
            adds_profile=True,
            session_config=overlay,
        )
        assert (target.saved_raw, target.peers.eligible) == (None, ('old',))
        assert target.sso_region == 'us-east-1'
        # With --profile old, old's answer.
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
        assert new.peers.eligible == ('old', 'new')


def headers_of(files, text):
    session = session_for(files, text)
    return session, config_headers(session)


@pytest.mark.parametrize(
    'text, kind, name, expected',
    [
        ('[profile dev]\nregion = x\n', SectionKind.PROFILE, 'dev', True),
        ('[default]\n', SectionKind.PROFILE, 'default', True),
        # Not in the config file: the writer adds it, and nothing else is
        # read as it.
        ('[profile other]\n', SectionKind.PROFILE, 'new', True),
        ("[profile 'a b']\n", SectionKind.PROFILE, 'a b', True),
        ('[sso-session acme]\n', SectionKind.SSO_SESSION, 'acme', True),
        # Read as dev, but the writer would add [profile dev], which then
        # replaces it.
        ('[profile dev ]\n', SectionKind.PROFILE, 'dev', False),
        ('[profile  dev]\n', SectionKind.PROFILE, 'dev', False),
        ('[profile "a b"]\n', SectionKind.PROFILE, 'a b', False),
        ('[profile default]\n', SectionKind.PROFILE, 'default', False),
        (
            '[sso-session "acme corp"]\n',
            SectionKind.SSO_SESSION,
            'acme corp',
            False,
        ),
        # The writer finds [profile dev] in [profile dev]q].
        (
            '[profile dev]q]\n[profile dev]\n',
            SectionKind.PROFILE,
            'dev',
            False,
        ),
        ('[profile dev]q]\n', SectionKind.PROFILE, 'dev]q', False),
        # Two headers read as dev.
        ('[profile dev]\n[profile dev]\n', SectionKind.PROFILE, 'dev', False),
        (
            '[default]\n[profile default]\n',
            SectionKind.PROFILE,
            'default',
            False,
        ),
        # A comment isn't a header.
        (
            '# [profile dev ]\n[profile dev]\n',
            SectionKind.PROFILE,
            'dev',
            True,
        ),
    ],
)
def test_section_addressable(files, text, kind, name, expected):
    _, headers = headers_of(files, text)
    assert section_addressable(kind, name, headers) is expected


def test_a_peer_the_writer_cant_address_is_left_out(files):
    session = session_for(
        files,
        DEV_ON_ACME + '[profile prod ]\nsso_session = acme\n'
        'sso_account_id = 222222222222\nsso_role_name = Admin\n'
        + ACME_SECTION,
    )
    peers = read_target(session, 'dev', {}, SSO).peers
    assert peers.eligible == ('dev',)
    assert peers.kept_on_files == ('prod',)
    assert [name for name, _ in peers.member_storage] == ['dev']


def test_an_unwritable_section_is_refused_with_its_fix(files):
    session, _ = headers_of(files, '[profile "a b"]\n[profile x]q]\n')
    with pytest.raises(UnwritableSectionError) as e:
        refuse_unwritable_sections(
            session, [Section(SectionKind.PROFILE, 'a b')]
        )
    assert "Write its section header as [profile 'a b']" in str(e.value)
    with pytest.raises(UnwritableSectionError) as e:
        refuse_unwritable_sections(
            session, [Section(SectionKind.PROFILE, 'x]q')]
        )
    assert 'Rename it' in str(e.value)
