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
"""Breaking-change classifier for two generated public surfaces.

``classify(old, new)`` compares two :class:`~tests.surface.surface.Records`
and returns findings, each with a fixed severity per rule (``RULES``) and
a source.

Severities:

* ``BREAKING``: something a customer relied on is gone.  That is the
  removal of an *input* (a command, an argument or alias, an accepted
  choice or enum value, a positional, a global option, an environment
  variable or config key that is read, an accepted input form such as
  shorthand or a ``file://`` prefix; an argument that becomes required
  or a type change that rejects previously accepted values counts as a
  removal), the removal of an *output* (a member of an operation's
  output, a key or column a customization prints, a paginator result
  key), or a change of *exit code* (an ``*_RC`` constant, the code an
  exception class maps to, the code a golden scenario exits with).
* ``ADDITIVE``: something new (never breaking).
* ``INFO``: everything else that changed, including every message,
  help and description text change.

Sources: ``model`` (botocore data), ``customization`` (hand-written
command code), ``cli.json`` (global options), ``configprovider`` (config
chains, env vars, config keys, built-in defaults), ``cli-core`` (exit
codes, error handlers, formatters, parsers, paramfile/shorthand grammar,
messages).  Model-sourced breaks are BREAKING too (an upstream output
member removal breaks scripts just the same); they are only attributed.

Gate (``blocking``): every BREAKING finding not acknowledged in
``tests/surface/acknowledged_breaks.txt`` (``rule | path pattern |
reason``) fails ``scripts/surface/compare.py``.
"""

from __future__ import annotations

import collections
import fnmatch
import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from tests.surface.surface import (
    ACK_FILE,
    PAGINATE_STD,
    Records,
    camel,
)

SEVERITIES = ('BREAKING', 'ADDITIVE', 'INFO')
SOURCES = ('model', 'customization', 'cli.json', 'configprovider', 'cli-core')
_B, _A, _I = SEVERITIES

#: rule -> (severity, meaning).  Every rule has a unit test.
RULES: dict[str, tuple[str, str]] = {
    # -- input: command tree ---------------------------------------------
    'command-removed': (_B, 'a command (or hidden alias) no longer exists'),
    'command-renamed': (_B, 'a command moved to a new name, no alias'),
    'top-level-removed': (_B, 'a top-level command is gone'),
    'command-added': (_A, 'a new command'),
    'top-level-added': (_A, 'a new top-level command'),
    'command-unhidden': (_A, 'a hidden command became visible'),
    'command-hidden': (_I, 'a command became hidden (still accepted)'),
    'operation-deprecated': (_I, 'the model deprecated an operation'),
    'operation-undeprecated': (_I, 'an operation is no longer deprecated'),
    'command-api-changed': (_I, 'the same command calls another API'),
    'command-kind-changed': (_I, 'service/operation/custom kind changed'),
    'command-class-changed': (_I, 'the implementing class changed'),
    'command-streaming-changed': (_I, 'streaming input/output changed'),
    # -- input: arguments (commands, global options, per-op std args) ----
    'arg-removed': (_B, 'an argument (or hidden alias) no longer exists'),
    'arg-renamed': (_B, 'an argument moved to a new flag, no alias'),
    'new-required-arg': (_B, 'a new argument is required'),
    'arg-became-required': (_B, 'an optional argument became required'),
    'arg-type-changed': (_B, 'the type changed and rejects old values'),
    'arg-nargs-narrowed': (_B, 'fewer value counts are accepted'),
    'arg-positional-changed': (_B, 'positional <-> option'),
    'arg-action-changed': (_B, 'argparse action changed'),
    'choice-removed': (_B, 'a value of an enforced choice list is gone'),
    'choices-restricted': (_B, 'a free-form argument now has choices'),
    'shorthand-dropped': (_B, 'shorthand syntax no longer accepted'),
    'paramfile-disabled': (_B, 'file:// values are no longer expanded'),
    'paginator-removed': (_B, 'auto-pagination and its args are gone'),
    'arg-added': (_A, 'a new optional argument'),
    'hidden-arg-added': (_A, 'a new hidden argument'),
    'arg-became-optional': (_A, 'a required argument became optional'),
    'arg-unhidden': (_A, 'a hidden argument became visible'),
    'choice-added': (_A, 'a new value in an enforced choice list'),
    'choices-relaxed': (_A, 'an argument no longer restricts choices'),
    'shorthand-added': (_A, 'shorthand syntax now accepted'),
    'arg-type-widened': (_I, 'the type changed and accepts old values'),
    'arg-nargs-widened': (_I, 'more value counts are accepted'),
    'paramfile-enabled': (_I, 'file:// values are now expanded'),
    'default-changed': (_I, 'the default value changed'),
    'arg-hidden': (_I, 'an argument became hidden (still accepted)'),
    'arg-wire-member-changed': (_I, 'the argument fills another member'),
    'arg-shape-changed': (_I, 'the model shape name behind it changed'),
    'arg-dest-changed': (_I, 'parsed_args attribute name changed'),
    'arg-class-changed': (_I, 'the argument class changed'),
    'arg-group-changed': (_I, 'argument group changed'),
    'arg-doc-required-changed': (_I, 'documented-as-required changed'),
    'abbreviation-ambiguous': (
        _I,
        'a new argument makes a prefix abbreviation ambiguous',
    ),
    # -- input: nested model input members -------------------------------
    'input-member-removed': (_B, 'a nested input member is gone'),
    'input-member-type-changed': (_B, 'an input member rejects old values'),
    'input-shape-type-changed': (_B, 'an input shape changed type'),
    'input-member-became-required': (_B, 'an input member is required'),
    'input-required-member-added': (_B, 'a new required input member'),
    'input-enum-value-removed': (_B, 'an accepted input enum value is gone'),
    'input-member-added': (_A, 'a new optional input member'),
    'input-member-became-optional': (_A, 'an input member is optional'),
    'enum-value-added': (_A, 'a new model enum value'),
    'shape-added': (_A, 'a new shape'),
    'input-member-type-widened': (_I, 'an input member accepts old values'),
    'output-enum-value-removed': (_I, 'an output-only enum value is gone'),
    'output-member-became-optional': (_I, 'an output member may be absent'),
    'output-member-became-required': (_I, 'an output member is required'),
    'shape-flag-changed': (_I, 'document/union/streaming changed'),
    'shape-member-ref-changed': (_I, 'a member points at a renamed shape'),
    'shape-removed': (_I, 'a shape is no longer reachable'),
    'shape-reachability-changed': (_I, 'input/output reachability changed'),
    # -- output -----------------------------------------------------------
    'output-member-removed': (_B, "a member of a command's output is gone"),
    'paginator-result-key-removed': (_B, 'a paginated result key is gone'),
    'output-member-added': (_A, "a new member of a command's output"),
    'paginator-result-key-added': (_A, 'a new paginated result key'),
    'paginator-added': (_A, 'auto-pagination added'),
    'waiter-config-added': (_A, 'a new waiter config'),
    'output-member-type-changed': (_I, 'an output member changed type'),
    'paginator-config-changed': (_I, 'tokens/limit key changed'),
    'waiter-config-changed': (_I, 'waiter delay/attempts/acceptors'),
    'waiter-config-removed': (_I, 'waiter config gone (see command tree)'),
    # -- golden output scenarios (goldens.py) ----------------------------
    'golden-exit-code-changed': (_B, 'a scenario exits with another code'),
    'golden-key-removed': (_B, 'a printed JSON/YAML key or URL param is gone'),
    'golden-column-removed': (_B, 'a printed line lost or moved a column'),
    'golden-newly-supported': (_A, 'a scenario rejected as usage now runs'),
    'golden-key-added': (_A, 'a new printed key'),
    'golden-column-added': (_A, 'a printed line gained trailing columns'),
    'golden-line-added': (_A, 'a new printed line layout'),
    'golden-key-type-changed': (_I, 'a printed key changed JSON type'),
    'golden-run-problem': (_I, 'the scenario hit a traceback/timeout/guard'),
    'golden-missing': (_I, 'the scenario ran on one side only'),
    # -- environment and config ------------------------------------------
    'config-var-removed': (_B, 'a resolved setting is gone'),
    'config-source-removed': (_B, 'an env var/config key stopped working'),
    'env-var-removed': (_B, 'an environment variable is no longer read'),
    'config-key-removed': (_B, 'a config-file key is no longer read'),
    'config-var-added': (_A, 'a new resolved setting'),
    'config-source-added': (_A, 'a new env var/config key for a setting'),
    'env-var-added': (_A, 'a new environment variable is read'),
    'config-key-added': (_A, 'a new config-file key is read'),
    'config-precedence-changed': (_I, 'resolution order changed'),
    'config-default-changed': (_I, 'a setting default changed'),
    'config-conversion-changed': (_I, 'value conversion changed'),
    'env-var-readers-changed': (_I, 'modules reading an env var changed'),
    'config-key-default-changed': (_I, 'a config-file key default changed'),
    'config-key-readers-changed': (_I, 'modules reading a key changed'),
    'builtin-default-changed': (_I, 'a built-in default table changed'),
    # -- exit codes ---------------------------------------------------------
    'exit-code-changed': (_B, 'an exit-code constant changed'),
    'exit-code-removed': (_B, 'an exit-code constant is gone'),
    'error-mapping-changed': (_B, 'an exception maps to another rc'),
    'exit-code-added': (_A, 'a new exit-code constant'),
    'error-handler-added': (_I, 'a new error handler (rc in detail)'),
    'error-handler-order-changed': (_I, 'handler order changed, same map'),
    # -- messages (never breaking) ----------------------------------------
    'message-template-changed': (_I, 'a user-visible message changed'),
    'message-template-removed': (_I, 'a user-visible message is gone'),
    'message-template-added': (_I, 'a new user-visible message'),
    # -- input forms and grammar -------------------------------------------
    'paramfile-prefix-removed': (_B, 'a file:// style prefix is gone'),
    'legacy-list-case-removed': (_B, 'a legacy list shorthand is gone'),
    'query-function-removed': (_B, 'a --query function is gone'),
    'abbreviation-disabled': (_B, 'option abbreviations are rejected'),
    'paramfile-prefix-added': (_A, 'a new paramfile prefix'),
    'legacy-list-case-added': (_A, 'a new legacy list shorthand'),
    'query-function-added': (_A, 'a new --query function'),
    'abbreviation-enabled': (_A, 'option abbreviations are accepted'),
    'paramfile-prefix-changed': (_I, 'a prefix reads files differently'),
    'shorthand-grammar-changed': (_I, 'the shorthand tokenizer changed'),
    'shorthand-grammar-added': (_I, 'a new shorthand grammar constant'),
    'legacy-list-case-changed': (_I, 'a legacy list shorthand changed'),
    'query-engine-version-changed': (_I, 'the JMESPath version changed'),
    'parser-changed': (_I, 'parser settings changed'),
    # -- plugin-facing API (not a customer input/output) -------------------
    'plugin-event-removed': (_I, 'an event plugins hook is gone'),
    'plugin-event-added': (_A, 'a new event'),
    'plugin-event-emitters-changed': (_I, 'modules emitting it changed'),
    'plugin-api-changed': (_I, 'a plugin-facing signature changed'),
    'plugin-api-removed': (_I, 'a plugin-facing API is gone'),
    'plugin-api-added': (_A, 'a new plugin-facing API'),
    'completer-interface-changed': (_I, 'aws_completer contract changed'),
    'completer-script-changed': (_I, 'a shell completion script changed'),
    # -- extraction -----------------------------------------------------------
    'extraction-error': (
        _B,
        'part of the head surface could not be extracted (cannot prove '
        'nothing was removed)',
    ),
    'surface-record-changed': (_I, 'an unclassified record changed'),
}

#: letter -> source attribution of global inventory records.
MISC_SOURCES = {
    'V': 'configprovider',
    'E': 'configprovider',
    'K': 'configprovider',
    'D': 'configprovider',
    'T': 'customization',
    'Y': 'customization',
    'N': 'customization',
}
DEFAULT_MISC_SOURCE = 'cli-core'

#: CLI/model scalar type -> types that accept every value it accepted.
WIDER_TYPES = {
    'integer': {'long', 'float', 'double', 'string'},
    'long': {'float', 'double', 'string'},
    'float': {'double', 'string'},
    'double': {'string'},
    'timestamp': {'string'},
}


def type_widens(old: str, new: str) -> bool:
    return new in WIDER_TYPES.get(old, ())


def _nargs_range(nargs) -> tuple[float, float]:
    if nargs is None:
        return (1, 1)
    if nargs == '?':
        return (0, 1)
    if nargs == '*':
        return (0, math.inf)
    if nargs == '+':
        return (1, math.inf)
    if isinstance(nargs, int):
        return (nargs, nargs)
    return (-1, -1)  # unknown: treat any change as narrowing


def nargs_narrowed(old, new) -> bool:
    lo_old, hi_old = _nargs_range(old)
    lo_new, hi_new = _nargs_range(new)
    if lo_old < 0 or lo_new < 0:
        return True
    return lo_new > lo_old or hi_new < hi_old


@dataclass(frozen=True)
class Finding:
    rule: str
    source: str
    path: str
    detail: str = ''
    acknowledged: bool = False

    @property
    def severity(self) -> str:
        return RULES[self.rule][0]

    @property
    def blocking(self) -> bool:
        return self.severity == 'BREAKING' and not self.acknowledged

    def sort_key(self):
        return (
            SEVERITIES.index(self.severity),
            SOURCES.index(self.source) if self.source in SOURCES else 9,
            self.path,
            self.rule,
            self.detail,
        )

    def format(self) -> str:
        ack = ' [acknowledged]' if self.acknowledged else ''
        text = self.detail.replace('\n', '\\n')
        detail = f' ({text})' if text else ''
        return (
            f'{self.severity:<8} [{self.source}] {self.rule}: '
            f'{self.path}{detail}{ack}'
        )

    def as_dict(self) -> dict:
        return {
            'severity': self.severity,
            'rule': self.rule,
            'source': self.source,
            'path': self.path,
            'detail': self.detail,
            'acknowledged': self.acknowledged,
            'blocking': self.blocking,
        }


class _Out:
    def __init__(self) -> None:
        self.findings: list[Finding] = []

    def add(self, rule: str, source: str, path: str, detail='') -> None:
        if rule not in RULES:
            raise KeyError(f'unknown rule {rule}')
        self.findings.append(Finding(rule, source, path, str(detail)))


def classify(old: Records, new: Records) -> list[Finding]:
    out = _Out()
    _commands(old, new, out)
    _arg_tables(old, new, out)
    _shapes(old, new, out)
    _outputs(old, new, out)
    _paginators(old, new, out)
    _waiters(old, new, out)
    _goldens(old, new, out)
    _misc(old, new, out)
    return sorted(set(out.findings), key=Finding.sort_key)


# -- commands -------------------------------------------------------------
def _cmd_source(records: Records, cmd: Mapping) -> str:
    return 'model' if cmd.get('origin') == 'model' else 'customization'


def _identity(records: Records, cmd: Mapping):
    if cmd['kind'] == 'service':
        return ('service', cmd.get('service'))
    if cmd.get('api'):
        return (cmd['kind'], records.service_of(cmd['path']), cmd['api'])
    if cmd.get('cls'):
        return ('cls', cmd['cls'])
    return None


def _parent(path: str) -> str | None:
    return path.rsplit(' ', 1)[0] if ' ' in path else None


def _model_still_has(records: Records, service: str | None, api: str):
    """True if the (new) model of ``service`` still defines ``api``."""
    return (service, api) in records.operations


def _waiters_gone(old: Records, new: Records, path: str, cmd) -> bool:
    service = old.service_of(path)
    if cmd['kind'] == 'waiter':
        key = f'{service}.{camel(path.rsplit(" ", 1)[-1])}'
        return key in old.waiters and key not in new.waiters
    prefix = f'{service}.'
    had = any(k.startswith(prefix) for k in old.waiters)
    return had and not any(k.startswith(prefix) for k in new.waiters)


def _commands(old: Records, new: Records, out: _Out) -> None:
    removed = sorted(set(old.commands) - set(new.commands))
    added = sorted(set(new.commands) - set(old.commands))
    new_by_identity = collections.defaultdict(list)
    for path in added:
        key = _identity(new, new.commands[path])
        if key is not None:
            new_by_identity[key].append(path)
    renamed_to = set()
    for path in removed:
        if _parent(path) in removed:
            continue  # reported at the highest removed ancestor
        cmd = old.commands[path]
        key = _identity(old, cmd)
        targets = new_by_identity.get(key, []) if key else []
        hidden = 'hidden' if cmd['hidden'] else ''
        if targets and not cmd['hidden']:
            renamed_to.update(targets)
            out.add('command-renamed', 'customization', path, f'-> {targets}')
            continue
        source = _cmd_source(old, cmd)
        if cmd['kind'] in ('wait', 'waiter') and _waiters_gone(
            old, new, path, cmd
        ):
            source = 'model'  # the waiters-2.json entries went away
        if (
            source == 'model'
            and cmd.get('api')
            and cmd['kind'] == 'operation'
            and _model_still_has(new, old.service_of(path), cmd['api'])
        ):
            source = 'customization'  # the model still has it
        detail = ' '.join(x for x in (cmd.get('api') or '', hidden) if x)
        out.add('command-removed', source, path, detail)
    for path in added:
        if _parent(path) in added or path in renamed_to:
            continue
        cmd = new.commands[path]
        detail = 'hidden' if cmd['hidden'] else (cmd.get('api') or '')
        out.add('command-added', _cmd_source(new, cmd), path, detail)
    for path in sorted(set(old.commands) & set(new.commands)):
        before, after = old.commands[path], new.commands[path]
        source = _cmd_source(new, after)
        if not before['hidden'] and after['hidden']:
            hidden_by = 'model' if after['deprecated'] else 'customization'
            out.add('command-hidden', hidden_by, path)
        if before['hidden'] and not after['hidden']:
            out.add('command-unhidden', source, path)
        if not before['deprecated'] and after['deprecated']:
            out.add('operation-deprecated', 'model', path)
        if before['deprecated'] and not after['deprecated']:
            out.add('operation-undeprecated', 'model', path)
        if before['kind'] != after['kind']:
            out.add(
                'command-kind-changed',
                source,
                path,
                f'{before["kind"]} -> {after["kind"]}',
            )
        if before.get('api') and after.get('api') not in (
            None,
            before['api'],
        ):
            out.add(
                'command-api-changed',
                source,
                path,
                f'{before.get("api")} -> {after.get("api")}',
            )
        if before.get('cls') != after.get('cls'):
            out.add('command-class-changed', source, path)
        if before.get('streaming') != after.get('streaming'):
            out.add('command-streaming-changed', 'model', path)


# -- arguments ------------------------------------------------------------
def _arg_label(path: str, name: str) -> str:
    return f'{path} --{name}' if path else f'aws --{name}'


def _arg_tables(old: Records, new: Records, out: _Out) -> None:
    old_by_cmd = collections.defaultdict(dict)
    new_by_cmd = collections.defaultdict(dict)
    for (path, name), arg in old.args.items():
        old_by_cmd[path][name] = arg
    for (path, name), arg in new.args.items():
        new_by_cmd[path][name] = arg
    for path in sorted(set(old.commands) & set(new.commands)):
        before_cmd, after_cmd = old.commands[path], new.commands[path]
        folded = set()
        if before_cmd.get('paginated') and not after_cmd.get('paginated'):
            gone = PAGINATE_STD & set(old_by_cmd[path])
            gone -= set(new_by_cmd[path])
            if gone:
                folded = gone
                out.add(
                    'paginator-removed',
                    'model',
                    path,
                    'drops ' + ', '.join(f'--{n}' for n in sorted(gone)),
                )
        compare_args(
            path,
            old_by_cmd[path],
            new_by_cmd[path],
            out,
            skip=folded,
            input_members=_input_members(new, path),
        )
    if old.has_global and new.has_global:
        compare_args('', old.globals, new.globals, out)
        # Templates only: a template disappears when no command uses it,
        # which the commands' own argument diffs already report.
        common = set(old.std) & set(new.std)
        compare_args(
            '<every operation>',
            {k: old.std[k] for k in common},
            {k: new.std[k] for k in common},
            out,
        )


def _input_members(records: Records, path: str) -> set[str] | None:
    """Members of the (new) input shape behind ``path``, if known."""
    cmd = records.commands.get(path)
    if not cmd or not cmd.get('api'):
        return None
    service = records.service_of(path)
    operation = records.operations.get((service, cmd['api']))
    if not operation or not operation.get('input'):
        return None
    entry = records.shapes.get((service, operation['input']))
    return set(entry.get('members', {})) if entry is not None else None


def compare_args(
    path: str,
    old_args: Mapping[str, Mapping],
    new_args: Mapping[str, Mapping],
    out: _Out,
    *,
    skip: Iterable[str] = (),
    input_members: set[str] | None = None,
) -> None:
    skip = set(skip)
    removed = sorted(set(old_args) - set(new_args) - skip)
    added = sorted(set(new_args) - set(old_args))
    for name in removed:
        arg = old_args[name]
        label = _arg_label(path, name)
        source = arg['source']
        member = arg.get('member')
        renamed = [
            n for n in added if member and new_args[n].get('member') == member
        ]
        if renamed and not arg['hidden']:
            out.add('arg-renamed', source, label, f'-> --{renamed[0]}')
            continue
        if (
            source == 'model'
            and input_members is not None
            and member in input_members
        ):
            source = 'customization'  # the model member is still there
        out.add(
            'arg-removed', source, label, 'hidden' if arg['hidden'] else ''
        )
    for name in added:
        arg = new_args[name]
        label = _arg_label(path, name)
        if arg['required'] and not arg['hidden']:
            out.add('new-required-arg', arg['source'], label)
        elif arg['hidden']:
            out.add('hidden-arg-added', arg['source'], label)
        else:
            out.add('arg-added', arg['source'], label)
    for name in sorted(set(old_args) & set(new_args)):
        _compare_arg(
            _arg_label(path, name), old_args[name], new_args[name], out
        )
    _abbreviations(path, old_args, new_args, out)


def _compare_arg(label: str, x: Mapping, y: Mapping, out: _Out) -> None:
    src = y['source']

    def changed(key):
        return x.get(key) != y.get(key)

    def detail(key):
        return f'{x.get(key)!r} -> {y.get(key)!r}'

    if not x['required'] and y['required']:
        out.add('arg-became-required', src, label)
    if x['required'] and not y['required']:
        out.add('arg-became-optional', src, label)
    if changed('type'):
        rule = (
            'arg-type-widened'
            if type_widens(x['type'], y['type'])
            else 'arg-type-changed'
        )
        out.add(rule, src, label, detail('type'))
    if changed('nargs'):
        rule = (
            'arg-nargs-narrowed'
            if nargs_narrowed(x.get('nargs'), y.get('nargs'))
            else 'arg-nargs-widened'
        )
        out.add(rule, src, label, detail('nargs'))
    if changed('positional'):
        out.add('arg-positional-changed', src, label)
    if changed('action'):
        out.add('arg-action-changed', src, label, detail('action'))
    old_choices, new_choices = x.get('choices'), y.get('choices')
    if old_choices and new_choices:
        gone = sorted(set(old_choices) - set(new_choices))
        extra = sorted(set(new_choices) - set(old_choices))
        if gone:
            out.add('choice-removed', src, label, gone)
        if extra:
            out.add('choice-added', src, label, extra)
    elif new_choices and not old_choices:
        out.add('choices-restricted', src, label, new_choices)
    elif old_choices and not new_choices:
        out.add('choices-relaxed', src, label)
    if changed('default'):
        out.add('default-changed', src, label, detail('default'))
    if x['shorthand'] and not y['shorthand']:
        out.add('shorthand-dropped', src, label)
    if not x['shorthand'] and y['shorthand']:
        out.add('shorthand-added', src, label)
    if not x['no_paramfile'] and y['no_paramfile']:
        out.add('paramfile-disabled', src, label)
    if x['no_paramfile'] and not y['no_paramfile']:
        out.add('paramfile-enabled', src, label)
    if not x['hidden'] and y['hidden']:
        out.add('arg-hidden', src, label)
    if x['hidden'] and not y['hidden']:
        out.add('arg-unhidden', src, label)
    if x.get('member') and y.get('member') and changed('member'):
        out.add('arg-wire-member-changed', src, label, detail('member'))
    if changed('shape'):
        out.add('arg-shape-changed', src, label, detail('shape'))
    if changed('dest'):
        out.add('arg-dest-changed', src, label, detail('dest'))
    if changed('cls') or changed('source'):
        out.add('arg-class-changed', src, label, detail('cls'))
    if changed('group'):
        out.add('arg-group-changed', src, label, detail('group'))
    if changed('doc_required'):
        out.add('arg-doc-required-changed', src, label)


def _common_prefix(a: str, b: str) -> int:
    length = 0
    for left, right in zip(a, b):
        if left != right:
            break
        length += 1
    return length


def _unique_from(name: str, others: Iterable[str]) -> int:
    """Shortest accepted abbreviation length of ``--name``."""
    longest = max((_common_prefix(name, o) for o in others), default=0)
    return min(len(name), longest + 1)


def _abbreviations(path, old_args, new_args, out) -> None:
    added = set(new_args) - set(old_args)
    if not added:
        return
    options_old = [n for n, a in old_args.items() if not a['positional']]
    options_new = [n for n, a in new_args.items() if not a['positional']]
    for name in sorted(set(options_old) & set(options_new)):
        before = _unique_from(name, [o for o in options_old if o != name])
        after = _unique_from(name, [o for o in options_new if o != name])
        if after > before:
            culprits = sorted(
                o for o in added if _common_prefix(name, o) >= before
            )
            out.add(
                'abbreviation-ambiguous',
                new_args[name]['source'],
                _arg_label(path, name),
                f'--{name[:before]}..--{name[: after - 1]} now ambiguous '
                f'with {", ".join("--" + c for c in culprits)}',
            )


# -- model input shapes ---------------------------------------------------
def _is_ref(token: str) -> bool:
    return token.startswith('@')


def _strip(token: str) -> tuple[str, bool]:
    required = token.endswith('!')
    return token.rstrip('!'), required


def _shapes(old: Records, new: Records, out: _Out) -> None:
    # A whole service appearing or disappearing is one command finding,
    # not one per shape.
    old_services = {service for service, _ in old.shapes}
    new_services = {service for service, _ in new.shapes}
    for key in sorted(set(old.shapes) - set(new.shapes)):
        if key[0] in new_services:
            out.add('shape-removed', 'model', '#'.join(key))
    for key in sorted(set(new.shapes) - set(old.shapes)):
        if key[0] in old_services:
            out.add('shape-added', 'model', '#'.join(key))
    for key in sorted(set(old.shapes) & set(new.shapes)):
        _compare_shape('#'.join(key), old.shapes[key], new.shapes[key], out)


def _compare_shape(label: str, x: Mapping, y: Mapping, out: _Out) -> None:
    """Input-side rules (output members are compared per command, from
    the flattened ``O`` records)."""
    is_input = 'i' in x['io'] and 'i' in y['io']
    if x['type'] != y['type']:
        rule = 'input-shape-type-changed' if is_input else 'shape-flag-changed'
        out.add(rule, 'model', label, f'{x["type"]} -> {y["type"]}')
        return
    if x['io'] != y['io']:
        out.add(
            'shape-reachability-changed',
            'model',
            label,
            f'{x["io"]} -> {y["io"]}',
        )
    if set(x.get('flags', ())) != set(y.get('flags', ())):
        out.add(
            'shape-flag-changed',
            'model',
            label,
            f'{x.get("flags", [])} -> {y.get("flags", [])}',
        )
    old_enum, new_enum = set(x.get('enum', ())), set(y.get('enum', ()))
    if old_enum - new_enum:
        rule = (
            'input-enum-value-removed'
            if is_input
            else 'output-enum-value-removed'
        )
        out.add(rule, 'model', label, sorted(old_enum - new_enum)[:10])
    if new_enum - old_enum and old_enum:
        out.add(
            'enum-value-added',
            'model',
            label,
            sorted(new_enum - old_enum)[:10],
        )
    slots_old = dict(x.get('members', {}))
    slots_new = dict(y.get('members', {}))
    for slot in ('member', 'key', 'value'):
        if slot in x:
            slots_old[f'<{slot}>'] = x[slot]
        if slot in y:
            slots_new[f'<{slot}>'] = y[slot]
    if is_input:
        for member in sorted(set(slots_old) - set(slots_new)):
            out.add('input-member-removed', 'model', f'{label}.{member}')
    for member in sorted(set(slots_new) - set(slots_old)):
        _, required = _strip(slots_new[member])
        if 'i' not in y['io']:
            continue
        rule = (
            'input-required-member-added' if required else 'input-member-added'
        )
        out.add(rule, 'model', f'{label}.{member}')
    for member in sorted(set(slots_old) & set(slots_new)):
        before, req_before = _strip(slots_old[member])
        after, req_after = _strip(slots_new[member])
        where = f'{label}.{member}'
        if before != after:
            if _is_ref(before) and _is_ref(after):
                rule = 'shape-member-ref-changed'
            elif not is_input:
                rule = None  # reported on the flattened output records
            elif type_widens(before.split('~')[0], after.split('~')[0]):
                rule = 'input-member-type-widened'
            else:
                rule = 'input-member-type-changed'
            if rule:
                out.add(rule, 'model', where, f'{before} -> {after}')
        if not req_before and req_after:
            rule = (
                'input-member-became-required'
                if is_input
                else 'output-member-became-required'
            )
            out.add(rule, 'model', where)
        if req_before and not req_after:
            rule = (
                'input-member-became-optional'
                if 'i' in y['io']
                else 'output-member-became-optional'
            )
            out.add(rule, 'model', where)


# -- outputs ----------------------------------------------------------------
def _outputs(old: Records, new: Records, out: _Out) -> None:
    """Flattened output members, per command.  A removed command is one
    ``command-removed`` finding, not one per member."""
    for path in sorted(set(old.outputs) | set(new.outputs)):
        if path not in new.commands or path not in old.commands:
            continue
        before = old.outputs.get(path, {})
        after = new.outputs.get(path, {})
        if before == after:
            continue
        gone = set(before) - set(after)
        for member in sorted(gone):
            parent = _member_parent(member)
            if parent in gone:
                continue  # reported at the highest removed member
            out.add(
                'output-member-removed',
                'model',
                f'{path} => {member}',
                before[member],
            )
        extra = set(after) - set(before)
        for member in sorted(extra):
            if _member_parent(member) in extra:
                continue
            out.add(
                'output-member-added',
                'model',
                f'{path} => {member}',
                after[member],
            )
        for member in sorted(set(before) & set(after)):
            if before[member] != after[member]:
                out.add(
                    'output-member-type-changed',
                    'model',
                    f'{path} => {member}',
                    f'{before[member]} -> {after[member]}',
                )


def _member_parent(member: str) -> str | None:
    """``A[].B`` -> ``A[]``; ``A[]`` -> ``A``; ``A{}`` -> ``A``."""
    if member.endswith(('[]', '{}')):
        return member[:-2] or None
    if '.' in member:
        return member.rsplit('.', 1)[0]
    return None


def _op_command(records: Records, key: str) -> str | None:
    service, _, api = key.partition('.')
    for path, cmd in records.commands.items():
        if (
            cmd.get('api') == api
            and cmd['kind'] == 'operation'
            and records.service_of(path) == service
        ):
            return path
    return None


def _result_keys(entry: Mapping) -> list[str]:
    value = entry.get('result_key')
    if value is None:
        return []
    return [value] if isinstance(value, str) else list(value)


def _paginators(old: Records, new: Records, out: _Out) -> None:
    for key in sorted(set(old.paginators) - set(new.paginators)):
        if _op_command(old, key) is not None:
            # Reported by the command: paginator-removed when it stays,
            # command-removed when it is gone too.
            continue
        out.add('paginator-removed', 'model', key)
    for key in sorted(set(new.paginators) - set(old.paginators)):
        out.add('paginator-added', 'model', key)
    for key in sorted(set(old.paginators) & set(new.paginators)):
        x, y = old.paginators[key], new.paginators[key]
        old_keys, new_keys = _result_keys(x), _result_keys(y)
        for name in [k for k in old_keys if k not in new_keys]:
            out.add('paginator-result-key-removed', 'model', key, name)
        for name in [k for k in new_keys if k not in old_keys]:
            out.add('paginator-result-key-added', 'model', key, name)
        rest_x = {k: v for k, v in x.items() if k != 'result_key'}
        rest_y = {k: v for k, v in y.items() if k != 'result_key'}
        if rest_x != rest_y:
            out.add('paginator-config-changed', 'model', key)


def _waiters(old: Records, new: Records, out: _Out) -> None:
    for key in sorted(set(old.waiters) - set(new.waiters)):
        out.add('waiter-config-removed', 'model', key)
    for key in sorted(set(new.waiters) - set(old.waiters)):
        out.add('waiter-config-added', 'model', key)
    for key in sorted(set(old.waiters) & set(new.waiters)):
        if old.waiters[key] != new.waiters[key]:
            out.add('waiter-config-changed', 'model', key)


# -- golden output scenarios ------------------------------------------------
#: Usage error (argparse / unknown command): the scenario's input did not
#: exist yet on the old side.
USAGE_RC = 252


def _goldens(old: Records, new: Records, out: _Out) -> None:
    for key in sorted(set(old.goldens) | set(new.goldens)):
        x, y = old.goldens.get(key), new.goldens.get(key)
        source = (y or x)['source']
        if x is None or y is None:
            side = 'head' if x is None else 'base'
            out.add('golden-missing', source, key, f'only on {side}')
            continue
        for problem in sorted(set(y['problems']) - set(x['problems'])):
            out.add('golden-run-problem', source, key, problem)
        if x['rc'] != y['rc']:
            if x['rc'] == USAGE_RC and y['rc'] == 0:
                out.add('golden-newly-supported', source, key)
            else:
                out.add(
                    'golden-exit-code-changed',
                    source,
                    key,
                    f'{x["rc"]} -> {y["rc"]}',
                )
            continue  # the rc finding explains the rest of the output
        _golden_keys(key, source, x['keys'], y['keys'], out)
        _golden_lines(key, source, x['lines'], y['lines'], out)


def _golden_keys(key, source, before, after, out) -> None:
    gone = set(before) - set(after)
    for path in sorted(gone):
        if _member_parent(path) not in gone:
            out.add('golden-key-removed', source, f'{key} => {path}')
    extra = set(after) - set(before)
    for path in sorted(extra):
        if _member_parent(path) not in extra:
            out.add('golden-key-added', source, f'{key} => {path}')
    for path in sorted(set(before) & set(after)):
        if before[path] != after[path]:
            out.add(
                'golden-key-type-changed',
                source,
                f'{key} => {path}',
                f'{before[path]} -> {after[path]}',
            )


def _golden_lines(key, source, before, after, out) -> None:
    old_set, new_set = set(before), set(after)
    extended = set()
    for line in sorted(old_set - new_set):
        longer = sorted(n for n in new_set if n.startswith(line + ' '))
        if longer:
            extended.update(longer)
            out.add(
                'golden-column-added',
                source,
                key,
                f'{line!r} -> {longer[0]!r}',
            )
        else:
            out.add('golden-column-removed', source, key, repr(line))
    for line in sorted(new_set - old_set - extended):
        out.add('golden-line-added', source, key, repr(line))


# -- global inventories ---------------------------------------------------
def _misc(old: Records, new: Records, out: _Out) -> None:
    keys = set(old.misc) | set(new.misc)
    by_letter = collections.defaultdict(set)
    for letter, key in keys:
        by_letter[letter].add(key)
    for letter in sorted(by_letter):
        handler = _MISC_HANDLERS.get(letter, _misc_generic)
        source = MISC_SOURCES.get(letter, DEFAULT_MISC_SOURCE)
        old_part = {
            k: v for (kind, k), v in old.misc.items() if kind == letter
        }
        new_part = {
            k: v for (kind, k), v in new.misc.items() if kind == letter
        }
        handler(old_part, new_part, out, source, old, new)


def _set_rules(
    old, new, out, source, removed, added, changed=None, readers=None
):
    for key in sorted(set(old) - set(new)):
        out.add(removed, source, key)
    for key in sorted(set(new) - set(old)):
        out.add(added, source, key)
    for key in sorted(set(old) & set(new)):
        if old[key] != new[key]:
            detail = f'{old[key]!r} -> {new[key]!r}' if changed else ''
            out.add(changed or readers, source, key, detail)


def _misc_generic(old, new, out, source, *_):
    for key in sorted(set(old) | set(new)):
        if old.get(key) != new.get(key):
            out.add('surface-record-changed', source, key)


def _misc_top(old, new, out, source, old_records, new_records):
    for key in sorted(set(old) - set(new)):
        if key not in old_records.commands:
            out.add('top-level-removed', source, key)
    for key in sorted(set(new) - set(old)):
        if key not in new_records.commands:
            out.add('top-level-added', source, key)


def _misc_config_chains(old, new, out, source, *_):
    for key in sorted(set(old) - set(new)):
        out.add('config-var-removed', source, key)
    for key in sorted(set(new) - set(old)):
        out.add('config-var-added', source, key)
    for key in sorted(set(old) & set(new)):
        x, y = old[key], new[key]
        if x == y:
            continue
        if x and x[0] == 'section' or y and y[0] == 'section':
            _section(key, x, y, out, source)
            continue
        _chain(key, x, y, out, source)


def _section(key, x, y, out, source):
    old_over = x[2] if len(x) > 2 else {}
    new_over = y[2] if len(y) > 2 else {}
    for name in sorted(set(old_over) - set(new_over)):
        out.add('config-var-removed', source, f'{key}.{name}')
    for name in sorted(set(new_over) - set(old_over)):
        out.add('config-var-added', source, f'{key}.{name}')
    for name in sorted(set(old_over) & set(new_over)):
        if old_over[name] != new_over[name]:
            _chain(
                f'{key}.{name}', old_over[name], new_over[name], out, source
            )


def _hashable(step):
    return json_key(step)


def json_key(value) -> str:
    return json.dumps(value, sort_keys=True)


def _chain(key, x, y, out, source):
    def parts(chain):
        lookups = [s for s in chain if s[0] in ('env', 'config', 'instance')]
        default = [s for s in chain if s[0] == 'default']
        convert = [s for s in chain if s[0] == 'convert']
        return lookups, default, convert

    old_lookups, old_default, old_convert = parts(x)
    new_lookups, new_default, new_convert = parts(y)
    old_keys = [_hashable(s) for s in old_lookups]
    new_keys = [_hashable(s) for s in new_lookups]
    gone = [k for k in old_keys if k not in new_keys]
    extra = [k for k in new_keys if k not in old_keys]
    for step in gone:
        out.add('config-source-removed', source, key, step)
    for step in extra:
        out.add('config-source-added', source, key, step)
    common_old = [k for k in old_keys if k in new_keys]
    common_new = [k for k in new_keys if k in old_keys]
    if common_old != common_new:
        out.add('config-precedence-changed', source, key)
    if old_default != new_default:
        out.add(
            'config-default-changed',
            source,
            key,
            f'{old_default} -> {new_default}',
        )
    if old_convert != new_convert:
        out.add(
            'config-conversion-changed',
            source,
            key,
            f'{old_convert} -> {new_convert}',
        )
    if not (
        gone
        or extra
        or old_default != new_default
        or old_convert != new_convert
        or common_old != common_new
    ):
        # e.g. a non-lookup provider (IMDS region) added or removed
        out.add('config-precedence-changed', source, key)


def _misc_env(old, new, out, source, *_):
    _set_rules(
        old,
        new,
        out,
        source,
        'env-var-removed',
        'env-var-added',
        readers='env-var-readers-changed',
    )


def _misc_config_keys(old, new, out, source, *_):
    for key in sorted(set(old) - set(new)):
        out.add('config-key-removed', source, key)
    for key in sorted(set(new) - set(old)):
        out.add('config-key-added', source, key)
    for key in sorted(set(old) & set(new)):
        x, y = old[key], new[key]
        if x.get('defaults') != y.get('defaults'):
            out.add(
                'config-key-default-changed',
                source,
                key,
                f'{x.get("defaults")} -> {y.get("defaults")}',
            )
        if x.get('modules') != y.get('modules'):
            out.add('config-key-readers-changed', source, key)


def _misc_defaults(old, new, out, source, *_):
    for key in sorted(set(old) | set(new)):
        x, y = old.get(key), new.get(key)
        if x == y:
            continue
        if isinstance(x, dict) and isinstance(y, dict):
            for name in sorted(set(x) | set(y)):
                if x.get(name, '<absent>') != y.get(name, '<absent>'):
                    out.add(
                        'builtin-default-changed',
                        source,
                        f'{key}.{name}',
                        f'{x.get(name)!r} -> {y.get(name)!r}',
                    )
        else:
            out.add('builtin-default-changed', source, key)


def _misc_exit_codes(old, new, out, source, *_):
    _set_rules(
        old,
        new,
        out,
        source,
        'exit-code-removed',
        'exit-code-added',
        changed='exit-code-changed',
    )


def _effective(handlers: Mapping[str, Mapping]) -> dict[tuple, int]:
    mapping = {}
    chains = collections.defaultdict(list)
    for key, entry in handlers.items():
        chain = key.split('.', 1)[0]
        chains[chain].append(entry)
    for chain, entries in chains.items():
        for entry in sorted(entries, key=lambda e: e.get('order', 0)):
            for exc in entry.get('exceptions', ()):
                mapping.setdefault((chain, exc), entry.get('rc'))
    return mapping


def _misc_handlers(old, new, out, source, *_):
    x, y = _effective(old), _effective(new)
    # A newly handled exception class shows up as error-handler-added (its
    # rc used to come from a base-class handler the record cannot see).
    for key in sorted(x):
        if x[key] != y.get(key):
            out.add(
                'error-mapping-changed',
                source,
                '/'.join(key),
                f'{x.get(key)} -> {y.get(key)}',
            )
    for key in sorted(set(new) - set(old)):
        out.add('error-handler-added', source, key, f'rc {new[key].get("rc")}')
    order_x = sorted(old, key=lambda k: old[k].get('order', 0))
    order_y = sorted(new, key=lambda k: new[k].get('order', 0))
    common = set(old) & set(new)
    if [k for k in order_x if k in common] != [
        k for k in order_y if k in common
    ] and x == y:
        out.add('error-handler-order-changed', source, 'error handlers')


def _misc_templates(old, new, out, source, *_):
    for key in sorted(set(old) | set(new)):
        x, y = old.get(key), new.get(key)
        if x == y:
            continue
        if isinstance(x, list) or isinstance(y, list):
            x_set, y_set = set(x or ()), set(y or ())
            for text in sorted(x_set - y_set):
                out.add('message-template-removed', source, key, text)
            for text in sorted(y_set - x_set):
                out.add('message-template-added', source, key, text)
        elif x is None:
            out.add('message-template-added', source, key, y)
        elif y is None:
            out.add('message-template-removed', source, key, x)
        else:
            out.add('message-template-changed', source, key, f'{x!r} -> {y!r}')


def _misc_events(old, new, out, source, *_):
    _set_rules(
        old,
        new,
        out,
        source,
        'plugin-event-removed',
        'plugin-event-added',
        readers='plugin-event-emitters-changed',
    )


def _misc_plugin_api(old, new, out, source, *_):
    _set_rules(
        old,
        new,
        out,
        source,
        'plugin-api-removed',
        'plugin-api-added',
        changed='plugin-api-changed',
    )


def _misc_paramfile(old, new, out, source, *_):
    for key in sorted(set(old) | set(new)):
        x, y = old.get(key, {}), new.get(key, {})
        for prefix in sorted(set(x) - set(y)):
            out.add('paramfile-prefix-removed', source, prefix)
        for prefix in sorted(set(y) - set(x)):
            out.add('paramfile-prefix-added', source, prefix)
        for prefix in sorted(set(x) & set(y)):
            if x[prefix] != y[prefix]:
                out.add(
                    'paramfile-prefix-changed',
                    source,
                    prefix,
                    f'{x[prefix]} -> {y[prefix]}',
                )


def _misc_shorthand(old, new, out, source, *_):
    for key in sorted(set(old) | set(new)):
        if key not in new or (key in old and old[key] != new[key]):
            out.add('shorthand-grammar-changed', source, key)
        elif key not in old:
            out.add('shorthand-grammar-added', source, key)


def _misc_old_list(old, new, out, source, *_):
    _set_rules(
        old,
        new,
        out,
        source,
        'legacy-list-case-removed',
        'legacy-list-case-added',
        changed='legacy-list-case-changed',
    )


def _misc_jmespath(old, new, out, source, *_):
    x, y = old.get('jmespath', {}), new.get('jmespath', {})
    for name in sorted(
        set(x.get('functions', ())) - set(y.get('functions', ()))
    ):
        out.add('query-function-removed', source, name)
    for name in sorted(
        set(y.get('functions', ())) - set(x.get('functions', ()))
    ):
        out.add('query-function-added', source, name)
    if x.get('version') != y.get('version'):
        out.add(
            'query-engine-version-changed',
            source,
            'jmespath',
            f'{x.get("version")} -> {y.get("version")}',
        )


def _misc_completer(old, new, out, source, *_):
    for key in sorted(set(old) | set(new)):
        if old.get(key) == new.get(key):
            continue
        rule = (
            'completer-script-changed'
            if key.endswith('.sha256')
            else 'completer-interface-changed'
        )
        out.add(rule, source, key, f'{old.get(key)} -> {new.get(key)}')


def _misc_parsers(old, new, out, source, *_):
    for key in sorted(set(old) | set(new)):
        x, y = old.get(key, {}), new.get(key, {})
        if x == y:
            continue
        before, after = x.get('allow_abbrev'), y.get('allow_abbrev')
        if before and after is False:
            out.add('abbreviation-disabled', source, key)
        elif before is False and after:
            out.add('abbreviation-enabled', source, key)
        else:
            out.add('parser-changed', source, key, f'{x} -> {y}')


def _misc_errors(old, new, out, source, *_):
    for key in sorted(set(new)):
        if old.get(key) != new[key]:
            out.add('extraction-error', source, key, new[key])


_MISC_HANDLERS = {
    'T': _misc_top,
    'V': _misc_config_chains,
    'E': _misc_env,
    'K': _misc_config_keys,
    'D': _misc_defaults,
    'R': _misc_exit_codes,
    'X': _misc_handlers,
    'M': _misc_templates,
    'N': _misc_events,
    'Y': _misc_plugin_api,
    'F': _misc_paramfile,
    'H': _misc_shorthand,
    'L': _misc_old_list,
    'J': _misc_jmespath,
    'Q': _misc_completer,
    'B': _misc_parsers,
    'Z': _misc_errors,
}


# -- acknowledgements and reports -----------------------------------------
class AckError(ValueError):
    pass


@dataclass(frozen=True)
class Ack:
    rule: str
    path: str  # fnmatch pattern
    reason: str

    def matches(self, finding: Finding) -> bool:
        return finding.rule == self.rule and fnmatch.fnmatchcase(
            finding.path, self.path
        )


def load_acks(path: Path | None = None) -> list[Ack]:
    """``<rule> | <path pattern> | <PR or reason>`` per line."""
    path = path or ACK_FILE
    if not path.exists():
        return []
    acks = []
    for number, raw in enumerate(path.read_text('utf-8').splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        parts = [p.strip() for p in line.split(' | ')]
        if len(parts) != 3 or not all(parts):
            raise AckError(f'{path}:{number}: expected "rule | path | reason"')
        rule, pattern, reason = parts
        if rule not in RULES:
            raise AckError(f'{path}:{number}: unknown rule {rule!r}')
        if RULES[rule][0] != 'BREAKING':
            raise AckError(f'{path}:{number}: {rule} is not BREAKING')
        acks.append(Ack(rule, pattern, reason))
    return acks


def acknowledge(
    findings: Iterable[Finding], acks: Iterable[Ack]
) -> list[Finding]:
    acks = list(acks)
    return [
        replace(f, acknowledged=True)
        if f.severity == 'BREAKING' and any(a.matches(f) for a in acks)
        else f
        for f in findings
    ]


def counts(findings: Iterable[Finding]) -> dict[str, dict[str, int]]:
    """``{severity: {source: n}}``."""
    table: dict[str, dict[str, int]] = {s: {} for s in SEVERITIES}
    for finding in findings:
        per = table[finding.severity]
        per[finding.source] = per.get(finding.source, 0) + 1
    return {k: dict(sorted(v.items())) for k, v in table.items()}


def summarize(findings: Iterable[Finding], limit: int = 60) -> str:
    findings = sorted(findings, key=Finding.sort_key)
    lines = []
    for severity, per_source in counts(findings).items():
        if per_source:
            total = sum(per_source.values())
            detail = ', '.join(f'{s} {n}' for s, n in per_source.items())
            lines.append(f'  {severity:<8} {total:>6}  ({detail})')
    blocking = [f for f in findings if f.blocking]
    lines.append(f'  blocking (BREAKING, not acknowledged): {len(blocking)}')
    lines.append('')
    for finding in findings[:limit]:
        lines.append('  ' + finding.format())
    if len(findings) > limit:
        lines.append(f'  ... {len(findings) - limit} more findings')
    return '\n'.join(lines)
