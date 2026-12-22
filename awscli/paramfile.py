# Copyright 2012-2013 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import copy
import logging
import os

from awscli import argprocess
from awscli.compat import getpreferredencoding

logger = logging.getLogger(__name__)


class ResourceLoadingError(Exception):
    pass


def register_init_uri_param_handler(event_emitter):
    event_emitter.register(
        'session-initialized',
        register_uri_param_handler,
    )


def register_uri_param_handler(session, **kwargs):
    prefix_map = copy.deepcopy(LOCAL_PREFIX_MAP)
    handler = URIArgumentHandler(prefix_map, session=session)
    session.register('load-cli-arg', handler)


class URIArgumentHandler:
    def __init__(self, prefixes, session=None):
        self._prefixes = prefixes
        self._session = session

    def __call__(self, event_name, param, value, **kwargs):
        """Handler that supports param values from local files."""
        if getattr(param, 'is_path', False) and (
            getattr(param, 'file_prefix', 'legacy') != 'legacy'
        ):
            # Path parameters that opted out of file:// substitution
            # handle the prefix themselves (PathArgument.file_prefix).
            return None
        if isinstance(value, list) and len(value) == 1:
            value = value[0]
        try:
            return get_paramfile(value, self._prefixes, session=self._session)
        except ResourceLoadingError as e:
            raise argprocess.ParamError(param.cli_name, str(e))


def get_paramfile(path, cases, session=None):
    """Load parameter based on a resource URI.

    It is possible to pass parameters to operations by referring
    to files or URI's.  If such a reference is detected, this
    function attempts to retrieve the data from the file or URI
    and returns it.  If there are any errors or if the ``path``
    does not appear to refer to a file or URI, a ``None`` is
    returned.

    :type path: str
    :param path: The resource URI, e.g. file://foo.txt.  This value
        may also be a non resource URI, in which case ``None`` is returned.

    :type cases: dict
    :param cases: A dictionary of URI prefixes to function mappings
        that a parameter is checked against.

    :param session: The botocore session, if the caller has one. The file
        is read through that session's ``LocalFS``; without a session the
        default policy applies.

    :return: The loaded value associated with the resource URI.
        If the provided ``path`` is not a resource URI, then a
        value of ``None`` is returned.

    """
    data = None
    if isinstance(path, str):
        for prefix, function_spec in cases.items():
            if path.startswith(prefix):
                function, kwargs = function_spec
                if session is not None:
                    kwargs = dict(kwargs, session=session)
                data = function(prefix, path, **kwargs)
    return data


def get_file(prefix, path, mode, session=None):
    from awscli.localfs import PathKind, PolicyViolation, get_localfs

    file_path = os.path.expandvars(os.path.expanduser(path[len(prefix) :]))
    fs = get_localfs(session)
    binary = 'b' in mode
    try:
        # Expansion stays here (expanduser, then expandvars) and the path
        # is opened as given, so the file opened and the error messages
        # are the same as with open().
        local_path = fs.resolve(file_path, kind=PathKind.INPUT_FILE)
        with fs.open_read(
            local_path,
            binary=binary,
            encoding=None if binary else getpreferredencoding(),
        ) as f:
            return f.read()
    except UnicodeDecodeError:
        raise ResourceLoadingError(
            'Unable to load paramfile (%s), text contents could '
            'not be decoded.  If this is a binary file, please use the '
            'fileb:// prefix instead of the file:// prefix.' % file_path
        )
    except (OSError, PolicyViolation) as e:
        raise ResourceLoadingError(
            'Unable to load paramfile %s: %s' % (path, e)
        )


LOCAL_PREFIX_MAP = {
    'file://': (get_file, {'mode': 'r'}),
    'fileb://': (get_file, {'mode': 'rb'}),
}
