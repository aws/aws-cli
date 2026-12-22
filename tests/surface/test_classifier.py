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
"""Unit tests for every classifier rule, on synthetic old/new records.

The policy under test: removing an input or an output, or changing an
exit code, is BREAKING; additions are ADDITIVE; message/help text and
every other change is INFO.

``CASES`` holds one (or more) synthetic change per rule in
``classify.RULES``; ``test_every_rule_has_a_case`` keeps it complete.
"""

from __future__ import annotations

import copy

import pytest

from tests.surface import classify as cls
from tests.surface.surface import Records

SVC = 'svc'
OP = f'{SVC} do-thing'


# -- builders -------------------------------------------------------------
def cmd(path, kind='operation', **kw):
    record = {
        'path': path,
        'kind': kind,
        'origin': kw.pop(
            'origin',
            'model' if kind in ('service', 'operation') else 'customization',
        ),
        'api': kw.pop('api', 'DoThing' if kind == 'operation' else None),
        'service': kw.pop('service', SVC if kind == 'service' else None),
        'cls': kw.pop('cls', None),
        'streaming': kw.pop('streaming', None),
        'error': None,
        'hidden': kw.pop('hidden', False),
        'deprecated': kw.pop('deprecated', False),
        'paginated': kw.pop('paginated', False),
        'std': set(kw.pop('std', ())),
    }
    assert not kw, kw
    return record


def arg(name, source='model', **kw):
    record = {
        'name': name,
        'type': kw.pop('type', 'string'),
        'source': source,
        'required': False,
        'hidden': False,
        'positional': False,
        'shorthand': False,
        'no_paramfile': False,
        'doc_required': False,
        'nargs': None,
        'default': None,
        'action': None,
        'choices': None,
        'member': None,
        'shape': None,
        'cls': None,
        'group': None,
        'dest': None,
    }
    if source == 'model':
        record['member'] = ''.join(w.capitalize() for w in name.split('-'))
    for key, value in kw.items():
        assert key in record, key
        record[key] = value
    return record


def base(**extra_args):
    """A service ``svc`` with one operation and some arguments."""
    records = Records()
    records.commands = {SVC: cmd(SVC, 'service'), OP: cmd(OP)}
    args = {'name': arg('name'), 'mode': arg('mode')}
    args.update(extra_args)
    records.args = {(OP, n): a for n, a in args.items()}
    records.operations = {(SVC, 'DoThing'): {'input': 'DoThingRequest'}}
    records.shapes = {
        (SVC, 'DoThingRequest'): {
            'type': 'structure',
            'io': 'i',
            'members': {'Name': 'string', 'Mode': 'string'},
        }
    }
    return records


def with_global(records=None):
    records = records or Records()
    records.has_global = True
    return records


def misc(letter, **entries):
    records = with_global()
    for key, value in entries.items():
        records.misc[(letter, key.replace('__', '.'))] = value
    return records


def edit(records, fn):
    new = copy.deepcopy(records)
    fn(new)
    return new


def _set(target, key, value):
    target[key] = value


def _arg_edit(name, **changes):
    def apply(records):
        records.args[(OP, name)].update(changes)

    return apply


def _shape(**kw):
    shape = {'type': 'structure', 'io': 'i', 'members': {}}
    shape.update(kw)
    return shape


def _shapes(old_shape, new_shape, name='Thing'):
    old, new = Records(), Records()
    # An unchanged sibling: the service itself exists on both sides.
    for records in (old, new):
        records.shapes[(SVC, 'Unchanged')] = _shape(io='o')
    if old_shape is not None:
        old.shapes[(SVC, name)] = old_shape
    if new_shape is not None:
        new.shapes[(SVC, name)] = new_shape
    return old, new


B = base()


def _remove_op(records):
    del records.commands[OP]
    for key in [k for k in records.args if k[0] == OP]:
        del records.args[key]


def _remove_op_and_model(records):
    _remove_op(records)
    records.operations.clear()


def _rename_op(records):
    records.commands['svc do-it'] = dict(records.commands.pop(OP), path='')
    records.commands['svc do-it']['path'] = 'svc do-it'
    for path, name in list(records.args):
        records.args[('svc do-it', name)] = records.args.pop((path, name))


def _add_cmd(path, **kw):
    def apply(records):
        records.commands[path] = cmd(path, **kw)

    return apply


def _with_waiters():
    records = Records()
    records.commands = {
        SVC: cmd(SVC, 'service'),
        'svc wait': cmd('svc wait', 'wait'),
    }
    records.waiters = {'svc.Ready': {'operation': 'Get'}}
    return records


def _paginated_old():
    records = base(
        **{
            'max-items': arg('max-items', 'customization'),
            'starting-token': arg('starting-token', 'customization'),
        }
    )
    records.commands[OP]['paginated'] = True
    return records


def _drop_pagination(records):
    records.commands[OP]['paginated'] = False
    del records.args[(OP, 'max-items')]
    del records.args[(OP, 'starting-token')]


def _global_args(**args):
    records = with_global()
    records.globals = dict(args)
    return records


CHAIN = [['env', 'AWS_X'], ['config', 'x'], ['default', 'a']]


def _case(rule, old, new, source, path=None, id=None):
    return pytest.param(rule, old, new, source, path, id=id or rule)


CASES = [
    # -- command tree -----------------------------------------------------
    _case('command-removed', B, edit(B, _remove_op_and_model), 'model', OP),
    _case(
        'command-removed',
        B,
        edit(B, _remove_op),
        'customization',
        OP,
        id='command-removed-by-customization',
    ),
    _case(
        'command-removed',
        _with_waiters(),
        edit(
            _with_waiters(),
            lambda r: (r.commands.pop('svc wait'), r.waiters.clear()),
        ),
        'model',
        'svc wait',
        id='wait-command-removed-with-its-waiters',
    ),
    _case(
        'command-removed',
        _with_waiters(),
        edit(_with_waiters(), lambda r: r.commands.pop('svc wait')),
        'customization',
        'svc wait',
        id='wait-command-dropped-by-cli',
    ),
    _case('command-renamed', B, edit(B, _rename_op), 'customization', OP),
    _case(
        'command-api-changed',
        B,
        edit(B, lambda r: r.commands[OP].update(api='Other')),
        'model',
        OP,
    ),
    _case(
        'command-removed',
        edit(B, lambda r: r.commands[OP].update(hidden=True)),
        edit(B, _remove_op_and_model),
        'model',
        OP,
        id='hidden-alias-command-removed',
    ),
    _case(
        'command-hidden',
        B,
        edit(B, lambda r: r.commands[OP].update(hidden=True)),
        'customization',
        OP,
    ),
    _case(
        'operation-deprecated',
        B,
        edit(B, lambda r: r.commands[OP].update(deprecated=True)),
        'model',
        OP,
    ),
    _case(
        'command-added',
        B,
        edit(B, _add_cmd('svc new-op', api='NewOp')),
        'model',
        'svc new-op',
    ),
    _case(
        'command-added',
        B,
        edit(B, _add_cmd('svc new-op', api='NewOp', hidden=True)),
        'model',
        'svc new-op',
        id='hidden-command-added',
    ),
    _case(
        'command-unhidden',
        edit(B, lambda r: r.commands[OP].update(hidden=True)),
        B,
        'model',
        OP,
    ),
    _case(
        'operation-undeprecated',
        edit(B, lambda r: r.commands[OP].update(deprecated=True)),
        B,
        'model',
        OP,
    ),
    _case(
        'command-kind-changed',
        B,
        edit(
            B,
            lambda r: r.commands[OP].update(
                kind='custom', origin='customization', api=None
            ),
        ),
        'customization',
        OP,
    ),
    _case(
        'command-class-changed',
        B,
        edit(B, lambda r: r.commands[OP].update(cls='a.B')),
        'model',
        OP,
    ),
    _case(
        'command-streaming-changed',
        B,
        edit(
            B, lambda r: r.commands[OP].update(streaming=['streaming_output'])
        ),
        'model',
        OP,
    ),
    # -- arguments --------------------------------------------------------
    _case(
        'arg-removed', base(extra=arg('extra')), B, 'model', f'{OP} --extra'
    ),
    _case(
        'arg-removed',
        B,
        edit(B, lambda r: r.args.pop((OP, 'mode'))),
        'customization',
        f'{OP} --mode',
        id='arg-removed-model-member-still-there',
    ),
    _case(
        'arg-removed',
        _global_args(debug=arg('debug', 'cli.json')),
        _global_args(),
        'cli.json',
        'aws --debug',
        id='global-removed',
    ),
    _case(
        'arg-renamed',
        B,
        edit(
            B,
            lambda r: (
                r.args.pop((OP, 'mode')),
                r.args.__setitem__(
                    (OP, 'the-mode'), arg('the-mode', member='Mode')
                ),
            ),
        ),
        'model',
        f'{OP} --mode',
    ),
    _case(
        'new-required-arg',
        B,
        edit(
            B,
            lambda r: r.args.__setitem__(
                (OP, 'force'), arg('force', required=True)
            ),
        ),
        'model',
        f'{OP} --force',
    ),
    _case(
        'arg-became-required',
        B,
        edit(B, _arg_edit('mode', required=True)),
        'model',
        f'{OP} --mode',
    ),
    _case(
        'arg-type-changed',
        B,
        edit(B, _arg_edit('mode', type='integer')),
        'model',
        f'{OP} --mode',
    ),
    _case(
        'arg-nargs-widened',
        B,
        edit(B, _arg_edit('mode', nargs='+')),
        'model',
        f'{OP} --mode',
    ),
    _case(
        'arg-nargs-narrowed',
        edit(B, _arg_edit('mode', nargs='*')),
        B,
        'model',
        f'{OP} --mode',
    ),
    _case(
        'arg-nargs-narrowed',
        edit(B, _arg_edit('mode', nargs='+')),
        edit(B, _arg_edit('mode', nargs=2)),
        'model',
        f'{OP} --mode',
        id='arg-nargs-fixed-count',
    ),
    _case(
        'arg-type-widened',
        edit(B, _arg_edit('mode', type='integer')),
        B,
        'model',
        f'{OP} --mode',
    ),
    _case(
        'arg-positional-changed',
        B,
        edit(B, _arg_edit('mode', positional=True)),
        'model',
        f'{OP} --mode',
    ),
    _case(
        'arg-action-changed',
        B,
        edit(B, _arg_edit('mode', action='store_true')),
        'model',
        f'{OP} --mode',
    ),
    _case(
        'choice-removed',
        edit(B, _arg_edit('mode', choices=['a', 'b'])),
        edit(B, _arg_edit('mode', choices=['a'])),
        'model',
        f'{OP} --mode',
    ),
    _case(
        'choices-restricted',
        B,
        edit(B, _arg_edit('mode', choices=['a'])),
        'model',
        f'{OP} --mode',
    ),
    _case(
        'default-changed',
        B,
        edit(B, _arg_edit('mode', default='x')),
        'model',
        f'{OP} --mode',
    ),
    _case(
        'shorthand-dropped',
        edit(B, _arg_edit('mode', shorthand=True)),
        B,
        'model',
        f'{OP} --mode',
    ),
    _case(
        'paramfile-disabled',
        B,
        edit(B, _arg_edit('mode', no_paramfile=True)),
        'model',
        f'{OP} --mode',
    ),
    _case(
        'paramfile-enabled',
        edit(B, _arg_edit('mode', no_paramfile=True)),
        B,
        'model',
        f'{OP} --mode',
    ),
    _case(
        'arg-wire-member-changed',
        B,
        edit(B, _arg_edit('mode', member='Other')),
        'model',
        f'{OP} --mode',
    ),
    _case(
        'paginator-removed',
        _paginated_old(),
        edit(_paginated_old(), _drop_pagination),
        'model',
        OP,
    ),
    _case(
        'arg-hidden',
        B,
        edit(B, _arg_edit('mode', hidden=True)),
        'model',
        f'{OP} --mode',
    ),
    _case(
        'arg-removed',
        base(old=arg('old', hidden=True)),
        B,
        'model',
        f'{OP} --old',
        id='hidden-alias-arg-removed',
    ),
    _case(
        'hidden-arg-added',
        B,
        base(old=arg('old', hidden=True)),
        'model',
        f'{OP} --old',
    ),
    _case(
        'arg-shape-changed',
        B,
        edit(B, _arg_edit('mode', shape='S2')),
        'model',
        f'{OP} --mode',
    ),
    _case(
        'arg-dest-changed',
        B,
        edit(B, _arg_edit('mode', dest='m')),
        'model',
        f'{OP} --mode',
    ),
    _case(
        'arg-class-changed',
        B,
        edit(B, _arg_edit('mode', cls='a.Arg')),
        'model',
        f'{OP} --mode',
    ),
    _case(
        'arg-group-changed',
        B,
        edit(B, _arg_edit('mode', group='g')),
        'model',
        f'{OP} --mode',
    ),
    _case(
        'arg-doc-required-changed',
        B,
        edit(B, _arg_edit('mode', doc_required=True)),
        'model',
        f'{OP} --mode',
    ),
    _case(
        'abbreviation-ambiguous',
        B,
        base(**{'mode-x': arg('mode-x')}),
        'model',
        f'{OP} --mode',
    ),
    _case('arg-added', B, base(extra=arg('extra')), 'model', f'{OP} --extra'),
    _case(
        'arg-became-optional',
        edit(B, _arg_edit('mode', required=True)),
        B,
        'model',
        f'{OP} --mode',
    ),
    _case(
        'arg-unhidden',
        edit(B, _arg_edit('mode', hidden=True)),
        B,
        'model',
        f'{OP} --mode',
    ),
    _case(
        'choice-added',
        edit(B, _arg_edit('mode', choices=['a'])),
        edit(B, _arg_edit('mode', choices=['a', 'b'])),
        'model',
        f'{OP} --mode',
    ),
    _case(
        'choices-relaxed',
        edit(B, _arg_edit('mode', choices=['a'])),
        B,
        'model',
        f'{OP} --mode',
    ),
    _case(
        'shorthand-added',
        B,
        edit(B, _arg_edit('mode', shorthand=True)),
        'model',
        f'{OP} --mode',
    ),
    # -- shapes -----------------------------------------------------------
    _case(
        'input-member-removed',
        *_shapes(
            _shape(members={'A': 'string', 'B': 'string'}),
            _shape(members={'A': 'string'}),
        ),
        'model',
        'svc#Thing.B',
    ),
    _case(
        'input-member-type-changed',
        *_shapes(
            _shape(members={'A': 'string'}), _shape(members={'A': 'integer'})
        ),
        'model',
        'svc#Thing.A',
    ),
    _case(
        'input-member-type-widened',
        *_shapes(
            _shape(members={'A': 'integer'}), _shape(members={'A': 'long'})
        ),
        'model',
        'svc#Thing.A',
    ),
    _case(
        'input-member-type-changed',
        *_shapes(
            {'type': 'list', 'io': 'i', 'member': 'string'},
            {'type': 'list', 'io': 'i', 'member': '@Other'},
        ),
        'model',
        'svc#Thing.<member>',
        id='list-member-type-changed',
    ),
    _case(
        'input-shape-type-changed',
        *_shapes(
            _shape(),
            {'type': 'map', 'io': 'i', 'key': 'string', 'value': 'string'},
        ),
        'model',
        'svc#Thing',
    ),
    _case(
        'input-member-became-required',
        *_shapes(
            _shape(members={'A': 'string'}), _shape(members={'A': 'string!'})
        ),
        'model',
        'svc#Thing.A',
    ),
    _case(
        'input-required-member-added',
        *_shapes(_shape(), _shape(members={'A': 'string!'})),
        'model',
        'svc#Thing.A',
    ),
    _case(
        'shape-flag-changed',
        *_shapes(_shape(), _shape(flags=['document'])),
        'model',
        'svc#Thing',
    ),
    _case(
        'input-enum-value-removed',
        *_shapes(
            {'type': 'string', 'io': 'i', 'enum': ['a', 'b']},
            {'type': 'string', 'io': 'i', 'enum': ['a']},
        ),
        'model',
        'svc#Thing',
    ),
    _case(
        'output-enum-value-removed',
        *_shapes(
            {'type': 'string', 'io': 'o', 'enum': ['a', 'b']},
            {'type': 'string', 'io': 'o', 'enum': ['a']},
        ),
        'model',
        'svc#Thing',
    ),
    _case(
        'output-member-became-optional',
        *_shapes(
            _shape(io='o', members={'A': 'string!'}),
            _shape(io='o', members={'A': 'string'}),
        ),
        'model',
        'svc#Thing.A',
    ),
    _case(
        'shape-flag-changed',
        *_shapes(_shape(io='o'), _shape(io='o', flags=['union'])),
        'model',
        'svc#Thing',
        id='output-shape-flag-changed',
    ),
    _case(
        'shape-member-ref-changed',
        *_shapes(_shape(members={'A': '@X'}), _shape(members={'A': '@Y'})),
        'model',
        'svc#Thing.A',
    ),
    _case(
        'output-member-became-required',
        *_shapes(
            _shape(io='o', members={'A': 'string'}),
            _shape(io='o', members={'A': 'string!'}),
        ),
        'model',
        'svc#Thing.A',
    ),
    _case('shape-removed', *_shapes(_shape(), None), 'model', 'svc#Thing'),
    _case(
        'shape-reachability-changed',
        *_shapes(_shape(io='o'), _shape(io='io')),
        'model',
        'svc#Thing',
    ),
    _case('shape-added', *_shapes(None, _shape()), 'model', 'svc#Thing'),
    _case(
        'input-member-added',
        *_shapes(_shape(), _shape(members={'A': 'string'})),
        'model',
        'svc#Thing.A',
    ),
    _case(
        'input-member-became-optional',
        *_shapes(
            _shape(members={'A': 'string!'}), _shape(members={'A': 'string'})
        ),
        'model',
        'svc#Thing.A',
    ),
    _case(
        'enum-value-added',
        *_shapes(
            {'type': 'string', 'io': 'i', 'enum': ['a']},
            {'type': 'string', 'io': 'i', 'enum': ['a', 'b']},
        ),
        'model',
        'svc#Thing',
    ),
]


def _pag(**entries):
    records = Records()
    records.paginators = dict(entries)
    return records


def _wait(**entries):
    records = Records()
    records.waiters = dict(entries)
    return records


P1 = {
    'input_token': 'NextToken',
    'output_token': 'NextToken',
    'result_key': 'Items',
}
W1 = {'operation': 'Get', 'delay': 5, 'max_attempts': 40, 'acceptors': 'abc'}
CASES += [
    _case(
        'paginator-removed',
        _pag(**{'svc.ListThings': P1}),
        _pag(),
        'model',
        'svc.ListThings',
        id='paginator-removed-table',
    ),
    _case(
        'paginator-added',
        _pag(),
        _pag(**{'svc.ListThings': P1}),
        'model',
        'svc.ListThings',
    ),
    _case(
        'paginator-result-key-added',
        _pag(**{'svc.ListThings': P1}),
        _pag(**{'svc.ListThings': dict(P1, result_key=['Items', 'B'])}),
        'model',
        'svc.ListThings',
    ),
    _case(
        'paginator-result-key-removed',
        _pag(**{'svc.ListThings': dict(P1, result_key=['Items', 'B'])}),
        _pag(**{'svc.ListThings': P1}),
        'model',
        'svc.ListThings',
    ),
    _case(
        'paginator-config-changed',
        _pag(**{'svc.ListThings': P1}),
        _pag(**{'svc.ListThings': dict(P1, limit_key='MaxResults')}),
        'model',
        'svc.ListThings',
    ),
    _case(
        'waiter-config-removed',
        _wait(**{'svc.Ready': W1}),
        _wait(),
        'model',
        'svc.Ready',
    ),
    _case(
        'waiter-config-added',
        _wait(),
        _wait(**{'svc.Ready': W1}),
        'model',
        'svc.Ready',
    ),
    _case(
        'waiter-config-changed',
        _wait(**{'svc.Ready': W1}),
        _wait(**{'svc.Ready': dict(W1, delay=15)}),
        'model',
        'svc.Ready',
    ),
    # -- global inventories -------------------------------------------------
    _case(
        'top-level-removed',
        misc('T', ec2='-'),
        misc('T'),
        'customization',
        'ec2',
    ),
    _case(
        'top-level-added',
        misc('T'),
        misc('T', ec2='-'),
        'customization',
        'ec2',
    ),
    _case(
        'config-var-removed',
        misc('V', x=CHAIN),
        misc('V'),
        'configprovider',
        'x',
    ),
    _case(
        'config-var-added',
        misc('V'),
        misc('V', x=CHAIN),
        'configprovider',
        'x',
    ),
    _case(
        'config-source-removed',
        misc('V', x=CHAIN),
        misc('V', x=CHAIN[1:]),
        'configprovider',
        'x',
    ),
    _case(
        'config-source-added',
        misc('V', x=CHAIN[1:]),
        misc('V', x=CHAIN),
        'configprovider',
        'x',
    ),
    _case(
        'config-precedence-changed',
        misc('V', x=CHAIN),
        misc('V', x=[CHAIN[1], CHAIN[0], CHAIN[2]]),
        'configprovider',
        'x',
    ),
    _case(
        'config-default-changed',
        misc('V', x=CHAIN),
        misc('V', x=CHAIN[:2] + [['default', 'b']]),
        'configprovider',
        'x',
    ),
    _case(
        'config-conversion-changed',
        misc('V', x=CHAIN),
        misc('V', x=CHAIN + [['convert', 'ensure_boolean']]),
        'configprovider',
        'x',
    ),
    _case(
        'config-var-removed',
        misc('V', s3=['section', 's3', {'a': CHAIN}]),
        misc('V', s3=['section', 's3', {}]),
        'configprovider',
        's3.a',
        id='config-section-var-removed',
    ),
    _case(
        'env-var-removed',
        misc('E', AWS_X=['m']),
        misc('E'),
        'configprovider',
        'AWS_X',
    ),
    _case(
        'env-var-added',
        misc('E'),
        misc('E', AWS_X=['m']),
        'configprovider',
        'AWS_X',
    ),
    _case(
        'env-var-readers-changed',
        misc('E', AWS_X=['m']),
        misc('E', AWS_X=['n']),
        'configprovider',
        'AWS_X',
    ),
    _case(
        'config-key-removed',
        misc('K', k={'defaults': [], 'modules': ['m']}),
        misc('K'),
        'configprovider',
        'k',
    ),
    _case(
        'config-key-added',
        misc('K'),
        misc('K', k={'defaults': [], 'modules': ['m']}),
        'configprovider',
        'k',
    ),
    _case(
        'config-key-default-changed',
        misc('K', k={'defaults': ["'a'"], 'modules': ['m']}),
        misc('K', k={'defaults': ["'b'"], 'modules': ['m']}),
        'configprovider',
        'k',
    ),
    _case(
        'config-key-readers-changed',
        misc('K', k={'defaults': [], 'modules': ['m']}),
        misc('K', k={'defaults': [], 'modules': ['n']}),
        'configprovider',
        'k',
    ),
    _case(
        'builtin-default-changed',
        misc('D', t={'max': 10}),
        misc('D', t={'max': 20}),
        'configprovider',
        't.max',
    ),
    _case(
        'exit-code-changed',
        misc('R', A_RC=252),
        misc('R', A_RC=253),
        'cli-core',
        'A_RC',
    ),
    _case(
        'exit-code-removed',
        misc('R', A_RC=252),
        misc('R'),
        'cli-core',
        'A_RC',
    ),
    _case(
        'exit-code-added',
        misc('R'),
        misc('R', A_RC=252),
        'cli-core',
        'A_RC',
    ),
    _case(
        'error-mapping-changed',
        misc('X', cli__H={'order': 0, 'rc': 252, 'exceptions': ['E']}),
        misc('X', cli__H={'order': 0, 'rc': 255, 'exceptions': ['E']}),
        'cli-core',
        'cli/E',
    ),
    _case(
        'error-handler-order-changed',
        misc(
            'X',
            cli__A={'order': 0, 'rc': 1, 'exceptions': ['E']},
            cli__B={'order': 1, 'rc': 2, 'exceptions': ['F']},
        ),
        misc(
            'X',
            cli__A={'order': 1, 'rc': 1, 'exceptions': ['E']},
            cli__B={'order': 0, 'rc': 2, 'exceptions': ['F']},
        ),
        'cli-core',
        'error handlers',
    ),
    _case(
        'error-handler-added',
        misc('X'),
        misc('X', cli__A={'order': 0, 'rc': 1, 'exceptions': ['E']}),
        'cli-core',
        'cli.A',
    ),
    _case(
        'message-template-changed',
        misc('M', m__E__fmt='a {x}'),
        misc('M', m__E__fmt='b {x}'),
        'cli-core',
        'm.E.fmt',
    ),
    _case(
        'message-template-removed',
        misc('M', m__f=['a', 'b']),
        misc('M', m__f=['a']),
        'cli-core',
        'm.f',
    ),
    _case(
        'message-template-added',
        misc('M'),
        misc('M', m__E__fmt='a'),
        'cli-core',
        'm.E.fmt',
    ),
    _case(
        'plugin-event-removed',
        misc('N', **{'before-call.*.*': ['m']}),
        misc('N'),
        'customization',
        'before-call.*.*',
    ),
    _case(
        'plugin-event-added',
        misc('N'),
        misc('N', **{'before-call.*.*': ['m']}),
        'customization',
        'before-call.*.*',
    ),
    _case(
        'plugin-event-emitters-changed',
        misc('N', **{'before-call.*.*': ['m']}),
        misc('N', **{'before-call.*.*': ['n']}),
        'customization',
        'before-call.*.*',
    ),
    _case(
        'plugin-api-changed',
        misc('Y', f='(a)'),
        misc('Y', f='(a, b)'),
        'customization',
        'f',
    ),
    _case(
        'plugin-api-removed',
        misc('Y', f='(a)'),
        misc('Y'),
        'customization',
        'f',
    ),
    _case(
        'plugin-api-added', misc('Y'), misc('Y', f='(a)'), 'customization', 'f'
    ),
    _case(
        'paramfile-prefix-removed',
        misc('F', MAP={'file://': {}, 'fileb://': {}}),
        misc('F', MAP={'file://': {}}),
        'cli-core',
        'fileb://',
    ),
    _case(
        'paramfile-prefix-changed',
        misc('F', MAP={'file://': {'m': 'r'}}),
        misc('F', MAP={'file://': {'m': 'rb'}}),
        'cli-core',
        'file://',
    ),
    _case(
        'paramfile-prefix-added',
        misc('F', MAP={}),
        misc('F', MAP={'s3://': {}}),
        'cli-core',
        's3://',
    ),
    _case(
        'shorthand-grammar-changed',
        misc('H', _A='x'),
        misc('H', _A='y'),
        'cli-core',
        '_A',
    ),
    _case(
        'shorthand-grammar-added',
        misc('H'),
        misc('H', _A='x'),
        'cli-core',
        '_A',
    ),
    _case(
        'legacy-list-case-removed',
        misc('L', a__b__c='Key'),
        misc('L'),
        'cli-core',
        'a.b.c',
    ),
    _case(
        'legacy-list-case-changed',
        misc('L', a__b__c='Key'),
        misc('L', a__b__c='Id'),
        'cli-core',
        'a.b.c',
    ),
    _case(
        'legacy-list-case-added',
        misc('L'),
        misc('L', a__b__c='Key'),
        'cli-core',
        'a.b.c',
    ),
    _case(
        'query-function-removed',
        misc('J', jmespath={'version': '1', 'functions': ['abs', 'avg']}),
        misc('J', jmespath={'version': '1', 'functions': ['abs']}),
        'cli-core',
        'avg',
    ),
    _case(
        'query-function-added',
        misc('J', jmespath={'version': '1', 'functions': ['abs']}),
        misc('J', jmespath={'version': '1', 'functions': ['abs', 'avg']}),
        'cli-core',
        'avg',
    ),
    _case(
        'query-engine-version-changed',
        misc('J', jmespath={'version': '1', 'functions': []}),
        misc('J', jmespath={'version': '2', 'functions': []}),
        'cli-core',
        'jmespath',
    ),
    _case(
        'completer-interface-changed',
        misc('Q', e=['COMP_LINE']),
        misc('Q', e=['COMP_LINE', 'X']),
        'cli-core',
        'e',
    ),
    _case(
        'completer-script-changed',
        misc('Q', **{'s.sha256': 'a'}),
        misc('Q', **{'s.sha256': 'b'}),
        'cli-core',
        's.sha256',
    ),
    _case(
        'abbreviation-disabled',
        misc('B', P={'allow_abbrev': True}),
        misc('B', P={'allow_abbrev': False}),
        'cli-core',
        'P',
    ),
    _case(
        'abbreviation-enabled',
        misc('B', P={'allow_abbrev': False}),
        misc('B', P={'allow_abbrev': True}),
        'cli-core',
        'P',
    ),
    _case(
        'parser-changed',
        misc('B', P={'allow_abbrev': True, 'prefix_chars': '-'}),
        misc('B', P={'allow_abbrev': True, 'prefix_chars': '-+'}),
        'cli-core',
        'P',
    ),
    _case(
        'extraction-error',
        misc('Z'),
        misc('Z', jmespath='boom'),
        'cli-core',
        'jmespath',
    ),
    _case(
        'surface-record-changed',
        misc('O', x=1),
        misc('O', x=2),
        'cli-core',
        'x',
    ),
]


# -- outputs and golden scenarios -------------------------------------------
OUT = {
    'Items': 'list',
    'Items[]': 'structure',
    'Items[].Id': 'string',
    'Items[].Tags{}': 'string',
}


def _out(members):
    records = base()
    records.outputs = {OP: dict(members)}
    return records


GKEY = 's3 ls#objects default'


def _golden(**kw):
    record = {
        'rc': 0,
        'source': 'customization',
        'keys': {},
        'lines': [],
        'problems': [],
    }
    record.update(kw)
    records = Records()
    records.goldens = {GKEY: record}
    return records


CASES += [
    _case(
        'output-member-removed',
        _out(OUT),
        _out({k: v for k, v in OUT.items() if k != 'Items[].Id'}),
        'model',
        f'{OP} => Items[].Id',
    ),
    _case(
        'output-member-removed',
        _out(OUT),
        _out({}),
        'model',
        f'{OP} => Items',
        id='output-subtree-removed-once',
    ),
    _case(
        'output-member-removed',
        _out(OUT),
        _out({'Items': 'list', 'Items[]': '@Item'}),
        'model',
        f'{OP} => Items[].Id',
        id='output-member-now-recursive-ref',
    ),
    _case(
        'output-member-added',
        _out(OUT),
        _out({**OUT, 'Items[].Name': 'string'}),
        'model',
        f'{OP} => Items[].Name',
    ),
    _case(
        'output-member-type-changed',
        _out(OUT),
        _out({**OUT, 'Items[].Id': 'integer'}),
        'model',
        f'{OP} => Items[].Id',
    ),
    _case(
        'golden-exit-code-changed',
        _golden(rc=254),
        _golden(rc=255),
        'customization',
        GKEY,
    ),
    _case(
        'golden-exit-code-changed',
        _golden(rc=0, lines=['<v>']),
        _golden(rc=252),
        'customization',
        GKEY,
        id='golden-now-rejected',
    ),
    _case(
        'golden-newly-supported',
        _golden(rc=252),
        _golden(rc=0, lines=['<v>']),
        'customization',
        GKEY,
    ),
    _case(
        'golden-key-removed',
        _golden(keys={'A': 'string', 'B': 'object', 'B.C': 'string'}),
        _golden(keys={'A': 'string'}),
        'customization',
        f'{GKEY} => B',
    ),
    _case(
        'golden-key-added',
        _golden(keys={'A': 'string'}),
        _golden(keys={'A': 'string', '?X-Amz-Date': 'param'}),
        'customization',
        f'{GKEY} => ?X-Amz-Date',
    ),
    _case(
        'golden-key-type-changed',
        _golden(keys={'A': 'string'}),
        _golden(keys={'A': 'number'}),
        'customization',
        f'{GKEY} => A',
    ),
    _case(
        'golden-column-removed',
        _golden(lines=['<date> <time> <num> <v>', 'PRE <v>']),
        _golden(lines=['<date> <time> <v>', 'PRE <v>']),
        'customization',
        GKEY,
    ),
    _case(
        'golden-column-removed',
        _golden(lines=['NAME : VALUE : TYPE'], source='cli-core'),
        _golden(lines=['NAME : TYPE : VALUE'], source='cli-core'),
        'cli-core',
        GKEY,
        id='golden-columns-reordered',
    ),
    _case(
        'golden-column-added',
        _golden(lines=['<date> <time> <num> <v>']),
        _golden(lines=['<date> <time> <num> <v> <v>']),
        'customization',
        GKEY,
    ),
    _case(
        'golden-line-added',
        _golden(lines=['<v>']),
        _golden(lines=['<v>', 'Total Objects: <num>']),
        'customization',
        GKEY,
    ),
    _case(
        'golden-run-problem',
        _golden(),
        _golden(problems=['traceback']),
        'customization',
        GKEY,
    ),
    _case(
        'golden-missing',
        _golden(),
        Records(),
        'customization',
        GKEY,
    ),
]


def test_every_rule_has_a_case():
    covered = {case.values[0] for case in CASES}
    assert sorted(set(cls.RULES) - covered) == []


@pytest.mark.parametrize('rule,old,new,source,path', CASES)
def test_rule(rule, old, new, source, path):
    findings = cls.classify(old, new)
    hits = [f for f in findings if f.rule == rule]
    assert hits, f'{rule} not reported; got {[f.format() for f in findings]}'
    assert any(f.source == source for f in hits), [f.format() for f in hits]
    if path is not None:
        assert any(f.path == path for f in hits), [f.format() for f in hits]
    severity = cls.RULES[rule][0]
    assert all(f.severity == severity for f in hits)
    if severity != 'BREAKING':
        # A non-breaking change must not also be reported as breaking.
        breaking = [f.format() for f in findings if f.severity == 'BREAKING']
        assert not breaking, breaking
    assert cls.classify(old, copy.deepcopy(old)) == []


def test_hidden_alias_rename_is_not_breaking():
    """ededd6f87 shape: o-tel renamed to otel, the old name kept hidden."""
    old = Records()
    old.commands = {
        'cw': cmd('cw', 'service', service='cloudwatch'),
        'cw get-o-tel': cmd('cw get-o-tel', api='GetOTel'),
    }
    new = copy.deepcopy(old)
    new.commands['cw get-o-tel']['hidden'] = True
    new.commands['cw get-otel'] = cmd('cw get-otel', api='GetOTel')
    findings = cls.classify(old, new)
    rules = sorted((f.severity, f.rule) for f in findings)
    assert rules == [
        ('ADDITIVE', 'command-added'),
        ('INFO', 'command-hidden'),
    ]
    assert not any(f.blocking for f in findings)


def test_service_rename_through_command_table_is_breaking():
    """b005219d9 shape: eventbridgev2 -> eventsv2, no alias left."""
    old, new = Records(), Records()
    old.commands = {
        'eventbridgev2': cmd(
            'eventbridgev2', 'service', service='eventbridgev2'
        )
    }
    new.commands = {
        'eventsv2': cmd('eventsv2', 'service', service='eventbridgev2')
    }
    findings = cls.classify(old, new)
    assert [(f.rule, f.source, f.path) for f in findings] == [
        ('command-renamed', 'customization', 'eventbridgev2')
    ]
    assert findings[0].blocking


def test_removed_service_is_one_finding_not_one_per_shape():
    old = Records()
    old.commands = {
        'gone': cmd('gone', 'service', service='gone'),
        'gone list': cmd('gone list', api='List', paginated=True),
    }
    old.shapes = {('gone', 'ListRequest'): _shape(), ('gone', 'X'): _shape()}
    old.operations = {('gone', 'List'): {'input': 'ListRequest'}}
    old.paginators = {'gone.List': P1}
    findings = cls.classify(old, Records())
    assert [(f.rule, f.path) for f in findings] == [
        ('command-removed', 'gone')
    ]


def test_only_highest_removed_command_is_reported():
    old = Records()
    old.commands = {
        'gone': cmd('gone', 'service', service='gone'),
        'gone a': cmd('gone a', api='A'),
        'gone b': cmd('gone b', api='B'),
    }
    findings = cls.classify(old, Records())
    assert [(f.rule, f.path) for f in findings] == [
        ('command-removed', 'gone')
    ]


def test_std_template_change_reports_every_operation_path():
    old = with_global()
    old.std = {'cli-input-json': arg('cli-input-json', 'customization')}
    new = with_global()
    new.std = {
        'cli-input-json': arg('cli-input-json', 'customization', hidden=True)
    }
    findings = cls.classify(old, new)
    assert [(f.rule, f.path) for f in findings] == [
        ('arg-hidden', '<every operation> --cli-input-json')
    ]


def test_blocking_policy_and_acknowledgements(tmp_path):
    model_break = cls.Finding('arg-removed', 'model', 'svc op --a')
    custom_break = cls.Finding('arg-removed', 'customization', 's3 cp --b')
    note = cls.Finding('arg-hidden', 'customization', 's3 cp --c')
    # Model-sourced breaks block too: they break scripts just the same.
    assert model_break.blocking
    assert custom_break.blocking
    assert not note.blocking
    ack_file = tmp_path / 'acks.txt'
    ack_file.write_text(
        '# comment\n\narg-removed | s3 cp --* | #123 removed on purpose\n'
    )
    acks = cls.load_acks(ack_file)
    marked = cls.acknowledge([model_break, custom_break, note], acks)
    assert [f.acknowledged for f in marked] == [False, True, False]
    assert [f.blocking for f in marked] == [True, False, False]
    assert '[acknowledged]' in marked[1].format()


@pytest.mark.parametrize(
    'line',
    [
        'arg-removed | path',
        'no-such-rule | p | reason',
        'arg-added | p | additions need no acknowledgement',
        'arg-removed |  | reason',
    ],
)
def test_bad_acknowledgement_lines_are_rejected(tmp_path, line):
    ack_file = tmp_path / 'acks.txt'
    ack_file.write_text(line + '\n')
    with pytest.raises(cls.AckError):
        cls.load_acks(ack_file)


def test_summary_groups_by_severity_and_source():
    findings = [
        cls.Finding('arg-removed', 'model', 'a --x'),
        cls.Finding('arg-removed', 'customization', 'b --y'),
        cls.Finding('arg-added', 'model', 'a --z'),
    ]
    text = cls.summarize(findings)
    assert 'BREAKING      2  (customization 1, model 1)' in text
    assert 'ADDITIVE      1  (model 1)' in text
    assert 'blocking (BREAKING, not acknowledged): 2' in text
    order = [line.split()[0] for line in text.splitlines()[-3:]]
    assert order == ['BREAKING', 'BREAKING', 'ADDITIVE']


def test_unknown_rule_is_a_programming_error():
    with pytest.raises(KeyError):
        cls._Out().add('not-a-rule', 'model', 'x')


# -- the policy, stated once ---------------------------------------------------
POLICY = [
    # (description, old, new, expected severity of the rule, rule)
    (
        'input removal is breaking',
        base(extra=arg('extra')),
        B,
        'BREAKING',
        'arg-removed',
    ),
    (
        'addition is not breaking',
        B,
        base(extra=arg('extra')),
        'ADDITIVE',
        'arg-added',
    ),
    (
        'message change is not breaking',
        misc('M', m__E__fmt='a {x}'),
        misc('M', m__E__fmt='b {x}'),
        'INFO',
        'message-template-changed',
    ),
    (
        'exit code change is breaking',
        misc('R', A_RC=254),
        misc('R', A_RC=255),
        'BREAKING',
        'exit-code-changed',
    ),
    (
        'output key removal is breaking',
        _out(OUT),
        _out({k: v for k, v in OUT.items() if k != 'Items[].Id'}),
        'BREAKING',
        'output-member-removed',
    ),
    (
        'printed key removal is breaking',
        _golden(keys={'A': 'string', 'B': 'string'}),
        _golden(keys={'A': 'string'}),
        'BREAKING',
        'golden-key-removed',
    ),
    (
        'a new required argument is breaking',
        B,
        edit(
            B,
            lambda r: r.args.__setitem__(
                (OP, 'force'), arg('force', required=True)
            ),
        ),
        'BREAKING',
        'new-required-arg',
    ),
    (
        'an argument becoming required is breaking',
        B,
        edit(B, _arg_edit('mode', required=True)),
        'BREAKING',
        'arg-became-required',
    ),
    (
        'choice removal is breaking',
        edit(B, _arg_edit('mode', choices=['a', 'b'])),
        edit(B, _arg_edit('mode', choices=['a'])),
        'BREAKING',
        'choice-removed',
    ),
    (
        'env var removal is breaking',
        misc('E', AWS_X=['m']),
        misc('E'),
        'BREAKING',
        'env-var-removed',
    ),
    (
        'help/default text is not breaking',
        B,
        edit(B, _arg_edit('mode', default='x')),
        'INFO',
        'default-changed',
    ),
]


@pytest.mark.parametrize(
    'old,new,severity,rule',
    [pytest.param(*p[1:], id=p[0]) for p in POLICY],
)
def test_policy(old, new, severity, rule):
    findings = cls.classify(old, new)
    assert [f.rule for f in findings if f.rule == rule], findings
    assert cls.RULES[rule][0] == severity
    assert any(f.blocking for f in findings) == (severity == 'BREAKING')


def test_removed_command_outputs_are_not_repeated():
    old = _out(OUT)
    new = edit(old, _remove_op_and_model)
    new.outputs.clear()
    rules = [f.rule for f in cls.classify(old, new)]
    assert 'output-member-removed' not in rules
    assert 'command-removed' in rules


def test_rc_change_suppresses_the_output_diff_of_that_run():
    findings = cls.classify(
        _golden(rc=0, keys={'A': 'string'}), _golden(rc=255)
    )
    assert [f.rule for f in findings] == ['golden-exit-code-changed']


@pytest.mark.parametrize(
    'old,new,narrowed',
    [
        (None, '*', False),
        (None, '+', False),
        ('?', '*', False),
        ('*', '+', True),
        ('*', None, True),
        ('+', None, True),
        (None, '?', False),
        ('?', None, True),
        (1, 2, True),
        ('x', '*', True),
    ],
)
def test_nargs_narrowing(old, new, narrowed):
    assert cls.nargs_narrowed(old, new) is narrowed


@pytest.mark.parametrize(
    'old,new,widens',
    [
        ('integer', 'long', True),
        ('integer', 'string', True),
        ('timestamp', 'string', True),
        ('string', 'integer', False),
        ('long', 'integer', False),
        ('list', 'string', False),
        ('boolean', 'string', False),
    ],
)
def test_type_widening(old, new, widens):
    assert cls.type_widens(old, new) is widens
