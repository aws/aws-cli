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
"""Human output that every stdout and stderr encoding can show.

amplifygen3 marks its human-readable output with characters such as the
check mark (see :mod:`~awscli.customizations.amplifygen3.multi_env`). Where
stdout is a pipe or a file, Windows encodes it with the ANSI code page
(cp1252 and the like), which has no check mark, so writing one raised
``UnicodeEncodeError`` and ended the command with 255 after it had done its
work.

:func:`human_output` is the one place that is handled. For the length of a
command it puts a wrapper on ``sys.stdout`` and ``sys.stderr`` when, and
only when, the stream's encoding cannot show the characters in
:data:`ASCII_FALLBACKS`. The wrapper writes each such character as its ASCII
fallback, and any other character the encoding cannot show (a service value
in a message, say) as ``?``. A UTF-8 stream, a console, and a ``StringIO``
are left as they are.

Data output stays strict, as it does in the rest of the CLI: a document a
script reads must fail rather than be quietly altered. Code that writes
data (``--output`` documents, a variable's value) writes to :func:`strict`
of the stream, which is the stream under the wrapper. Log events are the
exception: they hold whatever a build or a server printed, so
:func:`write_utf8` writes them as UTF-8 bytes, as the db commands write
their results.
"""

import contextlib
import functools
import sys

import colorama

from awscli.utils import is_a_tty

SUCCESS_STYLE = colorama.Style.BRIGHT + colorama.Fore.GREEN
HEADING_STYLE = colorama.Style.BRIGHT + colorama.Fore.CYAN

#: The characters amplifygen3 writes in its own messages, and the plain
#: ASCII each is written as where the stream's encoding cannot show it.
ASCII_FALLBACKS = {
    '\u2713': 'OK',  # check mark
    '\u2717': 'X',  # ballot X
    '\u2026': '...',  # horizontal ellipsis
    '\u2192': '->',  # rightwards arrow
    '\u2022': '*',  # bullet
    '\u00b7': '-',  # middle dot
    '\u2500': '-',  # box drawings light horizontal
    '\u2014': '-',  # em dash
    '\u2013': '-',  # en dash
}


class StatusStyler:
    """Apply the CLI's --color modes to human-readable status output."""

    def __init__(self, color='off'):
        self._color_stream = None
        if color == 'on' or (color == 'auto' and is_a_tty()):
            self._color_stream = colorama.AnsiToWin32(
                sys.stdout, strip=False
            ).stream

    @property
    def stream(self):
        if self._color_stream is None:
            return sys.stdout
        return self._color_stream

    def style(self, text, color):
        if self._color_stream is None:
            return text
        return color + text + colorama.Style.RESET_ALL

    def write(self, text):
        stream = self.stream
        stream.write(text)
        stream.flush()


def _can_encode(text, encoding):
    try:
        text.encode(encoding)
    except UnicodeEncodeError:
        return False
    return True


@functools.cache
def _fallback_table(encoding):
    """The ``str.translate`` table for the characters ``encoding`` lacks."""
    return {
        ord(char): fallback
        for char, fallback in ASCII_FALLBACKS.items()
        if not _can_encode(char, encoding)
    }


def displayable(text, encoding):
    """``text`` as a stream in ``encoding`` can write it.

    Unchanged when ``encoding`` can encode all of it, or is unknown. Otherwise
    each character of :data:`ASCII_FALLBACKS` the encoding lacks becomes its
    fallback, and any other character it lacks becomes ``?``.
    """
    if not isinstance(encoding, str):
        return text
    try:
        text.encode(encoding)
        return text
    except UnicodeEncodeError:
        pass
    except LookupError:
        return text
    text = text.translate(_fallback_table(encoding))
    return text.encode(encoding, errors='replace').decode(encoding)


class _HumanStream:
    """A text stream that writes what its encoding cannot show as ASCII.

    Everything but writing is the wrapped stream's own (``flush``,
    ``isatty``, ``buffer``, ``encoding``, ``reconfigure``), so code that
    checks for a terminal or writes bytes behaves as before. The encoding is
    read at each write, so a later ``reconfigure`` is honored.
    """

    def __init__(self, stream):
        self.strict = stream

    def write(self, text):
        return self.strict.write(displayable(text, self.strict.encoding))

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def __getattr__(self, name):
        return getattr(self.strict, name)


def strict(stream):
    """``stream`` without :func:`human_output`'s wrapper, for data output."""
    if isinstance(stream, _HumanStream):
        return stream.strict
    return stream


def strict_stdout():
    """The stdout data output writes to: see :func:`strict`."""
    return strict(sys.stdout)


def write_utf8(text, stream=None, flush=False):
    """Write ``text`` to ``stream`` (stdout by default) as UTF-8 bytes.

    For log events, whose text comes from a build or a server and often
    holds characters the stream's encoding lacks (a framework's check marks
    and box drawing): written as UTF-8, they are neither lost nor a reason
    to fail. Text already written is flushed first so the two stay in
    order. A stream with no binary buffer (a ``StringIO`` in tests) gets the
    text as it is.
    """
    stream = strict(sys.stdout if stream is None else stream)
    buffer = getattr(stream, 'buffer', None)
    if buffer is None:
        stream.write(text)
        if flush:
            stream.flush()
        return
    stream.flush()
    buffer.write(text.encode('utf-8'))
    if flush:
        buffer.flush()


def _needs_wrapper(stream):
    encoding = getattr(stream, 'encoding', None)
    if isinstance(stream, _HumanStream) or not isinstance(encoding, str):
        return False
    try:
        return not _can_encode(''.join(ASCII_FALLBACKS), encoding)
    except LookupError:
        return False


@contextlib.contextmanager
def human_output():
    """Make ``sys.stdout`` and ``sys.stderr`` show amplifygen3's human output.

    Each stream whose encoding cannot show the characters in
    :data:`ASCII_FALLBACKS` is wrapped for the length of the block, and put
    back afterwards unless something else has replaced it meanwhile.
    """
    original_stdout, original_stderr = sys.stdout, sys.stderr
    wrapped_stdout = wrapped_stderr = None
    if _needs_wrapper(original_stdout):
        wrapped_stdout = sys.stdout = _HumanStream(original_stdout)
    if _needs_wrapper(original_stderr):
        wrapped_stderr = sys.stderr = _HumanStream(original_stderr)
    try:
        yield
    finally:
        if wrapped_stdout is not None and sys.stdout is wrapped_stdout:
            sys.stdout = original_stdout
        if wrapped_stderr is not None and sys.stderr is wrapped_stderr:
            sys.stderr = original_stderr
