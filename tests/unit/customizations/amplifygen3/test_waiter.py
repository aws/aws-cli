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
import pytest

from awscli.customizations.amplifygen3 import waiter
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    OperationFailedError,
)
from awscli.customizations.amplifygen3.exit_codes import GENERAL_ERROR_RC


class FakeClock:
    """Deterministic monotonic clock; sleeping advances time."""

    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def _poll_sequence(statuses):
    it = iter(statuses)

    def poll():
        return {'Status': next(it)}

    return poll


def test_returns_on_success_terminal():
    clock = FakeClock()
    poll = _poll_sequence(['ENABLING', 'ENABLING', 'ENABLED'])
    resp = waiter.wait_for_status(
        poll,
        {'ENABLED'},
        {'ENABLE_FAILED'},
        _sleep=clock.sleep,
        _now=clock.now,
    )
    assert resp['Status'] == 'ENABLED'


def test_raises_on_failure_terminal_with_reason():
    clock = FakeClock()

    def poll():
        return {'Status': 'ENABLE_FAILED', 'StatusReason': 'AVP quota'}

    with pytest.raises(AmplifyError) as exc:
        waiter.wait_for_status(
            poll,
            {'ENABLED'},
            {'ENABLE_FAILED'},
            _sleep=clock.sleep,
            _now=clock.now,
        )
    assert 'AVP quota' in str(exc.value)
    assert 'ENABLE_FAILED' in str(exc.value)


def test_times_out():
    clock = FakeClock()

    def poll():
        return {'Status': 'ENABLING'}

    with pytest.raises(AmplifyError) as exc:
        waiter.wait_for_status(
            poll,
            {'ENABLED'},
            {'ENABLE_FAILED'},
            interval=5,
            timeout=10,
            _sleep=clock.sleep,
            _now=clock.now,
        )
    assert 'Timed out' in str(exc.value)


def test_times_out_stays_unclassified():
    # A poll deadline is NOT 243: the mutation that preceded this loop
    # returned 2xx, so delivery is known and 243's "no response was
    # received" is false. It is not 245 either, since nothing failed.
    # Pinned at the unclassified code until the contract says which
    # block a poll deadline belongs to.
    clock = FakeClock()

    def poll():
        return {'Status': 'ENABLING'}

    with pytest.raises(AmplifyError) as exc:
        waiter.wait_for_status(
            poll,
            {'ENABLED'},
            {'ENABLE_FAILED'},
            interval=5,
            timeout=10,
            _sleep=clock.sleep,
            _now=clock.now,
        )
    # ``WaitTimeout`` is a subclass added so the CI/agent cap can tell
    # "we stopped watching" from a real failure. It deliberately does not
    # define its own ``exit_code``, so the unclassified pin still holds --
    # asserted structurally, which also catches a subclass that tried to
    # carry its own code.
    assert isinstance(exc.value, AmplifyError)
    assert 'exit_code' not in type(exc.value).__dict__
    assert exc.value.exit_code == GENERAL_ERROR_RC


def test_failure_terminal_stays_unclassified():
    # ENABLE_FAILED carries a free-text StatusReason and no reason code
    # on the wire, so the CLI cannot tell a bad customer-supplied IdP
    # config from an Amplify fault. Unclassified until that is resolved;
    # this test exists so the choice cannot be changed silently.
    clock = FakeClock()

    def poll():
        return {'Status': 'ENABLE_FAILED', 'StatusReason': 'AVP quota'}

    with pytest.raises(AmplifyError) as exc:
        waiter.wait_for_status(
            poll,
            {'ENABLED'},
            {'ENABLE_FAILED'},
            _sleep=clock.sleep,
            _now=clock.now,
        )
    assert type(exc.value) is OperationFailedError
    assert exc.value.exit_code == GENERAL_ERROR_RC


def test_status_comparison_is_case_insensitive():
    clock = FakeClock()
    poll = _poll_sequence(['enabling', 'enabled'])
    resp = waiter.wait_for_status(
        poll,
        {'ENABLED'},
        {'ENABLE_FAILED'},
        _sleep=clock.sleep,
        _now=clock.now,
    )
    assert resp['Status'] == 'enabled'


def test_missing_status_keeps_polling_then_times_out():
    clock = FakeClock()

    def poll():
        return {}  # no Status key

    with pytest.raises(AmplifyError) as exc:
        waiter.wait_for_status(
            poll,
            {'ENABLED'},
            {'ENABLE_FAILED'},
            interval=5,
            timeout=5,
            _sleep=clock.sleep,
            _now=clock.now,
        )
    assert 'unknown' in str(exc.value)


def test_wait_for_access_control_polls_get():
    clock = FakeClock()

    class FakeApi:
        def __init__(self):
            self.calls = []

        def get_access_control(self, app_name, environment):
            self.calls.append((app_name, environment))
            return {'Status': 'ENABLED'}

    api = FakeApi()
    resp = waiter.wait_for_access_control(
        api,
        'proj',
        'env',
        _sleep=clock.sleep,
        _now=clock.now,
    )
    assert resp['Status'] == 'ENABLED'
    assert api.calls == [('proj', 'env')]


def test_wait_for_access_control_disabled_polls_get():
    clock = FakeClock()

    class FakeApi:
        def get_access_control(self, app_name, environment):
            return {'Status': 'DISABLED'}

    resp = waiter.wait_for_access_control_disabled(
        FakeApi(),
        'proj',
        'env',
        _sleep=clock.sleep,
        _now=clock.now,
    )
    assert resp['Status'] == 'DISABLED'


def test_wait_for_access_control_disabled_failed():
    clock = FakeClock()

    class FakeApi:
        def get_access_control(self, app_name, environment):
            return {
                'Status': 'DISABLE_FAILED',
                'StatusReason': 'removal failed',
            }

    with pytest.raises(AmplifyError) as exc:
        waiter.wait_for_access_control_disabled(
            FakeApi(),
            'proj',
            'env',
            _sleep=clock.sleep,
            _now=clock.now,
        )
    assert 'DISABLE_FAILED' in str(exc.value)


def test_wait_for_identity_provider_rolled_back():
    clock = FakeClock()

    class FakeApi:
        def get_identity_provider_config(self, app_name):
            return {
                'Status': 'ROLLED_BACK',
                'StatusReason': 'discovery failed',
            }

    with pytest.raises(AmplifyError) as exc:
        waiter.wait_for_identity_provider(
            FakeApi(),
            'proj',
            _sleep=clock.sleep,
            _now=clock.now,
        )
    assert 'discovery failed' in str(exc.value)


def test_identity_provider_rolled_back_stays_unclassified():
    # Third of the three APIs behind the shared poller's failure branch
    # (GetAccessControl, GetIdentityProviderConfig, GetNetworkConnector).
    # None carries a reason code, so none can attribute the fault. All
    # three are pinned so a classification change is visible.
    clock = FakeClock()

    class FakeApi:
        def get_identity_provider_config(self, app_name):
            return {
                'Status': 'ROLLED_BACK',
                'StatusReason': 'discovery failed',
            }

    with pytest.raises(AmplifyError) as exc:
        waiter.wait_for_identity_provider(
            FakeApi(),
            'proj',
            _sleep=clock.sleep,
            _now=clock.now,
        )
    assert type(exc.value) is OperationFailedError
    assert exc.value.exit_code == GENERAL_ERROR_RC


class TestWaitSpinner:
    """On a terminal a ``--watch`` wait draws the CLI's one spinner, on stderr."""

    @staticmethod
    def _statuses(*statuses):
        responses = iter({'Status': s} for s in statuses)
        return lambda: next(responses)

    def _wait(self, monkeypatch, capsys, poll, ticking=True, **kwargs):
        monkeypatch.setattr(
            waiter, 'progress_enabled', lambda stream=None: ticking
        )
        try:
            result = waiter.wait_for_status(
                poll,
                {'ENABLED'},
                {'ENABLE_FAILED'},
                operation_label='access control',
                interval=0.01,
                **kwargs,
            )
        finally:
            captured = capsys.readouterr()
        return result, captured

    def test_a_terminal_sees_the_labelled_spinner_on_stderr_and_a_clean_line_after(
        self, monkeypatch, capsys
    ):
        result, captured = self._wait(
            monkeypatch,
            capsys,
            self._statuses('ENABLING', 'ENABLING', 'ENABLED'),
        )
        assert result == {'Status': 'ENABLED'}
        assert captured.out == ''
        assert '\r  | Waiting for access control... 0.0s' in captured.err
        # The line is erased, so the result line that follows starts clean.
        assert captured.err.endswith('\r')
        assert captured.err.rstrip('\r').split('\r')[-1].strip() == ''

    def test_a_failure_clears_the_line_before_it_is_raised(
        self, monkeypatch, capsys
    ):
        monkeypatch.setattr(
            waiter, 'progress_enabled', lambda stream=None: True
        )
        with pytest.raises(AmplifyError, match='failed'):
            waiter.wait_for_status(
                self._statuses('ENABLING', 'ENABLE_FAILED'),
                {'ENABLED'},
                {'ENABLE_FAILED'},
                operation_label='access control',
                interval=0.01,
            )
        err = capsys.readouterr().err
        assert 'Waiting for access control' in err
        assert (
            err.endswith('\r')
            and err.rstrip('\r').split('\r')[-1].strip() == ''
        )

    def test_nothing_is_drawn_off_a_terminal(self, monkeypatch, capsys):
        _, captured = self._wait(
            monkeypatch,
            capsys,
            self._statuses('ENABLING', 'ENABLED'),
            ticking=False,
        )
        assert captured.err == ''
        assert captured.out == ''

    def test_an_injected_sleep_is_used_and_nothing_is_drawn(
        self, monkeypatch, capsys
    ):
        slept = []
        monkeypatch.setattr(
            waiter, 'progress_enabled', lambda stream=None: True
        )
        result = waiter.wait_for_status(
            self._statuses('ENABLING', 'ENABLED'),
            {'ENABLED'},
            {'ENABLE_FAILED'},
            interval=5,
            _sleep=slept.append,
        )
        assert result == {'Status': 'ENABLED'}
        assert slept == [5]
        assert capsys.readouterr().err == ''

    def test_a_wait_without_a_label_says_waiting(self, monkeypatch, capsys):
        monkeypatch.setattr(
            waiter, 'progress_enabled', lambda stream=None: True
        )
        waiter.wait_for_status(
            self._statuses('ENABLING', 'ENABLED'),
            {'ENABLED'},
            {'ENABLE_FAILED'},
            interval=0.01,
        )
        assert '| Waiting... ' in capsys.readouterr().err
