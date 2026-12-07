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
"""A stand-in Postgres client the db edges really exec, for argv and stdin
tests.

The kernel caps one argv string (Linux ``MAX_ARG_STRLEN``, 128 KiB), so only
a real ``exec`` shows whether SQL rides argv; a mocked ``subprocess.run``
cannot. The script answers ``--version`` like psql 16. Otherwise it takes
the SQL from ``-c`` or, for ``-f -``, decodes it from the
:func:`amplifygen3.dbexec_core.psql_stdin_script` on its standard input
(printing the script's ``\\warn`` line to stderr, as psql does), and prints
one row: the SQL's size in bytes and the total bytes of its argv, as CSV or,
under :func:`amplifygen3.dbexec_core.result_set_args`, as that format. It also
records the SQL size in ``received`` beside itself, for callers that discard
stdout (``backend seed``). ``drops_stdin`` makes it a wrapper that never hands
psql its standard input. ``forwards_stdin`` makes it a container runtime run
with ``-i``: it reads all of its standard input first, whatever psql does with
it, as ``docker exec -i`` copies it into the container. POSIX only: it starts
through a ``#!/bin/sh`` wrapper, which runs this interpreter by its quoted
path (so neither the ``#!`` length cap nor a space in that path matters).
"""

import json
import os
import shlex
import stat
import subprocess
import sys

# One more byte than one argv string may hold on Linux (MAX_ARG_STRLEN).
OVER_ONE_ARGV_STRING = 128 * 1024 + 1
# Over macOS's ARG_MAX (1 MiB for argv + environment together) as well.
TWO_MIB = 2 * 1024 * 1024

_CLIENT = '''\
import base64, os, re, sys
DROPS_STDIN = {drops_stdin}
forwarded = sys.stdin.buffer.read() if {forwards_stdin} else None
args = sys.argv[1:]
if '--version' in args:
    print('psql (PostgreSQL) 16.4')
    sys.exit(0)
if '-c' in args:
    sql = os.fsencode(args[args.index('-c') + 1])
elif DROPS_STDIN:
    sys.exit(0)
else:
    script = sys.stdin.buffer.read() if forwarded is None else forwarded
    warn = re.match(rb"\\\\warn ([^\\n]*)\\n", script)
    if warn:
        sys.stderr.write(warn.group(1).decode() + '\\n')
    encoded = re.search(rb"decode[(]'([A-Za-z0-9+/=]*)', 'base64'[)]", script)
    sql = base64.b64decode(encoded.group(1)) if encoded else script
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       'received'), 'w') as f:
    f.write(str(len(sql)))
argv_bytes = sum(len(os.fsencode(a)) for a in sys.argv)
if '--field-separator-zero' in args:
    # db query's result-set format (dbexec_core.result_set_args).
    opts = dict(a.split('=', 1) for a in args if a.startswith(('recordsep=', 'title=', 'null=')))
    rs = opts['recordsep']
    sys.stdout.write(opts['title'] + rs + 'sql_bytes\\0argv_bytes' + rs
                     + '%d\\0%d' % (len(sql), argv_bytes) + rs + '(1 row)\\n')
else:
    sys.stdout.write('sql_bytes,argv_bytes\\n%d,%d\\n' % (len(sql), argv_bytes))
'''


def write_fake_pg_client(
    directory, name='psql', drops_stdin=False, forwards_stdin=False
):
    """Write the stand-in client into ``directory``; return its path."""
    path = os.path.join(directory, name)
    with open(path + '.py', 'w') as f:
        f.write(
            _CLIENT.format(
                drops_stdin=drops_stdin, forwards_stdin=forwards_stdin
            )
        )
    python = shlex.quote(sys.executable)
    script = shlex.quote(path + '.py')
    with open(path, 'w') as f:
        f.write(f'#!/bin/sh\nexec {python} {script} "$@"\n')
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
    return path


def received_bytes(client_path):
    """The SQL size the client at ``client_path`` last recorded, in bytes."""
    with open(os.path.join(os.path.dirname(client_path), 'received')) as f:
        return int(f.read())


# The lines a script still has to run after a db command.
REST_OF_SCRIPT = 'echo after the query\n'

_LEFTOVER_MARKER = 'LEFTOVER_STDIN='
# A child interpreter: ``code`` runs with this interpreter's ``sys.path``, then
# the child reports what its standard input still holds.
_LEFTOVER_CHILD = f"""\
import json, sys
sys.path[:0] = json.loads(sys.argv[1])
exec(sys.argv[2])
sys.stdout.write({_LEFTOVER_MARKER!r} + json.dumps(sys.stdin.read()))
"""
_CHILD_TIMEOUT_SECS = 120


def leftover_stdin(code, stdin=REST_OF_SCRIPT):
    """Run ``code`` in a child interpreter whose standard input is ``stdin``,
    the way a script fed by a heredoc or a ``while read`` loop runs a
    command; return what ``code`` left of it unread."""
    result = subprocess.run(
        [sys.executable, '-c', _LEFTOVER_CHILD, json.dumps(sys.path), code],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=_CHILD_TIMEOUT_SECS,
    )
    for line in reversed(result.stdout.splitlines()):
        if line.startswith(_LEFTOVER_MARKER):
            return json.loads(line[len(_LEFTOVER_MARKER) :])
    raise AssertionError(
        f'the child did not finish (exit {result.returncode}):\n'
        f'{result.stderr}'
    )


def sql_of_size(size):
    """A read-only SQL script of exactly ``size`` bytes: a comment + SELECT."""
    tail = '\nSELECT 1 AS ok;\n'
    return '-- ' + 'x' * (size - len('-- ') - len(tail)) + tail
