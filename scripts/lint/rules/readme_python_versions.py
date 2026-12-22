# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import os
import re

from lint.core import FileRule, register

PYPROJECT = 'pyproject.toml'
README = 'README.rst'

_CLASSIFIER_RE = re.compile(
    r'''["']Programming Language :: Python :: (3\.\d+)["']'''
)
_REQUIRES_RE = re.compile(
    r'''^\s*requires-python\s*=\s*["']\s*>=\s*(3\.\d+)''', re.M
)
_INTRO_RE = re.compile(r'works on Python versions:\s*$')
_BULLET_RE = re.compile(r'^\* (3\.\d+)\.x\s*$')


def _version_key(v):
    return tuple(int(p) for p in v.split('.'))


def classifier_versions(text):
    """{version: line} for 'Programming Language :: Python :: 3.N'."""
    out = {}
    for lineno, line in enumerate(text.split('\n'), 1):
        for m in _CLASSIFIER_RE.finditer(line):
            out.setdefault(m.group(1), lineno)
    return out


def requires_python_floor(text):
    m = _REQUIRES_RE.search(text)
    if not m:
        return None
    line = text.count('\n', 0, m.start(1)) + 1
    return m.group(1), line


def readme_versions(text):
    """({version: line}, intro_line) from the bullet list that follows
    'works on Python versions:'.  intro_line is None if absent."""
    out = {}
    intro = None
    for lineno, line in enumerate(text.split('\n'), 1):
        if intro is None:
            if _INTRO_RE.search(line):
                intro = lineno
            continue
        if not line.strip():
            if out:
                break
            continue
        m = _BULLET_RE.match(line)
        if not m:
            break
        out.setdefault(m.group(1), lineno)
    return out, intro


def _fmt(versions):
    return ', '.join(sorted(versions, key=_version_key))


@register
class ReadmePythonVersionsSync(FileRule):
    id = 'readme-python-versions-sync'
    title = 'README supported Python versions match the pyproject classifiers'
    rationale = (
        'PR 10130 added the Python 3.14 classifier but not README.rst\'s '
        '"3.14.x" bullet; the reviewer asked "Can we add `3.14.x` to the '
        'list of supported Python versions in the README?". The two '
        'lists must be equal, and requires-python\'s lower bound must be '
        'the lowest classifier. Whole-file consistency check: fix the '
        'data, there is no suppression.'
    )
    evidence_prs = (10130,)
    scope = (PYPROJECT, README)
    diff_only = False
    fix = (
        'keep the "Programming Language :: Python :: 3.N" classifiers, '
        'requires-python and the README.rst "* 3.N.x" bullets in step'
    )

    def _read(self, ctx, path):
        if path == ctx.path:
            return ctx.text
        if ctx.root is None:
            return None
        try:
            with open(os.path.join(ctx.root, path), encoding='utf-8') as f:
                return f.read()
        except OSError:
            return None

    def check(self, ctx):
        # Under --all both files are checked; report once, on pyproject.
        # In --diff mode report on whichever file the change touched.
        if ctx.path == README and not ctx.diff_mode:
            return
        pyproject = self._read(ctx, PYPROJECT)
        readme = self._read(ctx, README)
        if pyproject is None or readme is None:
            return
        classifiers = classifier_versions(pyproject)
        if not classifiers:
            return
        listed, intro = readme_versions(readme)
        on_readme = ctx.path == README
        if intro is None:
            yield ctx.violation(
                1,
                f"no 'works on Python versions:' list in {README} to "
                f'compare with the {PYPROJECT} classifiers',
            )
            return
        missing = set(classifiers) - set(listed)
        if missing:
            first = min(missing, key=_version_key)
            yield ctx.violation(
                intro if on_readme else classifiers[first],
                f'{PYPROJECT} classifier(s) {_fmt(missing)} not listed in '
                f'{README}',
            )
        for version in sorted(
            set(listed) - set(classifiers), key=_version_key
        ):
            yield ctx.violation(
                listed[version] if on_readme else 1,
                f'{README} lists {version}.x but {PYPROJECT} has no '
                'classifier for it',
            )
        floor = requires_python_floor(pyproject)
        lowest = min(classifiers, key=_version_key)
        if floor is not None and floor[0] != lowest:
            yield ctx.violation(
                1 if on_readme else floor[1],
                f'requires-python >={floor[0]} but the lowest classifier '
                f'is {lowest}',
            )
