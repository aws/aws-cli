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
"""Catalog-driven input sweep over every generated operation.

Equivalence classes are ``(protocol, value type, serialization location)``
of every model-backed argument of every operation in the catalog
(research_input dimensions 1-8).  Each class is crossed with the input
forms its type supports and the whole-document forms
(``--cli-input-json`` / ``--cli-input-yaml``).

smoke / targeted: for every ``(class, form)``

* one **valid** case: a model-valid value delivered in that form must
  reach the wire (rc 0) and decode back to the same value;
* one **mutation** case from the registry (rotating with ``--adv-seed``),
  and every registered mutation id is used at least once.

The representative operation of a class is drawn from all operations of
the class with the seeded RNG, so the full surface rotates through over
nightly seeds.  nightly: every applicable mutation per ``(class, form)``
plus the valid baseline of every operation.

Customization commands: every customization leaf (amplifygen3 sampled
outside nightly) gets an unknown option and must reject it client-side
with rc 252, no request and no exec.

Signatures are class based (``input/<proto>/<type>/<location>/<form>/
<mutation-or-valid>``) so model churn does not stale the ledger.
"""

from __future__ import annotations

import collections
import functools
from dataclasses import dataclass

import pytest

from tests.adversarial import inputlib
from tests.adversarial.harness import argv as argvmod
from tests.adversarial.harness import oracles, valuegen
from tests.adversarial.harness.catalog import load_catalog
from tests.adversarial.harness.plugin import adv_options

pytestmark = [pytest.mark.adv_input]

#: Input forms per value type (``file``/``fileb`` go through the sandbox).
FORMS_BY_TYPE = {
    'string': ('scalar', 'file'),
    'enum': ('scalar',),
    'integer': ('scalar',),
    'long': ('scalar',),
    'float': ('scalar',),
    'double': ('scalar',),
    'boolean': ('scalar',),
    'timestamp': ('scalar',),
    'blob': ('scalar', 'fileb'),
    'list': ('list', 'json', 'shorthand', 'file'),
    'structure': ('shorthand', 'json', 'file'),
    'map': ('shorthand', 'json'),
}
DOCUMENT_FORMS = ('cli-input-json', 'cli-input-yaml')
#: Representatives tried per case before giving up on a class.
MAX_CANDIDATES = 12
CUSTOM_AMPLIFY_SAMPLE = 8


@dataclass(frozen=True)
class SweepCase:
    protocol: str
    vtype: str
    location: str
    form: str
    mutation: str | None  # registry id, or None for the valid case
    candidates: tuple[tuple[str, str], ...]  # (command path, arg name)

    @property
    def signature(self) -> str:
        return '/'.join(
            (
                'input',
                self.protocol,
                self.vtype,
                self.location,
                self.form,
                self.mutation or 'valid',
            )
        )


def _vtype(arg) -> str:
    if arg.shape_type == 'string' and arg.enum:
        return 'enum'
    return arg.shape_type or arg.type


#: Operations the wire decoder cannot route (harness gaps, reported).
UNROUTABLE = frozenset({'s3api write-get-object-response'})
#: Members whose wire value the HTTP layer owns, not the argument.
TRANSPORT_HEADERS = frozenset({'Content-Length'})


def _eligible(spec) -> bool:
    """Operations whose required inputs are all model members."""
    if spec.kind != 'operation' or spec.denylisted:
        return False
    if spec.path in UNROUTABLE:
        return False
    return all(a.source == 'model' and a.member for a in spec.required_args)


def _target_arg(spec, arg) -> bool:
    if arg.source != 'model' or not arg.member or arg.positional:
        return False
    if arg.wire_name in TRANSPORT_HEADERS:
        return False
    # ``--no-x`` duplicates ``--x`` (same member): keep the positive one.
    return not (arg.name.startswith('no-') and spec.has_arg(arg.name[3:]))


@functools.cache
def _classes() -> dict[tuple[str, str, str], list]:
    catalog = load_catalog()
    groups: dict[tuple[str, str, str], list] = collections.defaultdict(list)
    for spec in catalog.iter_operations(include_denylisted=False):
        if not _eligible(spec):
            continue
        for arg in spec.args:
            if not _target_arg(spec, arg):
                continue
            key = (spec.protocol, _vtype(arg), arg.location or 'body')
            groups[key].append((spec.path, arg.name))
    return dict(groups)


def _mutation_ids(vtype: str, form: str) -> list[str]:
    ids = [m.id for m in valuegen.mutations_for(vtype, form)]
    if form in DOCUMENT_FORMS:
        ids = [i for i in ids if i.startswith(form + '.')]
    return ids


def _build_cases(opts) -> list[SweepCase]:
    groups = {
        key: [c for c in members if _wanted(opts, c[0])]
        for key, members in _classes().items()
    }
    groups = {k: v for k, v in groups.items() if v}
    rng = opts.rng('input-sweep')
    cases: list[SweepCase] = []
    used: set[str] = set()
    by_form: dict[str, list[tuple]] = collections.defaultdict(list)
    for key in sorted(groups):
        protocol, vtype, location = key
        members = sorted(groups[key])
        for form in FORMS_BY_TYPE.get(vtype, ('scalar',)):
            candidates = _candidates(rng, members)
            cases.append(
                SweepCase(protocol, vtype, location, form, None, candidates)
            )
            ids = _mutation_ids(vtype, form)
            if not ids:
                continue
            by_form[(vtype, form)].append((key, members))
            chosen = ids if opts.tier == 'nightly' else [rng.choice(ids)]
            for mutation_id in chosen:
                used.add(mutation_id)
                cases.append(
                    SweepCase(
                        protocol,
                        vtype,
                        location,
                        form,
                        mutation_id,
                        _candidates(rng, members),
                    )
                )
    # Whole-document forms, once per protocol.
    per_protocol: dict[str, list] = collections.defaultdict(list)
    for (protocol, _vt, _loc), members in groups.items():
        per_protocol[protocol].extend(members)
    for protocol in sorted(per_protocol):
        members = sorted(set(per_protocol[protocol]))
        for form in DOCUMENT_FORMS:
            ids = [None] + _mutation_ids('*', form)
            for mutation_id in ids:
                if mutation_id:
                    used.add(mutation_id)
                cases.append(
                    SweepCase(
                        protocol,
                        'document',
                        'document',
                        form,
                        mutation_id,
                        _candidates(rng, members),
                    )
                )
    # Every registered mutation at least once.
    for mutation_id in sorted(valuegen.MUTATIONS):
        if mutation_id in used:
            continue
        mutation = valuegen.MUTATIONS[mutation_id]
        options = [
            (vtype, form, key, members)
            for (vtype, form), entries in sorted(by_form.items())
            if mutation.applies(vtype, form)
            for key, members in entries
        ]
        if not options:
            continue
        vtype, form, key, members = rng.choice(options)
        used.add(mutation_id)
        cases.append(
            SweepCase(
                key[0],
                key[1],
                key[2],
                form,
                mutation_id,
                _candidates(rng, members),
            )
        )
    return cases


def _wanted(opts, path: str) -> bool:
    spec = load_catalog().get(path)
    return opts.wants(spec.service, spec.top)


def _candidates(rng, members) -> tuple[tuple[str, str], ...]:
    count = min(MAX_CANDIDATES, len(members))
    return tuple(rng.sample(members, count))


def _custom_commands(opts) -> list:
    catalog = load_catalog()
    specs = [
        s
        for s in catalog.iter_commands(('custom',))
        if s.is_leaf and opts.wants(s.service, s.top)
    ]
    amplify = [s for s in specs if s.top == 'amplifygen3']
    others = [s for s in specs if s.top != 'amplifygen3']
    amplify = opts.sample_items(
        amplify,
        default=CUSTOM_AMPLIFY_SAMPLE,
        label='input-custom-amplify',
        key=lambda s: s.path,
    )
    return sorted(others + amplify, key=lambda s: s.path)


def pytest_generate_tests(metafunc):
    opts = adv_options(metafunc.config)
    if 'sweep_case' in metafunc.fixturenames:
        cases = _build_cases(opts)
        metafunc.parametrize(
            'sweep_case',
            [
                pytest.param(c, marks=pytest.mark.adv_signature(c.signature))
                for c in cases
            ],
            ids=[c.signature.removeprefix('input/') for c in cases],
        )
    if 'custom_spec' in metafunc.fixturenames:
        specs = _custom_commands(opts)
        metafunc.parametrize(
            'custom_spec', specs, ids=[s.path.replace(' ', '/') for s in specs]
        )
    if 'baseline_spec' in metafunc.fixturenames:
        catalog = load_catalog()
        specs = [
            s
            for s in catalog.iter_operations(include_denylisted=False)
            if _eligible(s) and opts.wants(s.service, s.top)
        ]
        specs = opts.sample_items(
            specs,
            default=24,
            label='input-baseline',
            key=lambda s: s.path,
            group=lambda s: s.protocol,
        )
        metafunc.parametrize(
            'baseline_spec',
            specs,
            ids=[s.path.replace(' ', '/') for s in specs],
        )


# -- case construction ----------------------------------------------------
@dataclass
class Prepared:
    spec: object
    arg: object
    params: dict
    argv: list
    expect: str


class _Renderer(argvmod.ArgvRenderer):
    """ArgvRenderer that maps a boolean member to ``--x``, not ``--no-x``.

    The core renderer keys members to the *last* argument naming them,
    which for boolean pairs is ``--no-x``: rendering True then sends
    False (harness gap, reported).  Streaming blob members take a plain
    path, not ``fileb://``.
    """

    def __init__(self, spec, proto=None, sandbox=None):
        super().__init__(spec, proto, sandbox)
        for arg in spec.args:
            positive = not arg.name.startswith('no-')
            if arg.source == 'model' and arg.member and positive:
                self._member_args[arg.member] = arg

    def render_arg(self, key, value, form='auto'):
        arg = self.arg_for(key)
        shape = self.member_shape(arg.member) if arg.member else None
        if shape is not None and shape.serialization.get('streaming'):
            data = value if isinstance(value, bytes) else str(value).encode()
            path = self.payload(data, binary=True).removeprefix('fileb://')
            return [arg.cli_name, path]
        return super().render_arg(key, value, form)


def _has_empty(value) -> bool:
    if value in ({}, [], b''):
        return True
    if isinstance(value, dict):
        return any(_has_empty(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_empty(v) for v in value)
    return False


def _pruned(value, shape=None):
    """``value`` without optional empty structures/lists nested in it (a
    query list of ``{}`` serializes to nothing, so it cannot round-trip).
    Members the shape requires are kept even when empty."""
    if isinstance(value, dict):
        members = getattr(shape, 'members', {}) or {}
        required = set(getattr(shape, 'required_members', ()) or ())
        if getattr(shape, 'type_name', None) == 'map':
            members = {}
            child = shape.value
        items = {}
        for key, item in value.items():
            sub = members.get(key) if members else None
            if getattr(shape, 'type_name', None) == 'map':
                sub = child
            items[key] = _pruned(item, sub)
        return {
            k: v
            for k, v in items.items()
            if v not in ({}, []) or k in required
        }
    if isinstance(value, list):
        member = getattr(shape, 'member', None)
        items = [_pruned(v, member) for v in value]
        return [v for v in items if v not in ({}, [])]
    return value


def _target_value(proto, spec, arg, seed):
    operation = proto.operation_model(spec.service, spec.api)
    shape = operation.input_shape.members[arg.member]
    rng = valuegen.rng_for(seed, f'{spec.path}:{arg.member}')
    value = valuegen.ValueGenerator(rng, mode='baseline').value(
        shape, arg.member
    )
    if _has_empty(value):
        value = valuegen.ValueGenerator(
            rng, mode='maximal', max_depth=2
        ).value(shape, arg.member)
    if _has_empty(value):
        value = _pruned(value, shape)
    return shape, value


def _render(case, proto, sandbox, spec, arg, seed) -> Prepared:
    params = valuegen.baseline_params(proto, spec, seed)
    shape, value = _target_value(proto, spec, arg, seed)
    document = case.form in DOCUMENT_FORMS
    if not document:
        params[arg.member] = value
    elif _has_empty(params):
        raise argvmod.RenderError('baseline document has empty members')
    renderer = _Renderer(spec, proto, sandbox)
    if case.mutation is None:
        if document:
            argv = renderer.render(params, form=case.form)
        else:
            others = {k: v for k, v in params.items() if k != arg.member}
            argv = renderer.render(others) + renderer.render_arg(
                arg.member, value, case.form
            )
        return Prepared(spec, arg, params, argv, 'accept')
    mutation = valuegen.MUTATIONS[case.mutation]
    expect = inputlib.expectation(mutation)
    if mutation.id == 'arg.missing' and not arg.required:
        expect = 'accept'
    scalar_list = (
        shape.type_name == 'list'
        and shape.member.type_name in valuegen.SCALAR_TYPES
    )
    if scalar_list and mutation.id.startswith(('json.', 'shorthand.')):
        # A list of scalars takes any token that does not start with
        # '[' as a literal element (argprocess._unpack_complex_cli_arg).
        expect = 'either'
    mutated = mutation.make(params if document else value)
    key = case.form if document else arg.member
    argv = renderer.render(
        params,
        form=case.form if document else 'auto',
        mutations={key: (mutated, case.form)},
    )
    return Prepared(spec, arg, params, argv, expect)


def _prepare(case, proto, sandbox, seed):
    """The first renderable candidate of ``case`` (and why others were
    passed over)."""
    catalog = load_catalog()
    reasons = []
    for path, arg_name in case.candidates:
        spec = catalog.get(path)
        arg = spec.arg(arg_name)
        operation = proto.operation_model(spec.service, spec.api)
        if (
            operation.has_event_stream_input
            or operation.has_event_stream_output
        ):
            reasons.append(f'{path}: event stream')
            continue
        if (case.mutation or '').startswith('enum.') and not arg.enum:
            reasons.append(f'{path}: not an enum')
            continue
        try:
            return _render(case, proto, sandbox, spec, arg, seed), reasons
        except (argvmod.RenderError, TypeError, ValueError) as error:
            reasons.append(f'{path}: {error}')
    return None, reasons


def test_sweep(sweep_case, adv_run, adv_proto, adv_opts, adv_signature):
    adv_signature(sweep_case.signature)
    prepared, reasons = _prepare(
        sweep_case, adv_proto, adv_run.sandbox, adv_opts.seed
    )
    if prepared is None:
        pytest.fail(
            f'harness: no candidate of {sweep_case.signature} renders: '
            f'{reasons[:4]}'
        )
    result = inputlib.run(adv_run, prepared.argv)
    valid = sweep_case.mutation is None
    extra = []
    if valid and result.requests and result.requests[0].params is not None:
        sent = result.requests[0].params
        if sweep_case.form in DOCUMENT_FORMS:
            got = {
                k: inputlib.normalize(v)
                for k, v in sent.items()
                if k in prepared.params
            }
            want = inputlib.normalize(prepared.params)
            what = f'{sweep_case.form} document decoded from the wire'
        else:
            member = prepared.arg.member
            got = inputlib.normalize(sent.get(member))
            want = inputlib.normalize(prepared.params[member])
            what = (
                f'{prepared.arg.cli_name} ({sweep_case.form}) decoded '
                'from the wire'
            )
        if (sweep_case.vtype, sweep_case.location) == ('map', 'querystring'):
            # wire.reconstruct does not decode querystring maps (gap):
            # compare with the raw query instead.
            _path, query = inputlib.split_target(result.requests[0])
            got = {
                k: (v if len(v) > 1 else v[0])
                for k, v in query.items()
                if k in (want or {})
            }
            want = {
                k: (v[0] if isinstance(v, list) and len(v) == 1 else v)
                for k, v in (want or {}).items()
            }
        extra = inputlib.mismatch('IN3', what, got, want)
    inputlib.verdict(
        result,
        extra=extra,
        rc=0 if valid else None,
        rejected_client_side=inputlib.rejected_for(prepared.expect),
    )


def test_operation_baseline(baseline_spec, adv_run, adv_proto, adv_signature):
    """A model-valid baseline (required members) of an operation is sent
    and decodes back to the same params (rotating sample; all nightly)."""
    adv_signature(f'input/{baseline_spec.protocol}/baseline/valid')
    operation = adv_proto.operation_model(
        baseline_spec.service, baseline_spec.api
    )
    params = valuegen.baseline_params(adv_proto, baseline_spec)
    try:
        argv = _Renderer(baseline_spec, adv_proto, adv_run.sandbox).render(
            params
        )
    except argvmod.RenderError as error:
        pytest.fail(f'harness: baseline does not render: {error}')
    result = inputlib.run(adv_run, argv)
    extra = []
    if result.requests and result.requests[0].params is not None:
        sent = result.requests[0].params
        tokens = (
            {
                name
                for name, member in operation.input_shape.members.items()
                if member.metadata.get('idempotencyToken')
            }
            if operation.input_shape is not None
            else set()
        )
        got = {
            k: inputlib.normalize(v)
            for k, v in sent.items()
            if k not in tokens
        }
        extra = inputlib.mismatch(
            'IN3',
            'baseline params decoded from the wire',
            got,
            inputlib.normalize(params),
        )
    inputlib.verdict(result, extra=extra, rc=0, rejected_client_side=False)


def test_customization_rejects_unknown_option(
    custom_spec, adv_run, adv_signature
):
    """Every customization leaf rejects an unknown option client-side."""
    adv_signature(
        'input/custom/'
        + custom_spec.path.replace(' ', '-')
        + '/arg.unknown-extra'
    )
    result = inputlib.run(
        adv_run, [*custom_spec.argv, '--adversarial-unknown', 'x']
    )
    inputlib.verdict(
        result,
        oracles.Expect(rejected_client_side=True, json_stdout=False),
    )
