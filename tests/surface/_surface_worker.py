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
"""Surface worker: model tables and runtime inventories, printed as JSON.

Run as a script by ``tests/surface/surface.py`` in the same hermetic
sandbox environment as the catalog walk (fresh HOME, empty config files,
network guard, fake credentials, IMDS disabled).  Imports only the stdlib
and ``awscli`` so it can walk another source tree (the base of a compare).

Modes::

    _surface_worker.py model SERVICE...   # shapes, paginators, waiters,
                                          # flattened output members
    _surface_worker.py runtime            # config chains, error handlers,
                                          # paramfile/shorthand grammar,
                                          # jmespath, plugin API, parsers
"""

import hashlib
import inspect
import json
import os
import sys

if sys.path and os.path.abspath(sys.path[0]) == os.path.dirname(
    os.path.abspath(__file__)
):
    del sys.path[0]

COMPLEX = ('structure', 'list', 'map')


def _check_source_root():
    expected = os.environ.get('ADV_CATALOG_SOURCE_ROOT')
    if not expected:
        return
    import awscli

    root = os.path.realpath(expected)
    actual = os.path.realpath(awscli.__file__)
    if not actual.startswith(root + os.sep):
        raise SystemExit(f'awscli imported from {actual}, not under {root}')


def _jsonable(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_jsonable(v) for v in value), key=repr)
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if callable(value):
        name = getattr(value, '__qualname__', None) or type(value).__name__
        return f'<{getattr(value, "__module__", "?")}.{name}>'
    text = repr(value)
    if ' at 0x' in text:
        cls = type(value)
        return f'<{cls.__module__}.{cls.__qualname__} instance>'
    return text


def _digest(value):
    blob = json.dumps(_jsonable(value), sort_keys=True).encode()
    return hashlib.sha256(blob).hexdigest()[:16]


# -- model mode -----------------------------------------------------------
def _ref(shape):
    """How a member/list/map slot refers to its target shape."""
    if shape.type_name in COMPLEX or getattr(shape, 'enum', None):
        return '@' + shape.name
    return shape.type_name


def _flags(shape):
    flags = []
    if shape.metadata.get('document'):
        flags.append('document')
    if shape.metadata.get('union'):
        flags.append('union')
    if shape.serialization.get('streaming'):
        flags.append('streaming')
    if shape.serialization.get('eventstream'):
        flags.append('eventstream')
    return flags


def _describe_shape(shape):
    record = {'type': shape.type_name}
    flags = _flags(shape)
    if flags:
        record['flags'] = flags
    enum = getattr(shape, 'enum', None)
    if enum:
        record['enum'] = sorted(str(e) for e in enum)
    if shape.type_name == 'structure':
        required = set(shape.required_members)
        members = {}
        for name, member in shape.members.items():
            token = _ref(member)
            if member.serialization.get('jsonvalue'):
                token += '~json'
            if name in required:
                token += '!'
            members[name] = token
        record['members'] = members
    elif shape.type_name == 'list':
        record['member'] = _ref(shape.member)
    elif shape.type_name == 'map':
        record['key'] = _ref(shape.key)
        record['value'] = _ref(shape.value)
    return record


def _children(shape):
    if shape.type_name == 'structure':
        return list(shape.members.values())
    if shape.type_name == 'list':
        return [shape.member]
    if shape.type_name == 'map':
        return [shape.key, shape.value]
    return []


#: Output shape types recorded by name; anything else is a scalar type.
_DOCUMENT = 'document'


def _output_type(shape):
    if shape.type_name == 'structure' and shape.metadata.get('document'):
        return _DOCUMENT
    return shape.type_name


def flatten_output(shape, prefix='', stack=frozenset(), out=None):
    """``[[path, type], ...]`` for every member reachable from ``shape``.

    Paths use ``.`` for structure members, ``[]`` for list members and
    ``{}`` for map values (``Reservations[].Instances[].InstanceId``).
    A structure already on the current path is recorded as ``@Name``
    and not expanded again, so recursive shapes stay finite and the
    result never depends on traversal order.
    """
    out = [] if out is None else out
    kind = _output_type(shape)
    if kind == 'structure':
        if shape.name in stack:
            out.append([prefix, '@' + shape.name])
            return out
        stack = stack | {shape.name}
        for name, member in shape.members.items():
            path = f'{prefix}.{name}' if prefix else name
            out.append([path, _output_type(member)])
            if _output_type(member) in COMPLEX:
                flatten_output(member, path, stack, out)
    elif kind == 'list':
        path = prefix + '[]'
        out.append([path, _output_type(shape.member)])
        if _output_type(shape.member) in COMPLEX:
            flatten_output(shape.member, path, stack, out)
    elif kind == 'map':
        path = prefix + '{}'
        out.append([path, _output_type(shape.value)])
        if _output_type(shape.value) in COMPLEX:
            flatten_output(shape.value, path, stack, out)
    return out


def service_tables(session, service_name):
    model = session.get_service_model(service_name)
    shapes = {}
    reach = {}
    operations = {}
    outputs = {}
    for op_name in model.operation_names:
        op = model.operation_model(op_name)
        if op.output_shape is not None:
            # Recursive cut-offs replace the member itself (the line for
            # ``path`` repeats with ``@Name``), so keep the last one.
            flat = dict(
                (path, kind) for path, kind in flatten_output(op.output_shape)
            )
            outputs[op_name] = sorted(flat.items())
        operations[op_name] = {
            key: shape.name
            for key, shape in (
                ('input', op.input_shape),
                ('output', op.output_shape),
            )
            if shape is not None
        }
        for tag, root in (('i', op.input_shape), ('o', op.output_shape)):
            if root is None:
                continue
            pending = [root]
            while pending:
                shape = pending.pop()
                if not (
                    shape.type_name in COMPLEX or getattr(shape, 'enum', None)
                ):
                    continue
                seen = reach.setdefault(shape.name, set())
                if tag in seen:
                    continue
                seen.add(tag)
                if shape.name not in shapes:
                    shapes[shape.name] = _describe_shape(shape)
                pending.extend(_children(shape))
    for name, record in shapes.items():
        record['io'] = ''.join(sorted(reach[name]))
    paginators = {}
    try:
        config = session.get_paginator_model(service_name)._paginator_config
    except Exception:  # noqa: BLE001 - the service has no paginators
        config = {}
    for op_name, entry in config.items():
        paginators[op_name] = {
            key: _jsonable(entry[key])
            for key in (
                'input_token',
                'output_token',
                'result_key',
                'limit_key',
                'more_results',
                'non_aggregate_keys',
            )
            if key in entry
        }
    waiters = {}
    try:
        waiter_model = session.get_waiter_model(service_name)
        raw = waiter_model._waiter_config
    except Exception:  # noqa: BLE001 - the service has no waiters
        raw = {}
    for name, entry in raw.items():
        waiters[name] = {
            'operation': entry.get('operation'),
            'delay': entry.get('delay'),
            'max_attempts': entry.get('maxAttempts'),
            'acceptors': _digest(entry.get('acceptors', [])),
        }
    return {
        'operations': operations,
        'outputs': outputs,
        'shapes': shapes,
        'paginators': paginators,
        'waiters': waiters,
    }


def model_main(services):
    from awscli.botocore.session import get_session

    session = get_session()
    out = {}
    for name in services:
        out[name] = service_tables(session, name)
    return out


# -- runtime mode ---------------------------------------------------------
def describe_provider(provider, default_pager):
    # Matched by class name: ``botocore`` and ``awscli.botocore`` can be
    # distinct module objects, so isinstance checks are unreliable here.
    cls = type(provider).__name__
    if cls == 'ChainProvider':
        chain = [
            describe_provider(p, default_pager) for p in provider._providers
        ]
        conversion = provider._conversion_func
        if conversion is not None:
            chain.append(['convert', getattr(conversion, '__name__', '?')])
        return chain
    if cls == 'EnvironmentProvider':
        return ['env', provider._name]
    if cls == 'InstanceVarProvider':
        return ['instance', provider._instance_var]
    if cls == 'ScopedConfigProvider':
        return ['config', _jsonable(provider._config_var_name)]
    if cls == 'SectionConfigProvider':
        overrides = {
            k: describe_provider(v, default_pager)
            for k, v in sorted(provider._override_providers.items())
        }
        return ['section', provider._section_name, overrides]
    if cls == 'ConstantProvider':
        value = provider._value
        if default_pager is not None and value == default_pager:
            value = '<compat.default_pager>'
        return ['default', _jsonable(value)]
    return ['provider', cls]


def _config_chains(driver):
    try:
        from awscli.compat import default_pager
    except ImportError:
        default_pager = None
    store = driver.session.get_component('config_store')
    return {
        name: describe_provider(provider, default_pager)
        for name, provider in sorted(store._mapping.items())
    }


def _handler_chains(driver):
    from awscli import errorhandler

    chains = {}
    builders = {
        'cli': lambda: errorhandler.construct_cli_error_handlers_chain(
            driver.session
        ),
        'entry-point': errorhandler.construct_entry_point_handlers_chain,
    }
    for chain_name, build in builders.items():
        try:
            chain = build()
        except Exception as error:  # noqa: BLE001 - recorded
            chains[chain_name] = {'error': repr(error)}
            continue
        for order, handler in enumerate(chain._exception_handlers):
            exceptions = getattr(handler, 'EXCEPTIONS_TO_HANDLE', ())
            if not isinstance(exceptions, tuple):
                exceptions = (exceptions,)
            key = f'{chain_name}.{type(handler).__name__}'
            chains[key] = {
                'order': order,
                'rc': getattr(handler, 'RC', None),
                'exceptions': [
                    f'{e.__module__}.{e.__qualname__}' for e in exceptions
                ],
            }
    return chains


def _paramfile_prefixes():
    from awscli import paramfile

    out = {}
    for name in sorted(vars(paramfile)):
        value = getattr(paramfile, name)
        if name.endswith('PREFIX_MAP') and isinstance(value, dict):
            out[name] = {
                prefix: _jsonable(spec[1] if isinstance(spec, tuple) else {})
                for prefix, spec in sorted(value.items())
            }
    return out


def _old_list_cases():
    from awscli.argprocess import ParamShorthand

    out = {}
    for service, ops in ParamShorthand._OLD_LIST_CASES.items():
        for op, args in ops.items():
            for arg, key in args.items():
                out[f'{service}.{op}.{arg}'] = key
    return out


def _shorthand_grammar():
    from awscli import shorthand

    out = {}
    for name, value in sorted(vars(shorthand.ShorthandParser).items()):
        if not name.lstrip('_').isupper():
            continue
        if isinstance(value, str):
            out[name] = value
        elif hasattr(value, 'regex') and hasattr(value, 'name'):
            out[name] = {'name': value.name, 'regex': value.regex.pattern}
    return out


def _jmespath():
    import jmespath
    from jmespath import functions

    table = getattr(functions.Functions, 'FUNCTION_TABLE', {})
    out = {
        'version': jmespath.__version__,
        'functions': sorted(table),
    }
    return out


def _signature(obj):
    try:
        return str(inspect.signature(obj))
    except (TypeError, ValueError):
        return '<no signature>'


def _plugin_api():
    from awscli import plugin
    from awscli.customizations import commands

    api = {}
    targets = (
        'awscli.clidriver.create_clidriver',
        'awscli.plugin.load_plugins',
        'awscli.arguments.CustomArgument.__init__',
        'awscli.arguments.BaseCLIArgument.add_to_arg_table',
        'awscli.arguments.BaseCLIArgument.add_to_parser',
        'awscli.arguments.BaseCLIArgument.add_to_params',
        'awscli.customizations.commands.BasicCommand.__init__',
        'awscli.customizations.commands.BasicCommand.__call__',
        'awscli.customizations.commands.BasicCommand._run_main',
        'awscli.customizations.utils.rename_argument',
        'awscli.customizations.utils.make_hidden_alias',
        'awscli.customizations.utils.rename_command',
        'awscli.customizations.utils.alias_command',
        'awscli.customizations.utils.validate_mutually_exclusive_handler',
    )
    import importlib

    for dotted in targets:
        parts = dotted.split('.')
        obj = None
        for split in range(len(parts) - 1, 0, -1):
            try:
                obj = importlib.import_module('.'.join(parts[:split]))
            except ImportError:
                continue
            try:
                for attr in parts[split:]:
                    obj = getattr(obj, attr)
            except AttributeError:
                obj = None
            break
        if obj is not None:
            api[dotted] = _signature(obj)
    basic = commands.BasicCommand
    api['awscli.customizations.commands.BasicCommand.<attributes>'] = sorted(
        name
        for name in vars(basic)
        if name.isupper() and not name.startswith('_')
    )
    source = inspect.getsource(plugin)
    api['awscli.plugin.<module-hooks>'] = sorted(
        name
        for name in ('awscli_initialize', 'cli_legacy_plugin_path')
        if name in source
    )
    return api


def _parsers(driver):
    from awscli import argparser

    out = {}
    candidates = {
        'ArgTableArgParser': lambda: argparser.ArgTableArgParser({}),
        'SubCommandArgParser': lambda: argparser.SubCommandArgParser({}, {}),
        'ServiceArgParser': lambda: argparser.ServiceArgParser({}, 'svc'),
        'FirstPassGlobalArgParser': argparser.FirstPassGlobalArgParser,
        'MainArgParser': lambda: driver.create_parser({}),
    }
    for name, build in candidates.items():
        try:
            parser = build()
        except Exception as error:  # noqa: BLE001 - recorded
            out[name] = {'error': type(error).__name__}
            continue
        out[name] = {
            'allow_abbrev': bool(getattr(parser, 'allow_abbrev', True)),
            'prefix_chars': parser.prefix_chars,
        }
    return out


def _completer():
    out = {}
    try:
        from awscli.autocomplete import main as ac_main

        out['awscli.autocomplete.main.autocomplete'] = _signature(
            ac_main.autocomplete
        )
    except Exception as error:  # noqa: BLE001 - recorded
        out['awscli.autocomplete.main.autocomplete'] = repr(error)
    return out


def _defaults():
    out = {}
    try:
        from awscli.customizations.s3 import transferconfig

        out['awscli.customizations.s3.transferconfig.DEFAULTS'] = _jsonable(
            transferconfig.DEFAULTS
        )
    except Exception as error:  # noqa: BLE001 - recorded
        out['awscli.customizations.s3.transferconfig.DEFAULTS'] = repr(error)
    return out


def runtime_main():
    from awscli.clidriver import create_clidriver

    driver = create_clidriver()
    sections = {
        'config_chains': lambda: _config_chains(driver),
        'handlers': lambda: _handler_chains(driver),
        'paramfile': _paramfile_prefixes,
        'old_list_cases': _old_list_cases,
        'shorthand': _shorthand_grammar,
        'jmespath': _jmespath,
        'plugin_api': _plugin_api,
        'parsers': lambda: _parsers(driver),
        'completer': _completer,
        'defaults': _defaults,
        'top_level': lambda: sorted(driver._get_command_table()),
    }
    out = {}
    for name, build in sections.items():
        try:
            out[name] = build()
        except Exception as error:  # noqa: BLE001 - surfaced by extract.py
            out[name] = {'<error>': repr(error)}
    return out


def main(argv):
    _check_source_root()
    mode, rest = argv[0], argv[1:]
    if mode == 'model':
        result = model_main(rest)
    elif mode == 'runtime':
        result = runtime_main()
    else:
        raise SystemExit(f'unknown mode {mode!r}')
    json.dump(result, sys.stdout, sort_keys=True)


if __name__ == '__main__':
    main(sys.argv[1:])
