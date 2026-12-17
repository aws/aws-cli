# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import threading
import time

import pytest

from tests import mock
from tests.utils.credential_daemon.pauses import PauseWatch


@pytest.fixture
def new_watch():
    watches = []

    def new_watch(**kwargs):
        watch = PauseWatch(tick=0.01, **kwargs)
        watches.append(watch)
        watch.reset()
        return watch

    yield new_watch
    for watch in watches:
        watch.stop()


def held_watch(new_watch):
    # Holding the lock keeps the watch thread from running, as a runner
    # that stops the process does.
    watch = new_watch(reported=0.2)
    with watch._lock:
        time.sleep(0.3)
    time.sleep(0.05)
    return watch


def test_a_stopped_watch_thread_is_a_pause(new_watch):
    watch = held_watch(new_watch)
    assert watch.longest() >= 0.2
    assert 'kept from running for' in watch.describe()


def test_reset_forgets_earlier_pauses(new_watch):
    watch = held_watch(new_watch)
    # Stopped first, so a runner stall after the reset can't add a pause.
    watch.stop()
    watch.reset()
    assert watch._longest == 0.0


def test_a_short_pause_isnt_reported(new_watch):
    watch = new_watch(reported=3600)
    assert 'never kept from running' in watch.describe()


def test_stop_ends_the_thread(new_watch):
    watch = new_watch()
    watch.stop()
    assert not watch._thread.is_alive()


@pytest.mark.parametrize('name', ['time.sleep', 'time.monotonic'])
def test_a_later_patch_of_time_is_left_alone(name, new_watch):
    # The session's watch keeps running, so a later test that patches
    # time gets every call it expects (logs tail --follow does).
    new_watch()
    with mock.patch(name) as patched:
        threading.Event().wait(0.1)
    patched.assert_not_called()
