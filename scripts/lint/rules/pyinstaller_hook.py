# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast
import os
import posixpath
import re

from lint.core import AstRule, register

_AWSCLI_MODULE_RE = re.compile(r'^awscli(\.[A-Za-z_]\w*)+$')
_PY_TOKEN_RE = re.compile(r'(?<![\w.-])([\w/.-]*?)([A-Za-z_]\w*)\.py\b')
# Python 2 modules and modules removed from the standard library
# (PEP 594, distutils, imp).  A hidden import of one of these can never
# be found on a supported Python, so PyInstaller only warns about it.
_REMOVED_MODULES = {
    'httplib',
    'urllib2',
    'urlparse',
    'ConfigParser',
    'HTMLParser',
    'StringIO',
    'cPickle',
    'Queue',
    'imp',
    'distutils',
    'asynchat',
    'asyncore',
    'smtpd',
    'aifc',
    'audioop',
    'cgi',
    'cgitb',
    'chunk',
    'crypt',
    'imghdr',
    'mailcap',
    'msilib',
    'nis',
    'nntplib',
    'ossaudiodev',
    'pipes',
    'sndhdr',
    'spwd',
    'sunau',
    'telnetlib',
    'uu',
    'xdrlib',
    'lib2to3',
}
_BASENAME_CACHE = {}


def _module_exists(root, module):
    base = os.path.join(root, *module.split('.'))
    if os.path.isfile(base + '.py'):
        return True
    if os.path.isfile(os.path.join(base, '__init__.py')):
        return True
    parent = os.path.dirname(base)
    name = os.path.basename(base)
    try:
        entries = os.listdir(parent)
    except OSError:
        return False
    # Compiled extension modules (name.cpython-311-x86_64-linux-gnu.so).
    return any(
        e.startswith(name + '.') and e.endswith(('.so', '.pyd'))
        for e in entries
    )


# The vendored ports have their own hooks; a file named in hook-awscli.py
# must exist in awscli itself, not only in a port (awscli/botocore has a
# handlers.py, but the comment PR 10356 flagged meant awscli/handlers.py).
_PORTS = ('botocore', 's3transfer')


def _package_dir(hook_path):
    name = posixpath.basename(hook_path)[len('hook-') : -len('.py')]
    if name in _PORTS:
        return f'awscli/{name}', ()
    return 'awscli', _PORTS


def _basenames(root, package, skip):
    key = (root, package, skip)
    if key in _BASENAME_CACHE:
        return _BASENAME_CACHE[key]
    names = set()
    top = os.path.join(root, *package.split('/'))
    for dirpath, dirnames, filenames in os.walk(top):
        if dirpath == top:
            dirnames[:] = [d for d in dirnames if d not in skip]
        dirnames[:] = [d for d in dirnames if d != '__pycache__']
        names.update(f for f in filenames if f.endswith('.py'))
    _BASENAME_CACHE[key] = names
    return names


def _string_constants(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node


def _hiddenimports_lists(tree):
    """String elements of list literals assigned or added to
    ``hiddenimports``."""
    for node in ast.walk(tree):
        target = value = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AugAssign):
            target, value = node.target, node.value
        if not (isinstance(target, ast.Name) and target.id == 'hiddenimports'):
            continue
        if isinstance(value, (ast.List, ast.Tuple)):
            for elt in value.elts:
                if isinstance(elt, ast.Constant) and isinstance(
                    elt.value, str
                ):
                    yield elt


@register
class PyinstallerHookReferencesResolve(AstRule):
    id = 'pyinstaller-hook-references-resolve'
    title = 'Modules and files named in the PyInstaller hook must exist'
    rationale = (
        'When modules move or are removed, a stale hiddenimports entry '
        'makes the frozen installer warn or fail, and stale file names in '
        "the hook's comments mislead. PR 10363: \"Does this still need to "
        'be here, since it was removed?"; PR 10356: "nit: Not '
        '`handlers.py` anymore right?". Names are resolved on disk under '
        'the repo root, so the result does not depend on the Python '
        'running the lint. A new non-awscli hidden import that names a '
        'Python 2 or removed standard-library module is a warning. '
        'PLUGIN_REGISTRY '
        'entries are checked by tests/functional/test_handlers_registry.py.'
    )
    evidence_prs = (10363, 10356)
    scope = ('exe/pyinstaller/hook-*.py',)
    # Unresolvable awscli modules and stale comments are checked in the
    # whole hook whenever it changes (diff_scope='file'); the removed-module
    # warning only on added lines, because the hook has 3 legacy ones
    # (httplib, pipes, pkg_resources.py2_warn).
    diff_only = True
    diff_scope = 'file'
    fix = 'remove or update the stale reference'

    def check(self, ctx):
        tree = ctx.tree
        if ctx.root is not None:
            yield from self._awscli_modules(ctx, tree)
            yield from self._comment_files(ctx)
        yield from self._removed_modules(ctx, tree)

    def _awscli_modules(self, ctx, tree):
        for node in _string_constants(tree):
            if not _AWSCLI_MODULE_RE.match(node.value):
                continue
            if _module_exists(ctx.root, node.value):
                continue
            yield ctx.violation(
                node, f'module {node.value!r} does not exist in the repo'
            )

    def _comment_files(self, ctx):
        package, skip = _package_dir(ctx.path)
        names = _basenames(ctx.root, package, skip)
        hook_dir = posixpath.dirname(ctx.path)
        for line, (col, text) in sorted(ctx.comments.items()):
            for m in _PY_TOKEN_RE.finditer(text):
                prefix, stem = m.group(1), m.group(2)
                basename = stem + '.py'
                if prefix and '/' in prefix:
                    rel = prefix + basename
                    if os.path.isfile(os.path.join(ctx.root, rel)):
                        continue
                if basename in names:
                    continue
                if os.path.isfile(os.path.join(ctx.root, hook_dir, basename)):
                    continue
                yield ctx.violation(
                    line,
                    f'comment mentions {prefix}{basename}, but no file '
                    f'with that name exists under {package}/',
                    col=col + m.start() + 1,
                    fix='update the comment to name the current file',
                )

    def _removed_modules(self, ctx, tree):
        for node in _hiddenimports_lists(tree):
            top = node.value.split('.')[0]
            if top == 'awscli':
                continue
            if not ctx.is_added(node.lineno):
                continue
            if top in _REMOVED_MODULES or node.value.endswith('.py2_warn'):
                yield ctx.violation(
                    node,
                    f'hidden import {node.value!r} is a Python 2 module '
                    'or was removed from the standard library',
                    severity='warning',
                )
