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
"""One request to a backend's ``/mgmt/*`` endpoints, failing the way its callers expect.

Every caller maps ``urllib.error.URLError`` to "the backend could not be reached"
(``connection_error``), an ``HTTPError`` to the backend's refusal, and a
``ValueError`` to a reply that is not JSON. ``urlopen`` raises ``URLError`` for a
failure up to sending the request (connecting, sending it). After that,
``http.client`` and ``socket`` raise their own errors: ``TimeoutError`` when the
backend sends nothing in time (a hung gateway, a paused container),
``ConnectionResetError``, ``RemoteDisconnected`` or ``IncompleteRead`` when it
drops the connection. Those escaped every caller, so :func:`request_json` raises
them as :class:`NoAnswer`, a ``URLError``. The backend got the request, so it may
have run it: a caller whose request changes data says so.
"""

import http.client
import io
import json
import socket
import urllib.error
import urllib.request


__all__ = ['NoAnswer', 'request_json']


class NoAnswer(urllib.error.URLError):
    """The backend got the request but sent no complete answer: it may have run it."""


def request_json(req, timeout):
    """Send ``req`` (a ``urllib.request.Request``) and return its JSON body.

    Raises ``HTTPError`` for an error status, with its body already read, so a
    caller's ``e.read()`` cannot stall. Raises ``URLError`` when the backend could
    not be reached, :class:`NoAnswer` when it stopped answering (both reasons name
    the URL), and ``ValueError`` for a body that is not JSON.
    """
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = _read(r, req, timeout)
    except urllib.error.HTTPError as e:
        error_body = _read(e, req, timeout) if e.fp is not None else b""
        raise urllib.error.HTTPError(
            e.filename, e.code, e.msg, e.hdrs, io.BytesIO(error_body)
        ) from e
    except urllib.error.URLError:
        raise
    except http.client.InvalidURL as e:
        # Raised building the connection, before anything is sent.
        raise urllib.error.URLError(f"{req.full_url}: {e}") from e
    except (OSError, http.client.HTTPException) as e:
        raise _no_answer(req, timeout, e) from e
    return json.loads(body)


def _read(response, req, timeout):
    try:
        return response.read()
    except (OSError, http.client.HTTPException) as e:
        raise _no_answer(req, timeout, e) from e


def _no_answer(req, timeout, e):
    # socket.timeout is TimeoutError from Python 3.10, a separate class before.
    if isinstance(e, (TimeoutError, socket.timeout)):
        return NoAnswer(f"{req.full_url} sent nothing for {timeout} s")
    return NoAnswer(
        f"{req.full_url} dropped the connection before it answered: "
        f"{str(e) or type(e).__name__}"
    )
