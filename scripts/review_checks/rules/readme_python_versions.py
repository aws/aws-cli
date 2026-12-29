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
"""README.rst's supported Python versions match pyproject.toml."""

import os
import re

from review_checks.core import Rule, register

PYPROJECT = 'pyproject.toml'
README = 'README.rst'

# The checkout this module lives in, used when the cwd is not a checkout.
_CHECKOUT = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), *[os.pardir] * 3)
)

_CLASSIFIER_RE = re.compile(
    r'''["']Programming Language :: Python :: (3\.\d+)["']'''
)
_REQUIRES_RE = re.compile(
    r'''^\s*requires-python\s*=\s*["']\s*>=\s*(3\.\d+)''', re.M
)
_INTRO_RE = re.compile(r'works on Python versions:\s*$')
_BULLET_RE = re.compile(r'^[*-] +(3\.\d+)\.x\s*$')
_RST_COMMENT_RE = re.compile(r'^\.\.(?:\s|$)')


def _version_key(version):
    return tuple(int(p) for p in version.split('.'))


def _fmt(versions):
    return ', '.join(sorted(versions, key=_version_key))


def _strip_toml_comment(line):
    """``line`` without its TOML '#' comment; a '#' inside a quoted string
    is kept (escaped quotes are not handled, classifiers have none)."""
    quote = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in '"\'':
            quote = ch
        elif ch == '#':
            return line[:i]
    return line


def classifier_versions(text):
    """``{version: line}`` of the 'Programming Language :: Python :: 3.N'
    classifiers; commented-out classifiers are ignored."""
    out = {}
    for lineno, line in enumerate(text.split('\n'), 1):
        for m in _CLASSIFIER_RE.finditer(_strip_toml_comment(line)):
            out.setdefault(m.group(1), lineno)
    return out


def requires_python_floor(text):
    """``(version, line)`` of requires-python's '>=' bound, or None."""
    m = _REQUIRES_RE.search(text)
    if not m:
        return None
    return m.group(1), text.count('\n', 0, m.start(1)) + 1


def readme_versions(lines):
    """``({version: line}, intro_line)`` for the '* 3.N.x' bullets after
    'works on Python versions:' (RST comments in the list are skipped);
    ``intro_line`` is None if absent."""
    out = {}
    intro = None
    for lineno, line in enumerate(lines, 1):
        if intro is None:
            if _INTRO_RE.search(line):
                intro = lineno
            continue
        if not line.strip():
            if out:
                break
            continue
        if _RST_COMMENT_RE.match(line):  # e.g. a suppression
            continue
        m = _BULLET_RE.match(line)
        if not m:
            break
        out.setdefault(m.group(1), lineno)
    return out, intro


@register
class ReadmePythonVersionsSync(Rule):
    id = 'readme-python-versions-sync'
    title = 'README Python versions match the pyproject classifiers'
    why = (
        'The README is what users read to learn which Python versions are '
        'supported, and it drifts when a classifier is added or dropped.'
    )
    source = (
        'https://github.com/aws/aws-cli/pull/10130#issuecomment-4084776265',
    )
    scope = (README, PYPROJECT)

    def read_repo_file(self, path):
        """The text of ``path`` in the checkout being checked, or None.

        Found the way the CLI finds the checkout; tests override this.
        """
        from review_checks.engine import UsageError, find_root

        try:
            root = find_root(os.getcwd(), _CHECKOUT)
            with open(os.path.join(root, path), encoding='utf-8') as f:
                return f.read()
        except (OSError, UsageError):
            return None

    def check(self, ctx):
        if ctx.path == PYPROJECT:
            yield from self._check_floor(ctx)
        else:
            yield from self._check_readme(ctx)

    def _check_floor(self, ctx):
        classifiers = classifier_versions(ctx.text)
        floor = requires_python_floor(ctx.text)
        if not classifiers or floor is None:
            return
        lowest = min(classifiers, key=_version_key)
        if floor[0] != lowest:
            yield ctx.violation(
                floor[1],
                f'requires-python is >={floor[0]} but the lowest Python '
                f'classifier is {lowest}',
            )

    def _check_readme(self, ctx):
        pyproject = self.read_repo_file(PYPROJECT)
        classifiers = classifier_versions(pyproject or '')
        if not classifiers:
            return
        listed, intro = readme_versions(ctx.lines)
        if intro is None:
            yield ctx.violation(
                1,
                "no 'works on Python versions:' list to compare with the "
                f'{PYPROJECT} classifiers',
            )
            return
        missing = set(classifiers) - set(listed)
        if missing:
            yield ctx.violation(
                intro,
                f'Python {_fmt(missing)} classified in {PYPROJECT} but not '
                'listed; add a "* 3.N.x" bullet per version',
            )
        for version in sorted(
            set(listed) - set(classifiers), key=_version_key
        ):
            yield ctx.violation(
                listed[version],
                f'{version}.x is listed but {PYPROJECT} has no Python '
                f'{version} classifier',
            )
