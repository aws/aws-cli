# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.testing import check_snippet

RULE = 'local-servers-bind-loopback'
PATH = 'awscli/customizations/sso/utils.py'


def check(source):
    return [(v.line, v.message) for v in check_snippet(RULE, PATH, source)]


def test_pr_10764_callback_server_on_all_interfaces():
    # awscli/customizations/sso/utils.py before PR 10764.
    source = '''\
    from http.server import HTTPServer

    def start(server_port, handler):
        return HTTPServer(('', server_port), handler)
    '''
    assert check(source) == [
        (4, "`HTTPServer` listens on all interfaces ('')")
    ]


@pytest.mark.parametrize(
    'source',
    [
        "socketserver.TCPServer(('0.0.0.0', 0), H)\n",
        "ThreadingHTTPServer(('::', port), H)\n",
        "sock.bind(('', 8080))\n",
        "socket.create_server(('0.0.0.0', 0))\n",
        "loop.create_server(factory, '0.0.0.0', 8080)\n",
        "asyncio.start_server(cb, host='', port=0)\n",
        "HTTPServer(server_address=('', 0), RequestHandlerClass=H)\n",
    ],
)
def test_bad(source):
    assert len(check(source)) == 1


@pytest.mark.parametrize(
    'source',
    [
        "HTTPServer(('127.0.0.1', server_port), handler)\n",
        "HTTPServer(('::1', 0), handler)\n",
        "sock.bind(('localhost', 0))\n",
        'sock.bind(address)\n',
        "socket.create_server(('127.0.0.1', 0))\n",
        "loop.create_server(factory, '127.0.0.1', 8080)\n",
        "other.bind('', 1)\n",
    ],
)
def test_good(source):
    assert check(source) == []
