# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import ast

from lint.core import AstRule, register

# Layer (path prefix) -> the awscli subpackages it may import.  Bare
# ``botocore.*`` / ``s3transfer.*`` imports are the vendored code's normal
# style (aliased at run time) and are never flagged.
LAYERS = (
    ('awscli/botocore/', ('botocore',)),
    ('awscli/s3transfer/', ('botocore', 's3transfer')),
)
_IMPORT_MODULE_FUNCS = frozenset(('import_module', '__import__'))


def _package_of(path):
    """Dotted package of a repo-relative module path."""
    parts = path[: -len('.py')].split('/')
    if parts[-1] == '__init__':
        parts.pop()
    else:
        parts = parts[:-1]
    return parts


def _resolve(path, node):
    """Absolute dotted module(s) an Import/ImportFrom node refers to."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if not node.level:
        return [node.module or '']
    pkg = _package_of(path)
    if node.level - 1 > len(pkg):
        return []
    base = pkg[: len(pkg) - (node.level - 1)]
    if node.module:
        return ['.'.join(base + node.module.split('.'))]
    # from . import x: each name may be a submodule.
    return ['.'.join(base + [alias.name]) for alias in node.names]


@register
class ImportLayeringContracts(AstRule):
    id = 'import-layering-contracts'
    title = 'Vendored botocore and s3transfer must not import CLI layers'
    rationale = (
        'awscli/botocore and awscli/s3transfer are ports of the SDK '
        'packages and sit below the CLI: botocore cannot import CLI '
        'customizations (PR 10952 moved a shared constant into botocore '
        'for that reason), and s3transfer may only use botocore. The '
        'check resolves relative imports, includes function-level '
        'imports and importlib.import_module("awscli....") string '
        'constants. 0 hits on the current tree. The credential-daemon '
        'contracts from PR 10956 belong on that feature branch; the '
        'packages do not exist on v2.'
    )
    evidence_prs = (10952, 10956)
    scope = ('awscli/botocore/**/*.py', 'awscli/s3transfer/**/*.py')
    exclude = ('awscli/botocore/data/**',)
    diff_only = False
    fix = (
        'move the shared code down into awscli/botocore (or pass it in) '
        'instead of importing the CLI layer'
    )

    def check(self, ctx):
        allowed = None
        layer = None
        for prefix, ok in LAYERS:
            if ctx.path.startswith(prefix):
                layer, allowed = prefix.rstrip('/'), ok
                break
        if allowed is None:
            return
        shown_layer = layer.replace('/', '.')
        for node in ast.walk(ctx.tree):
            modules = []
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                modules = _resolve(ctx.path, node)
            elif isinstance(node, ast.Call):
                name = self._dynamic_import(node)
                if name:
                    modules = [name]
            for module in modules:
                bad = self._forbidden(module, allowed)
                if bad:
                    yield ctx.violation(
                        node,
                        f'{shown_layer} imports `{module}`; it may only '
                        'import ' + ', '.join(f'awscli.{a}' for a in allowed),
                    )

    @staticmethod
    def _dynamic_import(call):
        func = call.func
        name = None
        if isinstance(func, ast.Attribute):
            name = func.attr
        elif isinstance(func, ast.Name):
            name = func.id
        if name not in _IMPORT_MODULE_FUNCS or not call.args:
            return None
        arg = call.args[0]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return arg.value
        return None

    @staticmethod
    def _forbidden(module, allowed):
        parts = module.split('.')
        if parts[0] != 'awscli':
            return False
        return len(parts) < 2 or parts[1] not in allowed
