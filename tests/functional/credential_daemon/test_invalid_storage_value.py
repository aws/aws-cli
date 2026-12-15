# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import datetime
import re
import textwrap

import pytest

from awscli.testutils import create_clidriver
from tests import mock

ACCESS_KEY = 'AKIAIOSFODNN7EXAMPLE'
SECRET_KEY = 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY'
DEVICE = 'arn:aws:iam::111122223333:mfa/src'
SOURCE = f'[profile src]\nmfa_serial = {DEVICE}\n'
SOURCE_KEYS = (
    f'[src]\naws_access_key_id = {ACCESS_KEY}\n'
    f'aws_secret_access_key = {SECRET_KEY}\n'
)
STS_RESPONSE = {
    'Credentials': {
        'AccessKeyId': 'ASIAIOSFODNN7EXAMPLE',
        'SecretAccessKey': 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYzEXAMPLEKEY',
        'SessionToken': 'SESSION_TOKEN',
        'Expiration': datetime.datetime(
            2023, 5, 19, 18, 6, 10, tzinfo=datetime.timezone.utc
        ),
    }
}
ENV_TYPO = (
    'Invalid value "deamon" for AWS_CREDENTIAL_STORAGE. Use "daemon" or '
    '"file".'
)
SAVED_TYPO = (
    'Invalid value "deamon" for credential_storage in profile "dev". Use '
    '"daemon" or "file".'
)


@pytest.fixture(autouse=True)
def home(home_aws_dir, monkeypatch):
    for name in (
        'AWS_PROFILE',
        'AWS_DEFAULT_PROFILE',
        'AWS_CREDENTIAL_STORAGE',
    ):
        monkeypatch.delenv(name, raising=False)
    (home_aws_dir / 'credentials').chmod(0o600)
    return home_aws_dir


@pytest.fixture
def sts():
    client = mock.Mock()
    client.get_session_token.return_value = STS_RESPONSE
    with mock.patch(
        'botocore.session.Session.create_client', return_value=client
    ):
        yield client.get_session_token


def write(home, config='', credentials=''):
    (home / 'config').write_text(textwrap.dedent(config))
    (home / 'credentials').write_text(textwrap.dedent(credentials))


def files(home):
    return (home / 'config').read_text(), (home / 'credentials').read_text()


def error(capsys):
    # Without the prefix. For a profile in neither file, the CLI's error
    # handler leaves out "An error occurred (Configuration): ", as it does
    # for any error then.
    err = capsys.readouterr().err.strip()
    return re.sub(r'^aws: \[ERROR\]: (An error occurred \(\w+\): )?', '', err)


def configure(*typed):
    with mock.patch(
        'awscli.customizations.configure.configure.compat_input',
        side_effect=list(typed),
    ):
        return create_clidriver().main(['configure', '--profile', 'dev'])


def configure_set(name, value):
    return create_clidriver().main(
        ['configure', 'set', name, value, '--profile', 'dev']
    )


def mfa_login(target):
    with mock.patch(
        'awscli.customizations.configure.mfalogin.compat_input',
        side_effect=['123456'],
    ):
        return create_clidriver().main(
            [
                'configure',
                'mfa-login',
                '--profile',
                'src',
                '--update-profile',
                target,
            ]
        )


# The same typo, AWS_CREDENTIAL_STORAGE=deamon or credential_storage =
# deamon, refuses aws configure, aws configure set and aws configure
# mfa-login alike, before anything is written: it may have meant daemon,
# and the keys would then be in a file the customer meant to keep them
# out of.
TYPOS = [
    pytest.param('', 'deamon', ENV_TYPO, id='variable'),
    pytest.param(
        '[profile dev]\ncredential_storage = deamon\n',
        None,
        SAVED_TYPO,
        id='saved',
    ),
    pytest.param(
        '[profile dev]\ncredential_storage = file\n',
        'deamon',
        ENV_TYPO,
        id='variable-over-saved-file',
    ),
]


@pytest.mark.parametrize('config, env, message', TYPOS)
def test_aws_configure_refuses_the_typo(
    home, capsys, monkeypatch, config, env, message
):
    write(home, config)
    if env is not None:
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', env)
    before = files(home)
    assert configure(ACCESS_KEY, SECRET_KEY, '', '') == 253
    assert error(capsys) == message
    assert files(home) == before


@pytest.mark.parametrize('config, env, message', TYPOS)
@pytest.mark.parametrize(
    'name, value',
    [('aws_access_key_id', ACCESS_KEY), ('aws_session_token', 'token')],
)
def test_aws_configure_set_refuses_the_typo(
    home, capsys, monkeypatch, config, env, message, name, value
):
    write(home, config)
    if env is not None:
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', env)
    before = files(home)
    assert configure_set(name, value) == 253
    assert error(capsys) == message
    assert files(home) == before


@pytest.mark.parametrize('config, env, message', TYPOS)
def test_aws_configure_mfa_login_refuses_the_typo(
    home, capsys, monkeypatch, sts, config, env, message
):
    write(home, SOURCE + config, SOURCE_KEYS)
    if env is not None:
        monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', env)
    before = files(home)
    assert mfa_login('dev') == 253
    assert error(capsys) == message
    sts.assert_not_called()
    assert files(home) == before


@pytest.mark.parametrize('command', ['set', 'mfa-login'])
def test_a_saved_value_that_isnt_one_line_is_refused(
    home, capsys, sts, command
):
    # An indented line after the key makes the value a dict.
    config = '[profile dev]\ncredential_storage =\n  daemon = x\n'
    write(home, SOURCE + config, SOURCE_KEYS)
    before = files(home)
    if command == 'set':
        rc = configure_set('aws_access_key_id', ACCESS_KEY)
    else:
        rc = mfa_login('dev')
    assert rc == 253
    assert error(capsys) == (
        'Invalid value for credential_storage in profile "dev": it isn\'t '
        'a single value. Use "daemon" or "file", on the same line as the '
        'key.'
    )
    sts.assert_not_called()
    assert files(home) == before


def test_aws_configure_mfa_login_refuses_the_typo_for_a_new_profile(
    home, capsys, monkeypatch, sts
):
    write(home, SOURCE, SOURCE_KEYS)
    monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'deamon')
    before = files(home)
    assert mfa_login('new') == 253
    assert error(capsys) == ENV_TYPO
    sts.assert_not_called()
    assert files(home) == before


# Where aws configure doesn't read the storage for keys, aws configure set
# and mfa-login don't either: an SSO profile with no account and no role,
# whose keys tools read from the files, and a profile with role_arn and
# source_profile. The keys are written as before.
NOT_READ = [
    pytest.param(
        '[profile dev]\nsso_session = acme\ncredential_storage = deamon\n',
        id='sso-without-role',
    ),
    pytest.param(
        '[profile dev]\nrole_arn = arn:aws:iam::111122223333:role/dev\n'
        'source_profile = src\ncredential_storage = deamon\n',
        id='role-arn',
    ),
    # Two sections for the profile: aws configure writes to the first
    # and tools read the last.
    pytest.param(
        '[profile dev]\nregion = us-west-2\n'
        '[profile  dev]\ncredential_storage = deamon\n',
        id='two-sections',
    ),
    # A section aws configure doesn't write to.
    pytest.param(
        '[profile  dev]\ncredential_storage = deamon\n',
        id='section-not-written',
    ),
]


@pytest.mark.parametrize('config', NOT_READ)
def test_aws_configure_set_writes_where_storage_isnt_read(
    home, capsys, monkeypatch, config
):
    write(home, config)
    monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'deamon')
    assert configure_set('aws_access_key_id', ACCESS_KEY) == 0
    assert files(home)[1] == f'[dev]\naws_access_key_id = {ACCESS_KEY}\n'


@pytest.mark.parametrize('config', NOT_READ)
def test_aws_configure_mfa_login_writes_where_storage_isnt_read(
    home, capsys, monkeypatch, sts, config
):
    write(home, SOURCE + config, SOURCE_KEYS)
    monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'deamon')
    assert mfa_login('dev') == 0
    assert '[dev]\naws_access_key_id = ASIAIOSFODNN7EXAMPLE' in files(home)[1]


def test_aws_configure_writes_a_role_arn_profiles_keys_as_before(
    home, capsys, monkeypatch
):
    # The profile aws configure set and mfa-login match above.
    write(home, NOT_READ[1].values[0])
    monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'deamon')
    assert configure(ACCESS_KEY, SECRET_KEY, '', '') == 0
    assert files(home)[1] == (
        f'[dev]\naws_access_key_id = {ACCESS_KEY}\n'
        f'aws_secret_access_key = {SECRET_KEY}\n'
    )
