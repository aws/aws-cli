# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import botocore.session
import pytest

from awscli.customizations.credential_daemon.storage.profiles import (
    ShadowedWriteError,
)
from awscli.customizations.credential_daemon.storage.set_value import (
    check_set_value,
)
from awscli.customizations.exceptions import ParamValidationError


def real_session(tmp_path, config='', credentials=None):
    config_file = tmp_path / 'config'
    config_file.write_text(config)
    credentials_file = tmp_path / 'credentials'
    if credentials is not None:
        credentials_file.write_text(credentials)
    session = botocore.session.Session()
    session.set_config_variable('config_file', str(config_file))
    session.set_config_variable('credentials_file', str(credentials_file))
    return session


@pytest.mark.parametrize('value', ['daemn', 'Files', 'd aemon', ''])
def test_invalid_value_for_a_profile(tmp_path, value):
    session = real_session(tmp_path)
    with pytest.raises(ParamValidationError) as e:
        check_set_value(session, 'credential_storage', value, profile='dev')
    assert str(e.value) == (
        f'Invalid value "{value}" for credential_storage in profile '
        f'"dev". Use "daemon" or "file".'
    )


def test_message_names_the_value_as_typed(tmp_path):
    session = real_session(tmp_path)
    with pytest.raises(ParamValidationError) as e:
        check_set_value(
            session, 'credential_storage', ' daemn ', profile='dev'
        )
    assert str(e.value) == (
        'Invalid value " daemn " for credential_storage in profile "dev". '
        'Use "daemon" or "file".'
    )


@pytest.mark.parametrize(
    'value', ['daemon', 'file', 'DAEMON', 'File', ' daemon ', '\tfile\t']
)
def test_valid_value_for_a_profile(tmp_path, value):
    session = real_session(tmp_path)
    assert (
        check_set_value(session, 'credential_storage', value, profile='dev')
        is None
    )


def test_nested_value_is_refused(tmp_path):
    session = real_session(tmp_path)
    with pytest.raises(ParamValidationError) as e:
        check_set_value(
            session, 'credential_storage', {'mode': 'daemon'}, profile='dev'
        )
    assert str(e.value) == (
        'credential_storage takes a single value, "daemon" or "file", so '
        "credential_storage.mode can't be set."
    )


def test_control_characters_are_stripped_from_the_message(tmp_path):
    session = real_session(tmp_path)
    with pytest.raises(ParamValidationError) as e:
        check_set_value(
            session, 'credential_storage', 'da\x1b[2Jemn', profile='d\x07ev'
        )
    assert '\x1b' not in str(e.value)
    assert '\x07' not in str(e.value)


@pytest.mark.parametrize(
    'credentials, value',
    [
        ('[dev]\ncredential_storage = file\n', 'daemon'),
        ('[dev]\ncredential_storage = daemon\n', 'file'),
        ('[dev]\ncredential_storage = daemn\n', 'file'),
    ],
)
def test_credentials_file_sets_another_value(tmp_path, credentials, value):
    session = real_session(tmp_path, credentials=credentials)
    with pytest.raises(ShadowedWriteError) as e:
        check_set_value(session, 'credential_storage', value, profile='dev')
    assert str(e.value) == (
        f"Profile 'dev' sets credential_storage in "
        f"{tmp_path / 'credentials'}, which overrides {tmp_path / 'config'}. "
        f"Move it to {tmp_path / 'config'}, then run the command again."
    )


@pytest.mark.parametrize(
    'credentials, value',
    [
        ('[dev]\ncredential_storage = file\n', 'file'),
        ('[dev]\ncredential_storage = File\n', ' FILE '),
        ('[dev]\naws_access_key_id = AKID\n', 'daemon'),
        ('[prod]\ncredential_storage = file\n', 'daemon'),
        (None, 'daemon'),
    ],
)
def test_credentials_file_does_not_shadow(tmp_path, credentials, value):
    session = real_session(tmp_path, credentials=credentials)
    assert (
        check_set_value(session, 'credential_storage', value, profile='dev')
        is None
    )


def test_invalid_value_is_reported_before_the_credentials_file(tmp_path):
    session = real_session(
        tmp_path, credentials='[dev]\ncredential_storage = file\n'
    )
    with pytest.raises(ParamValidationError):
        check_set_value(session, 'credential_storage', 'daemn', profile='dev')


def test_sso_session_invalid_value(tmp_path):
    session = real_session(tmp_path)
    with pytest.raises(ParamValidationError) as e:
        check_set_value(
            session,
            'credential_storage',
            'daemn',
            subsection=('sso-session', 'acme'),
        )
    assert str(e.value) == (
        'Invalid value "daemn" for credential_storage in sso-session "acme". '
        'Use "daemon" or "file".'
    )


def test_sso_session_does_not_read_the_credentials_file(tmp_path):
    session = real_session(
        tmp_path, credentials='[acme]\ncredential_storage = file\n'
    )
    assert (
        check_set_value(
            session,
            'credential_storage',
            'daemon',
            subsection=('sso-session', 'acme'),
        )
        is None
    )


@pytest.mark.parametrize(
    'profile, subsection',
    [(None, ('services', 'local')), (None, None)],
)
def test_sections_that_are_not_read_are_not_checked(
    tmp_path, profile, subsection
):
    session = real_session(tmp_path)
    assert (
        check_set_value(
            session,
            'credential_storage',
            'daemn',
            profile=profile,
            subsection=subsection,
        )
        is None
    )


@pytest.mark.parametrize(
    'varname', ['region', 'credential_daemon', 'Credential_Storage']
)
def test_other_settings_are_not_checked(tmp_path, varname):
    session = real_session(
        tmp_path, credentials='[dev]\ncredential_storage = file\n'
    )
    assert check_set_value(session, varname, 'daemn', profile='dev') is None


def test_environment_variable_is_not_read(tmp_path, monkeypatch):
    monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'daemn')
    session = real_session(tmp_path)
    assert (
        check_set_value(session, 'credential_storage', 'file', profile='dev')
        is None
    )
