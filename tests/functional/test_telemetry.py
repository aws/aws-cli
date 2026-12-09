# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
import logging
import os
import sqlite3
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import MD5UnavailableError
from botocore.session import Session

from awscli.clidriver import create_clidriver
from awscli.telemetry import (
    CLISessionData,
    CLISessionDatabaseConnection,
    CLISessionDatabaseReader,
    CLISessionDatabaseSweeper,
    CLISessionDatabaseWriter,
    CLISessionGenerator,
    CLISessionOrchestrator,
    is_telemetry_disabled,
    register_session_id_event,
)
from tests.markers import skip_if_windows


@pytest.fixture
def session_conn():
    conn = CLISessionDatabaseConnection(
        connection=sqlite3.connect(
            # Use an in-memory db for testing.
            ':memory:',
            check_same_thread=False,
            isolation_level=None,
        ),
    )
    # Write an initial record.
    conn.execute(
        """
            INSERT OR REPLACE INTO session (
                key, session_id, timestamp
            ) VALUES ('first_key', 'first_id', 5555555555)
        """
    )
    # Overwrite host id with deterministic value for testing.
    conn.execute(
        """
            INSERT OR REPLACE INTO host_id (
                key, id
            ) VALUES (0, 'my-hostname')
        """
    )
    return conn


@pytest.fixture
def session_writer(session_conn):
    return CLISessionDatabaseWriter(session_conn)


@pytest.fixture
def session_reader(session_conn):
    return CLISessionDatabaseReader(session_conn)


@pytest.fixture
def session_sweeper(session_conn):
    return CLISessionDatabaseSweeper(session_conn)


@pytest.fixture
def session_generator():
    return CLISessionGenerator()


@pytest.fixture
def expired_data(session_writer, session_reader, session_sweeper):
    # Write an expired record.
    session_writer.write(
        CLISessionData(
            key='expired_key',
            session_id='expired_id',
            timestamp=1000000000,
        )
    )
    # Ensure expired record exists.
    assert session_reader.read('expired_key') is not None
    yield
    # Ensure cleanup after test is run.
    session_sweeper.sweep(1000000001)


class TestCLISessionDatabaseConnection:
    def test_ensure_database_setup(self, session_conn):
        cursor = session_conn.execute(
            """
                SELECT name
                FROM sqlite_master
                WHERE type='table';
            """
        )
        assert cursor.fetchall() == [('session',), ('host_id',)]

    def test_creates_database_when_cache_dir_does_not_exist(self, tmp_path):
        # When the cache directory doesn't exist, the connection should still
        # be established successfully.
        nonexistent_dir = tmp_path / 'nonexistent' / 'nested' / 'cache'
        assert not nonexistent_dir.exists()
        conn = CLISessionDatabaseConnection(cache_dir=nonexistent_dir)
        assert nonexistent_dir.exists()
        assert (nonexistent_dir / 'session.db').exists()
        # Verify the database is functional.
        writer = CLISessionDatabaseWriter(conn)
        reader = CLISessionDatabaseReader(conn)
        writer.write(CLISessionData('key', 'sid', 1000000000))
        assert reader.read('key').session_id == 'sid'

    def test_timeout_does_not_raise_exception(self, session_conn):
        test_query = """
            SELECT name
            FROM sqlite_master
            WHERE type='table'
            AND name='session';
        """

        class FakeConnection(sqlite3.Connection):
            def execute(self, query, *parameters):
                # Simulate timeout by always raising.
                if query == test_query:
                    raise sqlite3.OperationalError()
                # Mock host id count query.
                cur = MagicMock()
                cur.fetchone.return_value = (1,)
                return cur

        fake_conn = CLISessionDatabaseConnection(FakeConnection(":memory:"))
        cursor = fake_conn.execute(test_query)
        assert cursor.fetchall() == []

    def test_ensure_host_id_handles_operational_error(self):
        class LockedConnection(sqlite3.Connection):
            def execute(self, query, *parameters):
                raise sqlite3.OperationalError('database is locked')

        raw_conn = LockedConnection(':memory:')
        try:
            conn = CLISessionDatabaseConnection(raw_conn)
            assert conn is not None
        finally:
            raw_conn.close()

    def test_execute_cursor_closes_cursors_and_serializes_access(self):
        class TrackingCursor(sqlite3.Cursor):
            def __init__(self, conn):
                super().__init__(conn)
                self.is_closed = False

            def fetchone(self):
                # Yield to another thread while cursor is open to verify
                # the connection lock spans execute, fetch, and close.
                time.sleep(0.001)
                return super().fetchone()

            def close(self):
                if not self.is_closed:
                    self.is_closed = True
                    with self.connection.state_lock:
                        self.connection.active_cursors -= 1
                super().close()

        class TrackingConnection(sqlite3.Connection):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.state_lock = threading.Lock()
                self.active_cursors = 0
                self.max_concurrent_cursors = 0
                self.created_cursors = []

            def execute(self, query, *parameters):
                with self.state_lock:
                    self.active_cursors += 1
                    self.max_concurrent_cursors = max(
                        self.max_concurrent_cursors, self.active_cursors
                    )
                cursor = self.cursor(TrackingCursor)
                cursor.execute(query, *parameters)
                self.created_cursors.append(cursor)
                return cursor

        raw_conn = TrackingConnection(
            ':memory:', check_same_thread=False, isolation_level=None
        )
        try:
            conn = CLISessionDatabaseConnection(raw_conn)
            writer = CLISessionDatabaseWriter(conn)
            reader = CLISessionDatabaseReader(conn)
            sweeper = CLISessionDatabaseSweeper(conn)

            # Verify setup closed every cursor it opened.
            assert raw_conn.active_cursors == 0
            assert all(c.is_closed for c in raw_conn.created_cursors)

            barrier = threading.Barrier(3)
            errors = []

            def run_writer():
                try:
                    barrier.wait()
                    for i in range(20):
                        writer.write(
                            CLISessionData(f'key-{i}', f'sid-{i}', 1000 + i)
                        )
                except Exception as exc:
                    errors.append(exc)

            def run_reader():
                try:
                    barrier.wait()
                    for i in range(20):
                        reader.read_host_id()
                        reader.read(f'key-{i}')
                except Exception as exc:
                    errors.append(exc)

            def run_sweeper():
                try:
                    barrier.wait()
                    for i in range(20):
                        sweeper.sweep(1000 + i)
                except Exception as exc:
                    errors.append(exc)

            threads = [
                threading.Thread(target=run_writer),
                threading.Thread(target=run_reader),
                threading.Thread(target=run_sweeper),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            assert errors == []
            assert raw_conn.max_concurrent_cursors == 1
            assert raw_conn.active_cursors == 0
            assert all(c.is_closed for c in raw_conn.created_cursors)
        finally:
            raw_conn.close()

    def test_execute_cursor_closes_on_exception(self, session_conn):
        with pytest.raises(RuntimeError):
            with session_conn.execute_cursor('SELECT 1') as cursor:
                raise RuntimeError('boom')

        # Cursor was closed on exit and the lock was released for reuse.
        with pytest.raises(sqlite3.ProgrammingError):
            cursor.fetchone()
        with session_conn.execute_cursor('SELECT 1') as next_cursor:
            assert next_cursor.fetchone() == (1,)

    def test_concurrent_read_write_sweep_thread_safety(self, tmp_path, caplog):
        conn = CLISessionDatabaseConnection(cache_dir=tmp_path)
        writer = CLISessionDatabaseWriter(conn)
        reader = CLISessionDatabaseReader(conn)
        sweeper = CLISessionDatabaseSweeper(conn)

        barrier = threading.Barrier(4)
        errors = []

        def run_writer(worker_id):
            try:
                barrier.wait()
                for i in range(100):
                    writer.write(
                        CLISessionData(
                            f'key-{worker_id}-{i % 10}',
                            f'sid-{worker_id}-{i}',
                            1000000000 + i,
                        )
                    )
            except Exception as exc:
                errors.append(exc)

        def run_reader():
            try:
                barrier.wait()
                for i in range(100):
                    host_id = reader.read_host_id()
                    assert host_id is not None
                    reader.read(f'key-0-{i % 10}')
            except Exception as exc:
                errors.append(exc)

        def run_sweeper():
            try:
                barrier.wait()
                for i in range(100):
                    sweeper.sweep(1000000000 + i)
            except Exception as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=run_writer, args=(0,)),
            threading.Thread(target=run_writer, args=(1,)),
            threading.Thread(target=run_reader),
            threading.Thread(target=run_sweeper),
        ]
        try:
            with caplog.at_level(logging.DEBUG, logger='awscli.telemetry'):
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()

            assert errors == []
            assert caplog.records == []
            assert reader.read_host_id() is not None
        finally:
            conn._connection.close()


class TestCLISessionDatabaseWriter:
    def test_write(self, session_writer, session_reader, session_sweeper):
        session_writer.write(
            CLISessionData(
                key='new-key',
                session_id='new-id',
                timestamp=1000000000,
            )
        )
        session_data = session_reader.read('new-key')
        assert session_data.key == 'new-key'
        assert session_data.session_id == 'new-id'
        assert session_data.timestamp == 1000000000
        session_sweeper.sweep(1000000001)


class TestCLISessionDatabaseReader:
    def test_read(self, session_reader):
        session_data = session_reader.read('first_key')
        assert session_data.key == 'first_key'
        assert session_data.session_id == 'first_id'
        assert session_data.timestamp == 5555555555

    def test_read_nonexistent_record(self, session_reader):
        session_data = session_reader.read('bad_key')
        assert session_data is None

    def test_read_host_id(self, session_reader):
        host_id = session_reader.read_host_id()
        assert host_id == 'my-hostname'

    def test_read_host_id_returns_none_when_missing(
        self, session_conn, session_reader
    ):
        with session_conn.execute_cursor('DELETE FROM host_id'):
            pass
        assert session_reader.read_host_id() is None

    def test_read_host_id_handles_operational_error(self):
        class LockedConnection(sqlite3.Connection):
            def execute(self, query, *parameters):
                raise sqlite3.OperationalError('database is locked')

        raw_conn = LockedConnection(':memory:', check_same_thread=False)
        try:
            conn = CLISessionDatabaseConnection(raw_conn)
            reader = CLISessionDatabaseReader(conn)
            assert reader.read_host_id() is None
        finally:
            raw_conn.close()


class TestCLISessionDatabaseSweeper:
    def test_sweep(self, expired_data, session_reader, session_sweeper):
        session_sweeper.sweep(1000000001)
        swept_data = session_reader.read('expired_key')
        assert swept_data is None

    def test_sweep_not_expired(
        self, expired_data, session_reader, session_sweeper
    ):
        session_sweeper.sweep(1000000000)
        swept_data = session_reader.read('expired_key')
        assert swept_data is not None

    def test_sweep_never_raises(self, session_sweeper):
        # Normally this would raise `sqlite3.ProgrammingError`,
        # but the `sweep` method catches bare exceptions.
        session_sweeper.sweep({'bad': 'input'})


class TestCLISessionGenerator:
    def test_generate_session_id(self, session_generator):
        session_id = session_generator.generate_session_id(
            'my-hostname',
            'my-tty',
            1000000000,
        )
        assert session_id == 'd949713b13ee'

    def test_generate_cache_key(self, session_generator):
        cache_key = session_generator.generate_cache_key(
            'my-hostname',
            'my-tty',
        )
        assert cache_key == 'b1ca2be0ffac'

    @patch('awscli.telemetry.get_md5')
    def test_checksum_fips_fallback(self, patched_get_md5, session_generator):
        patched_get_md5.side_effect = MD5UnavailableError()
        session_id = session_generator.generate_session_id(
            'my-hostname',
            'my-tty',
            1000000000,
        )
        assert session_id == '183b154db015'


@skip_if_windows
@patch('sys.stdin')
@patch('time.time', return_value=5555555555)
@patch('os.ttyname', return_value='my-tty')
class TestCLISessionOrchestrator:
    def test_session_id_gets_cached(
        self,
        patched_tty_name,
        patched_time,
        patched_stdin,
        session_sweeper,
        session_generator,
        session_reader,
        session_writer,
    ):
        patched_stdin.fileno.return_value = None
        orchestrator = CLISessionOrchestrator(
            session_generator, session_writer, session_reader, session_sweeper
        )
        assert orchestrator.session_id == '881cea8546fa'

        session_data = session_reader.read(orchestrator.cache_key)
        assert session_data.key == orchestrator.cache_key
        assert session_data.session_id == orchestrator.session_id
        assert session_data.timestamp == 5555555555

    def test_cached_session_id_updated_if_expired(
        self,
        patched_tty_name,
        patched_time,
        patched_stdin,
        session_sweeper,
        session_generator,
        session_reader,
        session_writer,
    ):
        patched_stdin.fileno.return_value = None

        # First, generate and cache a session id.
        orchestrator_1 = CLISessionOrchestrator(
            session_generator, session_writer, session_reader, session_sweeper
        )
        session_id_1 = orchestrator_1.session_id
        session_data_1 = session_reader.read(orchestrator_1.cache_key)
        assert session_data_1.session_id == session_id_1

        # Update the timestamp and get the new session id.
        patched_time.return_value = 7777777777
        orchestrator_2 = CLISessionOrchestrator(
            session_generator, session_writer, session_reader, session_sweeper
        )
        session_id_2 = orchestrator_2.session_id
        session_data_2 = session_reader.read(orchestrator_2.cache_key)

        # Cache key should be the same.
        assert session_data_2.key == session_data_1.key
        # Session id and timestamp should be updated.
        assert session_data_2.session_id == session_id_2
        assert session_data_2.session_id != session_data_1.session_id
        assert session_data_2.timestamp == 7777777777
        assert session_data_2.timestamp != session_data_1.timestamp

    def test_cached_session_id_not_updated_if_valid(
        self,
        patched_tty_name,
        patched_time,
        patched_stdin,
        session_sweeper,
        session_generator,
        session_reader,
        session_writer,
    ):
        patched_stdin.fileno.return_value = None

        # First, generate and cache a session id.
        orchestrator_1 = CLISessionOrchestrator(
            session_generator, session_writer, session_reader, session_sweeper
        )
        session_id_1 = orchestrator_1.session_id
        session_data_1 = session_reader.read(orchestrator_1.cache_key)
        assert session_data_1.session_id == session_id_1

        # Update the timestamp.
        patched_time.return_value = 5555555556
        orchestrator_2 = CLISessionOrchestrator(
            session_generator, session_writer, session_reader, session_sweeper
        )
        session_id_2 = orchestrator_2.session_id
        session_data_2 = session_reader.read(orchestrator_2.cache_key)

        # Cache key should be the same.
        assert session_data_2.key == session_data_1.key
        # Session id should not be updated.
        assert session_data_2.session_id == session_id_2
        assert session_data_2.session_id == session_data_1.session_id
        # Only timestamp should be updated.
        assert session_data_2.timestamp == 5555555556
        assert session_data_2.timestamp != session_data_1.timestamp


def test_register_session_id_event_injects_sid_on_before_create_client():
    session = MagicMock(Session)
    session.user_agent_extra = 'md/installer#source'
    event_emitter = MagicMock()
    session.get_component.return_value = event_emitter
    orchestrator = MagicMock(CLISessionOrchestrator)
    orchestrator.session_id = 'my-session-id'

    def fake_orchestrator_factory():
        return orchestrator

    register_session_id_event(
        session, orchestrator_factory=fake_orchestrator_factory
    )
    handler = event_emitter.register.call_args[0][1]
    handler()
    assert session.user_agent_extra == 'md/installer#source sid/my-session-id'
    event_emitter.unregister.assert_called_once_with(
        'before-create-client', handler
    )

def test_is_telemetry_disabled():
    assert is_telemetry_disabled({'AWS_CLI_SESSION_ID_DISABLED': 'true'})
    assert not is_telemetry_disabled({'AWS_CLI_SESSION_ID_DISABLED': 'false'})
    assert not is_telemetry_disabled({})


def test_register_session_id_event_skipped_when_telemetry_disabled():
    session = MagicMock(Session)
    event_emitter = MagicMock()
    session.get_component.return_value = event_emitter
    orchestrator_factory = MagicMock()

    with patch.dict(os.environ, {'AWS_CLI_SESSION_ID_DISABLED': 'true'}):
        register_session_id_event(
            session, orchestrator_factory=orchestrator_factory
        )

    # No handler is registered, so the session database is never opened.
    event_emitter.register.assert_not_called()
    orchestrator_factory.assert_not_called()


def test_disabled_telemetry_does_not_create_database(tmp_path):
    # The whole point of opting out is to avoid the database's file locking,
    # so ensure no database file is created at all.
    cache_dir = tmp_path / '.aws' / 'cli' / 'cache'
    with (
        patch.dict(os.environ, {'AWS_CLI_SESSION_ID_DISABLED': 'true'}),
        patch('awscli.telemetry._CACHE_DIR', cache_dir),
    ):
        driver = create_clidriver()
        driver.session.create_client('sts', region_name='us-east-1')

    assert not cache_dir.exists()


def test_register_session_id_event_catches_bare_exceptions():
    session = MagicMock(Session)
    session.user_agent_extra = ''
    event_emitter = MagicMock()
    session.get_component.return_value = event_emitter
    register_session_id_event(
        session, orchestrator_factory=MagicMock(side_effect=Exception)
    )
    handler = event_emitter.register.call_args[0][1]
    handler()
    assert session.user_agent_extra == ''


def test_orchestrator_generates_session_id_on_operational_error():
    class LockedConnection(sqlite3.Connection):
        def execute(self, query, *parameters):
            raise sqlite3.OperationalError('database is locked')

    raw_conn = LockedConnection(':memory:', check_same_thread=False)
    sweep_done = threading.Event()
    try:
        conn = CLISessionDatabaseConnection(raw_conn)
        sweeper = CLISessionDatabaseSweeper(conn)
        original_sweep = sweeper.sweep

        def tracked_sweep(timestamp):
            try:
                original_sweep(timestamp)
            finally:
                sweep_done.set()

        sweeper.sweep = tracked_sweep
        orchestrator = CLISessionOrchestrator(
            CLISessionGenerator(),
            CLISessionDatabaseWriter(conn),
            CLISessionDatabaseReader(conn),
            sweeper,
        )
        session_id = orchestrator.session_id
        assert isinstance(session_id, str)
        assert len(session_id) == 12
        assert sweep_done.wait(timeout=5)
    finally:
        raw_conn.close()


def test_user_agent_extra_contains_installer_component():
    # register_session_id_event depends on md/installer being present
    # in user_agent_extra to insert sid at the correct position. This
    # test ensures that invariant holds after driver creation.
    driver = create_clidriver()
    assert 'md/installer#' in driver.session.user_agent_extra
