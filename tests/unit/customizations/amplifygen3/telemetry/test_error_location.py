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
import sys
import textwrap

from botocore.exceptions import ClientError

from awscli.customizations.amplifygen3.api import _TranslatingOperation
from awscli.customizations.amplifygen3.error_category import CUSTOMER_ERROR
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    InternalCLIError,
    ReportedFailure,
    ValidationError,
)
from awscli.customizations.amplifygen3.local._output import (
    LocalCommandExit,
    Output,
)
from awscli.customizations.amplifygen3.telemetry.error_location import (
    MAX_FRAME_LENGTH,
    PACKAGE,
    SEPARATOR,
    error_location,
)

# The file name a fake module's code claims, so a test can check that no
# path (and no home directory) reaches the location.
_FAKE_PATH_ROOT = '/home/someuser/private/'
_MESSAGE = 'secret-value-in-message'


def _module(name, source, *, package=PACKAGE):
    """Run ``source`` as module ``<package>.<name>`` and return its globals.

    Frames from these functions carry the module name the location reads,
    the same as frames from the real package code.
    """
    module_name = f'{package}.{name}' if package else name
    namespace = {'__name__': module_name}
    code = compile(
        textwrap.dedent(source), f'{_FAKE_PATH_ROOT}{name}.py', 'exec'
    )
    exec(code, namespace)
    return namespace


def _line(source, marker):
    """1-based line in ``source`` (as dedented) that contains ``marker``."""
    lines = textwrap.dedent(source).splitlines()
    return next(i for i, text in enumerate(lines, 1) if marker in text)


def _qual(qualname):
    """The function name a frame shows: no class prefix before 3.11."""
    if sys.version_info >= (3, 11):
        return qualname
    return qualname.rsplit('.', 1)[-1]


def _raise(fn, *args):
    try:
        fn(*args)
    except BaseException as e:
        return e
    raise AssertionError('expected an exception')


def _client_error():
    return ClientError(
        {
            'Error': {'Code': 'InternalFailure', 'Message': _MESSAGE},
            'ResponseMetadata': {'HTTPStatusCode': 500},
        },
        'GetApp',
    )


# --- exceptions raised in our code ---------------------------------------

_INTERNAL = """
from awscli.customizations.amplifygen3.exceptions import InternalCLIError

def run():
    check()

def check():
    raise InternalCLIError('secret-value-in-message')
"""


def test_internal_error_is_located_at_its_raise():
    mod = _module('fake_internal', _INTERNAL)
    location = error_location(_raise(mod['run']))
    assert location == (
        f'{PACKAGE}.fake_internal:check:{_line(_INTERNAL, "raise")}'
    )


_API = """
class Client:
    def __init__(self, operation):
        self._operation = operation

    def get_app(self):
        return self._operation(appId='a1')
"""


def test_translated_service_error_is_located_at_the_api_method():
    # Every translated error is raised in _TranslatingOperation.__call__;
    # the API method that made the call is the line worth sending.
    def operation(**kwargs):
        raise _client_error()

    mod = _module('fake_api', _API)
    client = mod['Client'](_TranslatingOperation(operation))
    error = _raise(client.get_app)
    assert isinstance(error, AmplifyError)
    assert error_location(error) == (
        f'{PACKAGE}.fake_api:{_qual("Client.get_app")}:'
        f'{_line(_API, "self._operation(appId")}'
    )


_REWORD = """
from awscli.customizations.amplifygen3.exceptions import ValidationError

def run():
    try:
        fail()
    except ValidationError as e:
        raise e.with_message('App not found.')

def fail():
    raise ValidationError('original')
"""


def test_reworded_error_is_located_where_it_was_reworded():
    mod = _module('fake_reword', _REWORD)
    location = error_location(_raise(mod['run']))
    assert location == (
        f'{PACKAGE}.fake_reword:run:{_line(_REWORD, "with_message")}'
    )


# --- exceptions that escaped from a library -------------------------------

_LIBRARY = """
import json

def parse():
    return json.loads('{')
"""


def test_library_error_adds_the_library_frame():
    mod = _module('fake_parse', _LIBRARY)
    location = error_location(_raise(mod['parse']))
    ours, library = location.split(SEPARATOR)
    assert (
        ours == f'{PACKAGE}.fake_parse:parse:{_line(_LIBRARY, "json.loads")}'
    )
    assert library.startswith('json.decoder:')


def test_error_with_no_frame_in_our_code_uses_the_deepest_frame():
    def fail():
        raise ValueError(_MESSAGE)

    location = error_location(_raise(fail))
    assert location.startswith(f'{__name__}:')
    assert SEPARATOR not in location


# --- ReportedFailure ------------------------------------------------------

_MULTI = """
from awscli.customizations.amplifygen3.exceptions import (
    InternalCLIError,
    ReportedFailure,
    ValidationError,
)

def customer():
    raise ValidationError('bad input')

def internal():
    raise InternalCLIError('bug')

def run():
    errors = []
    for op in (customer, internal):
        try:
            op()
        except Exception as e:
            errors.append(e)
    raise ReportedFailure(255, errors=errors)
"""


def test_reported_failure_uses_the_most_severe_error():
    mod = _module('fake_multi', _MULTI)
    location = error_location(_raise(mod['run']))
    assert location == (
        f'{PACKAGE}.fake_multi:internal:{_line(_MULTI, "raise InternalCLIError")}'
    )


_UNRAISED = """
from awscli.customizations.amplifygen3.exceptions import (
    InternalCLIError,
    ReportedFailure,
)

def run():
    raise ReportedFailure(255, errors=[InternalCLIError('never raised')])
"""


def test_reported_failure_with_an_unraised_error_uses_its_own_raise():
    mod = _module('fake_unraised', _UNRAISED)
    location = error_location(_raise(mod['run']))
    assert location == (
        f'{PACKAGE}.fake_unraised:run:{_line(_UNRAISED, "raise ReportedFailure")}'
    )


_REASON_ONLY = """
from awscli.customizations.amplifygen3.exceptions import ReportedFailure

def run():
    raise ReportedFailure(255, reason='DomainVerificationFailed', category='CustomerError')
"""


def test_reason_only_reported_failure_uses_its_raise():
    mod = _module('fake_reason', _REASON_ONLY)
    location = error_location(_raise(mod['run']))
    assert location == (
        f'{PACKAGE}.fake_reason:run:{_line(_REASON_ONLY, "raise")}'
    )


# --- local commands -------------------------------------------------------

_LOCAL = """
from awscli.customizations.amplifygen3.local._output import LocalCommandExit

def cmd(out):
    out.error('db_unreachable', 'secret-value-in-message')

def run(out):
    # As local/_base.py does.
    try:
        cmd(out)
    except LocalCommandExit as e:
        raise e.reported() from None
"""


def test_local_command_error_is_located_at_the_out_error_call():
    mod = _module('local.fake_cmd', _LOCAL)
    error = _raise(mod['run'], Output(json_mode=True))
    assert isinstance(error, ReportedFailure)
    assert isinstance(error.__context__, LocalCommandExit)
    assert error_location(error) == (
        f'{PACKAGE}.local.fake_cmd:cmd:{_line(_LOCAL, "out.error")}'
    )


# --- no location ----------------------------------------------------------


def test_no_exception_has_no_location():
    assert error_location(None) is None


def test_unraised_exception_has_no_location():
    assert error_location(InternalCLIError('never raised')) is None


def test_reported_failure_without_traceback_has_no_location():
    failure = ReportedFailure(
        255, reason='Local/sql_error', category=CUSTOMER_ERROR
    )
    assert error_location(failure) is None


def test_never_raises():
    assert error_location(object()) is None


# --- privacy and size -----------------------------------------------------


def test_no_path_or_message_reaches_the_location():
    locations = [
        error_location(_raise(_module('fake_internal', _INTERNAL)['run'])),
        error_location(_raise(_module('fake_parse', _LIBRARY)['parse'])),
        error_location(
            _raise(
                _module('local.fake_cmd', _LOCAL)['run'],
                Output(json_mode=True),
            )
        ),
    ]
    for location in locations:
        assert location
        assert _FAKE_PATH_ROOT not in location
        assert '/' not in location and '\\' not in location
        assert _MESSAGE not in location


def test_each_frame_is_capped():
    long_name = 'x' * 600
    library = _module(
        long_name,
        """
        def explode():
            raise ValueError('boom')
        """,
        package='',
    )
    ours = _module(long_name, 'def run(fn):\n    fn()\n')
    location = error_location(_raise(ours['run'], library['explode']))
    ours_frame, library_frame = location.split(SEPARATOR)
    assert len(ours_frame) == MAX_FRAME_LENGTH
    assert len(library_frame) == MAX_FRAME_LENGTH
    assert ours_frame.startswith(f'{PACKAGE}.x')


def test_validation_error_is_located_too():
    # Customer errors get a location as well: it shows which checks
    # customers run into most.
    mod = _module(
        'fake_validate',
        """
        from awscli.customizations.amplifygen3.exceptions import ValidationError

        def run():
            raise ValidationError('bad')
        """,
    )
    error = _raise(mod['run'])
    assert isinstance(error, ValidationError)
    assert error_location(error) == f'{PACKAGE}.fake_validate:run:5'


# --- deep tracebacks ------------------------------------------------------

# Deeper than the default recursion limit, so these need a higher one.
_DEPTH = 1500

_DIVE = """
def dive(n, fail):
    if n == 0:
        fail()
    return dive(n - 1, fail)
"""


def _with_recursion_limit(limit, fn, *args):
    previous = sys.getrecursionlimit()
    sys.setrecursionlimit(limit)
    try:
        return _raise(fn, *args)
    finally:
        sys.setrecursionlimit(previous)


_DEEP_OURS = (
    _DIVE
    + """
from awscli.customizations.amplifygen3.exceptions import InternalCLIError

def fail():
    raise InternalCLIError('bug')
"""
)

_DEEP_LIBRARY = (
    _DIVE
    + """
def fail():
    raise ValueError('boom')
"""
)

_DEEP_CALLER = """
def run(dive, fail, depth):
    dive(depth, fail)
"""


def test_deep_traceback_keeps_the_raise_site():
    mod = _module('fake_deep', _DEEP_OURS)
    error = _with_recursion_limit(_DEPTH * 3, mod['dive'], _DEPTH, mod['fail'])
    assert isinstance(error, InternalCLIError)
    assert error_location(error) == (
        f'{PACKAGE}.fake_deep:fail:{_line(_DEEP_OURS, "raise")}'
    )


def test_deep_library_recursion_keeps_our_frame():
    library = _module('deep_library', _DEEP_LIBRARY, package='')
    ours = _module('fake_caller', _DEEP_CALLER)
    error = _with_recursion_limit(
        _DEPTH * 3,
        ours['run'],
        library['dive'],
        library['fail'],
        _DEPTH,
    )
    assert error_location(error) == (
        f'{PACKAGE}.fake_caller:run:{_line(_DEEP_CALLER, "dive(depth")}'
        f'{SEPARATOR}deep_library:fail:{_line(_DEEP_LIBRARY, "raise")}'
    )
