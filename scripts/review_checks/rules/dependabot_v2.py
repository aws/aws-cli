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
"""Dependabot updates that target develop must also target v2."""

import re

from review_checks.core import Rule, register

DEFAULT_BRANCH = 'develop'
REQUIRED_BRANCH = 'v2'

_KEY_RE = re.compile(
    r'^(?P<indent> *)(?P<dash>- +)?(?P<key>[A-Za-z_-]+):(?P<rest>.*)$'
)


def _scalar(raw):
    """The value of a plain or quoted YAML scalar, without a trailing
    comment."""
    raw = raw.strip()
    if raw[:1] in ('"', "'"):
        end = raw.find(raw[0], 1)
        if end != -1:
            return raw[1:end]
    return re.split(r'\s+#', raw, maxsplit=1)[0].strip()


def _flow_list(raw):
    raw = re.split(r'\s+#', raw.strip(), maxsplit=1)[0].strip()
    if raw.startswith('[') and raw.endswith(']'):
        return [_scalar(i) for i in raw[1:-1].split(',') if i.strip()]
    return None


def parse_updates(lines):
    """Parse the ``updates:`` list of a dependabot.yml.

    Returns one dict per entry with ``line`` (1-based line of the entry),
    ``ecosystem``, ``directories`` (sorted tuple) and ``branch`` (None
    when ``target-branch`` is absent).  Only the keys this rule needs are
    read; this is not a general YAML parser.
    """
    entries = []
    in_updates = False
    item_indent = None
    current = None
    pending_list = None  # (key, indent) of a block list being read
    for lineno, text in enumerate(lines, 1):
        stripped = text.strip()
        if not stripped or stripped.startswith('#'):
            continue
        indent = len(text) - len(text.lstrip(' '))
        if indent == 0 and not stripped.startswith('- '):
            in_updates = stripped.startswith('updates:')
            current = None
            pending_list = None
            continue
        if not in_updates:
            continue
        if pending_list is not None:
            key, list_indent = pending_list
            if stripped.startswith('- ') and indent >= list_indent:
                current[key].append(_scalar(stripped[2:]))
                continue
            pending_list = None
        m = _KEY_RE.match(text)
        if not m:
            continue
        key_indent = indent
        if m.group('dash'):
            if item_indent is None:
                item_indent = indent
            key_indent = indent + len(m.group('dash'))
            if indent == item_indent:
                current = {'line': lineno, '_key_indent': key_indent}
                entries.append(current)
        # Keys of nested mappings (schedule:, ignore: items) are deeper.
        if current is None or key_indent != current['_key_indent']:
            continue
        key = m.group('key')
        rest = m.group('rest')
        if key in ('package-ecosystem', 'directory', 'target-branch'):
            current[key] = _scalar(rest)
        elif key == 'directories':
            flow = _flow_list(rest)
            if flow is not None:
                current[key] = flow
            else:
                current[key] = []
                pending_list = (key, key_indent)
    result = []
    for entry in entries:
        dirs = entry.get('directories')
        if dirs is None:
            dirs = [entry.get('directory', '/')]
        result.append(
            {
                'line': entry['line'],
                'ecosystem': entry.get('package-ecosystem'),
                'directories': tuple(sorted(dirs)),
                'branch': entry.get('target-branch'),
            }
        )
    return result


@register
class DependabotCoversV2(Rule):
    id = 'dependabot-covers-v2'
    title = 'Every Dependabot update for develop also has a v2 entry'
    why = (
        'Dependabot only updates the branches listed, so an ecosystem '
        'and directory that targets develop (the default when '
        'target-branch is absent) but not v2 leaves v2 dependencies, '
        'such as pinned actions, stale.'
    )
    source = (
        'https://github.com/aws/aws-cli/pull/10860#discussion_r4787795458',
    )
    scope = ('.github/dependabot.yml', '.github/dependabot.yaml')

    def check(self, ctx):
        groups = {}
        for entry in parse_updates(ctx.lines):
            if entry['ecosystem']:
                key = (entry['ecosystem'], entry['directories'])
                groups.setdefault(key, []).append(entry)
        for (ecosystem, dirs), entries in groups.items():
            branches = {e['branch'] or DEFAULT_BRANCH for e in entries}
            if DEFAULT_BRANCH not in branches or REQUIRED_BRANCH in branches:
                continue
            first = next(
                e
                for e in entries
                if (e['branch'] or DEFAULT_BRANCH) == DEFAULT_BRANCH
            )
            yield ctx.violation(
                first['line'],
                f'`{ecosystem}` updates for {", ".join(dirs)} target '
                f'{", ".join(sorted(branches))} but not {REQUIRED_BRANCH}; '
                f'add a copy of the entry with '
                f'`target-branch: "{REQUIRED_BRANCH}"`',
            )
