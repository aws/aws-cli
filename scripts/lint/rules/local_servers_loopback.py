# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast

from lint.core import AstRule, register
from lint.rules._shared_ast import last_name

SERVER_CALLS = frozenset(
    (
        'HTTPServer',
        'ThreadingHTTPServer',
        'TCPServer',
        'ThreadingTCPServer',
        'UDPServer',
        'ThreadingUDPServer',
        'create_server',
        'start_server',
        'bind',
    )
)
# asyncio's loop.create_server(factory, host, port) and
# asyncio.start_server(cb, host, port) take the host second.
HOST_SECOND = frozenset(('create_server', 'start_server'))
ALL_INTERFACES = frozenset(('', '0.0.0.0', '::'))


def _all_interfaces(node):
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value in ALL_INTERFACES
    )


def _address_host(node):
    if isinstance(node, (ast.Tuple, ast.List)) and node.elts:
        return node.elts[0]
    return None


@register
class LocalServersBindLoopback(AstRule):
    id = 'local-servers-bind-loopback'
    title = "Local servers bind 127.0.0.1/::1, never '', 0.0.0.0 or ::"
    rationale = (
        'The SSO authorization-code callback server listened on all '
        "interfaces (`HTTPServer(('', port), handler)`), so other hosts "
        'on the network could reach it. PR 10764 (2.38.2) bound it to '
        '127.0.0.1. This keeps that fix from regressing and covers new '
        'local servers (amplifygen3 local, agent tools).'
    )
    evidence_prs = (10764,)
    scope = ('awscli/**/*.py',)
    exclude = ('awscli/botocore/data/**',)
    diff_only = False
    fix = "bind to '127.0.0.1' (or '::1')"

    def check(self, ctx):
        for node in ast.walk(ctx.tree):
            if not isinstance(node, ast.Call):
                continue
            name = last_name(node.func)
            if name not in SERVER_CALLS:
                continue
            hosts = []
            if node.args:
                hosts.append(_address_host(node.args[0]))
                if name in HOST_SECOND and len(node.args) > 1:
                    hosts.append(node.args[1])
            for kw in node.keywords:
                if kw.arg == 'host':
                    hosts.append(kw.value)
                elif kw.arg in ('server_address', 'address'):
                    hosts.append(_address_host(kw.value))
            for host in hosts:
                if host is not None and _all_interfaces(host):
                    shown = host.value or "''"
                    yield ctx.violation(
                        host,
                        f'`{name}` listens on all interfaces ({shown})',
                    )
                    break
