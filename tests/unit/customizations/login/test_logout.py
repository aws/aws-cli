# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import json
from argparse import Namespace

import pytest
from botocore.utils import generate_login_cache_key

from awscli.customizations.login.logout import LogoutCommand
from tests.unit.customizations.login.helpers import (
    OTHER_SESSION_ARN,
    SESSION_ARN,
)

LOGIN_TOKEN = {
    'accessToken': {
        'accessKeyId': 'ASIATESTACCESSKEY',
        'secretAccessKey': 'secret',
        'sessionToken': 'token',
    },
    'refreshToken': 'refresh',
}


def cache_file(cache_dir, session_arn):
    return cache_dir / f'{generate_login_cache_key(session_arn)}.json'


def write_token(cache_dir, session_arn):
    path = cache_file(cache_dir, session_arn)
    path.write_text(json.dumps(LOGIN_TOKEN))
    return path


def run_logout(session, cache_dir, logout_all=False):
    command = LogoutCommand(session, cache_dir=str(cache_dir))
    return command._run_main(Namespace(all=logout_all), Namespace())


def test_logout_deletes_only_the_login_cache_file_for_the_profile(
    make_session, write_config, cache_dir, capsys
):
    write_config(
        f'[profile mine]\nlogin_session = {SESSION_ARN}\n'
        f'[profile other]\nlogin_session = {OTHER_SESSION_ARN}\n'
    )
    mine = write_token(cache_dir, SESSION_ARN)
    other = write_token(cache_dir, OTHER_SESSION_ARN)

    assert run_logout(make_session('mine'), cache_dir) == 0

    assert not mine.exists()
    assert other.exists()
    out = capsys.readouterr().out
    assert "Removed cached login credentials for profile 'mine'" in out


def test_logout_uses_default_profile_when_none_is_selected(
    make_session, write_config, cache_dir, capsys
):
    write_config(f'[default]\nlogin_session = {SESSION_ARN}\n')
    token_file = write_token(cache_dir, SESSION_ARN)

    assert run_logout(make_session(), cache_dir) == 0

    assert not token_file.exists()
    assert "profile 'default'" in capsys.readouterr().out


def test_logout_reports_success_when_cache_file_is_already_gone(
    make_session, write_config, cache_dir, capsys
):
    write_config(f'[profile mine]\nlogin_session = {SESSION_ARN}\n')

    assert run_logout(make_session('mine'), cache_dir) == 0

    assert "Removed cached login credentials for profile 'mine'" in (
        capsys.readouterr().out
    )


def test_logout_warns_when_profile_has_no_login_session(
    make_session, write_config, cache_dir, capsys
):
    write_config('[profile mine]\nregion = us-west-2\n')
    other = write_token(cache_dir, SESSION_ARN)

    assert run_logout(make_session('mine'), cache_dir) == 0

    captured = capsys.readouterr()
    assert (
        captured.err == "warning: no login session found for profile 'mine'\n"
    )
    assert captured.out == ''
    assert other.exists()


def test_logout_all_deletes_every_login_token_and_leaves_other_files(
    make_session, write_config, cache_dir, capsys
):
    write_config('[default]\nregion = us-west-2\n')
    deleted = [
        write_token(cache_dir, SESSION_ARN),
        write_token(cache_dir, OTHER_SESSION_ARN),
    ]
    sso_token = cache_dir / 'sso-token.json'
    sso_token.write_text(json.dumps({'accessToken': 'sso-access-token'}))
    not_json = cache_dir / 'notes.txt'
    not_json.write_text('not json')
    no_access_token = cache_dir / 'empty.json'
    no_access_token.write_text(json.dumps({'refreshToken': 'refresh'}))

    assert run_logout(make_session(), cache_dir, logout_all=True) == 0

    assert not any(path.exists() for path in deleted)
    assert sso_token.exists()
    assert not_json.exists()
    assert no_access_token.exists()
    assert capsys.readouterr().out.startswith(
        'Removed 2 cached login credentials. '
    )


def test_logout_all_uses_singular_message_for_one_token(
    make_session, cache_dir, capsys
):
    write_token(cache_dir, SESSION_ARN)

    run_logout(make_session(), cache_dir, logout_all=True)

    assert capsys.readouterr().out.startswith(
        'Removed 1 cached login credential. '
    )


def test_logout_all_reports_when_no_login_tokens_are_cached(
    make_session, cache_dir, capsys
):
    (cache_dir / 'sso-token.json').write_text(json.dumps({'foo': 'bar'}))

    assert run_logout(make_session(), cache_dir, logout_all=True) == 0

    assert capsys.readouterr().out == 'No cached login session tokens found.\n'


def test_logout_all_handles_missing_cache_directory(
    make_session, tmp_path, capsys
):
    missing = tmp_path / 'does-not-exist'

    assert run_logout(make_session(), missing, logout_all=True) == 0

    assert capsys.readouterr().out == 'No cached login session tokens found.\n'
