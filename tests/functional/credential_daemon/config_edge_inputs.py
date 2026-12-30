# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import json
import os
import shutil
import sys
from dataclasses import dataclass, field, replace

import botocore.session
from botocore.configloader import build_profile_map, raw_config_parse
from botocore.credentials import CredentialDaemonFetcher
from botocore.exceptions import BotoCoreError

from tests import mock

PROFILE = 'profile'
SSO_SESSION = 'sso-session'

# Paths: how AWS_CONFIG_FILE and AWS_SHARED_CREDENTIALS_FILE are written.
PLAIN = 'plain'
# AWS_CONFIG_FILE=$EDGE_DIR/config and AWS_SHARED_CREDENTIALS_FILE=
# $EDGE_DIR/credentials: botocore expands them.
ENV_VAR = 'env-var'
# Both variables name one file, which holds both files' text.
SAME_FILE = 'same-file'

_KEYS = 'aws_access_key_id = AKIAEDGE\naws_secret_access_key = edgesecret\n'


@dataclass(frozen=True)
class EdgeInput:
    """One shape: the files' text, the ``(kind, name)`` targets to look up,
    the environment, and how the paths are written (``PLAIN`` etc.)."""

    id: str
    config: str = ''
    credentials: str = ''
    targets: tuple = ((PROFILE, 'dev'),)
    env: dict = field(default_factory=dict)
    paths: str = PLAIN

    def names(self, kind):
        return [name for k, name in self.targets if k == kind]


# Every shape a config reader must agree with botocore on. New code that
# reads ~/.aws/config or ~/.aws/credentials adds the shapes it handles.
EDGE_INPUTS = (
    EdgeInput('plain', config='[profile dev]\nregion = us-west-2\n'),
    EdgeInput(
        'default',
        config='[default]\nregion = us-west-2\n',
        targets=((PROFILE, 'default'),),
    ),
    EdgeInput(
        'profile-default',
        config='[profile default]\nregion = us-west-2\n',
        targets=((PROFILE, 'default'),),
    ),
    EdgeInput(
        'default-then-profile-default',
        config=(
            '[default]\nregion = us-west-2\n'
            '[profile default]\nmfa_serial = arn:aws:iam::111122223333:mfa/a\n'
        ),
        targets=((PROFILE, 'default'),),
    ),
    EdgeInput(
        'profile-default-then-default',
        config=(
            '[profile default]\nmfa_serial = arn:aws:iam::111122223333:mfa/a\n'
            '[default]\nregion = us-west-2\n'
        ),
        targets=((PROFILE, 'default'),),
    ),
    EdgeInput(
        'double-quoted-name',
        config='[profile "my p"]\nregion = us-west-2\n',
        targets=((PROFILE, 'my p'),),
    ),
    EdgeInput(
        'single-quoted-name',
        config="[profile 'my p']\nregion = us-west-2\n",
        targets=((PROFILE, 'my p'),),
    ),
    EdgeInput(
        'quoted-plain-name',
        config='[profile "dev"]\nregion = us-west-2\n',
    ),
    EdgeInput('double-space', config='[profile  dev]\nregion = us-west-2\n'),
    EdgeInput('tab', config='[profile\tdev]\nregion = us-west-2\n'),
    EdgeInput(
        'space-before-bracket', config='[profile dev ]\nregion = us-west-2\n'
    ),
    EdgeInput(
        'space-after-bracket', config='[ profile dev]\nregion = us-west-2\n'
    ),
    EdgeInput(
        'profiles-prefix', config='[profiles dev]\nregion = us-west-2\n'
    ),
    EdgeInput('no-space', config='[profiledev]\nregion = us-west-2\n'),
    EdgeInput('capital-profile', config='[Profile dev]\nregion = us-west-2\n'),
    EdgeInput(
        'capital-name',
        config='[profile Dev]\nregion = us-west-2\n',
        targets=((PROFILE, 'Dev'), (PROFILE, 'dev')),
    ),
    EdgeInput(
        'bracket-in-name',
        config='[profile dev]x]\nregion = us-west-2\n',
        targets=((PROFILE, 'dev]x'), (PROFILE, 'dev')),
    ),
    EdgeInput(
        'bracket-decoy-first',
        config=(
            '[profile dev]x]\nregion = eu-west-1\n'
            '[profile dev]\nregion = us-west-2\n'
        ),
    ),
    EdgeInput(
        'quoted-decoy-first',
        config=(
            '[profile "dev"]\nmfa_serial = arn:aws:iam::111122223333:mfa/a\n'
            '[profile dev]\nregion = us-west-2\n'
        ),
    ),
    EdgeInput(
        'two-space-decoy-first',
        config=(
            '[profile  dev]\nmfa_serial = arn:aws:iam::111122223333:mfa/a\n'
            '[profile dev]\nregion = us-west-2\n'
        ),
    ),
    EdgeInput(
        'commented-header-first',
        config=(
            '# [profile dev]\n; [profile dev]\n'
            '[profile dev]\nregion = us-west-2\n'
        ),
    ),
    EdgeInput(
        'comment-after-header',
        config='[profile dev] # work\nregion = us-west-2\n',
    ),
    EdgeInput(
        'upper-case-option',
        config='[profile dev]\nREGION = us-west-2\n',
    ),
    EdgeInput('colon-delimiter', config='[profile dev]\nregion: us-west-2\n'),
    EdgeInput('empty-value', config='[profile dev]\nregion =\n'),
    EdgeInput('crlf', config='[profile dev]\r\nregion = us-west-2\r\n'),
    EdgeInput('no-final-newline', config='[profile dev]\nregion = us-west-2'),
    EdgeInput(
        'nested-block',
        config='[profile dev]\ns3 =\n  addressing_style = path\nregion = a\n',
    ),
    EdgeInput(
        'indented-header',
        config=(
            '[profile dev]\nregion = us-west-2\n'
            '  [profile other]\nmfa_serial = arn:aws:iam::111122223333:mfa/a\n'
        ),
        targets=((PROFILE, 'dev'), (PROFILE, 'other')),
    ),
    EdgeInput(
        'duplicate-option',
        config='[profile dev]\nregion = a\nregion = b\n',
    ),
    EdgeInput(
        'duplicate-header',
        config='[profile dev]\nregion = a\n[profile dev]\noutput = json\n',
    ),
    EdgeInput('bom', config='\ufeff[profile dev]\nregion = us-west-2\n'),
    # Keys: where botocore takes the pair and token from.
    EdgeInput('keys-in-credentials', credentials='[dev]\n' + _KEYS),
    EdgeInput(
        'keys-in-config',
        config='[profile dev]\n' + _KEYS,
    ),
    EdgeInput(
        'keys-in-both-files',
        config='[profile dev]\naws_access_key_id = AKIACONFIG\n'
        'aws_secret_access_key = configsecret\n',
        credentials='[dev]\n' + _KEYS,
    ),
    EdgeInput(
        'key-id-and-secret-split',
        config='[profile dev]\naws_secret_access_key = configsecret\n',
        credentials='[dev]\naws_access_key_id = AKIAEDGE\n',
    ),
    EdgeInput(
        'security-token-first',
        credentials='[dev]\n'
        + _KEYS
        + 'aws_security_token = old\naws_session_token = new\n',
    ),
    EdgeInput(
        'session-token-first',
        credentials='[dev]\n'
        + _KEYS
        + 'aws_session_token = new\naws_security_token = old\n',
    ),
    EdgeInput(
        'token-in-the-other-file',
        config='[profile dev]\naws_session_token = stale\n',
        credentials='[dev]\n' + _KEYS,
    ),
    EdgeInput(
        'wrapped-token',
        credentials='[dev]\n'
        + _KEYS
        + 'aws_session_token = IQoJb3\n  ZXIQoJ\n',
    ),
    EdgeInput(
        'wrapped-token-after-another-setting',
        credentials='[dev]\nregion = us-west-2\n'
        + _KEYS
        + 'aws_session_token = IQoJb3\n  ZXIQoJ==\n',
    ),
    EdgeInput(
        'upper-case-key-names',
        credentials='[dev]\nAWS_ACCESS_KEY_ID = AKIAEDGE\n'
        'AWS_SECRET_ACCESS_KEY = edgesecret\n',
    ),
    EdgeInput(
        'keys-in-default-before-profile-default',
        config='[default]\n' + _KEYS + '[profile default]\nregion = a\n',
        targets=((PROFILE, 'default'),),
    ),
    EdgeInput(
        'keys-in-profile-default-after-default',
        config='[default]\nregion = a\n[profile default]\n' + _KEYS,
        targets=((PROFILE, 'default'),),
    ),
    EdgeInput(
        'keys-hidden-by-two-space-header',
        config='[profile dev]\n' + _KEYS + '[profile  dev]\nregion = a\n',
    ),
    EdgeInput(
        'keys-hidden-by-quoted-header',
        config='[profile dev]\n' + _KEYS + '[profile "dev"]\nregion = a\n',
    ),
    EdgeInput(
        'two-sections-keys-in-credentials',
        config='[default]\nregion = a\n[profile default]\nregion = b\n',
        credentials='[default]\n' + _KEYS,
        targets=((PROFILE, 'default'),),
    ),
    EdgeInput(
        'lone-key-id-in-hidden-section',
        config='[profile dev]\naws_access_key_id = AKIAEDGE\n'
        '[profile  dev]\nregion = a\n',
    ),
    EdgeInput(
        'lone-secret-in-hidden-section',
        config='[profile dev]\naws_secret_access_key = edgesecret\n'
        '[profile  dev]\nregion = a\n',
    ),
    EdgeInput(
        'key-id-only-in-credentials',
        credentials='[dev]\naws_access_key_id = AKIAEDGE\n',
    ),
    EdgeInput(
        'secret-in-both-files',
        config='[profile dev]\naws_secret_access_key = configsecret\n',
        credentials='[dev]\naws_secret_access_key = edgesecret\n',
    ),
    EdgeInput(
        'key-id-before-whole-pair',
        config='[profile dev]\n' + _KEYS,
        credentials='[dev]\naws_access_key_id = AKIAHALF\n',
    ),
    EdgeInput(
        'secret-only-in-credentials',
        credentials='[dev]\naws_secret_access_key = edgesecret\n',
    ),
    EdgeInput(
        'nested-key-id',
        credentials='[dev]\naws_access_key_id =\n    x = y\n'
        'aws_secret_access_key = edgesecret\n',
    ),
    EdgeInput(
        'wrapped-key-id',
        credentials='[dev]\naws_access_key_id = AKIAEDGE\n    x = y\n'
        'aws_secret_access_key = edgesecret\n',
    ),
    EdgeInput(
        'wrapped-secret',
        credentials='[dev]\naws_access_key_id = AKIAEDGE\n'
        'aws_secret_access_key = edgesecret\n    x = y\n',
    ),
    EdgeInput(
        'nested-session-token',
        credentials='[dev]\n' + _KEYS + 'aws_session_token =\n    x = y\n',
    ),
    EdgeInput(
        'empty-secret',
        credentials='[dev]\naws_access_key_id = AKIAEDGE\n'
        'aws_secret_access_key =\n',
    ),
    EdgeInput(
        'keys-in-default-only-profile-default',
        config='[profile default]\nregion = us-west-2\n' + _KEYS,
        targets=((PROFILE, 'default'),),
    ),
    EdgeInput(
        'credentials-profile-prefix',
        credentials='[profile dev]\n' + _KEYS,
        targets=((PROFILE, 'dev'), (PROFILE, 'profile dev')),
    ),
    EdgeInput(
        'credentials-spaces-in-header',
        credentials='[ dev ]\n' + _KEYS,
        targets=((PROFILE, 'dev'), (PROFILE, ' dev ')),
    ),
    # Names only the credentials file has, whose [profile <name>] header
    # botocore can't parse (a lone quote) or reads as another profile.
    EdgeInput(
        'quote-in-name-keys-in-credentials',
        credentials="[it's]\n" + _KEYS,
        targets=((PROFILE, "it's"),),
    ),
    EdgeInput(
        'quoted-name-keys-in-credentials',
        config='[profile dev]\nregion = us-west-2\n',
        credentials='["dev"]\n' + _KEYS,
        targets=((PROFILE, '"dev"'),),
    ),
    EdgeInput(
        'credentials-crlf',
        credentials=('[dev]\r\n' + _KEYS).replace('\n', '\r\n'),
    ),
    EdgeInput(
        'paths-with-env-var',
        config='[profile dev]\nregion = us-west-2\n',
        credentials='[dev]\n' + _KEYS + 'credential_storage = file\n',
        paths=ENV_VAR,
    ),
    EdgeInput(
        'paths-with-env-var-daemon-setting-in-credentials',
        config='[profile dev]\nregion = us-west-2\n',
        credentials='[dev]\ncredential_daemon = keys.dev\n',
        paths=ENV_VAR,
    ),
    EdgeInput(
        'both-variables-one-file',
        config='[default]\n' + _KEYS,
        targets=((PROFILE, 'default'),),
        paths=SAME_FILE,
    ),
    EdgeInput(
        'env-keys-set',
        config='[default]\ncredential_daemon = keys.default\n',
        targets=((PROFILE, 'default'),),
        env={
            'AWS_ACCESS_KEY_ID': 'AKIAENV',
            'AWS_SECRET_ACCESS_KEY': 'envsecret',
        },
    ),
    EdgeInput(
        'env-keys-and-aws-profile',
        config='[profile dev]\ncredential_daemon = keys.dev\n',
        env={
            'AWS_ACCESS_KEY_ID': 'AKIAENV',
            'AWS_SECRET_ACCESS_KEY': 'envsecret',
            'AWS_PROFILE': 'dev',
        },
    ),
    # credential_daemon, as the provider reads it.
    EdgeInput(
        'daemon-setting-in-config',
        config='[profile dev]\ncredential_daemon = keys.dev\n',
    ),
    EdgeInput(
        'daemon-setting-in-credentials',
        credentials='[dev]\ncredential_daemon = keys.dev\n',
    ),
    EdgeInput(
        'daemon-setting-in-both-files',
        config='[profile dev]\ncredential_daemon = keys.config\n',
        credentials='[dev]\ncredential_daemon = keys.credentials\n',
    ),
    EdgeInput(
        'daemon-setting-and-role-arn-split',
        config='[profile dev]\nrole_arn = arn:aws:iam::111122223333:role/R\n'
        'source_profile = base\n',
        credentials='[dev]\ncredential_daemon = keys.dev\n',
    ),
    EdgeInput(
        'daemon-setting-upper-case-key',
        config='[profile dev]\nCREDENTIAL_DAEMON = keys.dev\n',
    ),
    EdgeInput(
        'daemon-setting-in-decoy-section',
        config=(
            '[profile dev]x]\ncredential_daemon = keys.decoy\n'
            '[profile dev]\nregion = us-west-2\n'
        ),
    ),
    EdgeInput(
        'daemon-setting-on-sso-profile-without-role',
        config=(
            '[profile dev]\nsso_session = acme\n'
            'credential_daemon = sso.acme\n'
            '[sso-session acme]\n'
            'sso_start_url = https://d-1234567890.awsapps.com/start\n'
            'sso_region = us-east-1\n'
        ),
        targets=((PROFILE, 'dev'), (SSO_SESSION, 'acme')),
    ),
    EdgeInput(
        'daemon-setting-on-sso-profile',
        config=(
            '[profile dev]\nsso_session = acme\n'
            'sso_account_id = 111122223333\nsso_role_name = Admin\n'
            'credential_daemon = sso.acme\n'
            '[sso-session acme]\n'
            'sso_start_url = https://d-1234567890.awsapps.com/start\n'
            'sso_region = us-east-1\n'
        ),
        targets=((PROFILE, 'dev'), (SSO_SESSION, 'acme')),
    ),
    EdgeInput(
        'daemon-setting-on-sso-profile-with-missing-session',
        config=(
            '[profile dev]\nsso_session = missing\n'
            'sso_account_id = 111122223333\nsso_role_name = Admin\n'
            'credential_daemon = sso.missing\n'
        ),
    ),
    # Profiles that use another profile's keys, or another source.
    EdgeInput(
        'source-profile-users',
        config=(
            '[profile dev]\nregion = us-west-2\n'
            '[profile admin]\nrole_arn = arn:aws:iam::111122223333:role/A\n'
            'source_profile = dev\n'
            '[profile web]\nrole_arn = arn:aws:iam::111122223333:role/W\n'
            'source_profile = dev\nweb_identity_token_file = /nonexistent/edge-token\n'
            '[profile nosource]\nsource_profile = dev\n'
            '[profile both]\nrole_arn = arn:aws:iam::111122223333:role/B\n'
            'source_profile = dev\ncredential_source = Environment\n'
        ),
        credentials='[dev]\n' + _KEYS,
    ),
    EdgeInput(
        'source-profile-split-across-files',
        config=(
            '[profile dev]\nregion = us-west-2\n'
            '[profile split]\nrole_arn = arn:aws:iam::111122223333:role/S\n'
        ),
        credentials='[dev]\n' + _KEYS + '[split]\nsource_profile = dev\n',
    ),
    EdgeInput(
        'keys-and-credential-process-in-credentials',
        config='[profile dev]\ncredential_process = {process}\n',
        credentials='[dev]\n' + _KEYS,
    ),
    EdgeInput(
        'keys-and-credential-process-in-config',
        config='[profile dev]\ncredential_process = {process}\n' + _KEYS,
    ),
    EdgeInput(
        'keys-and-role-arn',
        config='[profile dev]\nrole_arn = arn:aws:iam::111122223333:role/R\n'
        'source_profile = base\n[profile base]\n' + _KEYS,
        credentials='[dev]\n' + _KEYS,
    ),
    EdgeInput(
        'keys-and-sso-profile-without-role',
        config=(
            '[profile dev]\nsso_session = acme\n'
            '[sso-session acme]\n'
            'sso_start_url = https://d-1234567890.awsapps.com/start\n'
            'sso_region = us-east-1\n'
        ),
        credentials='[dev]\n' + _KEYS,
    ),
    EdgeInput(
        'keys-and-login-session',
        config='[profile dev]\nlogin_session = arn:aws:iam::111122223333:user/u\n',
        credentials='[dev]\n' + _KEYS,
    ),
    EdgeInput(
        'login-session-in-profile-default',
        config=(
            '[profile default]\nregion = us-west-2\n'
            'login_session = arn:aws:iam::111122223333:user/u\n'
        ),
        targets=((PROFILE, 'default'),),
    ),
    EdgeInput(
        'login-session-in-two-space-header',
        config=(
            '[profile  dev]\nregion = us-west-2\n'
            'login_session = arn:aws:iam::111122223333:user/u\n'
        ),
    ),
    EdgeInput(
        'login-session-in-quoted-header',
        config=(
            '[profile "dev"]\nregion = us-west-2\n'
            'login_session = arn:aws:iam::111122223333:user/u\n'
        ),
    ),
    # SSO group members, as the sign-in points them.
    EdgeInput(
        'sso-group-members',
        config=(
            '[profile dev]\nsso_session = acme\n'
            'sso_account_id = 111122223333\nsso_role_name = Admin\n'
            '[profile norole]\nsso_session = acme\n'
            '[profile accountonly]\nsso_session = acme\n'
            'sso_account_id = 111122223333\n'
            '[profile withrole]\nsso_session = acme\n'
            'sso_account_id = 111122223333\nsso_role_name = Admin\n'
            'role_arn = arn:aws:iam::111122223333:role/R\n'
            'source_profile = dev\n'
            '[profile webid]\nsso_session = acme\n'
            'sso_account_id = 111122223333\nsso_role_name = Admin\n'
            'web_identity_token_file = /nonexistent/edge-token\n'
            '[profile badaccount]\nsso_session = acme\n'
            'sso_account_id = 1111\nsso_role_name = Admin\n'
            '[profile "my p"]\nsso_session = acme\n'
            'sso_account_id = 111122223333\nsso_role_name = Admin\n'
            '[sso-session acme]\n'
            'sso_start_url = https://d-1234567890.awsapps.com/start\n'
            'sso_region = us-east-1\n'
        ),
        credentials='[split]\nsso_session = acme\n',
        targets=((PROFILE, 'dev'), (SSO_SESSION, 'acme')),
    ),
    EdgeInput(
        'sso-legacy-members',
        config=(
            '[profile dev]\n'
            'sso_start_url = https://d-1234567890.awsapps.com/start\n'
            'sso_region = us-east-1\n'
            'sso_account_id = 111122223333\nsso_role_name = Admin\n'
            '[profile other]\n'
            'sso_start_url = https://d-1234567890.awsapps.com/start\n'
            'sso_region = us-east-1\n'
            'sso_account_id = 222222222222\nsso_role_name = Admin\n'
        ),
    ),
    EdgeInput(
        'daemon-setting-in-profile-default-only',
        config=(
            '[profile default]\nregion = us-west-2\n'
            'credential_daemon = keys.default\n'
        ),
        targets=((PROFILE, 'default'),),
    ),
    EdgeInput(
        'daemon-setting-in-quoted-header',
        config='[profile "dev"]\nregion = us-west-2\ncredential_daemon = keys.dev\n',
    ),
    EdgeInput(
        'daemon-setting-in-two-space-header',
        config='[profile  dev]\nregion = us-west-2\ncredential_daemon = keys.dev\n',
    ),
    EdgeInput(
        'credentials-bracket-decoy-first',
        credentials='[dev]x]\nregion = eu-west-1\n[dev]\n' + _KEYS,
    ),
    EdgeInput(
        'wrapped-token-in-config',
        config='[profile dev]\nregion = us-west-2\n'
        + _KEYS
        + 'aws_session_token = IQoJb3\n  ZXIQoJ==\n',
    ),
    EdgeInput(
        'sso-session-name-with-bracket',
        config=(
            '[profile dev]\nsso_session = acme]x\n'
            'sso_account_id = 111122223333\nsso_role_name = Admin\n'
            '[sso-session acme]x]\n'
            'sso_start_url = https://d-1234567890.awsapps.com/start\n'
            'sso_region = us-east-1\n'
        ),
        targets=((PROFILE, 'dev'), (SSO_SESSION, 'acme]x')),
    ),
    EdgeInput(
        'sso-member-name-with-bracket',
        config=(
            '[profile dev]\nsso_session = acme\n'
            'sso_account_id = 111122223333\nsso_role_name = Admin\n'
            '[profile dev]x]\nsso_session = acme\n'
            'sso_account_id = 111122223333\nsso_role_name = Admin\n'
            '[sso-session acme]\n'
            'sso_start_url = https://d-1234567890.awsapps.com/start\n'
            'sso_region = us-east-1\n'
        ),
        targets=((PROFILE, 'dev'), (PROFILE, 'dev]x'), (SSO_SESSION, 'acme')),
    ),
    # sso-session headers.
    EdgeInput(
        'sso-session-plain',
        config=(
            '[sso-session acme]\n'
            'sso_start_url = https://d-1234567890.awsapps.com/start\n'
            'sso_region = us-east-1\n'
        ),
        targets=((SSO_SESSION, 'acme'),),
    ),
    EdgeInput(
        'sso-session-double-quoted',
        config=(
            '[sso-session "my s"]\n'
            'sso_start_url = https://d-1234567890.awsapps.com/start\n'
            'sso_region = us-east-1\n'
        ),
        targets=((SSO_SESSION, 'my s'),),
    ),
    EdgeInput(
        'sso-session-single-quoted',
        config=(
            "[sso-session 'my s']\n"
            'sso_start_url = https://d-1234567890.awsapps.com/start\n'
            'sso_region = us-east-1\n'
        ),
        targets=((SSO_SESSION, 'my s'),),
    ),
    EdgeInput(
        'sso-session-double-space',
        config=(
            '[sso-session  acme]\n'
            'sso_start_url = https://d-1234567890.awsapps.com/start\n'
            'sso_region = us-east-1\n'
        ),
        targets=((SSO_SESSION, 'acme'),),
    ),
    EdgeInput(
        'sso-session-bracket-decoy-first',
        config=(
            '[sso-session acme]x]\nsso_region = eu-west-1\n'
            '[sso-session acme]\n'
            'sso_start_url = https://d-1234567890.awsapps.com/start\n'
            'sso_region = us-east-1\n'
        ),
        targets=((SSO_SESSION, 'acme'), (SSO_SESSION, 'acme]x')),
    ),
    EdgeInput(
        'sso-session-and-profile-same-name',
        config=(
            '[profile acme]\nregion = us-west-2\n'
            '[sso-session acme]\n'
            'sso_start_url = https://d-1234567890.awsapps.com/start\n'
            'sso_region = us-east-1\n'
        ),
        targets=((PROFILE, 'acme'), (SSO_SESSION, 'acme')),
    ),
)


def edge_ids(cases):
    return [case.id for case in cases]


def cases_with(kind):
    """The shapes that look up a name of ``kind``."""
    return [case for case in EDGE_INPUTS if case.names(kind)]


class EdgeFiles:
    """One shape's files, written under ``directory``, with the environment
    set through ``monkeypatch`` as botocore would see it."""

    def __init__(self, case, directory, monkeypatch):
        self.case = case
        self.directory = str(directory)
        self.config_path = os.path.join(self.directory, 'config')
        self.credentials_path = os.path.join(self.directory, 'credentials')
        config_setting = self.config_path
        credentials_setting = self.credentials_path
        config_text = case.config.replace(
            '{process}', _process(self.directory)
        )
        case = replace(case, config=config_text)
        if case.paths == SAME_FILE:
            self.credentials_path = self.config_path
            credentials_setting = config_setting
            self._files = {self.config_path: case.config + case.credentials}
        else:
            self._files = {
                self.config_path: case.config,
                self.credentials_path: case.credentials,
            }
        if case.paths == ENV_VAR:
            monkeypatch.setenv('EDGE_DIR', self.directory)
            config_setting = os.path.join('$EDGE_DIR', 'config')
            credentials_setting = os.path.join('$EDGE_DIR', 'credentials')
        monkeypatch.setenv('AWS_CONFIG_FILE', config_setting)
        monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', credentials_setting)
        monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')
        # A write to a path botocore doesn't read lands here, not in the
        # checkout.
        self._cwd = os.path.join(self.directory, 'cwd')
        self.reset()
        monkeypatch.chdir(self._cwd)
        for name, value in case.env.items():
            monkeypatch.setenv(name, value)

    def reset(self):
        """Write the shape's files again, so each name's write starts from
        them."""
        for path, text in self._files.items():
            _write(path, text)
        os.makedirs(self._cwd, exist_ok=True)
        for entry in os.listdir(self._cwd):
            path = os.path.join(self._cwd, entry)
            if os.path.isdir(path):
                shutil.rmtree(path)
            else:
                os.remove(path)

    def session(self, profile=None):
        return botocore.session.Session(profile=profile)


def _process(directory):
    # A credential_process that prints keys, on any OS.
    script = os.path.join(directory, 'process.py')
    keys = {
        'Version': 1,
        'AccessKeyId': 'AKIAPROCESS',
        'SecretAccessKey': 'processsecret',
    }
    with open(script, 'w') as f:
        f.write(f'print({json.dumps(json.dumps(keys))})\n')
    return f'"{sys.executable}" "{script}"'


def _write(path, text):
    # Binary, so CRLF and a BOM reach the file as written.
    with open(path, 'wb') as f:
        f.write(text.encode('utf-8'))


class Failed:
    """A read botocore refuses: compared by the error's class name."""

    def __init__(self, error):
        self.kind = type(error).__name__

    def __eq__(self, other):
        return isinstance(other, Failed) and other.kind == self.kind

    def __repr__(self):
        return f'Failed({self.kind})'


def outcome(read):
    """``read()``, or ``Failed`` for the botocore error it raises."""
    try:
        return read()
    except BotoCoreError as e:
        return Failed(e)


def botocore_raw(path):
    """The file as botocore parses it, before profiles are built."""
    return raw_config_parse(path)


def botocore_section(path, kind, name):
    """The values botocore's config loader reads for ``name`` of ``kind``
    from the config file at ``path`` alone, or None."""
    loaded = build_profile_map(raw_config_parse(path))
    key = 'sso_sessions' if kind == SSO_SESSION else 'profiles'
    return loaded[key].get(name)


def botocore_header(raw, kind, name):
    """The header, as written, of the section whose values botocore's
    loader uses for ``name`` of ``kind``, or None."""
    marker = '__edge_header__'
    marked = {header: {marker: header} for header in raw}
    key = 'sso_sessions' if kind == SSO_SESSION else 'profiles'
    found = build_profile_map(marked)[key].get(name)
    return None if found is None else found[marker]


def botocore_credentials_section(path, name):
    """The credentials file's section for ``name``, as the shared
    credentials provider reads it, or None."""
    return raw_config_parse(path).get(name)


@dataclass(frozen=True)
class Resolved:
    """How botocore's chain resolves a profile, with the daemon credential
    it asked for."""

    method: str
    access_key: str = None
    token: str = None
    daemon_name: str = None


# Methods whose keys are read without a call to AWS.
_LOCAL_METHODS = (
    'env',
    'shared-credentials-file',
    'config-file',
    'credential-daemon',
)


def botocore_resolves(session):
    """``Resolved`` for the session's profile, or ``Failed``, with no daemon
    called and no role assumed."""
    asked = []
    with answered_daemon_fetch(asked):
        try:
            credentials = session.get_credentials()
        except (BotoCoreError, OSError) as e:
            # OSError: a web_identity_token_file that doesn't exist.
            return Failed(e)
        if credentials is None:
            return Resolved(method=None)
        if credentials.method not in _LOCAL_METHODS:
            return Resolved(method=credentials.method)
        frozen = credentials.get_frozen_credentials()
    daemon = asked[0] if asked else (None, None)
    return Resolved(
        method=credentials.method,
        access_key=frozen.access_key,
        token=frozen.token,
        daemon_name=daemon[0],
    )


def answered_daemon_fetch(asked):
    """Patch ``CredentialDaemonFetcher`` to answer every fetch, appending
    ``(name, (account_id, role_name))`` to ``asked``."""

    def fetch(fetcher):
        asked.append(
            (
                fetcher._credential_name,
                (fetcher._account_id, fetcher._role_name),
            )
        )
        return {
            'access_key': 'AKIADAEMON',
            'secret_key': 'daemonsecret',
            'token': 'daemontoken',
            'expiry_time': '2099-01-01T00:00:00Z',
        }

    patcher = mock.patch.object(
        CredentialDaemonFetcher,
        'fetch_credentials',
        autospec=True,
        side_effect=fetch,
    )
    return patcher
