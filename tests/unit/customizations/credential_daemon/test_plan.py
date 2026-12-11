# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import errno
import os
import stat
import tempfile

import pytest

from awscli.customizations.configure.writer import ConfigFileWriter
from awscli.customizations.credential_daemon.plan import (
    ABSENT,
    Edit,
    Expect,
    NotAsPlanned,
    PlanWriter,
    Stage,
)
from awscli.customizations.credential_daemon.storage.snapshot import (
    CONFIG_FILE,
    CREDENTIALS_FILE,
)
from awscli.customizations.credential_daemon.storage.values import (
    Section,
    SectionKind,
)
from awscli.testutils import skip_if_windows
from tests import mock
from tests.utils.credential_daemon.skips import skip_if_root

MKSTEMP = 'awscli.customizations.credential_daemon.plan.mkstemp'
DEV = Section(SectionKind.PROFILE, 'dev')
ACME = Section(SectionKind.SSO_SESSION, 'acme')


@pytest.fixture
def files(tmp_path):
    return {
        CONFIG_FILE: str(tmp_path / 'config'),
        CREDENTIALS_FILE: str(tmp_path / 'credentials'),
    }


@pytest.fixture
def writer(files):
    return PlanWriter(files)


def write(path, text, mode='w'):
    with open(path, mode) as f:
        f.write(text)


def read(path, mode='r'):
    with open(path, mode) as f:
        return f.read()


def pointer(name, header='profile dev'):
    return Edit(CONFIG_FILE, header, {'credential_daemon': name})


def by_update_config(path, edits):
    # The same edits as N update_config calls, for comparison.
    for edit in edits:
        ConfigFileWriter().update_config(
            dict(edit.values, __section__=edit.header), path
        )
    return read(path)


class TestWrite:
    def test_edits_read_as_update_config_writes_them(
        self, tmp_path, files, writer
    ):
        original = (
            '[profile dev]\nsso_session = acme\n\n'
            '[sso-session acme]\nsso_region = us-east-1\n'
        )
        edits = (
            pointer('sso.acme'),
            Edit(CONFIG_FILE, 'sso-session acme', {'credential_storage': 'd'}),
            Edit(CONFIG_FILE, 'profile prod', {'sso_session': 'acme'}),
            Edit(CONFIG_FILE, 'profile dev', {'sso_session': None}),
        )
        write(files[CONFIG_FILE], original)
        writer.write(Stage(edits))
        other = str(tmp_path / 'other')
        write(other, original)
        assert read(files[CONFIG_FILE]) == by_update_config(other, edits)

    def test_a_new_file_is_created_private(self, files, writer):
        writer.write(Stage((pointer('sso.acme'),)))
        assert read(files[CONFIG_FILE]) == (
            '[profile dev]\ncredential_daemon = sso.acme\n'
        )
        if os.name != 'nt':
            mode = stat.S_IMODE(os.stat(files[CONFIG_FILE]).st_mode)
            assert mode == 0o600

    def test_a_missing_folder_is_created(self, tmp_path):
        path = str(tmp_path / 'aws' / 'config')
        PlanWriter({CONFIG_FILE: path}).write(Stage((pointer('sso.acme'),)))
        assert 'credential_daemon = sso.acme' in read(path)

    @skip_if_windows('Text mode writes CRLF line ends on Windows.')
    def test_only_new_sections_keep_the_files_own_bytes(self, files, writer):
        with open(files[CONFIG_FILE], 'wb') as f:
            f.write(b'[default]\r\nregion = us-east-1\r\n')
        writer.write(Stage((pointer('sso.acme'),)))
        assert read(files[CONFIG_FILE], 'rb') == (
            b'[default]\r\nregion = us-east-1\r\n'
            b'[profile dev]\ncredential_daemon = sso.acme\n'
        )

    def test_one_replace_per_file(self, files, writer):
        write(files[CONFIG_FILE], '[profile dev]\nregion = a\n')
        write(files[CREDENTIALS_FILE], '[dev]\naws_access_key_id = A\n')
        edits = (
            pointer('keys.dev'),
            Edit(CONFIG_FILE, 'profile dev', {'region': 'b'}),
            Edit(CREDENTIALS_FILE, 'dev', {'aws_access_key_id': None}),
        )
        with mock.patch('os.replace', wraps=os.replace) as replace:
            writer.write(Stage(edits))
        assert sorted(
            os.path.basename(c[0][1]) for c in replace.call_args_list
        ) == ['config', 'credentials']
        assert read(files[CONFIG_FILE]) == (
            '[profile dev]\nregion = b\ncredential_daemon = keys.dev\n'
        )
        assert read(files[CREDENTIALS_FILE]) == '[dev]\n'

    def test_an_emptied_section_goes_when_asked(self, files, writer):
        write(
            files[CREDENTIALS_FILE],
            '[dev]\naws_access_key_id = A\n[ci]\nregion = x\n',
        )
        writer.write(
            Stage(
                (
                    Edit(
                        CREDENTIALS_FILE,
                        'dev',
                        {'aws_access_key_id': None},
                        remove_empty_section=True,
                    ),
                )
            )
        )
        assert read(files[CREDENTIALS_FILE]) == '[ci]\nregion = x\n'

    @skip_if_root('root writes read-only files')
    def test_a_read_only_file_isnt_replaced(self, files, writer):
        original = '[profile dev]\n'
        write(files[CONFIG_FILE], original)
        os.chmod(files[CONFIG_FILE], 0o400)
        try:
            with pytest.raises(PermissionError):
                writer.write(Stage((pointer('sso.acme'),)))
        finally:
            os.chmod(files[CONFIG_FILE], 0o600)
        assert read(files[CONFIG_FILE]) == original

    @skip_if_windows('File mode is POSIX only.')
    def test_mode_is_kept(self, files, writer):
        write(files[CONFIG_FILE], '[profile dev]\n')
        os.chmod(files[CONFIG_FILE], 0o640)
        writer.write(Stage((pointer('sso.acme'),)))
        mode = stat.S_IMODE(os.stat(files[CONFIG_FILE]).st_mode)
        assert mode == 0o640

    @skip_if_windows('Symlinks need privileges on Windows.')
    def test_a_symlink_stays_a_symlink(self, tmp_path, files, writer):
        real = tmp_path / 'real-config'
        write(str(real), '[profile dev]\n')
        os.symlink(str(real), files[CONFIG_FILE])
        writer.write(Stage((pointer('sso.acme'),)))
        assert os.path.islink(files[CONFIG_FILE])
        assert 'credential_daemon = sso.acme' in read(str(real))

    @skip_if_windows('Hard links are tested on POSIX only.')
    def test_a_hard_link_is_written_in_place(self, tmp_path, files, writer):
        write(files[CONFIG_FILE], '[profile dev]\n')
        other = str(tmp_path / 'linked')
        os.link(files[CONFIG_FILE], other)
        writer.write(Stage((pointer('sso.acme'),)))
        assert 'credential_daemon = sso.acme' in read(other)

    def test_a_failed_replace_falls_back_to_writing_in_place(
        self, files, writer
    ):
        write(files[CONFIG_FILE], '[profile dev]\n')
        with mock.patch(
            'os.replace', side_effect=PermissionError(errno.EACCES, 'in use')
        ):
            writer.write(Stage((pointer('sso.acme'),)))
        assert 'credential_daemon = sso.acme' in read(files[CONFIG_FILE])
        assert os.listdir(os.path.dirname(files[CONFIG_FILE])) == ['config']

    def test_a_file_mounted_on_its_own_is_written_in_place(
        self, files, writer
    ):
        write(files[CONFIG_FILE], '[profile dev]\n')
        busy = OSError(errno.EBUSY, 'Device or resource busy')
        with mock.patch('os.replace', side_effect=busy):
            writer.write(Stage((pointer('sso.acme'),)))
        assert 'credential_daemon = sso.acme' in read(files[CONFIG_FILE])

    def test_another_replace_error_writes_nothing(self, files, writer):
        original = '[profile dev]\n'
        write(files[CONFIG_FILE], original)
        with mock.patch('os.replace', side_effect=OSError(errno.EIO, 'I/O')):
            with pytest.raises(OSError):
                writer.write(Stage((pointer('sso.acme'),)))
        assert read(files[CONFIG_FILE]) == original
        assert os.listdir(os.path.dirname(files[CONFIG_FILE])) == ['config']

    def test_no_temp_file_folder_falls_back_to_writing_in_place(
        self, files, writer
    ):
        write(files[CONFIG_FILE], '[profile dev]\n')
        with mock.patch(MKSTEMP, side_effect=PermissionError('read-only')):
            writer.write(Stage((pointer('sso.acme'),)))
        assert 'credential_daemon = sso.acme' in read(files[CONFIG_FILE])

    def test_a_failed_write_leaves_the_file_as_it_was(self, files, writer):
        original = '[profile dev]\nregion = a\n'
        write(files[CONFIG_FILE], original)
        with mock.patch('os.replace', side_effect=KeyboardInterrupt):
            with pytest.raises(KeyboardInterrupt):
                writer.write(Stage((pointer('sso.acme'),)))
        assert read(files[CONFIG_FILE]) == original
        assert os.listdir(os.path.dirname(files[CONFIG_FILE])) == ['config']

    def test_a_full_disk_leaves_the_file_as_it_was(self, files, writer):
        original = '[profile dev]\nregion = a\n'
        write(files[CONFIG_FILE], original)
        with mock.patch(MKSTEMP, side_effect=OSError(28, 'No space left')):
            with pytest.raises(OSError):
                writer.write(Stage((pointer('sso.acme'),)))
        assert read(files[CONFIG_FILE]) == original

    def test_an_in_place_write_that_fails_is_put_back(self, files, writer):
        original = '[profile dev]\nregion = a\n'
        write(files[CONFIG_FILE], original)
        real_open = open

        def full_disk(path, mode='r', *args, **kwargs):
            f = real_open(path, mode, *args, **kwargs)
            if mode == 'w':
                f.close()
                raise OSError(28, 'No space left')
            return f

        with mock.patch(MKSTEMP, side_effect=PermissionError('read-only')):
            with mock.patch('builtins.open', side_effect=full_disk):
                with pytest.raises(OSError):
                    writer.write(
                        Stage(
                            (
                                Edit(
                                    CONFIG_FILE, 'profile dev', {'region': 'b'}
                                ),
                            )
                        )
                    )
        assert read(files[CONFIG_FILE]) == original

    @skip_if_windows('File mode is POSIX only.')
    def test_a_new_file_written_in_place_is_private(self, files, writer):
        with mock.patch(MKSTEMP, side_effect=PermissionError('read-only')):
            writer.write(Stage((pointer('sso.acme'),)))
        assert read(files[CONFIG_FILE]) == (
            '[profile dev]\ncredential_daemon = sso.acme\n'
        )
        mode = stat.S_IMODE(os.stat(files[CONFIG_FILE]).st_mode)
        assert mode == 0o600

    @skip_if_windows('Text mode writes CRLF line ends on Windows.')
    def test_new_sections_written_in_place_keep_the_files_bytes(
        self, files, writer
    ):
        with open(files[CONFIG_FILE], 'wb') as f:
            f.write(b'[default]\r\nregion = us-east-1\r\n')
        with mock.patch(MKSTEMP, side_effect=PermissionError('read-only')):
            writer.write(Stage((pointer('sso.acme'),)))
        assert read(files[CONFIG_FILE], 'rb') == (
            b'[default]\r\nregion = us-east-1\r\n'
            b'[profile dev]\ncredential_daemon = sso.acme\n'
        )

    def test_a_new_file_written_in_place_goes_when_the_check_fails(
        self, files, writer
    ):
        with mock.patch(MKSTEMP, side_effect=PermissionError('read-only')):
            with pytest.raises(NotAsPlanned):
                writer.write(
                    Stage(
                        (pointer('sso.acme'),),
                        (Expect(CONFIG_FILE, DEV, 'credential_daemon', 'x'),),
                    )
                )
        assert not os.path.exists(files[CONFIG_FILE])

    def test_an_in_place_write_goes_back_when_another_file_fails(
        self, files, writer
    ):
        # The config is written in place, then the credentials file can't
        # be written: the config goes back as it was.
        original = '[profile dev]\nregion = a\n'
        write(files[CONFIG_FILE], original)
        write(files[CREDENTIALS_FILE], '[dev]\naws_access_key_id = A\n')
        edits = (
            Edit(CONFIG_FILE, 'profile dev', {'region': 'b'}),
            Edit(CREDENTIALS_FILE, 'dev', {'aws_access_key_id': None}),
        )
        with mock.patch(
            MKSTEMP,
            side_effect=[PermissionError('read-only'), OSError(28, 'full')],
        ):
            with pytest.raises(OSError):
                writer.write(Stage(edits))
        assert read(files[CONFIG_FILE]) == original

    @skip_if_windows('Hard links are tested on POSIX only.')
    def test_a_failed_write_over_a_hard_link_is_put_back(
        self, tmp_path, files, writer
    ):
        original = '[profile dev]\nregion = a\n'
        write(files[CONFIG_FILE], original)
        os.link(files[CONFIG_FILE], str(tmp_path / 'linked'))
        real_open = open
        failed = []

        def full_disk(path, mode='r', *args, **kwargs):
            if mode == 'wb' and path == files[CONFIG_FILE] and not failed:
                failed.append(path)
                f = real_open(path, mode, *args, **kwargs)
                f.write(b'[prof')
                f.close()
                raise OSError(28, 'No space left')
            return real_open(path, mode, *args, **kwargs)

        with mock.patch('builtins.open', side_effect=full_disk):
            with pytest.raises(OSError):
                writer.write(
                    Stage((Edit(CONFIG_FILE, 'profile dev', {'region': 'b'}),))
                )
        assert failed
        assert read(files[CONFIG_FILE]) == original

    @skip_if_windows('/dev/null is POSIX only.')
    def test_a_device_is_written_to_not_replaced(self, tmp_path):
        # The temp file goes in tmp_path for any user, so a replace of the
        # device would fail here rather than replace it.
        real = tempfile.mkstemp

        def in_tmp_path(**kwargs):
            return real(**dict(kwargs, dir=str(tmp_path)))

        with mock.patch(MKSTEMP, side_effect=in_tmp_path):
            PlanWriter({CONFIG_FILE: os.devnull}).write(
                Stage((pointer('sso.acme'),))
            )
        assert stat.S_ISCHR(os.stat(os.devnull).st_mode)
        assert os.listdir(str(tmp_path)) == []

    @skip_if_windows('File mode is POSIX only.')
    def test_a_permissive_file_is_warned_about_when_asked(
        self, files, writer, capsys
    ):
        write(files[CREDENTIALS_FILE], '[dev]\naws_access_key_id = A\n')
        os.chmod(files[CREDENTIALS_FILE], 0o644)
        writer.write(
            Stage(
                (
                    Edit(
                        CREDENTIALS_FILE,
                        'dev',
                        {'aws_access_key_id': None},
                        check_permissions=True,
                    ),
                )
            )
        )
        assert 'restrict access' in capsys.readouterr().err


class TestExpects:
    def test_met_expects_write(self, files, writer):
        write(
            files[CONFIG_FILE],
            '[profile dev]\ncredential_daemon = login.dev\n',
        )
        writer.write(
            Stage(
                (pointer('sso.acme'),),
                (Expect(CONFIG_FILE, DEV, 'credential_daemon', 'sso.acme'),),
            )
        )
        assert 'credential_daemon = sso.acme' in read(files[CONFIG_FILE])

    def test_absent_is_met_by_a_removal(self, files, writer):
        write(files[CONFIG_FILE], '[profile dev]\ncredential_daemon = x\n')
        writer.write(
            Stage(
                (pointer(None),),
                (Expect(CONFIG_FILE, DEV, 'credential_daemon', ABSENT),),
            )
        )
        assert read(files[CONFIG_FILE]) == '[profile dev]\n'

    def test_an_unmet_expect_writes_nothing(self, files, writer):
        # botocore reads Credential_Daemon as credential_daemon, and the
        # writer removes only the lowercase key: the pointer would stay.
        original = '[profile dev]\nCredential_Daemon = login.dev\n'
        write(files[CONFIG_FILE], original)
        with pytest.raises(NotAsPlanned) as e:
            writer.write(
                Stage(
                    (pointer(None),),
                    (Expect(CONFIG_FILE, DEV, 'credential_daemon', ABSENT),),
                )
            )
        assert str(e.value) == (
            "profile 'dev' would still have credential_daemon after the "
            "edit, so the file wasn't changed."
        )
        assert read(files[CONFIG_FILE]) == original
        assert os.listdir(os.path.dirname(files[CONFIG_FILE])) == ['config']

    def test_an_unmet_value_names_it(self, files, writer):
        # A decoy header the writer finds first: botocore reads the last.
        original = '[sso-session acme]\n[sso-session "acme"]\n'
        write(files[CONFIG_FILE], original)
        with mock.patch.object(
            ConfigFileWriter, 'find_section', return_value=0
        ):
            with pytest.raises(NotAsPlanned) as e:
                writer.write(
                    Stage(
                        (
                            Edit(
                                CONFIG_FILE,
                                'sso-session acme',
                                {'credential_storage': 'daemon'},
                            ),
                        ),
                        (
                            Expect(
                                CONFIG_FILE,
                                ACME,
                                'credential_storage',
                                'daemon',
                            ),
                        ),
                    )
                )
        assert str(e.value) == (
            "sso-session 'acme' wouldn't have credential_storage = daemon "
            "after the edit, so the file wasn't changed."
        )
        assert read(files[CONFIG_FILE]) == original

    def test_an_unmet_expect_puts_back_an_in_place_write(self, files, writer):
        original = '[profile dev]\nCredential_Daemon = login.dev\n'
        write(files[CONFIG_FILE], original)
        with mock.patch(MKSTEMP, side_effect=PermissionError('read-only')):
            with pytest.raises(NotAsPlanned):
                writer.write(
                    Stage(
                        (pointer(None),),
                        (
                            Expect(
                                CONFIG_FILE, DEV, 'credential_daemon', ABSENT
                            ),
                        ),
                    )
                )
        assert read(files[CONFIG_FILE]) == original

    def test_credentials_file_expects(self, files, writer):
        write(files[CREDENTIALS_FILE], '[dev]\naws_access_key_id = A\n')
        writer.write(
            Stage(
                (Edit(CREDENTIALS_FILE, 'dev', {'aws_access_key_id': None}),),
                (Expect(CREDENTIALS_FILE, DEV, 'aws_access_key_id', ABSENT),),
            )
        )
        assert read(files[CREDENTIALS_FILE]) == '[dev]\n'
