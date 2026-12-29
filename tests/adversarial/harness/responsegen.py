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
"""Parsed service responses generated from output and error shapes.

Outputs come in the ValueGenerator modes ``minimal`` (required members
only - usually ``{}``), ``maximal`` (every member, bounded depth) and
``boundary``.  For paginated operations every output token is removed and
``more_results`` is set false unless ``pagination_token`` is given, so a
generated reply never makes the CLI page forever.

Errors are parsed dicts ``{'Error': {'Code', 'Message'}, **members}``
which ``wire.WireProtocol.serialize_parsed_response`` turns into the
protocol's error response, plus the HTTP status to send.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any

from tests.adversarial.harness.valuegen import ValueGenerator, rng_for


@dataclass(frozen=True)
class GeneratedError:
    parsed: dict[str, Any]
    status: int
    modeled: bool
    shape_name: str | None


def _token_names(expression: Any) -> list[str]:
    names = expression if isinstance(expression, list) else [expression]
    result = []
    for name in names:
        if not isinstance(name, str):
            continue
        # Paginator expressions can be JMESPath ("A.B || C"); the first
        # identifier of each alternative names the top-level member.
        for alternative in name.split('||'):
            head = alternative.strip().split('.')[0].split('[')[0]
            if head:
                result.append(head)
    return result


def output_for(
    proto: Any,
    service: str,
    operation: str,
    *,
    mode: str = 'minimal',
    seed: int | str = 0,
    case_id: str | None = None,
    pagination_token: str | None = None,
) -> dict[str, Any]:
    """A parsed output for ``service.operation`` in ``mode``."""
    operation_model = proto.operation_model(service, operation)
    output_shape = operation_model.output_shape
    if output_shape is None:
        return {}
    rng = rng_for(seed, case_id or f'output:{service}.{operation}:{mode}')
    generator = ValueGenerator(rng, mode=mode)
    parsed = generator.params(output_shape)
    for name, member in output_shape.members.items():
        if member.serialization.get('streaming') or (
            member.type_name == 'blob'
            and output_shape.serialization.get('payload') == name
        ):
            parsed.setdefault(name, b'adversarial-stream')
    config = proto.paginator_config(service, operation)
    if config:
        tokens = _token_names(config.get('output_token'))
        for token in tokens:
            parsed.pop(token, None)
        more = config.get('more_results')
        for name in _token_names(more) if more else ():
            if name in output_shape.members:
                parsed[name] = False
        if pagination_token is not None and tokens:
            first = tokens[0]
            if first in output_shape.members:
                parsed[first] = pagination_token
            for name in _token_names(more) if more else ():
                if name in output_shape.members:
                    parsed[name] = True
    return parsed


def error_for(
    proto: Any,
    service: str,
    operation: str,
    *,
    modeled: bool = True,
    index: int | None = None,
    seed: int | str = 0,
    code: str | None = None,
    status: int | None = None,
    message: str = 'adversarial error message',
) -> GeneratedError:
    """A modeled error of the operation (``index`` picks which, else a
    seeded choice) or an unmodeled one."""
    operation_model = proto.operation_model(service, operation)
    shapes = sorted(operation_model.error_shapes, key=lambda s: s.name)
    if modeled and shapes:
        if index is None:
            rng = rng_for(seed, f'error:{service}.{operation}')
            shape = rng.choice(shapes)
        else:
            shape = shapes[index % len(shapes)]
        error_meta = shape.metadata.get('error') or {}
        error_code = code or error_meta.get('code') or shape.name
        http_status = status or int(error_meta.get('httpStatusCode', 400))
        generator = ValueGenerator(random.Random(0), mode='minimal')
        members = generator.params(shape)
        for name in ('message', 'Message'):
            members.pop(name, None)
        parsed = {'Error': {'Code': error_code, 'Message': message}}
        parsed.update(members)
        return GeneratedError(parsed, http_status, True, shape.name)
    return GeneratedError(
        {
            'Error': {
                'Code': code or 'AdversarialUnmodeledError',
                'Message': message,
            }
        },
        status or 400,
        False,
        None,
    )


def modeled_errors(proto: Any, service: str, operation: str) -> list[str]:
    """Names of the operation's modeled error shapes (sorted)."""
    operation_model = proto.operation_model(service, operation)
    return sorted(s.name for s in operation_model.error_shapes)
