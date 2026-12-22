# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import re

from lint.core import FileRule, register

DEFAULT_BRANCH = 'develop'
REQUIRED_BRANCH = 'v2'

_KEY_RE = re.compile(
    r'^(?P<indent> *)(?P<dash>- +)?(?P<key>[A-Za-z_-]+):(?P<rest>.*)$'
)


def _scalar(raw):
    """Value of a plain or quoted YAML scalar, with a trailing comment
    removed."""
    raw = raw.strip()
    if raw[:1] in ('"', "'"):
        end = raw.find(raw[0], 1)
        if end != -1:
            return raw[1:end]
    raw = re.split(r'\s+#', raw, maxsplit=1)[0]
    return raw.strip()


def _flow_list(raw):
    raw = raw.strip()
    if raw.startswith('[') and ']' in raw:
        items = raw[1 : raw.index(']')].split(',')
        return [_scalar(i) for i in items if i.strip()]
    return None


def parse_updates(lines):
    """Parse the ``updates:`` list of a dependabot.yml.

    Returns a list of dicts with ``line`` (1-based line of the item),
    ``ecosystem``, ``directories`` (tuple) and ``branch`` (None when
    ``target-branch`` is absent).  Only the handful of keys this rule
    needs are read; this is not a general YAML parser.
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
                current.setdefault(key, []).append(_scalar(stripped[2:]))
                continue
            pending_list = None
        m = _KEY_RE.match(text)
        if not m:
            continue
        if m.group('dash'):
            if item_indent is None:
                item_indent = indent
            key_indent = indent + len(m.group('dash'))
            if indent == item_indent:
                current = {'line': lineno, '_key_indent': key_indent}
                entries.append(current)
        else:
            key_indent = indent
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
    out = []
    for e in entries:
        dirs = e.get('directories')
        if dirs is None:
            dirs = [e.get('directory', '/')]
        out.append(
            {
                'line': e['line'],
                'ecosystem': e.get('package-ecosystem'),
                'directories': tuple(sorted(dirs)),
                'branch': e.get('target-branch'),
            }
        )
    return out


@register
class DependabotCoversV2(FileRule):
    id = 'dependabot-covers-v2'
    title = (
        'Every Dependabot ecosystem that targets develop also has a v2 entry'
    )
    rationale = (
        'In PR 10860 the reviewer found that "the only `github-actions` '
        'entry targets `develop`, so Dependabot never updates the actions '
        'pinned here on `v2`". For each (package-ecosystem, directory) '
        'with an entry targeting develop (an entry without target-branch '
        'targets the default branch, develop), another entry must target '
        'v2. Dependabot reads only the default branch copy, so CI must '
        'also run this rule against a develop checkout '
        '(`run.py --repo <develop worktree> --all --rule '
        'dependabot-covers-v2`); on the v2 tree it keeps the v2 copy, '
        'which is merged back to develop, from regressing.'
    )
    evidence_prs = (10860,)
    scope = ('.github/dependabot.yml', '.github/dependabot.yaml')
    diff_only = False
    fix = 'add a copy of the entry with `target-branch: "v2"`'

    def check(self, ctx):
        groups = {}
        for entry in parse_updates(ctx.lines):
            if not entry['ecosystem']:
                continue
            key = (entry['ecosystem'], entry['directories'])
            groups.setdefault(key, []).append(entry)
        for (ecosystem, dirs), entries in groups.items():
            branches = {e['branch'] or DEFAULT_BRANCH for e in entries}
            if DEFAULT_BRANCH in branches and REQUIRED_BRANCH not in branches:
                first = next(
                    e
                    for e in entries
                    if (e['branch'] or DEFAULT_BRANCH) == DEFAULT_BRANCH
                )
                where = ', '.join(dirs)
                yield ctx.violation(
                    first['line'],
                    f'`{ecosystem}` updates for {where} target '
                    f'{", ".join(sorted(branches))} but not '
                    f'{REQUIRED_BRANCH}',
                )
