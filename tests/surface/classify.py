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
import re
from collections import namedtuple
from fnmatch import fnmatchcase

BREAKING = 'BREAKING'
ADDITIVE = 'ADDITIVE'
INFO = 'INFO'
SEVERITIES = (BREAKING, ADDITIVE, INFO)
ARG_NAME = re.compile(r'--\S+|<\S+>')
# fnmatch characters a key can contain, escaped for a literal match.
LITERAL = re.compile(r'[*?[]')

Finding = namedtuple('Finding', 'key rule severity old new')


def parse(text):
    # Returns the header line and {key: value}. A key is the record text
    # before `` :: ``, category included.
    lines = text.splitlines()
    records = {}
    for line in lines[1:]:
        if line:
            key, value = line.split(' :: ', 1)
            records[key] = value
    return (lines[0] if lines else ''), records


def path_of(key):
    cat, rest = key.split(' ', 1)
    if cat == 'C':
        return rest
    if _is_arg(key):
        return rest.rsplit(' ', 1)[0]
    return None


def _is_arg(key):
    parts = key.split(' ')
    return parts[0] == 'I' and len(parts) > 2 and ARG_NAME.fullmatch(parts[-1])


def compare(base_text, head_text):
    # R7: None when the base snapshot has another format (header line).
    base_header, base = parse(base_text)
    head_header, head = parse(head_text)
    if base_header != head_header:
        return None
    return classify(base, head)


def classify(base, head):
    # ``base`` and ``head`` are ``{key: value}`` from ``parse``.
    findings = []
    for key in sorted(base.keys() - head.keys()):
        rule = 'removed-command' if key.startswith('C ') else 'removed'
        findings.append(Finding(key, rule, BREAKING, base[key], None))
    for key in sorted(head.keys() - base.keys()):
        value = head[key]
        if (
            _is_arg(key)
            and 'required' in value.split(' ')
            and f'C {path_of(key)}' in base
        ):
            findings.append(
                Finding(key, 'new-required', BREAKING, None, value)
            )
        else:
            findings.append(Finding(key, 'added', ADDITIVE, None, value))
    for key in sorted(base.keys() & head.keys()):
        old, new = base[key], head[key]
        if old == new:
            continue
        if _is_arg(key):
            severity = BREAKING if _arg_breaks(old, new) else ADDITIVE
            findings.append(Finding(key, 'arg-changed', severity, old, new))
            continue
        if key.startswith('C '):
            severity = INFO
        elif key.startswith('I ') and _keeps_order(old, new):
            severity = ADDITIVE
        else:
            severity = BREAKING
        findings.append(Finding(key, 'changed', severity, old, new))
    return _fold(findings)


def _keeps_order(old, new):
    # The tokens of a setting are its lookup order, so the old ones must
    # still be there in the same order.
    tokens = iter(new.split(' '))
    return all(token in tokens for token in old.split(' '))


def _arg_breaks(old, new):
    old, new = set(old.split(' ')), set(new.split(' '))
    old_choices = _choices(old)
    new_choices = _choices(new)
    if old_choices is None and new_choices is not None:
        return True
    if None not in (old_choices, new_choices) and old_choices - new_choices:
        return True
    removed = {t for t in old - new if not t.startswith('choices=')}
    added = {t for t in new - old if not t.startswith('choices=')}
    return bool(
        removed - {'required', 'hidden'} or added - {'optional', 'hidden'}
    )


def _choices(tokens):
    for token in tokens:
        if token.startswith('choices='):
            return set(token[len('choices=') :].split('|'))
    return None


def _fold(findings):
    removed = [path_of(f.key) for f in findings if f.rule == 'removed-command']
    kept = []
    for finding in findings:
        path = path_of(finding.key)
        under = path is not None and any(
            path.startswith(prefix + ' ')
            or (path == prefix and finding.rule != 'removed-command')
            for prefix in removed
        )
        if not under:
            kept.append(finding)
    return kept


def parse_acks(head_text, base_text=''):
    # Only lines added on top of the base acknowledge anything, so an old
    # entry can't hide a later break.
    base_lines = set(base_text.splitlines())
    patterns = []
    for number, line in enumerate(head_text.splitlines(), 1):
        if line in base_lines or not line.strip() or line.startswith('#'):
            continue
        pattern, sep, reason = line.partition(' # ')
        if not sep or not pattern.strip() or not reason.strip():
            raise ValueError(
                f'acknowledged_breaks.txt line {number}: expected '
                f'"<key pattern> # <reason>", got {line!r}'
            )
        patterns.append(pattern.strip())
    return patterns


def is_acked(finding, patterns):
    return any(fnmatchcase(finding.key, p) for p in patterns)


def ack_line(finding):
    pattern = LITERAL.sub(lambda m: f'[{m.group()}]', finding.key)
    return f'{pattern} # <reason>'
