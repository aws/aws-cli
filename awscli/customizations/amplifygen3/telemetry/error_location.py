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
"""Where in the CLI's code a failed command's error came from.

Telemetry's ``errorLocation`` is ``module:function:line`` for the deepest
frame in this package's code that the error passed through. When the error
escaped from a library instead of being raised here, the library's deepest
frame follows after ``' > '``::

    awscli.customizations.amplifygen3.api:AmplifyApiClient.update_app:1296
    awscli.customizations.amplifygen3.deploy.create:_read:88 > json.decoder:JSONDecoder.raw_decode:355

Only module names, function names and line numbers are read. File paths
(which can contain the user's home directory), exception messages and local
variables never are.
"""

import sys

from awscli.customizations.amplifygen3.exceptions import ReportedFailure
from awscli.customizations.amplifygen3.telemetry.error_classifier import (
    primary_error,
)

PACKAGE = 'awscli.customizations.amplifygen3'
SEPARATOR = ' > '
MAX_FRAME_LENGTH = 200
MAX_LOCATION_LENGTH = 512

_LOCAL_OUTPUT_MODULE = f'{PACKAGE}.local._output'

# Frames in our code that only re-raise or raise on behalf of their caller,
# so the caller's line is the one worth sending. Matched on ``co_name``,
# which (unlike ``co_qualname``) exists on Python 3.9.
_PASS_THROUGH = frozenset(
    {
        # _TranslatingOperation.__call__: every translated service error is
        # raised here, from whichever API method made the call.
        (f'{PACKAGE}.api', '__call__'),
        # Output.error and Output.confirm_destructive raise LocalCommandExit
        # for the local command that called them.
        (_LOCAL_OUTPUT_MODULE, 'error'),
        (_LOCAL_OUTPUT_MODULE, 'confirm_destructive'),
    }
)


def error_location(exception):
    """The ``errorLocation`` for ``exception``, or ``None`` if it has none.

    Never raises: telemetry must not be able to change a command's result.
    """
    try:
        return _error_location(exception)
    except Exception:
        return None


def _error_location(exception):
    if exception is None:
        return None
    target = _located_exception(exception)
    deepest, ours = _deepest_frames(target.__traceback__)
    if deepest is None:
        return None
    if ours is None:
        return _clip(_format(deepest), MAX_LOCATION_LENGTH)
    location = _format(ours)
    if not _is_ours(deepest) and not _is_our_class(target):
        # The error escaped from a library: also say what blew up.
        location += SEPARATOR + _format(deepest)
    return _clip(location, MAX_LOCATION_LENGTH)


def _located_exception(exception):
    """The exception whose traceback says where the failure happened."""
    if isinstance(exception, ReportedFailure) and exception.errors:
        # The error telemetry reports the failure as. One that was built
        # but never raised has no traceback; the failure's own raise site
        # is the best there is then.
        chosen = primary_error(exception)
        if getattr(chosen, '__traceback__', None) is not None:
            return chosen
        return exception
    context = exception.__context__
    if context is not None and _is_local_command_exit(context):
        # A local command re-raises its LocalCommandExit as a
        # ReportedFailure ``from None`` in local/_base.py, always on the
        # same line; the LocalCommandExit still knows the real one.
        return context
    return exception


def _is_local_command_exit(exception):
    # Looked up rather than imported: local._output pulls in modules most
    # commands never load, and if it is not loaded nothing raised from it.
    module = sys.modules.get(_LOCAL_OUTPUT_MODULE)
    local_exit = getattr(module, 'LocalCommandExit', None)
    return local_exit is not None and isinstance(exception, local_exit)


def _deepest_frames(tb):
    """The deepest frame, and the deepest one in our code, of ``tb``.

    Each is ``(module, name, qualname, line)``, or ``None``. The whole
    traceback is walked but only these two frames are kept, so a deep one
    (runaway recursion) costs no memory and never loses its raise site.
    Copies strings and numbers only, so no frame (or its locals) outlives
    the call.
    """
    deepest = None
    ours = None
    while tb is not None:
        frame = tb.tb_frame
        code = frame.f_code
        module = frame.f_globals.get('__name__')
        name = code.co_name
        deepest = (
            module if isinstance(module, str) else '?',
            name,
            getattr(code, 'co_qualname', None) or name,
            tb.tb_lineno,
        )
        if _is_ours(deepest) and not _passes_through(deepest):
            ours = deepest
        tb = tb.tb_next
    return deepest, ours


def _is_ours(frame):
    return _in_package(frame[0])


def _in_package(module):
    return module == PACKAGE or module.startswith(PACKAGE + '.')


def _passes_through(frame):
    return (frame[0], frame[1]) in _PASS_THROUGH


def _is_our_class(exception):
    module = type(exception).__module__
    return isinstance(module, str) and _in_package(module)


def _format(frame):
    module, _, qualname, line = frame
    return _clip(f'{module}:{qualname}:{line}', MAX_FRAME_LENGTH)


def _clip(text, limit):
    return text if len(text) <= limit else text[:limit]
