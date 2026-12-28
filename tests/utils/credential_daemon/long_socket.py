# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import contextlib
import os
import socket


@contextlib.contextmanager
def listen_at_long_path(folder, size, name_prefix='x'):
    """Listen on a socket whose path under ``folder`` is ``size`` bytes."""
    # bind() refuses a path that long, so bind a short name and rename it.
    folder = os.fspath(folder)
    short = os.path.join(folder, 's.sock')
    deep = os.path.join(folder, 'd' * 40)
    os.makedirs(deep, mode=0o700, exist_ok=True)
    name_len = size - len(os.fsencode(deep)) - 1 - len('.sock')
    name_len -= len(os.fsencode(name_prefix))
    path = os.path.join(deep, name_prefix + 'x' * name_len + '.sock')
    assert len(os.fsencode(path)) == size
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    with server:
        server.bind(short)
        server.listen(4)
        server.setblocking(False)
        os.rename(short, path)
        yield path, server
