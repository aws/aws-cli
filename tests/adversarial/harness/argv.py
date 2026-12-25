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
"""Render operation params as CLI argv in each input form.

The inverse of awscli/argprocess.py + shorthand.py + paramfile.py:

* ``scalar``: ``--name value`` (booleans flags: ``--flag`` / ``--no-flag``;
  timestamps ISO 8601; blobs base64, the v2 ``cli_binary_format`` default)
* ``list``: ``--name v1 v2`` for lists of scalars
* ``shorthand``: ``--name Key=Value,Other={A=1},L=[a,b]`` (falls back to
  JSON when a value is not representable)
* ``json``: ``--name '<json>'``
* ``file`` / ``fileb``: the value is written to the sandbox, ``file://``
* ``cli-input-json`` / ``cli-input-yaml``: every model param in one
  document keyed by member name.

Params are keyed by input-shape *member* names (what valuegen produces);
customization arguments without a member are keyed by their CLI name.
Tokens that argv cannot carry (NUL, > MAX_ARG_TOKEN bytes) always go
through a ``file://`` payload in the sandbox.
"""

from __future__ import annotations

import base64
import itertools
import json
import re
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from tests.adversarial.harness.valuegen import SCALAR_TYPES, Mutated

MAX_ARG_TOKEN = 4096
_SAFE_SHORTHAND = re.compile(r'^[A-Za-z0-9_.:/@+\-]+$')
_PARAMFILE_PREFIXES = ('file://', 'fileb://', 'http://', 'https://')
_counter = itertools.count(1)


class RenderError(ValueError):
    pass


def to_jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bytes | bytearray | memoryview):
        return base64.b64encode(bytes(value)).decode()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, Mapping):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [to_jsonable(v) for v in value]
    return value


def scalar_text(value: Any) -> str:
    if value is True:
        return 'true'
    if value is False:
        return 'false'
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bytes | bytearray | memoryview):
        return base64.b64encode(bytes(value)).decode()
    return str(value)


def shorthand(value: Any, *, top: bool = True) -> str:
    """Shorthand text for a structure/map/list value (RenderError if not
    representable)."""
    if isinstance(value, Mapping):
        if not value:
            raise RenderError('empty structure has no shorthand form')
        parts = []
        for key, item in value.items():
            key = str(key)
            if not re.fullmatch(r'[A-Za-z0-9_.:\-]+', key):
                raise RenderError(f'key {key!r} not representable')
            parts.append(f'{key}={shorthand(item, top=False)}')
        body = ','.join(parts)
        return body if top else '{' + body + '}'
    if isinstance(value, list | tuple):
        return '[' + ','.join(shorthand(v, top=False) for v in value) + ']'
    text = scalar_text(value)
    if (
        text
        and _SAFE_SHORTHAND.match(text)
        and not text.startswith(_PARAMFILE_PREFIXES)
    ):
        return text
    if '\\' in text or '\n' in text:
        raise RenderError(f'string {text[:20]!r} not representable')
    return '"' + text.replace('"', '\\"') + '"'


def yaml_text(value: Any, indent: int = 0) -> str:
    """Block YAML (strings double-quoted JSON-style, which YAML accepts)."""
    pad = '  ' * indent
    value = to_jsonable(value)
    if isinstance(value, dict):
        if not value:
            return pad + '{}\n'
        out = []
        for key, item in value.items():
            if isinstance(item, dict | list) and item:
                out.append(f'{pad}{json.dumps(key)}:\n')
                out.append(yaml_text(item, indent + 1))
            else:
                out.append(f'{pad}{json.dumps(key)}: {json.dumps(item)}\n')
        return ''.join(out)
    if isinstance(value, list):
        if not value:
            return pad + '[]\n'
        out = []
        for item in value:
            if isinstance(item, dict | list) and item:
                nested = yaml_text(item, indent + 1).lstrip()
                out.append(f'{pad}- {nested}')
            else:
                out.append(f'{pad}- {json.dumps(item)}\n')
        return ''.join(out)
    return pad + json.dumps(value) + '\n'


class ArgvRenderer:
    """Renders params for one command.

    ``proto`` (wire.WireProtocol) supplies member shapes; ``sandbox``
    receives file payloads (required for the file forms and large
    tokens).
    """

    def __init__(self, spec: Any, proto: Any = None, sandbox: Any = None):
        self.spec = spec
        self.proto = proto
        self.sandbox = sandbox
        self._member_args = {
            a.member: a for a in spec.args if a.member and a.source == 'model'
        }
        self._input_shape = None
        if proto is not None and spec.service and spec.api:
            try:
                operation = proto.operation_model(spec.service, spec.api)
                self._input_shape = operation.input_shape
            except Exception:  # noqa: BLE001 - no model: render by type
                self._input_shape = None

    def member_shape(self, member: str) -> Any:
        if self._input_shape is None:
            return None
        return self._input_shape.members.get(member)

    def arg_for(self, key: str) -> Any:
        if key in self._member_args:
            return self._member_args[key]
        if self.spec.has_arg(key):
            return self.spec.arg(key)
        raise RenderError(
            f'{self.spec.path}: no CLI argument for {key!r} (a '
            'customization replaced or removed it; this command needs a '
            'per-command baseline)'
        )

    # -- payload files ----------------------------------------------------
    def payload(self, data: bytes | str, *, binary: bool = False) -> str:
        if self.sandbox is None:
            raise RenderError('a sandbox is needed for file payloads')
        raw = (
            data.encode('utf-8', 'surrogateescape')
            if isinstance(data, str)
            else data
        )
        path = self.sandbox.write(f'work/payloads/p{next(_counter)}.bin', raw)
        return ('fileb://' if binary else 'file://') + str(path)

    def _token(self, text: str) -> str:
        if '\x00' in text or len(text.encode('utf-8', 'surrogateescape')) > (
            MAX_ARG_TOKEN
        ):
            return self.payload(text)
        return text

    # -- rendering --------------------------------------------------------
    def render(
        self,
        params: Mapping[str, Any],
        *,
        form: str = 'auto',
        mutations: Mapping[str, tuple[Mutated, str]] | None = None,
        extra: list[str] | tuple[str, ...] = (),
    ) -> list[str]:
        """argv (command words first) for ``params``.

        ``mutations`` maps a param key to (Mutated, form) for that one
        argument; ``form`` applies to the others.
        """
        mutations = dict(mutations or {})
        argv = list(self.spec.argv)
        if form in ('cli-input-json', 'cli-input-yaml'):
            return (
                argv
                + self._render_input_document(params, form, mutations)
                + list(extra)
            )
        keys = list(params)
        keys += [k for k in mutations if k not in params]
        for key in keys:
            mutation = mutations.get(key)
            value = params.get(key)
            if mutation is not None:
                mutated, mutation_form = mutation
                argv += self._render_mutated(
                    key, value, mutated, mutation_form
                )
            else:
                argv += self.render_arg(key, value, form)
        return argv + list(extra)

    def render_arg(
        self, key: str, value: Any, form: str = 'auto'
    ) -> list[str]:
        arg = self.arg_for(key)
        shape = self.member_shape(arg.member) if arg.member else None
        type_name = shape.type_name if shape is not None else arg.type
        flag = [] if arg.positional else [arg.cli_name]
        if arg.is_boolean_flag and isinstance(value, bool):
            if value:
                return [arg.cli_name]
            negative = f'no-{arg.name}'
            if self.spec.has_arg(negative):
                return [f'--{negative}']
            raise RenderError(f'{arg.cli_name} has no negative form')
        if form in ('file', 'fileb'):
            if type_name in ('structure', 'map', 'list'):
                text = json.dumps(to_jsonable(value))
            elif form == 'fileb' and isinstance(value, bytes):
                return flag + [self.payload(value, binary=True)]
            else:
                text = scalar_text(value)
            return flag + [self.payload(text, binary=form == 'fileb')]
        if type_name in SCALAR_TYPES or type_name not in (
            'structure',
            'map',
            'list',
        ):
            return flag + [self._token(scalar_text(value))]
        if type_name == 'list':
            member = getattr(shape, 'member', None) if shape else None
            member_scalar = member is None or member.type_name in SCALAR_TYPES
            if form in ('auto', 'list', 'shorthand') and member_scalar:
                values = [self._token(scalar_text(v)) for v in value]
                if not values:
                    return flag + ['[]'] if form != 'list' else flag
                return flag + values
            if form == 'shorthand' and not member_scalar:
                try:
                    return (
                        flag + [shorthand(v) for v in value]
                        if value
                        else (flag + ['[]'])
                    )
                except RenderError:
                    pass
            return flag + [self._token(json.dumps(to_jsonable(value)))]
        if form == 'shorthand':
            try:
                return flag + [self._token(shorthand(value))]
            except RenderError:
                pass
        return flag + [self._token(json.dumps(to_jsonable(value)))]

    def _render_mutated(
        self, key: str, value: Any, mutated: Mutated, form: str
    ) -> list[str]:
        if mutated.drop:
            return []
        arg = self.arg_for(key)
        flag = [] if arg.positional else [arg.cli_name]
        if mutated.payload is not None:
            token = self.payload(mutated.payload, binary=mutated.binary)
            rendered = flag + [token]
        elif mutated.raw:
            rendered = flag + [self._token(str(mutated.value))]
        else:
            rendered = self.render_arg(key, mutated.value, form)
        if mutated.repeat:
            rendered = rendered + rendered
        return rendered + list(mutated.extra_argv)

    def _render_input_document(
        self,
        params: Mapping[str, Any],
        form: str,
        mutations: Mapping[str, tuple[Mutated, str]],
    ) -> list[str]:
        flag = '--' + form
        document = dict(params)
        doc_mutation = mutations.get(form)
        if doc_mutation is not None:
            mutated = doc_mutation[0]
            if mutated.payload is not None:
                return [flag, self.payload(mutated.payload)]
            if mutated.raw:
                return [flag, self._token(str(mutated.value))]
            if isinstance(mutated.value, Mapping):
                document.update(mutated.value)
        if form == 'cli-input-json':
            text = json.dumps(to_jsonable(document))
        else:
            text = yaml_text(document) if document else '{}\n'
        return [flag, self._token(text)]


def render(
    spec: Any,
    params: Mapping[str, Any],
    *,
    form: str = 'auto',
    proto: Any = None,
    sandbox: Any = None,
    mutations: Mapping[str, tuple[Mutated, str]] | None = None,
    extra: list[str] | tuple[str, ...] = (),
) -> list[str]:
    """Convenience wrapper around :class:`ArgvRenderer`."""
    return ArgvRenderer(spec, proto, sandbox).render(
        params, form=form, mutations=mutations, extra=extra
    )


def file_uri(path: Path | str, *, binary: bool = False) -> str:
    return ('fileb://' if binary else 'file://') + str(path)
