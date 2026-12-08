# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import os

import pytest

from awscli.customizations.configure.writer import ConfigFileWriter
from awscli.customizations.credential_daemon.keys import deletion
from awscli.customizations.credential_daemon.keys.deletion import (
    Delete,
    Keep,
    Removals,
    What,
)
from awscli.customizations.credential_daemon.keys.profile_keys import (
    CONFIG_FILE,
    CREDENTIALS_FILE,
    KeyFacts,
)
from awscli.customizations.credential_daemon.storage.lines import KeysNote
from tests import mock
from tests.utils.credential_daemon.skips import (
    skip_if_header_ends_at_first_bracket,
)

FILES = {
    CREDENTIALS_FILE: '~/.aws/credentials',
    CONFIG_FILE: '~/.aws/config',
}
ID = 'aws_access_key_id'
SECRET = 'aws_secret_access_key'
TOKEN = 'aws_session_token'
PAIR = {ID: 'AKIAOLD', SECRET: 'old'}
IN_CREDENTIALS = '~/.aws/credentials [dev]'
IN_CONFIG = '~/.aws/config [profile dev]'


def facts(
    config=None, credentials=None, source_users=(), paths=None, uneditable=()
):
    return KeyFacts(
        'dev',
        config=config,
        credentials=credentials,
        config_headers=0 if config is None else 1,
        config_section=None if config is None else 'profile dev',
        files=FILES,
        paths=paths or {},
        source_users=source_users,
        uneditable=frozenset(uneditable),
    )


def plan(*args, **kwargs):
    return deletion.plan(facts(*args, **kwargs), What.STORE)


def removed(where=IN_CREDENTIALS):
    return (KeysNote.REMOVED, ('dev', where))


class TestPlan:
    def test_d1_deletes_the_pair_in_the_credentials_file(self):
        assert plan({'region': 'x'}, PAIR) == Removals(
            Delete(CREDENTIALS_FILE, 'dev', (ID, SECRET), removed())
        )

    def test_d1_deletes_the_token_in_the_same_section(self):
        assert plan(None, {**PAIR, TOKEN: 'tok'}) == Removals(
            Delete(CREDENTIALS_FILE, 'dev', (ID, SECRET, TOKEN), removed())
        )

    def test_d1_deletes_aws_security_token_too(self):
        step = plan(None, {**PAIR, 'aws_security_token': 'tok'}).delete
        assert step.names == (ID, SECRET, 'aws_security_token')

    def test_d1_deletes_the_pair_in_the_config_file(self):
        # botocore reads the config file's keys when the credentials file
        # has no key ID for the profile.
        assert plan({**PAIR, 'region': 'x'}, {'region': 'y'}) == Removals(
            Delete(
                CONFIG_FILE, 'profile dev', (ID, SECRET), removed(IN_CONFIG)
            )
        )

    def test_d1_deletes_keys_another_profile_uses_and_names_it(self):
        assert plan(None, PAIR, source_users=('admin', 'ops')) == Removals(
            Delete(
                CREDENTIALS_FILE,
                'dev',
                (ID, SECRET),
                removed(),
                ((KeysNote.SOURCE_USERS_SERVED, (('admin', 'ops'),)),),
            )
        )

    def test_d1_keeps_a_second_pair_in_the_other_file(self):
        assert plan(PAIR, PAIR) == Removals(
            Delete(CREDENTIALS_FILE, 'dev', (ID, SECRET), removed()),
            (Keep((KeysNote.UNUSED_LEFT, (IN_CONFIG, (ID, SECRET)))),),
        )

    def test_a_key_split_across_the_files_is_kept(self):
        # The credentials file's lone ID fails in botocore, so no pair is
        # in use, and nothing is removed.
        assert plan({SECRET: 's'}, {ID: 'AKIAOLD'}) == Removals(
            keeps=(
                Keep((KeysNote.UNUSED_LEFT, (IN_CREDENTIALS, (ID,)))),
                Keep((KeysNote.UNUSED_LEFT, (IN_CONFIG, (SECRET,)))),
            )
        )

    def test_a_lone_secret_or_token_is_kept(self):
        assert plan(None, {SECRET: 's', TOKEN: 't'}) == Removals(
            keeps=(
                Keep(
                    (KeysNote.UNUSED_LEFT, (IN_CREDENTIALS, (SECRET, TOKEN)))
                ),
            )
        )

    def test_a_profile_with_no_keys_has_nothing_to_do(self):
        assert plan({'region': 'x'}, {'mfa_serial': 'arn'}) == Removals()

    def test_a_new_profile_has_nothing_to_do(self):
        assert (
            deletion.plan(KeyFacts('dev', files=FILES), What.STORE)
            == Removals()
        )

    def test_only_a_store_has_a_plan_yet(self):
        with pytest.raises(ValueError):
            deletion.plan(facts(), 'replace')


class TestRemovedSection:
    def test_the_section_a_delete_removes(self):
        removals = plan(None, PAIR)
        assert deletion.removed_section(facts(), removals) == IN_CREDENTIALS

    def test_the_section_when_another_profile_uses_them(self):
        removals = plan(None, PAIR, source_users=('admin',))
        assert deletion.removed_section(facts(), removals) == IN_CREDENTIALS

    def test_none_when_nothing_is_removed(self):
        removals = plan({'region': 'x'}, None)
        assert deletion.removed_section(facts(), removals) is None

    def test_none_when_the_writer_cant_remove_them(self):
        removals = plan(None, PAIR)
        uneditable = facts(uneditable=(CREDENTIALS_FILE,))
        assert deletion.removed_section(uneditable, removals) is None


class TestApply:
    def test_removes_the_keys_and_the_empty_section(self, tmp_path):
        credentials = tmp_path / 'credentials'
        credentials.write_text(
            '[other]\naws_access_key_id = AKIAOTHER\n'
            '[dev]\naws_access_key_id = AKIAOLD\n'
            'aws_secret_access_key = old\n'
        )
        paths = {CREDENTIALS_FILE: str(credentials)}
        f = facts(None, PAIR, paths=paths)
        deletion.apply(
            ConfigFileWriter(), f, deletion.plan(f, What.STORE).delete
        )
        assert credentials.read_text() == (
            '[other]\naws_access_key_id = AKIAOTHER\n'
        )

    def test_other_settings_in_the_section_stay(self, tmp_path):
        credentials = tmp_path / 'credentials'
        credentials.write_text(
            '[dev]\naws_access_key_id = AKIAOLD\nmfa_serial = arn\n'
            'aws_secret_access_key = old\n'
        )
        paths = {CREDENTIALS_FILE: str(credentials)}
        f = facts(None, {**PAIR, 'mfa_serial': 'arn'}, paths=paths)
        deletion.apply(
            ConfigFileWriter(), f, deletion.plan(f, What.STORE).delete
        )
        assert credentials.read_text() == '[dev]\nmfa_serial = arn\n'

    def test_a_config_file_section_keeps_its_header(self, tmp_path):
        config = tmp_path / 'config'
        config.write_text(
            '[profile dev]\naws_access_key_id = AKIAOLD\n'
            'aws_secret_access_key = old\ncredential_daemon = keys.dev\n'
        )
        paths = {CONFIG_FILE: str(config)}
        f = facts({**PAIR, 'credential_daemon': 'keys.dev'}, paths=paths)
        deletion.apply(
            ConfigFileWriter(), f, deletion.plan(f, What.STORE).delete
        )
        assert config.read_text() == (
            '[profile dev]\ncredential_daemon = keys.dev\n'
        )


class TestApplyChecks:
    def apply(self, tmp_path, text, section='dev'):
        credentials = tmp_path / 'credentials'
        credentials.write_text(text)
        paths = {CREDENTIALS_FILE: str(credentials)}
        step = Delete(CREDENTIALS_FILE, section, (ID, SECRET), removed())
        deletion.apply(
            ConfigFileWriter(), facts(None, PAIR, paths=paths), step
        )

    def test_a_quoted_header_for_another_profile_is_not_edited(self, tmp_path):
        text = f'[my "dev"]\n{ID} = AKIAVICTIM\n[my dev]\n{ID} = A\n{SECRET} = s\n'
        with pytest.raises(deletion.NotRemoved) as e:
            self.apply(tmp_path, text, section='my dev')
        assert (e.value.other_case, e.value.still_there) == ((), ())
        assert (tmp_path / 'credentials').read_text() == text

    def test_an_indented_header_is_not_edited(self, tmp_path):
        text = f'  [dev]\n{ID} = A\n{SECRET} = s\n'
        with pytest.raises(deletion.NotRemoved):
            self.apply(tmp_path, text)
        assert (tmp_path / 'credentials').read_text() == text

    def test_no_file_is_not_created(self, tmp_path):
        # The file went after the session read it: its OSError is the
        # reason, not "can't edit".
        paths = {CREDENTIALS_FILE: str(tmp_path / 'missing')}
        step = Delete(CREDENTIALS_FILE, 'dev', (ID, SECRET), removed())
        with pytest.raises(FileNotFoundError):
            deletion.apply(
                ConfigFileWriter(), facts(None, PAIR, paths=paths), step
            )
        assert not (tmp_path / 'missing').exists()

    def test_keys_in_capitals_are_refused_before_the_write(self, tmp_path):
        text = '[dev]\nAWS_ACCESS_KEY_ID = A\nAws_Secret_Access_Key = s\n'
        with pytest.raises(deletion.NotRemoved) as e:
            self.apply(tmp_path, text)
        assert e.value.other_case == (
            'AWS_ACCESS_KEY_ID',
            'Aws_Secret_Access_Key',
        )
        assert (tmp_path / 'credentials').read_text() == text

    def test_one_key_in_capitals_keeps_both(self, tmp_path):
        # The writer would remove only the secret.
        text = f'[dev]\nAWS_ACCESS_KEY_ID = A\n{SECRET} = s\n'
        with pytest.raises(deletion.NotRemoved) as e:
            self.apply(tmp_path, text)
        assert e.value.other_case == ('AWS_ACCESS_KEY_ID',)
        assert (tmp_path / 'credentials').read_text() == text

    @skip_if_header_ends_at_first_bracket
    def test_another_profiles_header_with_a_second_bracket(self, tmp_path):
        # The session reads [dev]] as profile 'dev]'; the writer would
        # match it first for dev and remove its keys.
        text = f'[dev]]\n{ID} = OTHER\n{SECRET} = o\n[dev]\n{ID} = A\n{SECRET} = s\n'
        with pytest.raises(deletion.NotRemoved):
            self.apply(tmp_path, text)
        assert (tmp_path / 'credentials').read_text() == text

    def test_a_key_name_under_an_indented_block_keeps_the_keys(self, tmp_path):
        # The writer would remove the s3 sub-key, not dev's key ID.
        text = f'[dev]\ns3 =\n    {ID} = x\n{ID} = A\n{SECRET} = s\n'
        with pytest.raises(deletion.NotRemoved) as e:
            self.apply(tmp_path, text)
        assert (e.value.other_case, e.value.still_there) == ((), ())
        assert (tmp_path / 'credentials').read_text() == text

    def test_names_the_write_missed_are_still_there(self, tmp_path):
        # The read-back after the write, as the session reads the file:
        # here a writer that changes nothing.
        class NoWrite(ConfigFileWriter):
            def update_config(self, new_values, config_filename, **kwargs):
                pass

        credentials = tmp_path / 'credentials'
        text = f'[dev]\n{ID} = A\n{SECRET} = s\n'
        credentials.write_text(text)
        paths = {CREDENTIALS_FILE: str(credentials)}
        step = Delete(CREDENTIALS_FILE, 'dev', (ID, SECRET), removed())
        with pytest.raises(deletion.NotRemoved) as e:
            deletion.apply(NoWrite(), facts(None, PAIR, paths=paths), step)
        assert (e.value.other_case, e.value.still_there) == ((), (ID, SECRET))

    def test_a_file_gone_after_the_write_has_nothing_left(self, tmp_path):
        class RemovesFile(ConfigFileWriter):
            def update_config(self, new_values, config_filename, **kwargs):
                os.remove(config_filename)

        credentials = tmp_path / 'credentials'
        credentials.write_text(f'[dev]\n{ID} = A\n{SECRET} = s\n')
        paths = {CREDENTIALS_FILE: str(credentials)}
        step = Delete(CREDENTIALS_FILE, 'dev', (ID, SECRET), removed())
        # Nothing is left to read back, so it doesn't raise.
        deletion.apply(RemovesFile(), facts(None, PAIR, paths=paths), step)
        assert not credentials.exists()

    def test_an_unreadable_file_raises_its_error(self, tmp_path):
        credentials = tmp_path / 'credentials'
        credentials.write_text(f'[dev]\n{ID} = A\n{SECRET} = s\n')
        paths = {CREDENTIALS_FILE: str(credentials)}
        step = Delete(CREDENTIALS_FILE, 'dev', (ID, SECRET), removed())
        with mock.patch('builtins.open', side_effect=PermissionError(13, 'x')):
            with pytest.raises(PermissionError):
                deletion.apply(
                    ConfigFileWriter(), facts(None, PAIR, paths=paths), step
                )
