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
"""Seeded, deterministic value generation and the mutation registry.

* ``rng_for(global_seed, case_id)`` is ``random.Random`` seeded from
  ``sha256(f'{global_seed}:{case_id}')``: a case replays exactly from its
  id and ``--adv-seed``, independent of collection order or xdist.
* :class:`ValueGenerator` builds *valid* values for botocore shapes
  honoring min/max, pattern (via a small regex generator), enum, tagged
  unions, document types and recursion, in four modes:
  ``baseline`` (required members only, typical values), ``minimal``,
  ``maximal`` (every member, bounded depth) and ``boundary`` (values at
  their min/max).  botocore's ArgumentGenerator ignores all of that.
* :data:`MUTATIONS` is the mutation registry, keyed by value type and the
  CLI input form the mutation is delivered through.  A mutation changes
  one dimension of an otherwise valid baseline.  Values that cannot go
  through argv (NUL, > 4 KiB, invalid UTF-8 in JSON) are delivered as
  ``file://`` payloads written in the sandbox (see argv.py).
"""

from __future__ import annotations

import base64
import hashlib
import json
import random
import re
import string
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

try:  # Python >= 3.11; ``sre_parse`` warns on import.
    import re._constants as sre_constants
    import re._parser as sre_parse
except ImportError:  # pragma: no cover
    import sre_constants  # type: ignore[no-redef]
    import sre_parse  # type: ignore[no-redef]

#: The fixed default seed (PR runs are pinned; nightly passes --adv-seed).
DEFAULT_SEED = 0

BASE_TIMESTAMP = datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

#: Input forms a value can be delivered through.
FORMS = (
    'scalar',  # --arg value
    'list',  # --arg v1 v2 (space separated list of scalars)
    'shorthand',  # --arg Key=Value,...
    'json',  # --arg '{"Key": "Value"}'
    'file',  # --arg file://path
    'fileb',  # --arg fileb://path
    'cli-input-json',  # --cli-input-json '{...}'
    'cli-input-yaml',  # --cli-input-yaml '...'
)

SCALAR_TYPES = frozenset(
    {
        'string',
        'integer',
        'long',
        'float',
        'double',
        'boolean',
        'timestamp',
        'blob',
        'bigdecimal',
        'biginteger',
    }
)


def case_seed(global_seed: int | str, case_id: str) -> int:
    digest = hashlib.sha256(f'{global_seed}:{case_id}'.encode()).digest()
    return int.from_bytes(digest[:8], 'big')


def rng_for(global_seed: int | str, case_id: str) -> random.Random:
    """The RNG for one case; replays from (global_seed, case_id) alone."""
    return random.Random(case_seed(global_seed, case_id))


# -- regex-driven string generation -------------------------------------
_CATEGORY_CHARS = {
    sre_constants.CATEGORY_DIGIT: string.digits,
    sre_constants.CATEGORY_NOT_DIGIT: string.ascii_letters,
    sre_constants.CATEGORY_WORD: string.ascii_letters + string.digits + '_',
    sre_constants.CATEGORY_NOT_WORD: '-.:/ ',
    sre_constants.CATEGORY_SPACE: ' ',
    sre_constants.CATEGORY_NOT_SPACE: string.ascii_letters + string.digits,
}
_PRINTABLE = string.ascii_letters + string.digits + '-_.'


class _PatternGenerator:
    def __init__(self, rng: random.Random, max_repeat: int = 8) -> None:
        self.rng = rng
        self.max_repeat = max_repeat

    def generate(self, pattern: str) -> str | None:
        try:
            parsed = sre_parse.parse(pattern)
        except (re.error, RecursionError, ValueError):
            return None
        try:
            return self._sequence(parsed, {})
        except (_Unsupported, RecursionError):
            return None

    def _sequence(self, items, groups) -> str:
        return ''.join(self._item(op, av, groups) for op, av in items)

    def _item(self, op, av, groups) -> str:
        c = sre_constants
        if op is c.LITERAL:
            return chr(av)
        if op is c.NOT_LITERAL:
            return next(ch for ch in _PRINTABLE if ord(ch) != av)
        if op is c.ANY:
            return self.rng.choice(string.ascii_letters)
        if op is c.IN:
            return self._in(av)
        if op in (
            c.MAX_REPEAT,
            c.MIN_REPEAT,
            getattr(c, 'POSSESSIVE_REPEAT', None),
        ):
            low, high, sub = av
            high = min(high, low + self.max_repeat)
            count = self.rng.randint(low, max(low, high)) if high else low
            return ''.join(self._sequence(sub, groups) for _ in range(count))
        if op is c.SUBPATTERN:
            group, _add, _del, sub = av
            value = self._sequence(sub, groups)
            if group:
                groups[group] = value
            return value
        if op is c.BRANCH:
            _, branches = av
            return self._sequence(self.rng.choice(branches), groups)
        if op is c.AT:
            return ''
        if op is c.GROUPREF:
            return groups.get(av, '')
        if op in (c.ASSERT, c.ASSERT_NOT):
            return ''
        if op is c.CATEGORY:
            return self.rng.choice(_CATEGORY_CHARS.get(av, _PRINTABLE))
        raise _Unsupported(op)

    def _in(self, items) -> str:
        c = sre_constants
        chars: list[str] = []
        negate = False
        for op, av in items:
            if op is c.NEGATE:
                negate = True
            elif op is c.LITERAL:
                chars.append(chr(av))
            elif op is c.RANGE:
                low, high = av
                chars.extend(
                    chr(x) for x in range(low, min(high, low + 94) + 1)
                )
            elif op is c.CATEGORY:
                chars.extend(_CATEGORY_CHARS.get(av, _PRINTABLE))
        if negate:
            pool = [ch for ch in _PRINTABLE if ch not in chars]
            return self.rng.choice(pool or ['a'])
        printable = [ch for ch in chars if ch.isprintable()] or chars
        return self.rng.choice(printable or ['a'])


class _Unsupported(Exception):
    pass


# -- valid values ---------------------------------------------------------
@dataclass
class ValueGenerator:
    """Valid values for botocore shapes (see module docstring for modes)."""

    rng: random.Random
    mode: str = 'baseline'  # baseline|minimal|maximal|boundary
    max_depth: int = 4
    max_list: int = 2

    def value(
        self,
        shape: Any,
        name: str = '',
        *,
        depth: int = 0,
        stack: tuple[str, ...] = (),
    ) -> Any:
        type_name = shape.type_name
        method = getattr(self, f'_gen_{type_name}', None)
        if method is None:
            return self._gen_string(shape, name)
        if type_name in ('structure', 'list', 'map'):
            return method(shape, name, depth, stack)
        return method(shape, name)

    def params(self, input_shape: Any) -> dict[str, Any]:
        """Top-level operation params (required members in baseline)."""
        if input_shape is None:
            return {}
        return self._gen_structure(input_shape, '', 0, ())

    # structures ---------------------------------------------------------
    def _member_names(self, shape: Any, depth: int) -> list[str]:
        members = list(shape.members)
        required = [m for m in members if m in shape.required_members]
        if self.mode == 'maximal' and depth < self.max_depth:
            return members
        if self.mode in ('baseline', 'minimal', 'boundary'):
            return required
        return required

    def _gen_structure(self, shape, name, depth, stack):
        if getattr(shape, 'is_document_type', False):
            return {'adversarialDocument': [1, 'two', {'three': True}]}
        if getattr(shape, 'is_tagged_union', False):
            options = sorted(shape.members)
            if not options:
                return {}
            choice = self.rng.choice(options)
            member = shape.members[choice]
            return {
                choice: self.value(
                    member, choice, depth=depth + 1, stack=stack
                )
            }
        result: dict[str, Any] = {}
        shape_key = getattr(shape, 'name', '') or name
        if shape_key in stack:
            # Recursive shape: only required members, and stop there.
            if depth >= self.max_depth:
                return result
        stack = (*stack, shape_key)
        for member_name in self._member_names(shape, depth):
            member = shape.members[member_name]
            if member.serialization.get('location') == 'statusCode':
                continue
            if depth >= self.max_depth * 2 and member_name not in (
                shape.required_members
            ):
                continue
            result[member_name] = self.value(
                member, member_name, depth=depth + 1, stack=stack
            )
        return result

    def _gen_list(self, shape, name, depth, stack):
        low = int(shape.metadata.get('min', 0) or 0)
        high = shape.metadata.get('max')
        if self.mode == 'minimal':
            count = max(low, 1)
        elif self.mode == 'boundary':
            count = max(low, 1) if high is None else int(min(high, 50))
        elif self.mode == 'maximal':
            count = max(low, self.max_list)
        else:
            count = max(low, 1)
        if high is not None:
            count = min(count, int(high))
        if depth >= self.max_depth * 2:
            count = low
        return [
            self.value(shape.member, name, depth=depth + 1, stack=stack)
            for _ in range(count)
        ]

    def _gen_map(self, shape, name, depth, stack):
        low = int(shape.metadata.get('min', 0) or 0)
        count = max(low, 1 if self.mode != 'maximal' else self.max_list)
        if depth >= self.max_depth * 2:
            count = low
        result: dict[Any, Any] = {}
        attempts = 0
        while len(result) < count and attempts < count * 5:
            attempts += 1
            key = self._gen_string(shape.key, f'{name}Key{len(result)}')
            result[key] = self.value(
                shape.value, name, depth=depth + 1, stack=stack
            )
        return result

    # scalars -------------------------------------------------------------
    def _bounds(self, shape) -> tuple[Any, Any]:
        return shape.metadata.get('min'), shape.metadata.get('max')

    def _gen_string(self, shape, name):
        enum = getattr(shape, 'enum', None) or shape.metadata.get('enum')
        if enum:
            return self.rng.choice(sorted(enum))
        low, high = self._bounds(shape)
        low = int(low or 0)
        high = int(high) if high is not None else None
        pattern = getattr(shape, '_shape_model', {}).get('pattern')
        candidates = self._string_candidates(name, low, high)
        if pattern:
            generator = _PatternGenerator(self.rng)
            for _ in range(8):
                value = generator.generate(pattern)
                if value is not None and _length_ok(value, low, high):
                    return value
            for value in candidates:
                if _safe_fullmatch(pattern, value) and _length_ok(
                    value, low, high
                ):
                    return value
        value = candidates[0]
        if self.mode == 'boundary':
            value = (
                'b' * max(low, 1) if high is None else 'b' * min(high, 4096)
            )
        return _fit_length(value, low, high)

    def _string_candidates(self, name: str, low: int, high: int | None):
        lowered = name.lower()
        token = f'adv{self.rng.randrange(10**6):06d}'
        if 'arn' in lowered:
            first = f'arn:aws:iam::123456789012:role/{token}'
        elif lowered.endswith('url') or lowered.endswith('uri'):
            first = f'https://example.invalid/{token}'
        elif 'email' in lowered:
            first = f'{token}@example.invalid'
        elif 'region' in lowered:
            first = 'us-east-1'
        elif lowered.endswith('id') or lowered.endswith('ids'):
            first = f'id-{token}'
        else:
            first = token
        return [first, token, 'a' * max(low, 1), '1', 'adversarial']

    def _gen_integer(self, shape, name):
        low, high = self._bounds(shape)
        if self.mode == 'boundary':
            return int(high if high is not None else (2**31 - 1))
        value = 1
        if low is not None:
            value = max(value, int(low))
        if high is not None:
            value = min(value, int(high))
        return value

    def _gen_long(self, shape, name):
        low, high = self._bounds(shape)
        if self.mode == 'boundary':
            return int(high if high is not None else (2**63 - 1))
        return self._gen_integer(shape, name)

    def _gen_float(self, shape, name):
        low, high = self._bounds(shape)
        value = 1.5
        if low is not None:
            value = max(value, float(low))
        if high is not None:
            value = min(value, float(high))
        return value

    _gen_double = _gen_float

    def _gen_boolean(self, shape, name):
        return True

    def _gen_timestamp(self, shape, name):
        if self.mode == 'boundary':
            return datetime(1970, 1, 1, tzinfo=timezone.utc)
        return BASE_TIMESTAMP

    def _gen_blob(self, shape, name):
        low, high = self._bounds(shape)
        size = max(int(low or 0), 3)
        if high is not None:
            size = min(size, int(high))
        return bytes((i * 37 + 11) % 256 for i in range(size)) or b'adv'


def _length_ok(value: str, low: int, high: int | None) -> bool:
    return len(value) >= low and (high is None or len(value) <= high)


def _fit_length(value: str, low: int, high: int | None) -> str:
    if len(value) < low:
        value = value + 'x' * (low - len(value))
    if high is not None and len(value) > high:
        value = value[:high]
    return value


def _safe_fullmatch(pattern: str, value: str) -> bool:
    try:
        return re.fullmatch(pattern, value) is not None
    except re.error:
        return False


# -- mutations --------------------------------------------------------------
@dataclass(frozen=True)
class Mutated:
    """A mutated value and how it must be delivered.

    ``value`` is a Python value rendered by argv.py in the case's input
    form, unless ``raw`` is set: then ``value`` is the exact argv token
    (str) or, with ``payload`` set, the bytes written to a sandbox file and
    passed as ``file://`` (``fileb://`` when ``binary``).
    ``drop`` removes the argument; ``repeat`` passes it twice;
    ``extra_argv`` is appended verbatim.
    """

    value: Any = None
    raw: bool = False
    payload: bytes | None = None
    binary: bool = False
    drop: bool = False
    repeat: bool = False
    extra_argv: tuple[str, ...] = ()


@dataclass(frozen=True)
class Mutation:
    id: str
    types: frozenset[str]  # shape/cli types it applies to ('*' = any)
    forms: frozenset[str]  # input forms it is delivered through
    make: Callable[[Any], Mutated] = field(repr=False, compare=False)
    #: What a correct CLI does: 'reject' (client-side, rc 252, no request),
    #: 'accept' (reaches the wire) or 'either' (no crash/contract breach).
    expect: str = 'either'
    description: str = ''

    def applies(self, type_name: str, form: str) -> bool:
        return ('*' in self.types or type_name in self.types) and (
            form in self.forms or '*' in self.forms
        )


MUTATIONS: dict[str, Mutation] = {}


def register(
    id: str,
    types: Iterable[str],
    forms: Iterable[str],
    expect: str = 'either',
    description: str = '',
) -> Callable[[Callable[[Any], Mutated]], Callable[[Any], Mutated]]:
    """Decorator adding a mutation to :data:`MUTATIONS` (ids are unique)."""

    def decorator(fn):
        if id in MUTATIONS:
            raise ValueError(f'duplicate mutation id {id!r}')
        MUTATIONS[id] = Mutation(
            id=id,
            types=frozenset(types),
            forms=frozenset(forms),
            make=fn,
            expect=expect,
            description=description or (fn.__doc__ or '').strip(),
        )
        return fn

    return decorator


def _raw(token: str) -> Callable[[Any], Mutated]:
    return lambda baseline: Mutated(value=token, raw=True)


def _reg_raw(id, types, token, expect='either', forms=('scalar',)):
    register(id, types, forms, expect, f'token {token[:40]!r}')(_raw(token))


_STRINGS = ('string',)
_INTS = ('integer', 'long')
_FLOATS = ('float', 'double')

_reg_raw('string.empty', _STRINGS, '')
_reg_raw('string.space', _STRINGS, ' ')
_reg_raw('string.dash-leading', _STRINGS, '-x')
_reg_raw('string.flag-like', _STRINGS, '--debug')
_reg_raw('string.json-like', _STRINGS, '{"json": 1}')
_reg_raw('string.file-missing', _STRINGS, 'file:///nonexistent/adv')
_reg_raw('string.fileb-empty-path', _STRINGS, 'fileb://')
_reg_raw('string.unicode', _STRINGS, 'ü€😀\u202e')
_reg_raw('string.newline', _STRINGS, 'a\nb\r\nc')
_reg_raw('string.percent', _STRINGS, '%s%d%(x)s%')
_reg_raw('string.braces', _STRINGS, '{}{0}{x}')
_reg_raw('string.invalid-utf8', _STRINGS, 'bad\udcff\udcfe')

for _type in _INTS:
    for _suffix, _token in (
        ('zero', '0'),
        ('negative', '-1'),
        ('int32-overflow', '2147483648'),
        ('int64-overflow', '9223372036854775808'),
        ('exponent', '1e3'),
        ('hex', '0x10'),
        ('alpha', 'abc'),
        ('empty', ''),
        ('padded', ' 1 '),
        ('fraction', '1.5'),
        ('huge-digits', '9' * 5000),
        ('underscore', '1_000'),
    ):
        _reg_raw(f'{_type}.{_suffix}', (_type,), _token)

for _type in _FLOATS:
    for _suffix, _token in (
        ('nan', 'nan'),
        ('inf', 'inf'),
        ('neg-inf', '-inf'),
        ('overflow', '1e309'),
        ('alpha', 'abc'),
        ('empty', ''),
        ('hexfloat', '0x1p3'),
    ):
        _reg_raw(f'{_type}.{_suffix}', (_type,), _token)

for _suffix, _token in (
    ('feb-30', '2024-02-30'),
    ('word', 'now'),
    ('empty', ''),
    ('huge-epoch', '1e20'),
    ('negative-epoch', '-1'),
    ('max', '9999-12-31T23:59:59Z'),
    ('bad-offset', '2024-01-01T00:00:00+25:00'),
    ('alpha', 'abc'),
):
    _reg_raw(f'timestamp.{_suffix}', ('timestamp',), _token)

for _suffix, _token in (
    ('invalid-base64', '!!!'),
    ('bad-padding', 'abc'),
    ('empty', ''),
    ('fileb-missing', 'fileb:///nonexistent/adv'),
):
    _reg_raw(f'blob.{_suffix}', ('blob',), _token)

for _suffix, _token in (('word', 'maybe'), ('one', '1'), ('upper', 'TRUE')):
    _reg_raw(f'boolean.{_suffix}', ('boolean',), _token, forms=('scalar',))


@register('string.nul', _STRINGS, ('file',), 'either')
def _string_nul(baseline):
    """A NUL byte, delivered through file:// (argv cannot carry NUL)."""
    return Mutated(raw=True, payload=b'a\x00b')


@register('string.huge', _STRINGS, ('file',), 'either')
def _string_huge(baseline):
    """A 1 MiB string through file://."""
    return Mutated(raw=True, payload=b'a' * (1 << 20))


@register('string.file-invalid-utf8', _STRINGS, ('file',), 'either')
def _string_file_invalid_utf8(baseline):
    """file:// content that is not UTF-8."""
    return Mutated(raw=True, payload=b'\xff\xfe\xfa')


@register('enum.invalid', ('enum',), ('scalar',), 'either')
def _enum_invalid(baseline):
    """A value outside the enum (the CLI does not validate enums)."""
    return Mutated(value='NOT_A_VALID_ENUM_VALUE', raw=True)


@register('enum.case-variant', ('enum',), ('scalar',), 'either')
def _enum_case(baseline):
    """The baseline enum value with its case swapped."""
    return Mutated(value=str(baseline).swapcase(), raw=True)


@register('list.empty', ('list',), ('list', 'json'), 'either')
def _list_empty(baseline):
    """An empty list."""
    return Mutated(value=[])


@register('list.many', ('list',), ('list', 'json'), 'either')
def _list_many(baseline):
    """10,000 copies of the first item."""
    item = baseline[0] if baseline else 'a'
    return Mutated(value=[item] * 10_000)


@register('json.invalid', ('structure', 'map', 'list'), ('json',), 'reject')
def _json_invalid(baseline):
    """Truncated JSON."""
    return Mutated(value='{"unterminated": ', raw=True)


@register('json.wrong-type', ('structure', 'map'), ('json',), 'reject')
def _json_wrong_type(baseline):
    """A JSON list where an object is expected."""
    return Mutated(value='[]', raw=True)


@register('json.null', ('structure', 'map', 'list'), ('json',), 'either')
def _json_null(baseline):
    """JSON null."""
    return Mutated(value='null', raw=True)


@register('json.extra-member', ('structure',), ('json',), 'reject')
def _json_extra(baseline):
    """An unmodeled member next to the baseline members."""
    value = dict(baseline or {})
    value['AdversarialUnknownMember'] = 1
    return Mutated(value=value)


@register('json.deep', ('structure', 'map', 'list'), ('file',), 'either')
def _json_deep(baseline):
    """JSON nested 100,000 levels deep through file:// (recursion)."""
    depth = 100_000
    return Mutated(raw=True, payload=b'[' * depth + b']' * depth)


@register('json.bom', ('structure', 'map', 'list'), ('file',), 'either')
def _json_bom(baseline):
    """A UTF-8 BOM before otherwise valid JSON, through file://."""
    return Mutated(
        raw=True,
        payload=b'\xef\xbb\xbf' + json.dumps(_jsonable(baseline)).encode(),
    )


@register('shorthand.trailing-comma', ('structure',), ('shorthand',), 'reject')
def _sh_trailing(baseline):
    """Shorthand with a trailing comma."""
    return Mutated(value='A=1,', raw=True)


@register(
    'shorthand.unbalanced', ('structure', 'list'), ('shorthand',), 'reject'
)
def _sh_unbalanced(baseline):
    """Shorthand with an unclosed brace."""
    return Mutated(value='A={B=1', raw=True)


@register('shorthand.duplicate-key', ('structure',), ('shorthand',), 'either')
def _sh_duplicate(baseline):
    """The same key twice."""
    return Mutated(value='A=1,A=2', raw=True)


@register(
    'shorthand.empty-key', ('structure', 'map'), ('shorthand',), 'reject'
)
def _sh_empty_key(baseline):
    """A key with no name."""
    return Mutated(value='=v', raw=True)


@register('file.directory', ('*',), ('file',), 'reject')
def _file_directory(baseline):
    """file:// naming a directory (the sandbox work dir)."""
    return Mutated(value='file://.', raw=True)


@register('file.missing', ('*',), ('file',), 'reject')
def _file_missing(baseline):
    """file:// naming a missing file."""
    return Mutated(value='file://does-not-exist.json', raw=True)


@register('cli-input-json.invalid', ('*',), ('cli-input-json',), 'reject')
def _cij_invalid(baseline):
    """Invalid JSON for --cli-input-json."""
    return Mutated(value='{', raw=True)


@register('cli-input-json.unknown-key', ('*',), ('cli-input-json',), 'reject')
def _cij_unknown(baseline):
    """An unknown top-level key in --cli-input-json."""
    return Mutated(value={'AdversarialUnknownKey': 1})


@register('cli-input-yaml.invalid', ('*',), ('cli-input-yaml',), 'reject')
def _ciy_invalid(baseline):
    """Invalid YAML for --cli-input-yaml."""
    return Mutated(value='a: [b', raw=True)


@register('cli-input-yaml.alias-bomb', ('*',), ('cli-input-yaml',), 'either')
def _ciy_bomb(baseline):
    """A YAML alias expansion bomb (billion laughs, small)."""
    lines = ['a0: &a0 ["x","x","x","x","x","x","x","x","x"]']
    for i in range(1, 9):
        refs = ','.join([f'*a{i - 1}'] * 9)
        lines.append(f'a{i}: &a{i} [{refs}]')
    return Mutated(value='\n'.join(lines) + '\n', raw=True)


@register('arg.missing', ('*',), ('*',), 'reject')
def _arg_missing(baseline):
    """Leave the (required) argument out."""
    return Mutated(drop=True)


@register('arg.repeated', ('*',), ('scalar', 'json', 'shorthand'), 'either')
def _arg_repeated(baseline):
    """Pass the argument twice."""
    return Mutated(value=baseline, repeat=True)


@register('arg.unknown-extra', ('*',), ('*',), 'reject')
def _arg_unknown(baseline):
    """An unknown option next to the valid baseline."""
    return Mutated(value=baseline, extra_argv=('--adversarial-unknown', 'x'))


def value_type(arg_type: str, shape: Any | None = None) -> str:
    """The registry key for an argument: its shape type, or 'enum'."""
    if shape is not None:
        if shape.type_name == 'string' and getattr(shape, 'enum', None):
            return 'enum'
        return shape.type_name
    return arg_type


def mutations_for(type_name: str, form: str) -> list[Mutation]:
    """Applicable mutations in stable id order."""
    return [
        MUTATIONS[mid]
        for mid in sorted(MUTATIONS)
        if MUTATIONS[mid].applies(type_name, form)
    ]


def sample_mutations(
    type_name: str, form: str, rng: random.Random, k: int
) -> list[Mutation]:
    pool = mutations_for(type_name, form)
    if k >= len(pool):
        return pool
    return sorted(rng.sample(pool, k), key=lambda m: m.id)


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bytes | bytearray):
        return base64.b64encode(bytes(value)).decode()
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    return value


def baseline_params(
    proto: Any, spec: Any, global_seed: int | str = 0, mode: str = 'baseline'
) -> dict[str, Any]:
    """Valid params (member name -> value) for a model-backed command.

    ``proto`` is a wire.WireProtocol (for its hermetic model loader),
    ``spec`` a catalog.CommandSpec with ``service`` and ``api``.
    """
    operation = proto.operation_model(spec.service, spec.api)
    generator = ValueGenerator(rng_for(global_seed, spec.path), mode=mode)
    return generator.params(operation.input_shape)
