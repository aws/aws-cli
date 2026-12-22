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
"""Public surface of a source tree: extraction, line format, cache.

The command tree and argument tables come from the one canonical catalog
(``tests/adversarial/harness/catalog.py``); this module adds the model
tables (shapes, flattened output members, paginators, waiters, from
``_surface_worker.py model``), the runtime inventories
(``_surface_worker.py runtime``), the static inventories (``astscan.py``)
and the golden output structure of customized commands (``goldens.py``),
and renders everything as sorted, one-record-per-line text files in a
directory (``scripts/surface/generate.py --out DIR``; nothing is checked
in)::

    _global.surface             global options (G), per-operation standard
                                args (S), top-level table (T), config
                                chains (V), env vars (E), config keys (K),
                                defaults (D), exit codes (R), error handler
                                chains (X), message templates (M), plugin
                                events (N), plugin API (Y), paramfile
                                prefixes (F), shorthand grammar (H) and
                                legacy list cases (L), JMESPath (J),
                                completer interface (Q), parsers (B)
    custom/<top>.surface        customization commands (C) and
                                customization arguments (A)
    model/<top>.surface         model commands (C) and model arguments (A)
    model/_shapes/<svc>.shapes  one line per structure/list/map/enum shape
    model/_outputs/<top>.outputs
                                O <command> :: <member path> <type>, the
                                flattened output shape of each operation
    model/_paginators.surface   P <svc>.<Op>
    model/_waiters.surface      W <svc>.<Waiter>
    golden/<top>.golden         U <scenario> <format> :: rc|key|line|problem
                                (golden output structure, ``goldens.py``)
    _meta.json                  schema, source root, cache key

Line grammar (``<rest>`` never contains a newline; JSON is compact with
sorted keys)::

    C <path> :: <kind> <flags> [<json>]
    A <path> :: <name> <type> <flags> [<json>]
    <Shape> :: <type> <io> [<json>]
    O <command> :: <member path> <type>
    U <scenario> <format> :: <kind> <rest>
    <letter> <key> :: <rest>

``<flags>`` is ``-`` or a comma list.  The cli-input-json/yaml,
generate-cli-skeleton and pagination arguments injected into every
operation are written once (S lines) and referenced from each C line as
``std=<codes>`` unless an operation's copy differs.

Every file is a pure function of the source tree (sorted, no
timestamps, no absolute paths), so two directories generated from the
same tree are byte-identical and ``compare.py`` can diff any two.
"""

from __future__ import annotations

import collections
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tests.adversarial.harness import REPO_ROOT
from tests.adversarial.harness import catalog as core_catalog
from tests.adversarial.harness.sandbox import Sandbox
from tests.surface import astscan, goldens

SURFACE_ROOT = Path(__file__).resolve().parent
ACK_FILE = SURFACE_ROOT / 'acknowledged_breaks.txt'
WORKER = SURFACE_ROOT / '_surface_worker.py'
SCHEMA = 2
GLOBAL_FILE = '_global.surface'
PAGINATORS_FILE = 'model/_paginators.surface'
WAITERS_FILE = 'model/_waiters.surface'
OUTPUTS_DIR = 'model/_outputs/'
GOLDEN_DIR = 'golden/'
META_FILE = '_meta.json'
SUFFIXES = ('.surface', '.shapes', '.outputs', '.golden')

#: Arguments customizations inject into (nearly) every operation.
STD_CODES = {
    'cli-input-json': 'J',
    'cli-input-yaml': 'Y',
    'generate-cli-skeleton': 'G',
    'max-items': 'M',
    'page-size': 'P',
    'starting-token': 'T',
}
CODE_STD = {code: name for name, code in STD_CODES.items()}
PAGINATE_STD = frozenset({'max-items', 'page-size', 'starting-token'})
MODEL_KINDS = frozenset({'service', 'operation', 'waiter'})
COMPLEX = frozenset({'structure', 'list', 'map'})
ARG_FLAGS = (
    'required',
    'hidden',
    'positional',
    'shorthand',
    'no_paramfile',
    'doc_required',
)
ARG_EXTRAS = (
    'nargs',
    'default',
    'action',
    'choices',
    'member',
    'shape',
    'cls',
    'group',
    'dest',
)
CMD_FLAGS = ('hidden', 'deprecated', 'paginated')
CUSTOM_ARGUMENT = 'awscli.arguments.CustomArgument'
#: Same as the adversarial oracles: user-agent platform probes.
BENIGN_EXECS = frozenset({'lsb_release', 'uname'})
SAFE_TOKEN = re.compile(r'^[\w.:<>@/*!~-]+$')
NO_SPACE = re.compile(r'^\S+$')


class SurfaceError(RuntimeError):
    """Extraction failed or a snapshot line is malformed."""


# -- normalized records ---------------------------------------------------
def camel(name: str) -> str:
    return ''.join(word.capitalize() for word in name.split('-'))


def default_origin(kind: str) -> str:
    return 'model' if kind in ('service', 'operation') else 'customization'


def normalize_arg(record: Mapping, source: str) -> dict:
    """Catalog arg record -> the normalized dict the classifier compares."""
    shape = record.get('shape') or {}
    is_model = source == 'model'
    arg = {
        'name': record['name'],
        'type': str(record.get('type') or '') or '-',
        'source': source,
    }
    for flag in ARG_FLAGS:
        arg[flag] = bool(record.get(flag, False))
    arg['nargs'] = record.get('nargs')
    arg['default'] = record.get('default')
    arg['action'] = record.get('action')
    choices = record.get('choices')
    arg['choices'] = list(choices) if choices else None
    arg['member'] = record.get('member') if is_model else None
    arg['shape'] = (
        shape.get('name')
        if is_model
        and (shape.get('type') in COMPLEX or shape.get('enum'))
        and shape.get('name')
        else None
    )
    arg['cls'] = None if is_model else record.get('class')
    arg['group'] = record.get('group')
    arg['dest'] = record.get('dest')
    return arg


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def _token(value: str) -> str:
    if value and SAFE_TOKEN.match(value):
        return value
    raise SurfaceError(f'unsafe token {value!r}')


def implied_extras(name: str, arg_type: str, source: str) -> dict:
    """Extras a record of this kind has unless it says otherwise.

    Omitted from the line when equal (most of the model-derived bulk);
    a value that differs, including ``None``, is written explicitly.
    """
    if source != 'model':
        return {'cls': CUSTOM_ARGUMENT}
    implied: dict[str, Any] = {'member': camel(name)}
    if arg_type == 'boolean':
        if name.startswith('no-'):
            implied.update(
                action='store_false',
                group=name[3:],
                member=camel(name[3:]),
            )
        else:
            implied['action'] = 'store_true'
    elif arg_type == 'list':
        implied['nargs'] = '*'
    return implied


def render_arg(arg: Mapping) -> str:
    """``<name> <type> <flags> [<json>]`` for a normalized arg."""
    flags = [f.replace('_', '-') for f in ARG_FLAGS if arg.get(f)]
    implied = implied_extras(arg['name'], arg['type'], arg['source'])
    extras = {}
    for key in ARG_EXTRAS:
        value = arg.get(key)
        if value != implied.get(key):
            extras[key] = value
    arg_type = arg['type']
    if not SAFE_TOKEN.match(arg_type):
        extras['type'] = arg_type
        arg_type = '?'
    parts = [_token(arg['name']), arg_type, ','.join(flags) or '-']
    if extras:
        parts.append(_json(extras))
    return ' '.join(parts)


def parse_arg(text: str, source: str) -> dict:
    parts = text.split(' ', 3)
    if len(parts) < 3:
        raise SurfaceError(f'bad argument record {text!r}')
    name, arg_type, flags = parts[:3]
    extras = json.loads(parts[3]) if len(parts) == 4 else {}
    flag_set = set() if flags == '-' else set(flags.split(','))
    if arg_type == '?' and 'type' in extras:
        arg_type = extras['type']
    # cli.json globals are rendered like customization arguments.
    implied = implied_extras(
        name, arg_type, 'model' if source == 'model' else 'customization'
    )
    arg: dict[str, Any] = {'name': name, 'type': arg_type, 'source': source}
    for flag in ARG_FLAGS:
        arg[flag] = flag.replace('_', '-') in flag_set
    for key in ARG_EXTRAS:
        arg[key] = extras[key] if key in extras else implied.get(key)
    return arg


def render_command(cmd: Mapping, parent_service: str | None) -> str:
    flags = [f for f in CMD_FLAGS if cmd.get(f)]
    std = cmd.get('std') or ()
    if std:
        flags.append('std=' + ''.join(sorted(STD_CODES[s] for s in std)))
    extras = {}
    if cmd.get('api') != implied_api(cmd['path'], cmd['kind']):
        extras['api'] = cmd.get('api')
    if cmd.get('service') and cmd['service'] != parent_service:
        extras['service'] = cmd['service']
    if cmd['origin'] != default_origin(cmd['kind']):
        extras['origin'] = cmd['origin']
    if cmd.get('cls'):
        extras['cls'] = cmd['cls']
    for key in ('streaming', 'error'):
        if cmd.get(key):
            extras[key] = cmd[key]
    parts = [_token(cmd['kind']), ','.join(flags) or '-']
    if extras:
        parts.append(_json(extras))
    return ' '.join(parts)


def implied_api(path: str, kind: str) -> str | None:
    return camel(path.rsplit(' ', 1)[-1]) if kind == 'operation' else None


def parse_command(path: str, text: str) -> dict:
    parts = text.split(' ', 2)
    kind, flags = parts[0], parts[1]
    extras = json.loads(parts[2]) if len(parts) == 3 else {}
    flag_set = set() if flags == '-' else set(flags.split(','))
    std: set[str] = set()
    for flag in list(flag_set):
        if flag.startswith('std='):
            std = {CODE_STD[c] for c in flag[4:]}
            flag_set.discard(flag)
    cmd = {
        'path': path,
        'kind': kind,
        'origin': extras.get('origin', default_origin(kind)),
        'api': extras.get('api', implied_api(path, kind)),
        'service': extras.get('service'),
        'cls': extras.get('cls'),
        'streaming': extras.get('streaming'),
        'error': extras.get('error'),
        'std': std,
    }
    for flag in CMD_FLAGS:
        cmd[flag] = flag in flag_set
    return cmd


def command_from_catalog(record: Mapping) -> dict:
    kind = record['kind']
    origin = record.get('origin', default_origin(kind))
    keep_cls = kind in ('custom', 'other') or (
        kind in ('service', 'operation') and origin == 'customization'
    )
    return {
        'path': record['path'],
        'kind': kind,
        'origin': origin,
        'api': record.get('api'),
        'service': record.get('service'),
        'cls': record.get('class') if keep_cls else None,
        'streaming': record.get('streaming') or None,
        'error': record.get('error'),
        'hidden': bool(record.get('hidden')),
        'deprecated': bool(record.get('deprecated')),
        'paginated': bool(record.get('paginated')),
        'std': set(),
    }


# -- shapes ---------------------------------------------------------------
def render_shape(name: str, shape: Mapping) -> str:
    """``<Shape> :: <type> <io> [+flags] [slot:token...] [enum=<json>]``.

    Slots are structure members, ``[]`` (list member), ``{key}`` and
    ``{value}`` (map); a token is a scalar type or ``@Shape`` for a
    structure/list/map/enum shape, ``~json`` marks a JSON-value member and
    ``!`` a required member.
    """
    parts = [_token(name), '::', shape['type'], shape['io']]
    if shape.get('flags'):
        parts.append('+' + ','.join(shape['flags']))
    for member, token in sorted(shape.get('members', {}).items()):
        parts.append(f'{_token(member)}:{_token(token)}')
    for slot, label in (
        ('member', '[]'),
        ('key', '{key}'),
        ('value', '{value}'),
    ):
        if slot in shape:
            parts.append(f'{label}:{_token(shape[slot])}')
    if shape.get('enum'):
        parts.append('enum=' + _json(shape['enum']))
    return ' '.join(parts)


_SLOTS = {'[]': 'member', '{key}': 'key', '{value}': 'value'}


def parse_shape(line: str) -> tuple[str, dict]:
    name, rest = line.split(' :: ', 1)
    if name.startswith('@'):
        return name, _parse_operation(name[1:], rest)
    enum = None
    if ' enum=' in rest:
        rest, enum_text = rest.split(' enum=', 1)
        enum = json.loads(enum_text)
    tokens = rest.split(' ')
    shape: dict[str, Any] = {'type': tokens[0], 'io': tokens[1]}
    members = {}
    for token in tokens[2:]:
        if token.startswith('+'):
            shape['flags'] = token[1:].split(',')
            continue
        slot, value = token.split(':', 1)
        if slot in _SLOTS:
            shape[_SLOTS[slot]] = value
        else:
            members[slot] = value
    if shape['type'] == 'structure':
        shape['members'] = members
    if enum is not None:
        shape['enum'] = enum
    return name, shape


def _short_name(operation: str, shape: str | None) -> str:
    if shape is None:
        return '-'
    if shape.startswith(operation) and SAFE_TOKEN.match(shape):
        return '~' + shape[len(operation) :]
    return _token(shape)


def render_operation(name: str, entry: Mapping) -> str:
    """``@<Operation> :: operation - <input> <output>`` (``~Suffix`` is
    short for ``<Operation>Suffix``; ``-`` means no shape)."""
    return (
        f'@{_token(name)} :: operation - '
        f'{_short_name(name, entry.get("input"))} '
        f'{_short_name(name, entry.get("output"))}'
    )


def _parse_operation(name: str, rest: str) -> dict:
    _, _, shape_in, shape_out = rest.split(' ')
    entry = {}
    for key, value in (('input', shape_in), ('output', shape_out)):
        if value != '-':
            entry[key] = name + value[1:] if value.startswith('~') else value
    return entry


# -- records --------------------------------------------------------------
@dataclass
class Records:
    """Parsed form of a surface, compared by the classifier."""

    commands: dict[str, dict] = field(default_factory=dict)
    args: dict[tuple[str, str], dict] = field(default_factory=dict)
    globals: dict[str, dict] = field(default_factory=dict)
    std: dict[str, dict] = field(default_factory=dict)
    shapes: dict[tuple[str, str], dict] = field(default_factory=dict)
    paginators: dict[str, dict] = field(default_factory=dict)
    waiters: dict[str, dict] = field(default_factory=dict)
    misc: dict[tuple[str, str], Any] = field(default_factory=dict)
    #: (service, Operation) -> {'input': shape, 'output': shape}
    operations: dict[tuple[str, str], dict] = field(default_factory=dict)
    #: command path -> {output member path: type}
    outputs: dict[str, dict[str, str]] = field(default_factory=dict)
    #: '<scenario> <format>' -> {'rc', 'keys', 'lines', 'problems'}
    goldens: dict[str, dict] = field(default_factory=dict)
    #: whether the std (S) lines were part of the parsed files
    has_global: bool = False

    def args_of(self, path: str) -> dict[str, dict]:
        return {n: a for (p, n), a in self.args.items() if p == path}

    def service_of(self, path: str) -> str | None:
        words = path.split(' ')
        for length in range(len(words), 0, -1):
            cmd = self.commands.get(' '.join(words[:length]))
            if cmd and cmd.get('service'):
                return cmd['service']
        return None


def new_golden() -> dict:
    return {
        'rc': None,
        'source': 'customization',
        'keys': {},
        'lines': [],
        'problems': [],
    }


def parse_files(
    files: Mapping[str, Iterable[str]], std: Mapping[str, dict] | None = None
) -> Records:
    """Lines -> Records.  ``std`` expands ``std=`` references when the
    ``_global`` file is not among ``files``."""
    records = Records()
    pending_std: list[tuple[str, set[str]]] = []
    for rel, lines in files.items():
        for line in lines:
            if not line:
                continue
            try:
                _parse_line(rel, line, records, pending_std)
            except (ValueError, KeyError, IndexError) as error:
                raise SurfaceError(f'{rel}: bad line {line!r}: {error}')
    std_records = records.std or dict(std or {})
    for path, names in pending_std:
        for name in names:
            template = std_records.get(name)
            if template is None:
                continue
            records.args[(path, name)] = dict(template)
    # Service names are written only where they change; inherit them.
    for path in sorted(records.commands, key=lambda p: p.count(' ')):
        cmd = records.commands[path]
        if not cmd.get('service') and ' ' in path:
            parent = records.commands.get(path.rsplit(' ', 1)[0])
            if parent and parent.get('service'):
                cmd['service'] = parent['service']
    return records


def _parse_line(rel, line, records, pending_std):
    if rel.startswith('model/_shapes/'):
        service = rel[len('model/_shapes/') : -len('.shapes')]
        name, shape = parse_shape(line)
        if name.startswith('@'):
            records.operations[(service, name[1:])] = shape
        else:
            records.shapes[(service, name)] = shape
        return
    letter, rest = line.split(' ', 1)
    key, value = rest.split(' :: ', 1)
    if rel.startswith(OUTPUTS_DIR):
        member, kind = value.rsplit(' ', 1)
        records.outputs.setdefault(key, {})[member] = kind
        return
    if rel.startswith(GOLDEN_DIR):
        _parse_golden(records.goldens.setdefault(key, new_golden()), value)
        return
    if rel in (PAGINATORS_FILE, WAITERS_FILE):
        target = records.paginators if letter == 'P' else records.waiters
        target[key] = json.loads(value)
        return
    if rel.startswith(('model/', 'custom/')):
        source = 'model' if rel.startswith('model/') else 'customization'
        if letter == 'C':
            cmd = parse_command(key, value)
            records.commands[key] = cmd
            if cmd['std']:
                pending_std.append((key, cmd['std']))
        elif letter == 'A':
            arg = parse_arg(value, source)
            records.args[(key, arg['name'])] = arg
        else:
            raise SurfaceError(f'unknown record {letter!r}')
        return
    records.has_global = True
    if letter == 'G':
        records.globals[key] = parse_arg(f'{key} {value}', 'cli.json')
    elif letter == 'S':
        records.std[key] = parse_arg(f'{key} {value}', 'customization')
    else:
        records.misc[(letter, key)] = json.loads(value)


def _parse_golden(golden: dict, value: str) -> None:
    kind, _, rest = value.partition(' ')
    if kind == 'rc':
        golden['rc'] = int(rest)
    elif kind == 'source':
        golden['source'] = rest
    elif kind == 'key':
        path, kind_name = rest.rsplit(' ', 1)
        golden['keys'][path] = kind_name
    elif kind == 'line':
        golden['lines'].append(rest)
    elif kind == 'problem':
        golden['problems'].append(rest)
    else:
        raise SurfaceError(f'unknown golden record {kind!r}')


# -- building the surface -------------------------------------------------
def line_sort_key(line: str):
    """Command files list each command (C) followed by its arguments (A);
    every other file is plain sorted."""
    letter = line[:2]
    if letter in ('C ', 'A '):
        path, _, rest = line[2:].partition(' :: ')
        name = rest.split(' ', 1)[0] if letter == 'A ' else ''
        return (path.split(' '), letter == 'A ', name, line)
    return ([line], False, '', line)


def sorted_lines(lines: Iterable[str]) -> list[str]:
    return sorted(set(lines), key=line_sort_key)


def _one_line(text: str) -> str:
    if '\n' in text or '\r' in text or ' :: ' in text.split(' ', 1)[0]:
        raise SurfaceError(f'unsafe record {text!r}')
    return text


def render_golden(key: str, record: Mapping) -> list[str]:
    """``U <scenario> <format> :: ...`` lines of one golden run."""
    if ' :: ' in key or '\n' in key:
        raise SurfaceError(f'unsafe scenario key {key!r}')
    lines = [
        f'U {key} :: rc {int(record["rc"])}',
        f'U {key} :: source {_token(record.get("source") or "-")}',
    ]
    for path, kind in record.get('keys', {}).items():
        if not NO_SPACE.match(kind):
            raise SurfaceError(f'unsafe key type {kind!r}')
        lines.append(_one_line(f'U {key} :: key {path} {kind}'))
    for signature in record.get('lines', ()):
        lines.append(_one_line(f'U {key} :: line {signature}'))
    for problem in record.get('problems', ()):
        lines.append(_one_line(f'U {key} :: problem {problem}'))
    return lines


def build_files(
    catalog_raw: Mapping,
    runtime: Mapping,
    models: Mapping[str, Mapping],
    inventory: astscan.Inventory,
    golden_records: Mapping[str, Mapping] | None = None,
) -> dict[str, list[str]]:
    """All surface files (relpath -> lines) from the extracted parts."""
    files: dict[str, list[str]] = collections.defaultdict(list)
    commands = {r['path']: r for r in catalog_raw['commands']}
    canonical = _canonical_std(commands.values())
    tops = sorted({path.split(' ')[0] for path in commands})
    for path in sorted(commands):
        record = commands[path]
        top = path.split(' ')[0]
        cmd = command_from_catalog(record)
        parent = commands.get(path.rsplit(' ', 1)[0]) if ' ' in path else None
        parent_service = parent.get('service') if parent else None
        arg_lines = []
        for arg_record in record.get('args', ()):
            source = arg_record.get('source', 'customization')
            arg = normalize_arg(arg_record, source)
            text = render_arg(arg)
            if source != 'model' and canonical.get(arg['name']) == text:
                cmd['std'].add(arg['name'])
                continue
            side = 'model' if source == 'model' else 'custom'
            arg_lines.append((side, f'A {path} :: {text}'))
        side = 'model' if cmd['kind'] in MODEL_KINDS else 'custom'
        files[f'{side}/{top}.surface'].append(
            f'C {path} :: {render_command(cmd, parent_service)}'
        )
        for arg_side, line in arg_lines:
            files[f'{arg_side}/{top}.surface'].append(line)
        if record['kind'] == 'operation' and record.get('api'):
            outputs = (
                models.get(record.get('service'), {})
                .get('outputs', {})
                .get(record['api'], ())
            )
            for member, kind in outputs:
                if not (NO_SPACE.match(member) and NO_SPACE.match(kind)):
                    raise SurfaceError(f'unsafe output member {member!r}')
                files[f'{OUTPUTS_DIR}{top}.outputs'].append(
                    f'O {path} :: {member} {kind}'
                )
    owners = service_owners(
        {p: command_from_catalog(r) for p, r in commands.items()}
    )
    for service, tables in sorted(models.items()):
        if service not in owners:
            continue
        rel = f'model/_shapes/{service}.shapes'
        for name, shape in sorted(tables['shapes'].items()):
            files[rel].append(render_shape(name, shape))
        for name, entry in sorted(tables['operations'].items()):
            files[rel].append(render_operation(name, entry))
        for op, entry in sorted(tables['paginators'].items()):
            files[PAGINATORS_FILE].append(
                f'P {service}.{op} :: {_json(entry)}'
            )
        for name, entry in sorted(tables['waiters'].items()):
            files[WAITERS_FILE].append(f'W {service}.{name} :: {_json(entry)}')
    for key, record in sorted((golden_records or {}).items()):
        top = key.split(' ', 1)[0].split('#', 1)[0]
        files[f'{GOLDEN_DIR}{top}.golden'].extend(render_golden(key, record))
    files[GLOBAL_FILE] = _global_lines(
        catalog_raw, runtime, inventory, canonical, tops
    )
    return {rel: sorted_lines(lines) for rel, lines in files.items()}


def _canonical_std(commands: Iterable[Mapping]) -> dict[str, str]:
    counts: dict[str, collections.Counter] = collections.defaultdict(
        collections.Counter
    )
    for record in commands:
        for arg_record in record.get('args', ()):
            if arg_record['name'] in STD_CODES and (
                arg_record.get('source') != 'model'
            ):
                arg = normalize_arg(arg_record, 'customization')
                counts[arg['name']][render_arg(arg)] += 1
    return {
        name: min(counter.items(), key=lambda kv: (-kv[1], kv[0]))[0]
        for name, counter in counts.items()
    }


def service_owners(commands: Mapping[str, Mapping]) -> dict[str, str]:
    """botocore service -> the top-level command whose unit owns its
    shapes/paginators/waiters (the first service command bound to it)."""
    owners: dict[str, str] = {}
    for path in sorted(commands):
        cmd = commands[path]
        if ' ' not in path and cmd['kind'] == 'service' and cmd.get('service'):
            owners.setdefault(cmd['service'], path)
    return owners


def _global_lines(catalog_raw, runtime, inventory, canonical, tops):
    lines = []
    for record in catalog_raw['globals']:
        arg = normalize_arg(record, 'customization')
        name, rest = render_arg(arg).split(' ', 1)
        lines.append(f'G {name} :: {rest}')
    for name, text in canonical.items():
        lines.append(f'S {name} :: {text.split(" ", 1)[1]}')
    for top in tops:
        lines.append(f'T {top} :: "-"')
    errors = {
        k: v
        for k, v in runtime.items()
        if isinstance(v, dict) and '<error>' in v
    }
    for section, value in sorted(errors.items()):
        lines.append(f'Z {section} :: {_json(value["<error>"])}')

    def section(name):
        value = runtime.get(name)
        return {} if name in errors or value is None else value

    for name, chain in section('config_chains').items():
        lines.append(f'V {name} :: {_json(chain)}')
    for key, entry in section('handlers').items():
        lines.append(f'X {key} :: {_json(entry)}')
    for key, entry in section('paramfile').items():
        lines.append(f'F {key} :: {_json(entry)}')
    for key, entry in section('old_list_cases').items():
        lines.append(f'L {key} :: {_json(entry)}')
    for key, entry in section('shorthand').items():
        lines.append(f'H {key} :: {_json(entry)}')
    if section('jmespath'):
        lines.append(f'J jmespath :: {_json(section("jmespath"))}')
    for key, entry in section('plugin_api').items():
        lines.append(f'Y {_token(key)} :: {_json(entry)}')
    for key, entry in section('parsers').items():
        lines.append(f'B {key} :: {_json(entry)}')
    for key, entry in section('completer').items():
        lines.append(f'Q {key} :: {_json(entry)}')
    for key, entry in section('defaults').items():
        lines.append(f'D {key} :: {_json(entry)}')
    completer_env = sorted(
        name
        for name, modules in inventory.env_vars.items()
        if 'bin.aws_completer' in modules
    )
    lines.append(f'Q bin/aws_completer.env :: {_json(completer_env)}')
    for rel, digest in sorted(inventory.files.items()):
        lines.append(f'Q {rel}.sha256 :: {_json(digest)}')
    for name, modules in inventory.env_vars.items():
        lines.append(f'E {name} :: {_json(sorted(modules))}')
    for key, entry in inventory.config_keys.items():
        value = {
            'defaults': sorted(entry['defaults']),
            'modules': sorted(entry['modules']),
        }
        lines.append(f'K {key} :: {_json(value)}')
    for key, value in inventory.exit_codes.items():
        lines.append(f'R {key} :: {_json(value)}')
    for key, value in inventory.templates.items():
        lines.append(f'M {key} :: {_json(value)}')
    for key, modules in inventory.events.items():
        lines.append(f'N {_token(key)} :: {_json(sorted(modules))}')
    return lines


# -- extraction -----------------------------------------------------------
@contextlib.contextmanager
def hermetic_env(source_root: Path | None):
    """The sandbox env (same as the catalog walk); checks the guard log."""
    with tempfile.TemporaryDirectory(prefix='surface-') as tmp:
        sandbox = Sandbox(Path(tmp))
        guard, stubs = sandbox.next_run_logs()
        env = sandbox.env(
            proxy_url=None, ca_bundle=None, guard_log=guard, stub_log=stubs
        )
        if source_root is not None:
            env['PYTHONPATH'] = os.pathsep.join(
                [str(source_root), env['PYTHONPATH']]
            )
        # The worker refuses to run on an awscli from anywhere else (a
        # stale non-editable install would record old code).
        env['ADV_CATALOG_SOURCE_ROOT'] = str(source_root or REPO_ROOT)
        yield env, sandbox
        log = sandbox.read_guard_log(guard, stubs)
        execs = [e for e in log.execs if e.get('program') not in BENIGN_EXECS]
        if log.blocked_connects or log.outside_writes or execs:
            raise SurfaceError(
                'surface extraction reached the network, wrote outside its '
                f'sandbox or exec-ed: {log.blocked_connects} '
                f'{log.outside_writes} {execs}'
            )


def _run_workers(env, cwd, jobs: list[list[str]]) -> list[dict]:
    procs = [
        subprocess.Popen(
            [sys.executable, str(WORKER), *job],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(cwd),
        )
        for job in jobs
    ]
    results, failures = [], []
    for proc in procs:
        stdout, stderr = proc.communicate(timeout=900)
        if proc.returncode != 0:
            failures.append(stderr.decode('utf-8', 'replace')[-4000:])
            continue
        results.append(json.loads(stdout))
    if failures:
        raise SurfaceError(
            'surface worker failed:\n' + '\n---\n'.join(failures)
        )
    return results


def _wanted_scenarios(only: list[str] | None):
    if only is None:
        return goldens.SCENARIOS
    wanted = set(only)
    return tuple(
        s for s in goldens.SCENARIOS if s.command.split(' ')[0] in wanted
    )


def extract(
    source_root: Path | None = None,
    *,
    only: Iterable[str] | None = None,
    workers: int | None = None,
    strict: bool = True,
    with_goldens: bool = True,
    timings: dict | None = None,
) -> dict[str, list[str]]:
    """Extract the surface of the working tree (``source_root=None``,
    reuses the cached catalog) or of another source tree (put first on
    PYTHONPATH; every subprocess checks it imported ``awscli`` from
    there).  ``only`` limits the walk to those top-level commands."""
    timings = {} if timings is None else timings
    started = time.monotonic()
    workers = workers or max(1, min(8, os.cpu_count() or 1))
    only = sorted(set(only)) if only is not None else None
    if source_root is None and only is None:
        catalog_raw = core_catalog.load_raw()
    else:
        catalog_raw = core_catalog.build_catalog(
            workers, source_root=source_root, only=only
        )
    timings['catalog'] = round(time.monotonic() - started, 1)
    services = sorted(
        {r['service'] for r in catalog_raw['commands'] if r.get('service')}
    )
    chunks = [services[i::workers] for i in range(workers)]
    started = time.monotonic()
    with hermetic_env(source_root) as (env, sandbox):
        jobs = [['runtime']] + [['model', *c] for c in chunks if c]
        results = _run_workers(env, sandbox.work, jobs)
    timings['models'] = round(time.monotonic() - started, 1)
    runtime, models = results[0], {}
    for part in results[1:]:
        models.update(part)
    if strict:
        broken = sorted(
            k
            for k, v in runtime.items()
            if isinstance(v, dict) and '<error>' in v
        )
        broken += [
            r['path'] for r in catalog_raw['commands'] if r.get('error')
        ]
        if broken:
            raise SurfaceError(f'surface extraction failed for {broken}')
    inventory = astscan.scan(source_root or REPO_ROOT)
    golden_records = None
    if with_goldens:
        started = time.monotonic()
        golden_records = goldens.collect(
            source_root or REPO_ROOT, _wanted_scenarios(only)
        )
        timings['goldens'] = round(time.monotonic() - started, 1)
    return build_files(catalog_raw, runtime, models, inventory, golden_records)


# -- cache ----------------------------------------------------------------
def tool_key() -> str:
    """Hash of everything that shapes the output besides the tree: this
    package, the harness, the interpreter and jmespath."""
    digest = hashlib.sha256()
    digest.update(f'surface-schema={SCHEMA}\n'.encode())
    digest.update(f'python={sys.version}\n'.encode())
    for path in sorted(SURFACE_ROOT.glob('*.py')):
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    for path in sorted((REPO_ROOT / 'tests/adversarial/harness').rglob('*')):
        if path.is_file() and path.suffix in ('.py', ''):
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    try:
        from importlib.metadata import version

        digest.update(version('jmespath').encode())
    except Exception:  # noqa: BLE001 - jmespath metadata unavailable
        pass
    return digest.hexdigest()[:16]


def _git(root: Path, *args: str) -> str | None:
    try:
        out = subprocess.run(
            ['git', '-C', str(root), *args],
            capture_output=True,
            check=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return out.stdout.strip()


def tree_key(source_root: Path | None) -> str | None:
    """Identity of the tree under test, or None (do not cache).

    The working tree: the catalog's content hash (every ``awscli/**/*.py``,
    the data trees, the harness).  Another root: its git tree id when it
    is a clean checkout of its own (``git worktree add``), so a base ref
    is extracted once per commit.
    """
    if source_root is None:
        key = core_catalog.cache_key()
        for rel in (*astscan.SCRIPTS, *astscan.SHELL_FILES):
            path = REPO_ROOT / rel
            if path.is_file():
                key += hashlib.sha256(path.read_bytes()).hexdigest()[:8]
        return 'wt-' + hashlib.sha256(key.encode()).hexdigest()[:16]
    root = Path(source_root).resolve()
    top = _git(root, 'rev-parse', '--show-toplevel')
    if top is None or Path(top).resolve() != root:
        return None
    if _git(root, 'status', '--porcelain', '--', 'awscli', 'bin') != '':
        return None
    tree = _git(root, 'rev-parse', 'HEAD^{tree}')
    return f'git-{tree}' if tree else None


def cache_dir() -> Path:
    override = os.environ.get('SURFACE_CACHE')
    if override:
        return Path(override)
    return REPO_ROOT / '.pytest_cache' / 'surface'


#: Cached surfaces kept (base and head of a few recent compares).
CACHE_KEEP = 6


def load(
    source_root: Path | None = None,
    *,
    rebuild: bool = False,
    strict: bool = True,
    timings: dict | None = None,
    tree: str | None = None,
    prepare: Callable[[], Path] | None = None,
    only: Iterable[str] | None = None,
) -> dict[str, list[str]]:
    """The surface of ``source_root`` (default: the working tree), cached
    on disk by tree and tool key.  ``tree`` overrides the tree identity
    and ``prepare`` creates the source root on a cache miss (a ``git
    archive`` of a base ref).  One process extracts; concurrent ones wait
    on the lock and read."""
    only = sorted(set(only)) if only is not None else None
    tree = tree or tree_key(source_root)
    if tree is None:
        root = prepare() if prepare else source_root
        return extract(root, strict=strict, timings=timings, only=only)
    key = f'{tree}-{tool_key()}'
    if only is not None:
        key += (
            '-only-' + hashlib.sha256(','.join(only).encode()).hexdigest()[:8]
        )
    path = cache_dir() / f'surface-{key}.json'
    with core_catalog._locked(cache_dir() / 'surface.lock'):
        if path.exists() and not rebuild:
            if timings is not None:
                timings['cached'] = True
            return json.loads(path.read_text('utf-8'))
        root = prepare() if prepare else source_root
        files = extract(root, strict=strict, timings=timings, only=only)
        tmp = path.with_suffix(f'.tmp{os.getpid()}')
        tmp.write_text(json.dumps(files, sort_keys=True), 'utf-8')
        os.replace(tmp, path)
        cached = sorted(
            cache_dir().glob('surface-*.json'),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in cached[CACHE_KEEP:]:
            with contextlib.suppress(OSError):
                stale.unlink()
        return files


# -- surface directories --------------------------------------------------
def read_surface(root: Path) -> dict[str, list[str]]:
    """The record files of a generated surface directory."""
    root = Path(root)
    if not root.is_dir():
        raise SurfaceError(f'{root} is not a directory')
    meta_path = root / META_FILE
    if meta_path.is_file():
        meta = json.loads(meta_path.read_text('utf-8'))
        if meta.get('schema') != SCHEMA:
            raise SurfaceError(
                f'{root} was generated with surface schema '
                f'{meta.get("schema")}, this tool reads {SCHEMA}; '
                'regenerate both sides with the same tool'
            )
    files = {}
    for path in sorted(root.rglob('*')):
        if path.is_file() and path.suffix in SUFFIXES:
            rel = path.relative_to(root).as_posix()
            files[rel] = path.read_text('utf-8').splitlines()
    if not files:
        raise SurfaceError(f'{root} holds no surface files')
    return files


def write_surface(
    files: Mapping[str, list[str]], root: Path, meta: Mapping | None = None
) -> int:
    """Replace the record files under ``root`` with ``files``; returns
    the bytes written."""
    root = Path(root)
    if root.exists():
        for path in sorted(root.rglob('*'), reverse=True):
            if path.is_file() and (
                path.suffix in SUFFIXES or path.name == META_FILE
            ):
                path.unlink()
            elif path.is_dir() and not any(path.iterdir()):
                path.rmdir()
    total = 0
    for rel, lines in sorted(files.items()):
        text = ''.join(f'{line}\n' for line in lines)
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, 'utf-8', newline='\n')
        total += len(text.encode('utf-8'))
    (root / META_FILE).write_text(
        json.dumps({'schema': SCHEMA, **(meta or {})}, sort_keys=True) + '\n',
        'utf-8',
    )
    return total


def copy_tree(source: Path, dest: Path) -> None:
    """``awscli/`` and ``bin/`` of ``source`` into ``dest`` (for tests that
    extract a mutated copy)."""
    for rel in ('awscli', 'bin'):
        shutil.copytree(Path(source) / rel, Path(dest) / rel, symlinks=True)
