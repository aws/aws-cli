# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest

from awscli.testutils import create_clidriver

INVALID = 'Invalid value "{value}" for credential_storage in {where}. Use "daemon" or "file".'


def aws(*args):
    return create_clidriver().main(list(args))


def read(aws_dir, name):
    path = aws_dir / name
    return path.read_text() if path.exists() else None


@pytest.mark.parametrize(
    'value', ['daemn', 'files', 'deamon', 'yes', 'daemon file', '']
)
def test_invalid_value_is_refused_and_nothing_written(aws_dir, capsys, value):
    (aws_dir / 'config').write_text('[profile dev]\nregion = us-west-2\n')
    rc = aws(
        'configure', 'set', 'credential_storage', value, '--profile', 'dev'
    )
    assert rc == 252
    err = capsys.readouterr().err
    assert INVALID.format(value=value, where='profile "dev"') in err
    assert read(aws_dir, 'config') == '[profile dev]\nregion = us-west-2\n'


@pytest.mark.parametrize('value', ['daemon', 'file', 'Daemon', ' FILE '])
def test_valid_value_is_written_as_typed(aws_dir, capsys, value):
    (aws_dir / 'config').write_text('[profile dev]\nregion = us-west-2\n')
    rc = aws(
        'configure', 'set', 'credential_storage', value, '--profile', 'dev'
    )
    assert rc == 0
    assert capsys.readouterr().err == ''
    assert read(aws_dir, 'config') == (
        f'[profile dev]\nregion = us-west-2\ncredential_storage = {value}\n'
    )


def test_default_profile_is_checked(aws_dir, capsys):
    rc = aws('configure', 'set', 'credential_storage', 'daemn')
    assert rc == 252
    err = capsys.readouterr().err
    assert INVALID.format(value='daemn', where='profile "default"') in err
    assert read(aws_dir, 'config') == ''


@pytest.mark.parametrize(
    'varname, where',
    [
        ('profile.dev.credential_storage', 'profile "dev"'),
        ('default.credential_storage', 'profile "default"'),
    ],
)
def test_qualified_name_is_checked(aws_dir, capsys, varname, where):
    rc = aws('configure', 'set', varname, 'daemn')
    assert rc == 252
    assert (
        INVALID.format(value='daemn', where=where) in capsys.readouterr().err
    )
    assert read(aws_dir, 'config') == ''


@pytest.mark.parametrize(
    'section_args',
    [['--profile', 'dev'], ['--sso-session', 'acme'], []],
)
def test_nested_value_is_refused(aws_dir, capsys, section_args):
    rc = aws(
        'configure', 'set', 'credential_storage.mode', 'daemon', *section_args
    )
    assert rc == 252
    assert (
        'credential_storage takes a single value, "daemon" or "file", so '
        "credential_storage.mode can't be set." in capsys.readouterr().err
    )
    assert read(aws_dir, 'config') == ''


def test_profile_from_the_environment_is_checked(aws_dir, capsys, monkeypatch):
    monkeypatch.setenv('AWS_PROFILE', 'dev')
    rc = aws('configure', 'set', 'credential_storage', 'daemn')
    assert rc == 252
    err = capsys.readouterr().err
    assert INVALID.format(value='daemn', where='profile "dev"') in err
    assert read(aws_dir, 'config') == ''


@pytest.mark.parametrize(
    'args, credentials',
    [
        (['credential_storage', 'daemon'], '[default]\n'),
        (['default.credential_storage', 'daemon'], '[default]\n'),
        (['profile.dev.credential_storage', 'daemon'], '[dev]\n'),
    ],
)
def test_credentials_file_refusal_for_any_way_of_naming_the_profile(
    aws_dir, capsys, args, credentials
):
    (aws_dir / 'credentials').write_text(
        credentials + 'credential_storage = file\n'
    )
    rc = aws('configure', 'set', *args)
    assert rc == 253
    assert 'which overrides' in capsys.readouterr().err
    assert read(aws_dir, 'config') == ''


def test_environment_variable_does_not_change_the_check(
    aws_dir, capsys, monkeypatch
):
    monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'daemon')
    rc = aws(
        'configure', 'set', 'credential_storage', 'daemn', '--profile', 'dev'
    )
    assert rc == 252
    assert read(aws_dir, 'config') == ''
    monkeypatch.setenv('AWS_CREDENTIAL_STORAGE', 'daemn')
    rc = aws(
        'configure', 'set', 'credential_storage', 'file', '--profile', 'dev'
    )
    assert rc == 0
    assert read(aws_dir, 'config') == (
        '[profile dev]\ncredential_storage = file\n'
    )


def test_credentials_file_with_another_value_is_refused(aws_dir, capsys):
    (aws_dir / 'config').write_text('[profile dev]\nregion = us-west-2\n')
    (aws_dir / 'credentials').write_text('[dev]\ncredential_storage = file\n')
    rc = aws(
        'configure', 'set', 'credential_storage', 'daemon', '--profile', 'dev'
    )
    assert rc == 253
    assert (
        f"Profile 'dev' sets credential_storage in {aws_dir / 'credentials'}, "
        f"which overrides {aws_dir / 'config'}. Move it to "
        f"{aws_dir / 'config'}, then run the command again."
    ) in capsys.readouterr().err
    assert read(aws_dir, 'config') == '[profile dev]\nregion = us-west-2\n'
    assert read(aws_dir, 'credentials') == (
        '[dev]\ncredential_storage = file\n'
    )


def test_credentials_file_with_the_same_value_is_fine(aws_dir):
    (aws_dir / 'credentials').write_text('[dev]\ncredential_storage = File\n')
    rc = aws(
        'configure', 'set', 'credential_storage', 'file', '--profile', 'dev'
    )
    assert rc == 0
    assert read(aws_dir, 'config') == (
        '[profile dev]\ncredential_storage = file\n'
    )


def test_credentials_file_of_another_profile_is_ignored(aws_dir):
    (aws_dir / 'credentials').write_text('[prod]\ncredential_storage = file\n')
    rc = aws(
        'configure', 'set', 'credential_storage', 'daemon', '--profile', 'dev'
    )
    assert rc == 0
    assert read(aws_dir, 'config') == (
        '[profile dev]\ncredential_storage = daemon\n'
    )


def test_invalid_value_is_refused_before_the_credentials_file(aws_dir, capsys):
    (aws_dir / 'credentials').write_text('[dev]\ncredential_storage = file\n')
    rc = aws(
        'configure', 'set', 'credential_storage', 'daemn', '--profile', 'dev'
    )
    assert rc == 252
    assert 'Invalid value "daemn"' in capsys.readouterr().err


def test_sso_session_invalid_value_is_refused(aws_dir, capsys):
    (aws_dir / 'config').write_text(
        '[sso-session acme]\nsso_region = us-east-1\n'
    )
    rc = aws(
        'configure',
        'set',
        'credential_storage',
        'daemn',
        '--sso-session',
        'acme',
    )
    assert rc == 252
    err = capsys.readouterr().err
    assert INVALID.format(value='daemn', where='sso-session "acme"') in err
    assert read(aws_dir, 'config') == (
        '[sso-session acme]\nsso_region = us-east-1\n'
    )


def test_sso_session_valid_value_is_written(aws_dir):
    (aws_dir / 'config').write_text(
        '[sso-session acme]\nsso_region = us-east-1\n'
    )
    # The credentials file has no [sso-session] sections, so it's never
    # read for one.
    (aws_dir / 'credentials').write_text('[acme]\ncredential_storage = file\n')
    rc = aws(
        'configure',
        'set',
        'credential_storage',
        'Daemon',
        '--sso-session',
        'acme',
    )
    assert rc == 0
    assert read(aws_dir, 'config') == (
        '[sso-session acme]\nsso_region = us-east-1\n'
        'credential_storage = Daemon\n'
    )


@pytest.mark.parametrize(
    'args, expected',
    [
        (
            ['plugins.credential_storage', 'daemn'],
            '[plugins]\ncredential_storage = daemn\n',
        ),
        (
            ['credential_storage', 'daemn', '--services', 'local'],
            '[services local]\ncredential_storage = daemn\n',
        ),
        # A profile whose name is part of "plugins" is written to a section
        # of its own name, which isn't read as a profile.
        (
            ['credential_storage', 'daemn', '--profile', 'plug'],
            '[plug]\ncredential_storage = daemn\n',
        ),
    ],
)
def test_sections_that_are_not_read_are_not_checked(aws_dir, args, expected):
    rc = aws('configure', 'set', *args)
    assert rc == 0
    assert read(aws_dir, 'config') == expected


@pytest.mark.parametrize(
    'args, config',
    [
        (['region', 'daemn'], '[profile dev]\nregion = daemn\n'),
        (
            ['credential_daemon', 'keys.dev'],
            '[profile dev]\ncredential_daemon = keys.dev\n',
        ),
        (
            ['credential_storagex', 'daemn'],
            '[profile dev]\ncredential_storagex = daemn\n',
        ),
    ],
)
def test_other_settings_are_written_as_before(aws_dir, args, config):
    # A credentials file credential_storage only matters for
    # credential_storage itself.
    (aws_dir / 'credentials').write_text('[dev]\ncredential_storage = file\n')
    rc = aws('configure', 'set', *args, '--profile', 'dev')
    assert rc == 0
    assert read(aws_dir, 'config') == config
