# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import os
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from botocore.credentials import CredentialDaemonProvider
from botocore.exceptions import (
    BotoCoreError,
    InvalidConfigError,
    PartialCredentialsError,
)

from awscli.customizations.configure.credential_daemon_keys import TypedKeys
from awscli.customizations.configure.credential_daemon_mfa import (
    CredentialDaemonMFALogin,
)
from awscli.customizations.configure.credential_daemon_sso import (
    credential_daemon_with_pair,
)
from awscli.customizations.configure.writer import (
    ConfigFileWriter,
    OptionsNotRemovedError,
)
from awscli.customizations.credential_daemon.keys import (
    actions,
    apply,
    deletion,
    profile_keys,
)
from awscli.customizations.credential_daemon.keys.typed import (
    Typed,
    TypedKind,
)
from awscli.customizations.credential_daemon.secure_credentials import (
    eligibility,
)
from awscli.customizations.credential_daemon.sessions import profiles_naming
from awscli.customizations.credential_daemon.storage.lines import keys_where
from awscli.customizations.credential_daemon.storage.profiles import (
    ShadowedWriteError,
    config_sections,
    credential_daemon_name,
    credentials_file_profile,
    profiles_naming_in_use,
    refuse_shadowed_write,
    session_writable,
    sso_group,
    sso_session_profiles,
)
from awscli.customizations.credential_daemon.storage.values import (
    ConfigSection,
    ConfigSectionKind,
    CredentialLocation,
    SessionGroup,
)
from awscli.customizations.login.credential_daemon import (
    SessionMove,
    _config_file_profile,
)
from awscli.customizations.login.login import LoginCommand
from awscli.customizations.sso.storage_flow import SSOStorageFlow
from tests import mock
from tests.functional.credential_daemon.config_edge_inputs import (
    EDGE_INPUTS,
    PROFILE,
    SSO_SESSION,
    EdgeFiles,
    Failed,
    answered_daemon_fetch,
    botocore_credentials_section,
    botocore_header,
    botocore_raw,
    botocore_resolves,
    botocore_section,
    cases_with,
    edge_ids,
    outcome,
)
from tests.utils.credential_daemon.skips import HEADER_ENDS_AT_FIRST_BRACKET

KINDS = {
    PROFILE: ConfigSectionKind.PROFILE,
    SSO_SESSION: ConfigSectionKind.SSO_SESSION,
}

# Whether configparser ends a header at its last "]" (Python 3.10+), so
# botocore reads [profile dev]x] as profile 'dev]x'.
HEADER_TO_LAST_BRACKET = not HEADER_ENDS_AT_FIRST_BRACKET

# Writer/reader mismatches that upstream aws configure has too: fixed in
# the files writer on v2, not here.
_WRITER_FIRST_BRACKET = (
    "the writer finds a header by its text up to the first ']', so it "
    "edits [profile dev]x] for dev, or appends a second [profile dev]x] "
    'that makes the file unreadable (upstream writer issue)'
)
_WRITER_FIRST_OF_TWO = (
    'with [profile "dev"] before [profile dev], the writer edits the '
    'first (it also matches the quoted form), botocore reads the last '
    '(upstream writer issue)'
)
_WRITER_INDENTED_HEADER = (
    'the writer stops at an indented [header] line, which botocore reads '
    'as part of the value above, so that text moves to the new key'
)
_TILDE_ONLY = (
    'the path is expanded for ~ only; botocore expands $VAR first, so '
    'this reads or writes a literal $EDGE_DIR path (#11020)'
)
_CANONICAL_HEADER = (
    'the write goes to the header the command builds, not the one in the '
    "file, so the value lands where botocore doesn't read it (upstream "
    'writer issue, #11021/#11023)'
)
_OTHER_SOURCE_FIRST = (
    'credential_process or login_session counts as another source, but '
    'botocore reads keys in ~/.aws/credentials before both, so it uses the '
    'keys; aws configure keeps them in the files and asks nothing'
)
_UNQUOTED_HEADER = (
    "the write adds [profile it's] or [profile \"dev\"], quoting only "
    "whitespace; botocore can't parse the first and reads the second as "
    "dev, so the value lands in an existing dev's section (upstream writer "
    'issue: aws configure set builds the same header)'
)
_KEYS_STORE_UNQUOTED_HEADER = (
    _UNQUOTED_HEADER + '; secure-credentials refuses these names '
    '(SECTION_UNREADABLE), but aws configure stores the keys and writes the '
    'daemon setting there (not fixed here)'
)

# (site, shape, name): a difference from botocore, not fixed here. The
# test xfails while it differs, and fails once it matches.
DIVERGES = {
    ('sso_flow_write', 'quoted-decoy-first', 'dev'): _WRITER_FIRST_OF_TWO,
    ('sso_flow_write', 'indented-header', 'dev'): _WRITER_INDENTED_HEADER,
    ('keys_store', 'indented-header', 'dev'): _WRITER_INDENTED_HEADER,
    ('sso_flow_write', 'paths-with-env-var', 'dev'): _TILDE_ONLY,
    (
        'sso_flow_write',
        'paths-with-env-var-daemon-setting-in-credentials',
        'dev',
    ): _TILDE_ONLY,
    ('credentials_file_profile', 'paths-with-env-var', 'dev'): _TILDE_ONLY,
    (
        'credentials_file_profile',
        'paths-with-env-var-daemon-setting-in-credentials',
        'dev',
    ): _TILDE_ONLY,
    ('other_source', 'keys-and-credential-process-in-credentials', 'dev'): (
        _OTHER_SOURCE_FIRST
    ),
    ('other_source', 'keys-and-login-session', 'dev'): _OTHER_SOURCE_FIRST,
}
# Names only ~/.aws/credentials has, which the config file's header for
# them can't name.
_UNQUOTED_NAMES = (
    ('quote-in-name-keys-in-credentials', "it's"),
    ('quoted-name-keys-in-credentials', '"dev"'),
)
DIVERGES.update(
    {
        (site, shape, name): _UNQUOTED_HEADER
        for site in ('sso_flow_write', 'sso_flow_own_write', 'login_write')
        for shape, name in _UNQUOTED_NAMES
    }
)
DIVERGES.update(
    {
        ('keys_store', shape, name): _KEYS_STORE_UNQUOTED_HEADER
        for shape, name in _UNQUOTED_NAMES
    }
)
# aws configure sso's own profile and sso-session, and aws login's
# profile, are written to the header the command builds, as upstream does.
_CANONICAL_SHAPES = (
    ('profile-default', 'default'),
    ('default-then-profile-default', 'default'),
    ('double-space', 'dev'),
    ('tab', 'dev'),
    ('space-before-bracket', 'dev'),
    ('profiles-prefix', 'dev'),
    ('keys-in-default-only-profile-default', 'default'),
    ('keys-in-default-before-profile-default', 'default'),
    ('keys-in-profile-default-after-default', 'default'),
    ('keys-hidden-by-two-space-header', 'dev'),
    ('keys-hidden-by-quoted-header', 'dev'),
    ('two-sections-keys-in-credentials', 'default'),
    ('lone-key-id-in-hidden-section', 'dev'),
    ('lone-secret-in-hidden-section', 'dev'),
    ('daemon-setting-in-profile-default-only', 'default'),
    ('daemon-setting-in-two-space-header', 'dev'),
    ('login-session-in-profile-default', 'default'),
    ('login-session-in-two-space-header', 'dev'),
)
DIVERGES.update(
    {
        ('login_session_removal', shape, name): _CANONICAL_HEADER
        for shape, name in _CANONICAL_SHAPES[-2:]
    }
)
for _site in ('sso_flow_own_write', 'login_write'):
    DIVERGES.update(
        {
            (_site, shape, name): _CANONICAL_HEADER
            for shape, name in _CANONICAL_SHAPES
        }
    )
    DIVERGES.update(
        {
            (_site, 'quoted-decoy-first', 'dev'): _WRITER_FIRST_OF_TWO,
            (_site, 'indented-header', 'dev'): _WRITER_INDENTED_HEADER,
            (_site, 'paths-with-env-var', 'dev'): _TILDE_ONLY,
            (
                _site,
                'paths-with-env-var-daemon-setting-in-credentials',
                'dev',
            ): _TILDE_ONLY,
        }
    )
DIVERGES.update(
    {
        ('sso_flow_own_write', 'double-quoted-name', 'my p'): (
            _CANONICAL_HEADER
        ),
        ('sso_flow_own_write', 'sso-session-double-quoted', 'my s'): (
            _CANONICAL_HEADER
        ),
        ('sso_flow_own_write', 'sso-session-double-space', 'acme'): (
            _CANONICAL_HEADER
        ),
        # A new [sso-session acme]x] that the writer can't find again.
        ('sso_flow_own_write', 'sso-session-name-with-bracket', 'acme]x'): (
            _WRITER_FIRST_BRACKET
        ),
        # aws login writes [profile my p], which botocore doesn't read.
        ('login_write', 'single-quoted-name', 'my p'): _CANONICAL_HEADER,
        # Names only the credentials file has: aws login writes [profile
        # profile dev] and [profile  dev ] to the config file.
        ('login_write', 'credentials-profile-prefix', 'profile dev'): (
            _CANONICAL_HEADER
        ),
        ('login_write', 'credentials-spaces-in-header', ' dev '): (
            _CANONICAL_HEADER
        ),
        (
            'keys_move_back',
            'paths-with-env-var-daemon-setting-in-credentials',
            'dev',
        ): (
            _TILDE_ONLY
            + "; the credentials file's daemon setting isn't seen, so aws configure "
            "doesn't refuse first, and it exits 1 when the daemon setting stays"
        ),
    }
)
if HEADER_TO_LAST_BRACKET:
    DIVERGES.update(
        {
            (site, shape, name): _WRITER_FIRST_BRACKET
            for site in ('sso_flow_own_write', 'login_write')
            for shape, name in (
                ('bracket-in-name', 'dev'),
                ('bracket-decoy-first', 'dev'),
                ('daemon-setting-in-decoy-section', 'dev'),
                ('sso-member-name-with-bracket', 'dev]x'),
            )
        }
    )
    DIVERGES[
        ('sso_flow_own_write', 'sso-session-bracket-decoy-first', 'acme')
    ] = _WRITER_FIRST_BRACKET
    # The pair is written by upstream's writer, as the files sign-in does.
    for _shape in ('bracket-in-name', 'sso-member-name-with-bracket'):
        DIVERGES[('sso_files_refusal', _shape, 'dev]x')] = (
            _WRITER_FIRST_BRACKET
        )
    DIVERGES[
        ('sso_flow_own_write', 'sso-session-bracket-decoy-first', 'acme]x')
    ] = _WRITER_FIRST_BRACKET
    DIVERGES.update(
        {
            (site, shape, name): _WRITER_FIRST_BRACKET
            for site, shape, name in (
                ('sso_flow_write', 'bracket-in-name', 'dev'),
                ('sso_flow_write', 'bracket-decoy-first', 'dev'),
                ('sso_flow_write', 'daemon-setting-in-decoy-section', 'dev'),
                ('sso_flow_write', 'sso-session-bracket-decoy-first', 'acme'),
                ('keys_store', 'bracket-in-name', 'dev]x'),
                ('keys_store', 'bracket-in-name', 'dev'),
                ('login_write', 'bracket-in-name', 'dev]x'),
                ('sso_flow_own_write', 'bracket-in-name', 'dev]x'),
                ('keys_store', 'bracket-decoy-first', 'dev'),
                ('keys_store', 'daemon-setting-in-decoy-section', 'dev'),
            )
        }
    )

# (site, shape, name): (why the site differs from botocore on purpose,
# the answer it gives instead). The test fails if botocore agrees.
DELIBERATE = {
    (
        'sso_group_members',
        'sso-group-members',
        "SessionGroup(name='acme')",
    ): (
        "The daemon refuses an account ID that isn't 12 digits, so the "
        'sign-in skips badaccount.',
        ['dev', 'my p'],
    ),
    ('keys_move_back', 'daemon-setting-upper-case-key', 'dev'): (
        'The writer matches names with case, so CREDENTIAL_DAEMON stays; '
        'aws configure reads the files again and says to remove the line.',
        {
            'credential_daemon': 'keys.dev',
            'aws_access_key_id': 'AKIANEW',
            'aws_secret_access_key': 'newsecret',
        },
    ),
}
_TWO_SECTIONS = (
    'Two config sections for the profile: the session reads only the last, '
    'so the command refuses (TWO_SECTIONS) rather than move or remove keys '
    'from a section the customer may not mean.',
    (('refused', 'two-sections'), None),
)
DELIBERATE.update(
    {
        ('secure_credentials_eligibility', shape, name): _TWO_SECTIONS
        for shape, name in (
            ('keys-in-default-before-profile-default', 'default'),
            ('keys-hidden-by-two-space-header', 'dev'),
            ('keys-hidden-by-quoted-header', 'dev'),
            ('lone-key-id-in-hidden-section', 'dev'),
            ('lone-secret-in-hidden-section', 'dev'),
        )
    }
)
DELIBERATE.update(
    {
        (
            'secure_credentials_eligibility',
            'keys-in-profile-default-after-default',
            'default',
        ): (
            _TWO_SECTIONS[0] + ' The pair has no one section to remove it '
            'from, so it is uneditable.',
            (('refused', 'two-sections'), False),
        ),
        (
            'secure_credentials_eligibility',
            'two-sections-keys-in-credentials',
            'default',
        ): (
            _TWO_SECTIONS[0] + " botocore takes the credentials file's "
            'pair, but the daemon setting would go to one of the two.',
            (('refused', 'two-sections'), True),
        ),
        ('secure_credentials_eligibility', 'secret-in-both-files', 'dev'): (
            'botocore skips secrets with no key ID; the command names the '
            "credentials file's section, which botocore reads first "
            '(HALF_PAIR).',
            (
                (
                    'partial',
                    keys_where(profile_keys.CREDENTIALS_FILE, 'dev'),
                    profile_keys.ACCESS_KEY_ID_KEY,
                ),
                None,
            ),
        ),
        ('secure_credentials_eligibility', 'key-id-and-secret-split', 'dev'): (
            'botocore stops at the key ID without its secret; the command '
            'names every section with a piece (SPLIT_PAIR).',
            (('refused', 'split-pair'), None),
        ),
        (
            'secure_credentials_eligibility',
            'secret-only-in-credentials',
            'dev',
        ): (
            'botocore skips a secret with no key ID; the command names it, '
            'so the customer fixes the half pair (HALF_PAIR).',
            (
                (
                    'partial',
                    keys_where(profile_keys.CREDENTIALS_FILE, 'dev'),
                    profile_keys.ACCESS_KEY_ID_KEY,
                ),
                None,
            ),
        ),
        ('secure_credentials_eligibility', 'nested-key-id', 'dev'): (
            'botocore reads indented lines under an empty key as a nested '
            "section, which isn't a key; the command refuses (NOT_ONE_VALUE).",
            (('refused', 'not-one-value'), False),
        ),
        ('secure_credentials_eligibility', 'wrapped-key-id', 'dev'): (
            'botocore reads an indented line under a key ID with a value as '
            'more of that value; the command refuses rather than store a '
            'two-line key (NOT_ONE_VALUE).',
            (('refused', 'not-one-value'), False),
        ),
        ('secure_credentials_eligibility', 'wrapped-secret', 'dev'): (
            'botocore reads an indented line under a secret with a value as '
            'more of that value; the command refuses rather than store a '
            'two-line secret (NOT_ONE_VALUE).',
            (('refused', 'not-one-value'), False),
        ),
        ('secure_credentials_eligibility', 'nested-session-token', 'dev'): (
            'botocore reads the nested token as a section; the command '
            'refuses rather than store the pair without it (NOT_ONE_VALUE).',
            (('refused', 'not-one-value'), False),
        ),
        ('secure_credentials_eligibility', 'empty-secret', 'dev'): (
            'The credential daemon refuses an empty key, so the command '
            'sends nothing (EMPTY_KEY).',
            (('refused', 'empty-key'), True),
        ),
    }
)
# The files sign-in's new [profile dev] or [default] section hides the
# credential_daemon line from botocore; refusing it is the safe side.
DELIBERATE.update(
    {
        ('sso_files_refusal', shape, name): (
            'The pair goes in a new section botocore reads instead; '
            'aws configure sso refuses the credential_daemon line left in '
            'the file.',
            f'keys.{name}',
        )
        for shape, name in (
            ('daemon-setting-in-profile-default-only', 'default'),
            ('daemon-setting-in-two-space-header', 'dev'),
        )
    }
)
_FIRST_BRACKET_NEW_NAME = (
    "On Python 3.9 botocore ends a header at its first ']', so it has no "
    "profile 'dev]x'; the new [profile dev]x] header repeats [profile dev] "
    "and the config file no longer parses"
)
if not HEADER_TO_LAST_BRACKET:
    DIVERGES.update(
        {
            (
                'keys_store',
                'bracket-in-name',
                'dev]x',
            ): _FIRST_BRACKET_NEW_NAME,
            ('login_write', 'bracket-in-name', 'dev]x'): (
                _FIRST_BRACKET_NEW_NAME
            ),
            ('sso_flow_own_write', 'bracket-in-name', 'dev]x'): (
                _FIRST_BRACKET_NEW_NAME
            ),
            # The files sign-in's pair write, not the refusal.
            ('sso_files_refusal', 'bracket-in-name', 'dev]x'): (
                _FIRST_BRACKET_NEW_NAME
            ),
        }
    )
if HEADER_TO_LAST_BRACKET:
    DELIBERATE[
        (
            'sso_group_members',
            'sso-member-name-with-bracket',
            "SessionGroup(name='acme')",
        )
    ] = (
        "The writer can't find a header with ']', so the sign-in leaves "
        'dev]x on files (kept_on_files).',
        ['dev'],
    )


# (site, why, shapes): shapes that compare no name at the site.
_UNREACHED_AT = (
    (
        'key_facts',
        'the profile has another credential source, which aws configure '
        'leaves as before (the other_source site compares it)',
        (
            'keys-and-credential-process-in-config',
            'keys-and-credential-process-in-credentials',
            'keys-and-login-session',
            'keys-and-role-arn',
            'login-session-in-profile-default',
            'login-session-in-quoted-header',
            'login-session-in-two-space-header',
            'daemon-setting-and-role-arn-split',
            'daemon-setting-on-sso-profile',
            'sso-group-members',
            'sso-legacy-members',
            'sso-member-name-with-bracket',
            'sso-session-name-with-bracket',
        ),
    ),
    (
        'keys_store',
        'aws configure writes the typed keys to the files, as before',
        (
            'default-then-profile-default',
            'double-quoted-name',
            'double-space',
            'keys-hidden-by-quoted-header',
            'keys-hidden-by-two-space-header',
            'keys-in-default-before-profile-default',
            'keys-in-profile-default-after-default',
            'lone-key-id-in-hidden-section',
            'lone-secret-in-hidden-section',
            'two-sections-keys-in-credentials',
            'keys-and-credential-process-in-config',
            'keys-and-credential-process-in-credentials',
            'keys-and-login-session',
            'keys-and-role-arn',
            'login-session-in-profile-default',
            'login-session-in-quoted-header',
            'login-session-in-two-space-header',
            'daemon-setting-on-sso-profile',
            'profile-default',
            'profile-default-then-default',
            'profiles-prefix',
            'quoted-decoy-first',
            'quoted-plain-name',
            'space-before-bracket',
            'sso-group-members',
            'sso-legacy-members',
            'sso-member-name-with-bracket',
            'sso-session-name-with-bracket',
            'tab',
            'two-space-decoy-first',
        ),
    ),
    (
        'keys_store',
        'the profile already points at the daemon, so aws configure '
        'replaces that credential',
        (
            'env-keys-and-aws-profile',
            'env-keys-set',
            'paths-with-env-var-daemon-setting-in-credentials',
            'daemon-setting-in-both-files',
            'daemon-setting-in-config',
            'daemon-setting-in-credentials',
            'daemon-setting-upper-case-key',
        ),
    ),
    (
        'keys_store',
        'aws configure refuses to store the keys',
        (
            'keys-in-default-only-profile-default',
            'daemon-setting-and-role-arn-split',
            'daemon-setting-in-profile-default-only',
            'daemon-setting-in-quoted-header',
            'daemon-setting-in-two-space-header',
        ),
    ),
    (
        'keys_move_back',
        '~/.aws/credentials overrides the daemon setting, so aws configure refuses '
        'the move',
        ('daemon-setting-in-both-files', 'daemon-setting-in-credentials'),
    ),
    (
        'keys_move_back',
        'aws configure refuses to move the keys back',
        ('daemon-setting-and-role-arn-split',),
    ),
    (
        'secure_credentials_eligibility',
        'the pair goes to OTHER_SOURCE, which aws configure '
        'secure-credentials keeps as it is (the other_source site '
        'compares it)',
        (
            'keys-and-credential-process-in-config',
            'keys-and-credential-process-in-credentials',
            'keys-and-login-session',
            'keys-and-role-arn',
        ),
    ),
    (
        'sso_group_members',
        "the CLI groups no sso-session whose name has ']'",
        ('sso-session-name-with-bracket',),
    ),
    (
        'source_users',
        'botocore has no profile by that name',
        ('capital-profile', 'no-space', 'space-after-bracket'),
    ),
)
# (site, why the other shapes compare no name there, the shapes that do).
# An _UNREACHED_AT row for the same site wins over the reason here.
_ONLY_REACHED_BY = (
    (
        'key_removal',
        'aws configure removes no keys from the files',
        (
            'both-variables-one-file',
            'credentials-crlf',
            'credentials-profile-prefix',
            'credentials-spaces-in-header',
            'quote-in-name-keys-in-credentials',
            'quoted-name-keys-in-credentials',
            'empty-secret',
            'keys-and-credential-process-in-config',
            'keys-and-credential-process-in-credentials',
            'keys-and-login-session',
            'keys-and-role-arn',
            'keys-and-sso-profile-without-role',
            'keys-in-both-files',
            'keys-in-config',
            'keys-in-credentials',
            'keys-in-default-only-profile-default',
            'paths-with-env-var',
            'security-token-first',
            'session-token-first',
            'source-profile-split-across-files',
            'source-profile-users',
            'token-in-the-other-file',
        ),
    ),
    (
        'keys_move_back',
        'aws configure has no daemon setting to move back to the files',
        (
            'env-keys-and-aws-profile',
            'env-keys-set',
            'paths-with-env-var-daemon-setting-in-credentials',
            'daemon-setting-in-config',
            'daemon-setting-in-profile-default-only',
            'daemon-setting-in-quoted-header',
            'daemon-setting-in-two-space-header',
            'daemon-setting-upper-case-key',
        ),
    ),
    (
        'login_session_removal',
        'the section botocore reads has no login_session',
        (
            'keys-and-login-session',
            'login-session-in-profile-default',
            'login-session-in-quoted-header',
            'login-session-in-two-space-header',
        ),
    ),
    (
        'other_source',
        'aws configure finds no key pair in the files',
        (
            'both-variables-one-file',
            'credentials-bracket-decoy-first',
            'credentials-crlf',
            'credentials-profile-prefix',
            'credentials-spaces-in-header',
            'quote-in-name-keys-in-credentials',
            'quoted-name-keys-in-credentials',
            'keys-and-credential-process-in-config',
            'keys-and-credential-process-in-credentials',
            'keys-and-login-session',
            'keys-and-role-arn',
            'keys-and-sso-profile-without-role',
            'keys-in-both-files',
            'keys-in-config',
            'keys-in-credentials',
            'keys-in-default-only-profile-default',
            'keys-in-profile-default-after-default',
            'two-sections-keys-in-credentials',
            'nested-key-id',
            'wrapped-key-id',
            'wrapped-secret',
            'nested-session-token',
            'empty-secret',
            'paths-with-env-var',
            'security-token-first',
            'session-token-first',
            'source-profile-split-across-files',
            'source-profile-users',
            'token-in-the-other-file',
            'upper-case-key-names',
            'wrapped-token',
            'wrapped-token-after-another-setting',
            'wrapped-token-in-config',
        ),
    ),
    *(
        (
            site,
            'no profile points at a daemon credential',
            (
                'env-keys-and-aws-profile',
                'env-keys-set',
                'paths-with-env-var-daemon-setting-in-credentials',
                'daemon-setting-in-both-files',
                'daemon-setting-in-config',
                'daemon-setting-in-credentials',
                'daemon-setting-in-profile-default-only',
                'daemon-setting-in-quoted-header',
                'daemon-setting-in-two-space-header',
                'daemon-setting-on-sso-profile',
                'daemon-setting-upper-case-key',
            ),
        )
        for site in ('profiles_naming_in_use', 'profiles_naming')
    ),
    (
        'sso_group_members',
        'no profile is in an sso-session or start URL group',
        (
            'keys-and-sso-profile-without-role',
            'daemon-setting-on-sso-profile',
            'daemon-setting-on-sso-profile-without-role',
            'sso-group-members',
            'sso-legacy-members',
            'sso-member-name-with-bracket',
        ),
    ),
)
# (site, shape): why the shape compares no name at that site. The test
# skips while it compares none, and fails once it compares one.
UNREACHED = {
    (site, shape): why
    for site, why, shapes in _UNREACHED_AT
    for shape in shapes
}
# How to fix the tables once a listed (site, shape) is compared.
_FIX = dict.fromkeys(UNREACHED, 'drop it from _UNREACHED_AT')
for _site, _why, _shapes in _ONLY_REACHED_BY:
    for _case in EDGE_INPUTS:
        if _case.id not in _shapes and (_site, _case.id) not in UNREACHED:
            UNREACHED[(_site, _case.id)] = _why
            _FIX[(_site, _case.id)] = (
                f'add it to the {_site} shapes in _ONLY_REACHED_BY'
            )

# The secure-credentials read-back runs only where keys' store writes the
# daemon setting, so it compares no name where keys_store compares none.
for (_site, _shape), _why in list(UNREACHED.items()):
    if _site == 'keys_store':
        UNREACHED[('secure_credentials_reads_back', _shape)] = _why
        _FIX[('secure_credentials_reads_back', _shape)] = _FIX[(_site, _shape)]

# Shapes botocore can't read: tests that write or name profiles skip them.
UNREADABLE = {'bom', 'duplicate-header', 'duplicate-option'}
if not HEADER_TO_LAST_BRACKET:
    UNREADABLE |= {
        'bracket-decoy-first',
        'credentials-bracket-decoy-first',
        'daemon-setting-in-decoy-section',
        'sso-member-name-with-bracket',
        'sso-session-bracket-decoy-first',
    }
    # Ending [dev]x] at its first ']' repeats the [dev] header, so the
    # file doesn't parse: the write test skips, the failure is compared.
    del UNREACHED[('keys_store', 'sso-member-name-with-bracket')]
    del UNREACHED[('key_facts', 'sso-member-name-with-bracket')]
    _key = ('other_source', 'credentials-bracket-decoy-first')
    UNREACHED[_key] = "botocore can't read the repeated [dev] header"
    _FIX[_key] = 'drop it from the Python 3.9 edits to UNREACHED'

_REACHED = set()
_UNREACHED_RAN = set()
_RAN = set()


@pytest.fixture(autouse=True)
def _record_ran(request):
    _RAN.add(request.node.nodeid)


class Parity:
    """Collects one test's comparisons, so a known difference for one name
    doesn't stop the names after it from being compared."""

    def __init__(self, case, sites):
        self.case = case
        self.sites = sites
        self.checked = set()
        self.failures = []
        self.known = []

    def check(self, site, name, ours, botocore):
        assert site in self.sites, site
        self.checked.add(site)
        key = (site, self.case.id, name)
        _REACHED.add(key)
        if key in DELIBERATE:
            reason, answer = DELIBERATE[key]
            if ours != answer:
                self.failures.append(
                    f'{key}: {ours!r} != {answer!r} ({reason})'
                )
            elif ours == botocore:
                self.failures.append(f'{key} now matches botocore: drop it')
        elif key in DIVERGES:
            if ours == botocore:
                self.failures.append(f'{key} now matches botocore: drop it')
            else:
                self.known.append(f'{key}: {DIVERGES[key]}')
        elif ours != botocore:
            self.failures.append(
                f'{key}: ours {ours!r} != botocore {botocore!r}'
            )

    def finish(self):
        unreached = []
        for site in self.sites:
            key = (site, self.case.id)
            if key in UNREACHED:
                _UNREACHED_RAN.add(key)
                if site in self.checked:
                    self.failures.append(f'{key} is now compared: {_FIX[key]}')
                else:
                    unreached.append(f'{key}: {UNREACHED[key]}')
            elif site not in self.checked:
                self.failures.append(
                    f'{key}: no name reached this site; list it in '
                    '_UNREACHED_AT with the reason, or drop it from the '
                    f'{site} shapes in _ONLY_REACHED_BY'
                )
        if self.failures:
            pytest.fail('\n'.join(self.failures))
        if self.known:
            pytest.xfail('; '.join(self.known))
        if not self.checked:
            pytest.skip('; '.join(unreached))


@contextmanager
def parity(case, *sites):
    p = Parity(case, sites)
    yield p
    p.finish()


@pytest.fixture
def edge(request, tmp_path, monkeypatch):
    return EdgeFiles(request.param, tmp_path, monkeypatch)


_EXPECTED = set()


def edge_params(cases):
    def parametrize(test):
        _EXPECTED.update(
            f'{test.__name__}[{case_id}]' for case_id in edge_ids(cases)
        )
        return pytest.mark.parametrize(
            'edge', cases, ids=edge_ids(cases), indirect=True
        )(test)

    return parametrize


def _unreadable(edge):
    return isinstance(outcome(lambda: botocore_raw(edge.config_path)), Failed)


def _files_unreadable(edge):
    return _unreadable(edge) or isinstance(
        outcome(lambda: botocore_raw(edge.credentials_path)), Failed
    )


def _skip_unreadable(edge, unreadable):
    listed = edge.case.id in UNREADABLE
    if unreadable and not listed:
        pytest.fail(
            f"botocore can't read {edge.case.id}: add it to UNREADABLE"
        )
    if unreadable:
        pytest.skip("botocore can't read the files, so nothing is compared")
    if listed and not _files_unreadable(edge):
        pytest.fail(f'botocore reads {edge.case.id}: drop it from UNREADABLE')


def _profile_names(case):
    return case.names(PROFILE)


@edge_params(EDGE_INPUTS)
def test_config_sections_last_is_the_section_botocore_reads(edge):
    _skip_unreadable(edge, _unreadable(edge))
    raw = botocore_raw(edge.config_path)
    with parity(edge.case, 'config_sections') as p:
        for kind, name in edge.case.targets:
            found = config_sections(raw, KINDS[kind], name)
            p.check(
                'config_sections',
                name,
                found[-1] if found else None,
                botocore_header(raw, kind, name),
            )


def _picked_sessions(edge):
    # The sso-session names the sign-in writes credential_storage to.
    profiles = edge.session().full_config['profiles'].values()
    return {
        group.name
        for group in map(sso_group, profiles)
        if isinstance(group, SessionGroup)
    }


def _sso_write(edge, own):
    _skip_unreadable(edge, _files_unreadable(edge))
    site = 'sso_flow_own_write' if own else 'sso_flow_write'
    picked = _picked_sessions(edge)
    with parity(edge.case, site) as p:
        for kind, name in edge.case.targets:
            if not own and not session_writable(name) and name not in picked:
                # The sign-in points no peer or sso-session with ']'; if
                # sso_group ever picks one, its write is compared here.
                continue
            edge.reset()
            before = botocore_section(edge.config_path, kind, name) or {}
            flow = SSOStorageFlow(
                edge.session(), storage=object(), sign_in=object()
            )
            flow._write(
                ConfigSection(KINDS[kind], name),
                {'credential_storage': 'daemon'},
                own=own,
            )
            p.check(
                site,
                name,
                outcome(
                    lambda: botocore_section(edge.config_path, kind, name)
                ),
                {**before, 'credential_storage': 'daemon'},
            )


@edge_params(EDGE_INPUTS)
def test_sso_flow_write_lands_in_the_section_botocore_reads(edge):
    _sso_write(edge, own=False)


@edge_params(EDGE_INPUTS)
def test_sso_flow_own_write_lands_in_the_section_botocore_reads(edge):
    _sso_write(edge, own=True)


# What aws configure typed, and the storage it decided.
NEW_PAIR = Typed(
    TypedKind.PAIR, key_id='AKIANEW', secret='newsecret', files_complete=True
)
TO_DAEMON = SimpleNamespace(storage=CredentialLocation.DAEMON, decision=None)
TO_FILES = SimpleNamespace(storage=CredentialLocation.FILE, decision=None)
# A credential daemon with no credentials.
NO_CREDENTIALS = profile_keys.CredentialNames(lambda: (), lambda name: ())


class StoredKeys:
    """A ``store.KeysStore`` whose stores succeed."""

    def ready(self):
        pass

    def store_new(self, *args, **kwargs):
        pass

    def replace(self, *args, **kwargs):
        pass


def _shadowed(edge, name, credential_name):
    # aws configure refuses a daemon setting write that ~/.aws/credentials
    # overrides, before it writes anything.
    try:
        refuse_shadowed_write(
            edge.session(), name, {'credential_daemon': credential_name}
        )
    except ShadowedWriteError:
        return True
    return False


def _facts(edge, name):
    return profile_keys.read(edge.session(), name, names=NO_CREDENTIALS)


@edge_params(cases_with(PROFILE))
def test_keys_store_points_the_section_botocore_reads(edge):
    _skip_unreadable(edge, _files_unreadable(edge))
    with parity(edge.case, 'keys_store') as p:
        for name in _profile_names(edge.case):
            edge.reset()
            facts = _facts(edge, name)
            action = actions.keys_action(facts, NEW_PAIR, TO_DAEMON)
            if not isinstance(action, actions.Store) or _shadowed(
                edge, name, action.name
            ):
                # Files as before, a refusal or a replace: no daemon setting.
                continue
            before = botocore_section(edge.config_path, PROFILE, name) or {}
            applied = apply.store_then_set(
                StoredKeys(), ConfigFileWriter(), facts, action, NEW_PAIR
            )
            assert applied.ok
            p.check(
                'keys_store',
                name,
                outcome(
                    lambda: botocore_section(edge.config_path, PROFILE, name)
                ),
                {**before, 'credential_daemon': action.name},
            )


# The refusals that say botocore wouldn't read the daemon setting back.
_READ_BACK_REFUSALS = (
    eligibility.Outcome.SECTION_UNREADABLE,
    eligibility.Outcome.SETTING_UNREADABLE,
)


@edge_params(cases_with(PROFILE))
def test_secure_credentials_moves_only_a_setting_botocore_reads_back(edge):
    _skip_unreadable(edge, _files_unreadable(edge))
    with parity(edge.case, 'secure_credentials_reads_back') as p:
        for name in _profile_names(edge.case):
            edge.reset()
            facts = _facts(edge, name)
            action = actions.keys_action(facts, NEW_PAIR, TO_DAEMON)
            if not isinstance(action, actions.Store):
                continue
            moved = eligibility.outcome_of(facts, action)
            if (
                isinstance(moved, eligibility.Done)
                and moved.outcome not in _READ_BACK_REFUSALS
            ):
                # Refused for another reason first.
                continue
            # The write the move would do, read back by botocore.
            apply.store_then_set(
                StoredKeys(), ConfigFileWriter(), facts, action, NEW_PAIR
            )
            read = outcome(
                lambda: (
                    botocore_section(edge.config_path, PROFILE, name) or {}
                ).get('credential_daemon')
            )
            p.check(
                'secure_credentials_reads_back',
                name,
                isinstance(moved, eligibility.KeysMove),
                read == action.name,
            )


@edge_params(cases_with(PROFILE))
def test_keys_move_back_removes_the_daemon_setting_botocore_reads(edge):
    _skip_unreadable(edge, _files_unreadable(edge))
    with parity(edge.case, 'keys_move_back') as p:
        for name in _profile_names(edge.case):
            edge.reset()
            facts = _facts(edge, name)
            action = actions.keys_action(facts, NEW_PAIR, TO_FILES)
            if not isinstance(action, actions.ToFiles) or _shadowed(
                edge, name, None
            ):
                continue
            # aws configure writes the typed keys first, as upstream does
            # (_write_out_creds_file_values: ~ only).
            session = edge.session()
            ConfigFileWriter().update_config(
                {
                    '__section__': name,
                    'aws_access_key_id': NEW_PAIR.key_id,
                    'aws_secret_access_key': NEW_PAIR.secret,
                },
                os.path.expanduser(
                    session.get_config_variable('credentials_file')
                ),
            )
            before = edge.session().full_config['profiles'].get(name, {})
            command = SimpleNamespace(
                _writer=ConfigFileWriter(),
                _move_to_files=lambda *args, **kwargs: 0,
            )
            TypedKeys._move_back(command, facts, action.name, NEW_PAIR)
            after = outcome(lambda: edge.session().full_config['profiles'])
            # The whole profile, so a section the write adds that hides the
            # one botocore read shows too.
            p.check(
                'keys_move_back',
                name,
                after if isinstance(after, Failed) else after.get(name, {}),
                _without(before, 'credential_daemon'),
            )


def _without(section, key):
    return {k: v for k, v in section.items() if k != key}


def _key_answer(facts):
    if facts.used_pair is None:
        return None
    section = facts.key_section
    return (section.key_id, section.token)


def _botocore_key_answer(resolved):
    # Only keys botocore takes from the files.
    if isinstance(resolved, Failed) or resolved.method not in (
        'shared-credentials-file',
        'config-file',
    ):
        return None
    return (resolved.access_key, resolved.token)


def _resolved_failure(resolved):
    return resolved if isinstance(resolved, Failed) else None


@edge_params(cases_with(PROFILE))
def test_key_facts_find_the_keys_botocore_uses(edge):
    with parity(edge.case, 'key_facts') as p:
        for name in _profile_names(edge.case):
            facts = outcome(lambda: _facts(edge, name))
            resolved = botocore_resolves(edge.session(profile=name))
            if isinstance(facts, Failed):
                p.check('key_facts', name, facts, _resolved_failure(resolved))
                continue
            if facts.other_source is not None:
                # aws configure keeps such keys in the files before it reads
                # them (files_as_before); see the other_source site.
                continue
            p.check(
                'key_facts',
                name,
                _key_answer(facts),
                _botocore_key_answer(resolved),
            )


@edge_params(cases_with(PROFILE))
def test_key_facts_merge_the_profile_as_botocore_does(edge):
    with parity(edge.case, 'key_facts_merged') as p:
        for name in _profile_names(edge.case):
            botocore = outcome(
                lambda: edge.session().full_config['profiles'].get(name, {})
            )
            facts = outcome(lambda: _facts(edge, name))
            p.check(
                'key_facts_merged',
                name,
                facts if isinstance(facts, Failed) else facts.merged,
                botocore,
            )


def _flat(section):
    # parse_subsections=False keeps a nested block as text; only which
    # keys are there and their single-line values are compared.
    if isinstance(section, Failed):
        return section
    return {
        key: value
        if isinstance(value, str) and '\n' not in value
        else '<block>'
        for key, value in section.items()
    }


@edge_params(cases_with(PROFILE))
def test_credentials_file_profile_is_the_section_botocore_reads(edge):
    with parity(edge.case, 'credentials_file_profile') as p:
        for name in _profile_names(edge.case):
            session = edge.session()
            ours = outcome(lambda: credentials_file_profile(session, name))
            botocore = outcome(
                lambda: botocore_credentials_section(
                    session.get_config_variable('credentials_file'), name
                )
                or {}
            )
            p.check(
                'credentials_file_profile', name, _flat(ours), _flat(botocore)
            )


@edge_params(cases_with(PROFILE))
def test_login_config_file_profile_is_the_section_botocore_reads(edge):
    with parity(edge.case, 'login_config_file_profile') as p:
        for name in _profile_names(edge.case):
            ours = _config_file_profile(edge.session(), name)
            botocore = outcome(
                lambda: botocore_section(edge.config_path, PROFILE, name) or {}
            )
            if isinstance(botocore, Failed):
                # The login reader treats an unreadable file as no section.
                botocore = {}
            p.check('login_config_file_profile', name, ours, botocore)


@edge_params(cases_with(PROFILE))
def test_login_write_lands_in_the_section_botocore_reads(edge):
    _skip_unreadable(edge, _files_unreadable(edge))
    with parity(edge.case, 'login_write') as p:
        for name in _profile_names(edge.case):
            edge.reset()
            before = botocore_section(edge.config_path, PROFILE, name) or {}
            command = SimpleNamespace(
                _session=edge.session(),
                _config_file_writer=ConfigFileWriter(),
            )
            try:
                LoginCommand._write_profile(
                    command, name, {'credential_storage': 'daemon'}, None
                )
            except ShadowedWriteError:
                # Refused before the write, with a message.
                continue
            p.check(
                'login_write',
                name,
                outcome(
                    lambda: botocore_section(edge.config_path, PROFILE, name)
                ),
                {**before, 'credential_storage': 'daemon'},
            )


@edge_params(cases_with(PROFILE))
def test_login_session_removal_clears_what_botocore_reads(edge):
    _skip_unreadable(edge, _files_unreadable(edge))
    with parity(edge.case, 'login_session_removal') as p:
        for name in _profile_names(edge.case):
            edge.reset()
            before = botocore_section(edge.config_path, PROFILE, name) or {}
            if 'login_session' not in before:
                continue
            move = SimpleNamespace(
                _session=edge.session(), _config_writer=None
            )
            SessionMove._drop_login_session(move, name)
            after = outcome(
                lambda: botocore_section(edge.config_path, PROFILE, name)
            )
            p.check(
                'login_session_removal',
                name,
                after if isinstance(after, Failed) else after or {},
                _without(before, 'login_session'),
            )


def _daemon_setting_answer(session, name):
    try:
        setting = credential_daemon_name(name, session.full_config)
    except BotoCoreError as e:
        return Failed(e)
    if setting.error is not None:
        return Failed(InvalidConfigError(error_msg=''))
    return setting.name


def _botocore_daemon_setting(resolved, edge, name):
    if isinstance(resolved, Failed):
        # An InvalidConfigError from another provider (an sso-session it
        # can't find, say) isn't about credential_daemon.
        profile = edge.session().full_config['profiles'].get(name, {})
        if resolved.kind == 'InvalidConfigError' and (
            'credential_daemon' in profile
        ):
            return resolved
        return None
    return resolved.daemon_name


@edge_params(cases_with(PROFILE))
def test_daemon_setting_names_the_credential_botocore_asks_for(edge):
    with parity(edge.case, 'daemon_setting') as p:
        for name in _profile_names(edge.case):
            ours = _daemon_setting_answer(edge.session(), name)
            resolved = botocore_resolves(edge.session(profile=name))
            if isinstance(ours, Failed) and ours.kind != 'InvalidConfigError':
                p.check(
                    'daemon_setting', name, ours, _resolved_failure(resolved)
                )
                continue
            p.check(
                'daemon_setting',
                name,
                ours,
                _botocore_daemon_setting(resolved, edge, name),
            )


SSO_PAIR = {'sso_account_id': '111111111111', 'sso_role_name': 'Files'}


def _botocore_with_pair(edge, name, ours):
    resolved = botocore_resolves(edge.session(profile=name))
    if isinstance(ours, Failed) and ours.kind != 'InvalidConfigError':
        return _resolved_failure(resolved)
    return _botocore_daemon_setting(resolved, edge, name)


@edge_params(cases_with(PROFILE))
def test_sso_files_refusal_names_what_botocore_asks_for_with_the_pair(edge):
    # aws configure sso refuses with files when the pair would go next to
    # the credential_daemon botocore then asks for.
    _skip_unreadable(edge, _files_unreadable(edge))
    with parity(edge.case, 'sso_files_refusal') as p:
        for name in _profile_names(edge.case):
            edge.reset()
            ours = outcome(
                lambda: credential_daemon_with_pair(edge.session(), name)
            )
            flow = SSOStorageFlow(
                edge.session(), storage=object(), sign_in=object()
            )
            # Under the header the files sign-in writes (own=True).
            flow._write(
                ConfigSection(KINDS[PROFILE], name), SSO_PAIR, own=True
            )
            p.check(
                'sso_files_refusal',
                name,
                ours,
                outcome(lambda: _botocore_with_pair(edge, name, ours)),
            )


class _UsesDaemon(Exception):
    pass


@edge_params(cases_with(PROFILE))
def test_mfa_login_uses_the_daemon_when_botocore_does(edge):
    with parity(edge.case, 'mfa_login') as p:
        for name in _profile_names(edge.case):
            # No --profile for the default profile or with AWS_PROFILE set,
            # so the env keys can win.
            no_profile = name == 'default' or 'AWS_PROFILE' in edge.case.env
            given = None if no_profile else name
            mfa = CredentialDaemonMFALogin(edge.session(profile=given))
            with mock.patch.object(
                CredentialDaemonMFALogin,
                'require_daemon',
                side_effect=_UsesDaemon,
            ):
                try:
                    mfa.start(None, False, False, lambda: None)
                    ours = None
                except _UsesDaemon:
                    ours = mfa._credential_name(name)
                except BotoCoreError as e:
                    ours = Failed(e)
            resolved = botocore_resolves(edge.session(profile=given))
            if isinstance(ours, Failed) and ours.kind != 'InvalidConfigError':
                botocore = _resolved_failure(resolved)
            else:
                botocore = _botocore_daemon_setting(resolved, edge, name)
            p.check('mfa_login', name, ours, botocore)


@edge_params(cases_with(PROFILE))
def test_daemon_setting_users_are_the_profiles_botocore_sends_there(edge):
    session = edge.session()
    profiles = outcome(lambda: session.full_config['profiles'])
    _skip_unreadable(edge, isinstance(profiles, Failed))
    with parity(edge.case, 'profiles_naming_in_use', 'profiles_naming') as p:
        for name in _profile_names(edge.case):
            target = _daemon_setting_answer(session, name)
            if not isinstance(target, str):
                continue
            botocore = sorted(
                other
                for other in profiles
                if other != name
                and _botocore_daemon_setting(
                    botocore_resolves(edge.session(profile=other)), edge, other
                )
                == target
            )
            p.check(
                'profiles_naming_in_use',
                name,
                profiles_naming_in_use(
                    session.full_config, target, exclude={name}
                ),
                botocore,
            )
            p.check(
                'profiles_naming',
                name,
                profiles_naming(session, target, name),
                botocore,
            )


# Asked nothing and set to the credential daemon, so only the files
# decide (secure-credentials' decide_profile answer).
_SECURE_DECISION = SimpleNamespace(
    refusal=None, source=None, storage=CredentialLocation.DAEMON
)
_SECURE_FILE = {
    'shared-credentials-file': profile_keys.CREDENTIALS_FILE,
    'config-file': profile_keys.CONFIG_FILE,
}


def _secure_answer(facts, checked):
    # What check_files says about the files' keys: the pair it hands on,
    # the half pair it names, or its refusal.
    if isinstance(checked, eligibility.Listed):
        pair = facts.used_pair
        if pair is None:
            # Only a daemon setting: nothing in the files to move.
            return None
        key_id = pair.values[profile_keys.ACCESS_KEY_ID_KEY]
        return ('moves', keys_where(pair.file, pair.section), key_id)
    if checked.outcome is eligibility.Outcome.HALF_PAIR:
        _, where, missing = checked.args
        # The section the line names, by file setting, not shown path.
        (at,) = (
            at
            for at in facts.unused_pieces
            if eligibility.where(facts, at) == where
        )
        return ('partial', keys_where(at.file, at.section), missing)
    if checked.outcome in (
        eligibility.Outcome.NO_PROFILE,
        eligibility.Outcome.NO_KEYS,
        eligibility.Outcome.BROKEN_POINTER,
    ):
        return None
    return ('refused', checked.outcome.value)


def _botocore_secure_answer(edge, session, name):
    # The keys botocore's chain takes from the files, or where it stops.
    with answered_daemon_fetch([]):
        try:
            credentials = session.get_credentials()
        except PartialCredentialsError as e:
            file = _SECURE_FILE[e.kwargs['provider']]
            where = _botocore_where(edge, file, name)
            return ('partial', where, e.kwargs['cred_var'])
        except (BotoCoreError, OSError):
            return None
    if credentials is None or credentials.method not in _SECURE_FILE:
        return None
    file = _SECURE_FILE[credentials.method]
    key_id = credentials.get_frozen_credentials().access_key
    return ('moves', _botocore_where(edge, file, name), key_id)


def _botocore_where(edge, file, name):
    return keys_where(file, _botocore_section_name(edge, file, name))


def _editable(facts):
    pair = facts.used_pair
    if pair is None:
        return None
    return pair.file not in facts.uneditable


def _botocore_section_name(edge, file, name):
    # The header botocore reads the profile's keys from in ``file``.
    if file == profile_keys.CONFIG_FILE:
        return botocore_header(botocore_raw(edge.config_path), PROFILE, name)
    return name


def _botocore_editable(edge, facts, name):
    # Whether removing the pair from the section botocore reads it from
    # leaves botocore reading none of it there.
    pair = facts.used_pair
    if pair is None:
        return None
    path = facts.paths[pair.file]
    section = _botocore_section_name(edge, pair.file, name)
    try:
        ConfigFileWriter().remove_options(
            pair.names, section, path, remove_empty_section=True
        )
    except (OptionsNotRemovedError, OSError, UnicodeDecodeError):
        return False
    if pair.file == profile_keys.CONFIG_FILE:
        after = outcome(lambda: botocore_section(path, PROFILE, name))
    else:
        after = outcome(lambda: botocore_credentials_section(path, name))
    if isinstance(after, Failed):
        return False
    return not any(key in (after or {}) for key in pair.names)


@edge_params(cases_with(PROFILE))
def test_secure_credentials_check_files_takes_the_pair_botocore_uses(edge):
    with parity(edge.case, 'secure_credentials_eligibility') as p:
        for name in _profile_names(edge.case):
            edge.reset()
            session = edge.session()
            facts = outcome(lambda: _facts(edge, name))
            if isinstance(facts, Failed):
                # The command stops before any profile (FILES_UNREADABLE).
                p.check(
                    'secure_credentials_eligibility',
                    name,
                    facts,
                    _resolved_failure(
                        botocore_resolves(edge.session(profile=name))
                    ),
                )
                continue
            checked = eligibility.check_files(
                facts,
                _SECURE_DECISION,
                known=name in session.available_profiles,
                named=True,
            )
            if (
                isinstance(checked, eligibility.Listed)
                and facts.used_pair is not None
                and facts.other_source is not None
            ):
                # The command keeps such keys (OTHER_SOURCE, after the
                # daemon's list); the other_source site compares it.
                continue
            ours = (_secure_answer(facts, checked), _editable(facts))
            botocore = (
                _botocore_secure_answer(
                    edge, edge.session(profile=name), name
                ),
                _botocore_editable(edge, facts, name),
            )
            p.check('secure_credentials_eligibility', name, ours, botocore)


@edge_params(cases_with(PROFILE))
def test_key_removal_leaves_botocore_without_the_pair(edge):
    with parity(edge.case, 'key_removal') as p:
        for name in _profile_names(edge.case):
            edge.reset()
            facts = outcome(lambda: _facts(edge, name))
            if isinstance(facts, Failed) or facts.config_headers > 1:
                # Two config sections: aws configure writes the files as
                # before (actions.files_as_before) and removes nothing.
                continue
            step = deletion.plan(facts).delete
            if step is None:
                continue
            path = facts.paths[step.file]
            with open(path, 'rb') as f:
                text = f.read()
            before = botocore_raw(path)[step.section]
            try:
                deletion.apply(ConfigFileWriter(), facts, step)
            except deletion.NotRemoved:
                # All or nothing: a removal it can't make writes nothing.
                with open(path, 'rb') as f:
                    assert f.read() == text
                continue
            after = outcome(lambda: botocore_raw(path).get(step.section, {}))
            expected = {k: v for k, v in before.items() if k not in step.names}
            p.check('key_removal', name, after, expected)


def _resolved_method(session):
    resolved = botocore_resolves(session)
    return None if isinstance(resolved, Failed) else resolved.method


@edge_params(cases_with(PROFILE))
def test_source_users_are_the_profiles_botocore_assumes_a_role_with(edge):
    session = edge.session()
    profiles = outcome(lambda: session.full_config['profiles'])
    _skip_unreadable(edge, isinstance(profiles, Failed))
    with parity(edge.case, 'source_users') as p:
        for name in _profile_names(edge.case):
            if name not in profiles:
                continue
            botocore = sorted(
                other
                for other, config in profiles.items()
                if other != name
                and config.get('source_profile') == name
                and _resolved_method(edge.session(profile=other))
                == 'assume-role'
            )
            p.check(
                'source_users',
                name,
                list(_facts(edge, name).source_users),
                botocore,
            )


@edge_params(cases_with(PROFILE))
def test_other_source_is_set_when_botocore_skips_the_keys(edge):
    with parity(edge.case, 'other_source') as p:
        for name in _profile_names(edge.case):
            facts = outcome(lambda: _facts(edge, name))
            if isinstance(facts, Failed) or facts.used_pair is None:
                continue
            resolved = botocore_resolves(edge.session(profile=name))
            if isinstance(resolved, Failed):
                continue
            p.check(
                'other_source',
                name,
                facts.other_source is not None,
                resolved.method
                not in ('shared-credentials-file', 'config-file'),
            )


@edge_params(EDGE_INPUTS)
def test_sso_sign_in_points_the_profiles_botocore_sends_a_role_for(edge):
    loaded = outcome(lambda: edge.session().full_config)
    _skip_unreadable(edge, isinstance(loaded, Failed))
    groups = {
        group: None
        for config in loaded['profiles'].values()
        for group in [sso_group(config)]
        if group is not None
    }
    with parity(edge.case, 'sso_group_members') as p:
        for group in groups:
            ours = sorted(sso_session_profiles(loaded, group).eligible)
            botocore = sorted(
                name
                for name, config in loaded['profiles'].items()
                if sso_group(config) == group
                and _daemon_role_for(loaded, name, group.credential_name())
            )
            p.check('sso_group_members', str(group), ours, botocore)


def _daemon_role_for(loaded, name, credential_name):
    # Whether botocore, with the profile's daemon setting naming the group's credential,
    # asks the daemon for it with an account and a role.
    with_setting = {
        **loaded,
        'profiles': {
            **loaded['profiles'],
            name: {
                **loaded['profiles'][name],
                'credential_daemon': credential_name,
            },
        },
    }
    asked = []
    provider = CredentialDaemonProvider(
        load_config=lambda: with_setting, profile_name=name
    )
    with answered_daemon_fetch(asked):
        try:
            provider.load()
        except BotoCoreError:
            return False
    return bool(asked) and None not in asked[0][1]


def test_parity_reports_a_site_that_compares_no_name():
    listed = SimpleNamespace(id='capital-profile')
    before = set(_REACHED), set(_UNREACHED_RAN)
    try:
        with pytest.raises(pytest.fail.Exception, match='no name reached'):
            Parity(SimpleNamespace(id='unlisted'), ('source_users',)).finish()
        with pytest.raises(pytest.skip.Exception, match='no profile by'):
            Parity(listed, ('source_users',)).finish()
        for site, fix in (
            ('source_users', 'drop it from _UNREACHED_AT'),
            ('key_removal', 'add it to the key_removal shapes'),
        ):
            reached = Parity(listed, (site,))
            reached.check(site, 'unused-name', 1, 1)
            with pytest.raises(pytest.fail.Exception, match=fix):
                reached.finish()
        with pytest.raises(AssertionError):
            Parity(listed, ('source_users',)).check('key_facts', 'dev', 1, 1)
    finally:
        # Keeps this test out of what the completeness test counts.
        _REACHED.intersection_update(before[0])
        _UNREACHED_RAN.intersection_update(before[1])


def test_every_listed_difference_is_compared(request):
    # Runs last: a DIVERGES, DELIBERATE or _UNREACHED_AT entry no test
    # reached is stale, and so is a table name that isn't an EDGE_INPUTS id.
    items = [i for i in request.session.items if i.module is request.module]
    if not _EXPECTED <= {i.name for i in items}:
        pytest.skip('only a full run of this module reaches every entry')
    if not {i.nodeid for i in items} <= _RAN | {request.node.nodeid}:
        pytest.skip("this worker didn't run every test in this module")
    listed = {
        (site, shape) for site, _, shapes in _UNREACHED_AT for shape in shapes
    }
    unreached = sorted((set(DIVERGES) | set(DELIBERATE)) - _REACHED)
    unreached += sorted((listed & set(UNREACHED)) - _UNREACHED_RAN)
    named = UNREADABLE | {
        shape
        for _, _, shapes in _UNREACHED_AT + _ONLY_REACHED_BY
        for shape in shapes
    }
    unreached += sorted(named - {case.id for case in EDGE_INPUTS})
    assert not unreached, unreached
