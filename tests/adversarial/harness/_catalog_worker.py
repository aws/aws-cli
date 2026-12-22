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
# lint: allow-file imports-at-top-unless-lazy -- awscli is imported only after the worker drops its own directory from sys.path, inside the hermetic sandbox env
"""Catalog worker: walks some top-level commands, prints JSON records.

Run as a script by catalog.py in a hermetic sandbox environment (fresh
HOME, empty config files, network guard).  Imports only the stdlib and
awscli so it never drags the test package in.  Each top-level command gets
a fresh ``create_clidriver()`` so handler registrations do not pile up
across commands (critique #4).
"""

import json
import os
import sys

# Running as a script puts this directory first on sys.path; the harness
# modules there must not shadow anything awscli imports.
if sys.path and os.path.abspath(sys.path[0]) == os.path.dirname(
    os.path.abspath(__file__)
):
    del sys.path[0]


def _jsonable(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [_jsonable(v) for v in value]
        if isinstance(value, (set, frozenset)):
            items.sort(key=repr)
        return items
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, type):
        return f'{value.__module__}.{value.__qualname__}'
    text = repr(value)
    if ' at 0x' in text:
        # Sentinels and other identity-only objects: their address
        # changes every run, their type does not.
        cls = type(value)
        return f'<{cls.__module__}.{cls.__qualname__} instance>'
    return text


def _qualname(obj):
    cls = type(obj)
    return f'{cls.__module__}.{cls.__qualname__}'


def _safe(fn, default=None):
    try:
        return fn()
    except Exception as error:  # noqa: BLE001 - recorded, not hidden
        return default if default is not None else f'<error: {error!r}>'


def describe_arg(key, arg, op_model):
    from awscli.arguments import BooleanArgument, CLIArgument, ListArgument

    record = {'name': key}
    record['cli_name'] = _safe(lambda: arg.cli_name)
    record['type'] = _safe(lambda: arg.cli_type_name)
    record['class'] = _qualname(arg)
    required = _safe(lambda: bool(arg.required), False)
    if required:
        record['required'] = True
    nargs = _safe(lambda: arg.nargs, None)
    if nargs is not None:
        record['nargs'] = str(nargs)
    if _safe(lambda: bool(arg.positional_arg), False):
        record['positional'] = True
    choices = _safe(lambda: arg.choices, None)
    if choices and not isinstance(choices, str):
        try:
            record['choices'] = sorted(str(c) for c in choices)
        except TypeError:
            record['choices'] = [repr(choices)]
    default = getattr(arg, '_default', None)
    if default is not None:
        record['default'] = _jsonable(default)
    if getattr(arg, '_UNDOCUMENTED', False):
        record['hidden'] = True
    if getattr(arg, '_DOCUMENT_AS_REQUIRED', False):
        record['doc_required'] = True
    if getattr(arg, 'no_paramfile', False):
        record['no_paramfile'] = True
    group = _safe(lambda: arg.group_name, None)
    if group and group != key:
        record['group'] = str(group)
    action = getattr(arg, '_action', None)
    if action is not None:
        record['action'] = _jsonable(action)
    py_name = _safe(lambda: arg.py_name, None)
    if py_name and py_name != key.replace('-', '_'):
        record['dest'] = py_name
    model = getattr(arg, 'argument_model', None)
    serialized = getattr(arg, '_serialized_name', None)
    input_shape = getattr(op_model, 'input_shape', None)
    members = input_shape.members if input_shape is not None else {}
    if serialized is not None:
        record['member'] = serialized
    if model is not None:
        shape = {'type': model.type_name}
        name = getattr(model, 'name', None)
        if name:
            shape['name'] = name
        enum = getattr(model, 'enum', None)
        if enum:
            shape['enum'] = sorted(str(e) for e in enum)
        record['shape'] = shape
        if model.type_name in ('structure', 'list', 'map') and _safe(
            lambda: _supports_shorthand(model), False
        ):
            record['shorthand'] = True
        location = model.serialization.get('location')
        if location is None and serialized in members:
            payload = input_shape.serialization.get('payload')
            location = 'payload' if payload == serialized else 'body'
        if location is not None:
            record['location'] = location
        wire = model.serialization.get('name')
        if wire:
            record['wire_name'] = wire
    from_model = (
        type(arg) in (CLIArgument, ListArgument, BooleanArgument)
        and serialized in members
        and model is members.get(serialized)
    )
    record['source'] = 'model' if from_model else 'customization'
    return record


def _supports_shorthand(model):
    from awscli.argprocess import _supports_shorthand_syntax

    return bool(_supports_shorthand_syntax(model))


def _arg_table_with_call_time_args(obj, session, event_name):
    table = obj.arg_table
    # Call-time customizations (ecs express gateway, emr, OverrideRequired
    # args) mutate the table in this event, which a plain walk skips.
    session.emit(event_name, argument_table=table, args=[], session=session)
    return table


def describe_command(obj, path, ctx, session):
    from awscli.clidriver import ServiceCommand, ServiceOperation
    from awscli.customizations.commands import BasicCommand
    from awscli.customizations.waiters import WaitCommand

    try:
        from awscli.lazy import LazyCommand
    except ImportError:  # older source trees (surface --diff mode)
        LazyCommand = ()

    record = {'path': ' '.join(path)}
    if LazyCommand and isinstance(obj, LazyCommand):
        record['lazy'] = True
        obj = obj._resolve()
    record['class'] = _qualname(obj)
    record['module'] = type(obj).__module__
    if getattr(obj, '_UNDOCUMENTED', False):
        record['hidden'] = True
    children = {}
    args = []
    op_model = None
    if isinstance(obj, ServiceCommand):
        record['kind'] = 'service'
        record['origin'] = (
            'model' if type(obj) is ServiceCommand else 'customization'
        )
        model = obj.service_model
        ctx = dict(
            ctx, service=model.service_name, protocol=model.resolved_protocol
        )
        children = obj._get_command_table()
    elif isinstance(obj, ServiceOperation):
        op_model = obj._operation_model
        if type(obj).__module__ == 'awscli.customizations.waiters':
            record['kind'] = 'waiter'
        else:
            record['kind'] = 'operation'
        record['origin'] = (
            'model' if type(obj) is ServiceOperation else 'customization'
        )
        record['api'] = op_model.name
        if op_model.deprecated:
            record['deprecated'] = True
        event = (
            'before-building-argument-table-parser.'
            f'{obj._parent_name}.{obj._name}'
        )
        table = _arg_table_with_call_time_args(obj, session, event)
        args = [describe_arg(k, table[k], op_model) for k in sorted(table)]
        children = obj.subcommand_table
    elif isinstance(obj, BasicCommand):
        record['kind'] = 'wait' if isinstance(obj, WaitCommand) else 'custom'
        record['origin'] = 'customization'
        event = 'before-building-argument-table-parser.' + '.'.join(
            obj.lineage_names
        )
        table = _arg_table_with_call_time_args(obj, session, event)
        args = [describe_arg(k, table[k], None) for k in sorted(table)]
        children = obj.subcommand_table
    else:
        record['kind'] = 'other'
        record['origin'] = 'customization'
        table = _safe(lambda: obj.arg_table, {}) or {}
        args = [describe_arg(k, table[k], None) for k in sorted(table)]
        children = _safe(lambda: obj.subcommand_table, {}) or {}
    if ctx.get('service'):
        record['service'] = ctx['service']
        record['protocol'] = ctx['protocol']
    if op_model is not None:
        streaming = []
        for attr in (
            'has_streaming_input',
            'has_streaming_output',
            'has_event_stream_input',
            'has_event_stream_output',
        ):
            if getattr(op_model, attr, False):
                streaming.append(attr[4:])
        if streaming:
            record['streaming'] = streaming
        paginator = ctx.get('paginators', {}).get(op_model.name)
        if paginator:
            record['paginated'] = True
    record['args'] = args
    record['children'] = sorted(children)
    return record, children, ctx


def walk(obj, path, ctx, session, out):
    try:
        record, children, ctx = describe_command(obj, path, ctx, session)
    except Exception as error:  # noqa: BLE001 - recorded as a gap
        out.append(
            {
                'path': ' '.join(path),
                'kind': 'error',
                'origin': 'unknown',
                'error': repr(error),
                'args': [],
                'children': [],
            }
        )
        return
    if record['kind'] == 'service':
        ctx = dict(ctx, paginators=_paginators(session, ctx['service']))
    out.append(record)
    for name in sorted(children):
        walk(children[name], path + [name], ctx, session, out)


def _paginators(session, service_name):
    try:
        model = session.get_paginator_model(service_name)
        return dict(model._paginator_config)
    except Exception:  # noqa: BLE001 - no paginators for this service
        return {}


def service_info(session, service_name):
    model = session.get_service_model(service_name)
    metadata = model.metadata
    return {
        'name': service_name,
        'endpoint_prefix': model.endpoint_prefix or '',
        'signing_name': model.signing_name or '',
        'protocol': model.resolved_protocol,
        'protocols': list(metadata.get('protocols') or [metadata['protocol']]),
        'target_prefix': metadata.get('targetPrefix'),
        'api_version': metadata.get('apiVersion'),
    }


def _check_source_root():
    # surface --diff mode walks an archived tree put first on PYTHONPATH;
    # refuse to silently walk a different (installed) awscli instead.
    expected = os.environ.get('ADV_CATALOG_SOURCE_ROOT')
    if not expected:
        return
    import awscli

    root = os.path.realpath(expected)
    actual = os.path.realpath(awscli.__file__)
    if not actual.startswith(root + os.sep):
        raise SystemExit(f'awscli imported from {actual}, not under {root}')


def main(argv):
    _check_source_root()
    from awscli.clidriver import ServiceCommand, create_clidriver

    names = argv
    commands = []
    services = []
    globals_ = []
    for name in names:
        driver = create_clidriver()
        session = driver.session
        if name == '':
            table = driver._get_argument_table()
            globals_ = [describe_arg(k, table[k], None) for k in sorted(table)]
            continue
        command = driver._get_command_table()[name]
        if isinstance(command, ServiceCommand):
            services.append(service_info(session, command._service_name))
        walk(command, [name], {}, session, commands)
    json.dump(
        {'commands': commands, 'services': services, 'globals': globals_},
        sys.stdout,
        sort_keys=True,
    )


if __name__ == '__main__':
    main(sys.argv[1:])
