# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import contextlib
import inspect

from tests import mock

# How long a test's client waits on the fake or a scripted daemon. Both
# answer at once, so only a stalled test runner gets near it. The client's
# own defaults (a 5-second call and a 1-second connect timeout) are short
# enough that a CI runner that stalls for a few seconds trips them, and the
# test then fails on a timeout it isn't about.
SCRIPTED_CALL_TIMEOUT = 120

_TIMEOUT_PARAMETERS = ('timeout', 'connect_timeout')


def _defaults_with(init, timeout):
    positional = [
        parameter.name
        for parameter in inspect.signature(init).parameters.values()
        if parameter.kind is not inspect.Parameter.KEYWORD_ONLY
    ]
    names = positional[-len(init.__defaults__) :]
    # A renamed or keyword-only timeout would make this patch nothing.
    assert set(_TIMEOUT_PARAMETERS) <= set(names), names
    return tuple(
        timeout if name in _TIMEOUT_PARAMETERS else value
        for name, value in zip(names, init.__defaults__)
    )


@contextlib.contextmanager
def scripted_client_timeouts(timeout=SCRIPTED_CALL_TIMEOUT):
    """Give clients built without their own timeouts ``timeout`` to call
    and connect."""
    # Imported here, so RawClient, which only needs the constant, doesn't
    # load the clients.
    from botocore.credential_daemon.client import (
        CredentialDaemonClient as BotocoreCredentialDaemonClient,
    )

    from awscli.customizations.credential_daemon.client import (
        CredentialDaemonClient,
    )

    with contextlib.ExitStack() as stack:
        for cls in (BotocoreCredentialDaemonClient, CredentialDaemonClient):
            init = cls.__init__
            stack.enter_context(
                mock.patch.object(
                    init, '__defaults__', _defaults_with(init, timeout)
                )
            )
        yield
