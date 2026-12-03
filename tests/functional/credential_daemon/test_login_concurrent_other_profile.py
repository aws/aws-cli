# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import configparser
import json

from botocore.utils import generate_login_cache_key

from tests import mock
from tests.functional.credential_daemon.login_helpers import (
    FETCH_TOKEN,
    SAMPLE_ID_TOKEN,
    files_sign_in,
    login,
    read_config,
    write_config,
)
from tests.utils.credential_daemon import (
    DEFAULT_PRINCIPAL,
    KIND_LOGIN,
    NO_SESSION,
)

# The name the credential daemon gives DEFAULT_PRINCIPAL's aws login
# credential, and the session id both runs get for the same identity.
ALICE = 'login.123456789012-role-Admin'
SESSION_ID = DEFAULT_PRINCIPAL


def profile_value(config, profile, key):
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(config)
    return parser.get(f'profile {profile}', key, fallback=None)


def test_move_back_keeps_a_credential_another_run_just_named(
    fake, aws_dir, browser, capsys
):
    # Run A: `aws login --profile a` moves 'a' back to files. While A waits
    # for its browser, run B (`aws login --profile b`, daemon storage, the
    # same identity) signs in and writes [profile b] credential_daemon =
    # ALICE. A's after-write check must see 'b' and keep ALICE.
    fake.seed(ALICE, kind=KIND_LOGIN)
    write_config(
        aws_dir,
        f'''
        [profile a]
        credential_storage = file
        credential_daemon = {ALICE}
        ''',
    )
    b_output = {}

    def a_waits_for_its_browser(*args, **kwargs):
        # Run B, start to finish, in the time A's browser is open.
        login(fake, profile='b', storage_answer=True)
        b_output['config'] = read_config(aws_dir)
        b_output['out'] = capsys.readouterr().out
        return {'accessToken': 'x', 'idToken': SAMPLE_ID_TOKEN}, SESSION_ID

    fetch, base_uri, auth_code = files_sign_in()
    with mock.patch(FETCH_TOKEN, side_effect=a_waits_for_its_browser):
        with base_uri, auth_code:
            login(fake, profile='a')

    # B finished first: it signed in and named ALICE.
    assert f'Signed in as {DEFAULT_PRINCIPAL}' in b_output['out']
    assert profile_value(b_output['config'], 'b', 'credential_daemon') == (
        ALICE
    )
    config = read_config(aws_dir)
    assert profile_value(config, 'b', 'credential_daemon') == ALICE
    a_out = capsys.readouterr().out
    status = fake.credential(ALICE).status
    assert status != NO_SESSION, (
        f"[profile b] names {ALICE!r}, which run B just signed in, but "
        f"run A's move back signed it out (status {status!r}). Config "
        f'now:\n{config}\nA printed:\n{a_out}'
    )


def test_first_move_keeps_a_session_file_another_run_just_named(
    fake, aws_dir, browser, capsys
):
    # Run A: `aws login --profile a` moves 'a' from its session file into
    # the credential daemon. While A waits for its browser, run B (`aws
    # login --profile b`, file storage, the same identity, so the same
    # session id) saves the session file and writes [profile b]
    # login_session. A's after-write check must see 'b' and keep the file.
    write_config(
        aws_dir,
        f'''
        [profile a]
        login_session = {SESSION_ID}
        ''',
    )
    cache = aws_dir / 'cache'
    cache.mkdir()
    session_file = cache / f'{generate_login_cache_key(SESSION_ID)}.json'
    session_file.write_text(json.dumps({'accessToken': {}}))
    b_output = {}

    def a_waits_for_its_browser(*args, **kwargs):
        # Run B, start to finish, in the time A's browser is open.
        fetch, base_uri, auth_code = files_sign_in(SESSION_ID)
        with fetch, base_uri, auth_code:
            login(fake, profile='b', storage_answer=False)
        b_output['config'] = read_config(aws_dir)
        b_output['out'] = capsys.readouterr().out
        b_output['file'] = session_file.read_text()

    browser.side_effect = a_waits_for_its_browser
    login(fake, profile='a', storage_answer=True)

    # B finished first: it saved the session file and named it.
    assert profile_value(b_output['config'], 'b', 'login_session') == (
        SESSION_ID
    )
    assert b_output['file'] != json.dumps({'accessToken': {}})
    config = read_config(aws_dir)
    assert profile_value(config, 'b', 'login_session') == SESSION_ID
    a_out = capsys.readouterr().out
    assert session_file.exists(), (
        f"[profile b] has login_session = {SESSION_ID}, whose file run B "
        f"just saved, but run A's first move deleted it ({session_file}). "
        f'Config now:\n{config}\nA printed:\n{a_out}'
    )


def test_move_back_keeps_a_credential_the_credentials_file_names(
    fake, aws_dir, browser, capsys
):
    # 'b' names ALICE only in ~/.aws/credentials. The check that reads the
    # config file again still counts it.
    fake.seed(ALICE, kind=KIND_LOGIN)
    write_config(
        aws_dir,
        f'''
        [profile a]
        credential_storage = file
        credential_daemon = {ALICE}
        ''',
    )
    (aws_dir / 'credentials').write_text(f'[b]\ncredential_daemon = {ALICE}\n')
    fetch, base_uri, auth_code = files_sign_in()
    with fetch, base_uri, auth_code:
        login(fake, profile='a')
    assert fake.credential(ALICE).status != NO_SESSION
    assert "because 'b' still uses it" in capsys.readouterr().out
