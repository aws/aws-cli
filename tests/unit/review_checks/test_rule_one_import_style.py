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
import pytest
from review_checks.rules.one_import_style import (
    _is_patched,
    _is_patched_through,
)
from review_checks.testing import check_snippet

RULE = 'one-import-style-per-module'
PATH = 'awscli/customizations/example.py'
# A real plain module of this checkout.  The rule also scans this file
# for patches, so only get_policy_arn_suffix is patched by name below and
# the flagged cases read other names.
UTILS = 'awscli.customizations.utils'


def _hits(text, path=PATH):
    return [
        (v.line, v.col)
        for v in check_snippet(RULE, path, text)
        if v.rule_id == RULE
    ]


def test_flags_the_pr_11152_shape():
    # The snippet the source comment is about: a vendored module imported
    # from non-vendored code both as an alias and with from-import.
    vs = check_snippet(
        RULE,
        'tests/unit/customizations/login/test_utils.py',
        'from awscli.botocore import exceptions as botocore_exceptions\n'
        'from awscli.botocore.exceptions import (\n'
        '    ClientError,\n'
        '    LoginAuthorizationCodeError,\n'
        ')\n'
        '\n'
        '\n'
        'def test_x():\n'
        '    botocore_exceptions.LoginInsufficientPermissions()\n',
    )
    assert [(v.rule_id, v.line, v.col) for v in vs] == [(RULE, 1, 1)]
    assert vs[0].message == (
        'awscli.botocore.exceptions is imported as a module only to read '
        'LoginInsufficientPermissions, and also with from-import on line 2; '
        'add LoginInsufficientPermissions to that from-import and drop the '
        'module import'
    )


@pytest.mark.parametrize(
    'module_import, from_module',
    [
        ('import botocore.exceptions', 'botocore.exceptions'),
        ('import botocore.exceptions', 'awscli.botocore.exceptions'),
        ('import awscli.botocore.exceptions', 'botocore.exceptions'),
    ],
)
def test_flags_vendored_modules_by_their_top_level_alias(
    module_import, from_module
):
    # awscli/__init__.py makes ``botocore`` alias ``awscli.botocore``.
    ref = module_import.split()[1]
    text = (
        f'{module_import}\n'
        f'from {from_module} import ClientError\n'
        f'{ref}.PartialCredentialsError\n'
    )
    assert _hits(text) == [(1, 1)]


def test_flags_a_module_alias_and_from_import():
    vs = check_snippet(
        RULE,
        PATH,
        'from awscli.customizations import utils as cli_utils\n'
        'from awscli.customizations.utils import uni_print\n'
        '\n'
        '\n'
        'def f(table):\n'
        '    cli_utils.rename_argument(table, "a", new_name="b")\n'
        '    uni_print("done")\n',
    )
    assert [(v.rule_id, v.line, v.col) for v in vs] == [(RULE, 1, 1)]
    assert vs[0].message == (
        f'{UTILS} is imported as a module only to read rename_argument, '
        'and also with from-import on line 2; add rename_argument to that '
        'from-import and drop the module import'
    )


@pytest.mark.parametrize(
    'module_import, ref',
    [
        ('from awscli.customizations import utils', 'utils'),
        ('import awscli.customizations.utils as u', 'u'),
        ('import awscli.customizations.utils', UTILS),
    ],
)
def test_flags_each_way_of_binding_the_module(module_import, ref):
    text = (
        f'{module_import}\n'
        f'from {UTILS} import uni_print\n'
        f'{ref}.rename_argument(1)\n'
    )
    assert _hits(text) == [(1, 1)]


def test_flags_relative_imports():
    text = 'from . import utils\nfrom .utils import uni_print\nutils.uni_x\n'
    assert _hits(text) == [(1, 1)]


def test_flags_one_name_read_several_times():
    text = (
        f'from awscli.customizations import utils\n'
        f'from {UTILS} import uni_print\n'
        'utils.rename_argument(1)\n'
        'utils.rename_argument(2)\n'
    )
    assert _hits(text) == [(1, 1)]


def test_flags_imports_inside_module_level_try():
    text = (
        'try:\n'
        '    from awscli.customizations import utils\n'
        'except ImportError:\n'
        '    pass\n'
        f'from {UTILS} import uni_print\n'
        'utils.rename_argument(1)\n'
    )
    assert _hits(text) == [(2, 5)]


def test_flags_test_files():
    text = (
        'from awscli.customizations import utils\n'
        f'from {UTILS} import uni_print\n'
        'utils.rename_argument(1)\n'
    )
    assert _hits(text, 'tests/unit/customizations/test_x.py') == [(1, 1)]


@pytest.mark.parametrize(
    'body',
    [
        # Several names read through the module object.
        'utils.rename_argument(1)\nutils.get_policy_arn_suffix(1)\n',
        # The module object itself is needed, e.g. for patching.
        'patch.object(utils, "get_policy_arn_suffix")\n',
        'monkeypatch.setattr(utils, "get_policy_arn_suffix", 1)\n',
        'x = utils\nutils.rename_argument(1)\n',
        # Writes through the module object.
        'utils.rename_argument = None\n',
        'del utils.rename_argument\n',
        # Module dunders cannot be from-imported sensibly.
        'utils.__file__\n',
        # The name is rebound.
        'utils = None\nutils.rename_argument(1)\n',
        # Unused module imports are ruff's F401.
        '',
    ],
)
def test_allows_module_object_needed(body):
    text = (
        'from awscli.customizations import utils\n'
        f'from {UTILS} import uni_print\n'
        f'{body}'
    )
    assert _hits(text) == []


@pytest.mark.parametrize(
    'text',
    [
        # Only one import style.
        'from awscli.customizations import utils\nutils.uni_print(1)\n',
        f'from {UTILS} import uni_print\nuni_print(1)\n',
        # The from-import is inside a function.
        'from awscli.customizations import utils\n'
        'def f():\n'
        f'    from {UTILS} import uni_print\n'
        'utils.rename_argument(1)\n',
        # A package: ``from awscli import compat`` imports a submodule.
        'import awscli\nfrom awscli import compat\nawscli.x\n',
        # Not a first-party module.
        'import os.path\nfrom os.path import join\nos.path.exists(1)\n',
        # A dotted import also binds its first part for other modules.
        'import awscli.customizations.utils\n'
        f'from {UTILS} import uni_print\n'
        'awscli.compat.ensure_text_type(1)\n',
        'import awscli.customizations.utils\n'
        f'from {UTILS} import uni_print\n'
        'awscli.customizations.utils.rename_argument(1)\n'
        'awscli.compat.ensure_text_type(1)\n',
        # A dotted import whose first part is rebound or used bare.
        'import awscli.customizations.utils\n'
        f'from {UTILS} import uni_print\n'
        'awscli = None\n'
        'awscli.customizations.utils.rename_argument(1)\n',
        'import awscli.customizations.utils\n'
        f'from {UTILS} import uni_print\n'
        'f(awscli.customizations.utils)\n'
        'awscli.customizations.utils.rename_argument(1)\n',
        # A test patches the module attribute by its dotted path.
        'import awscli.compat\n'
        'from awscli.compat import compat_open\n'
        'awscli.compat.linux_distribution()\n',
        # The name read is already bound at module level, so adding it to
        # the from-import would clash.
        'from awscli.customizations import utils\n'
        f'from {UTILS} import uni_print\n'
        'def rename_argument(): pass\n'
        'utils.rename_argument(1)\n',
        'from awscli.customizations import utils\n'
        f'from {UTILS} import uni_print\n'
        'class rename_argument: pass\n'
        'utils.rename_argument(1)\n',
        'from awscli.customizations import utils\n'
        f'from {UTILS} import uni_print\n'
        'rename_argument = None\n'
        'utils.rename_argument(1)\n',
        'from awscli.customizations import utils\n'
        f'from {UTILS} import uni_print\n'
        'from os import rename_argument\n'
        'utils.rename_argument(1)\n',
        'from awscli.customizations import utils\n'
        f'from {UTILS} import uni_print as rename_argument\n'
        'utils.rename_argument(1)\n',
    ],
)
def test_allows(text):
    assert _hits(text) == []


def test_flags_a_name_also_from_imported_unaliased():
    # ``uni_print`` is bound by the from-import the fix would use.
    text = (
        'from awscli.customizations import utils\n'
        f'from {UTILS} import uni_print\n'
        'utils.uni_print(1)\n'
    )
    assert _hits(text) == [(1, 1)]


def test_suppressed():
    text = (
        f'from awscli.customizations import utils  # review-check: allow {RULE}'
        '\n'
        f'from {UTILS} import uni_print\n'
        'utils.rename_argument(1)\n'
    )
    assert check_snippet(RULE, PATH, text) == []


@pytest.mark.parametrize(
    'sources',
    [
        "mock.patch('pkg.mod.name')",
        'patch("pkg.mod.name", None)',
        "patch(f'{MODULE}.name')",
        "patch.object(mod, 'name')",
        'monkeypatch.setattr(pkg.mod, "name", 1)',
        "setattr(mod, 'name', 1)",
    ],
)
def test_is_patched(sources):
    assert _is_patched('pkg.mod', 'name', sources)


@pytest.mark.parametrize(
    'sources',
    [
        '',
        "mock.patch('pkg.mod.name_other')",
        "mock.patch('other.mod.name.x')",
        "patch.object(mod, 'names')",
        'mod.name()',
    ],
)
def test_is_not_patched(sources):
    assert not _is_patched('pkg.mod', 'name', sources)


@pytest.mark.parametrize(
    'sources',
    [
        "mock.patch('pkg.mod.name.attr')",
        'patch("pkg.mod.name.attr.deeper", None)',
    ],
)
def test_is_patched_through(sources):
    # ``pkg.mod.name`` is a module object bound in ``pkg.mod``; the patch
    # reaches the real module through it.
    assert _is_patched_through('pkg.mod', 'name', sources)


@pytest.mark.parametrize(
    'sources',
    [
        '',
        "mock.patch('pkg.mod.name')",
        "mock.patch('pkg.mod.names.attr')",
        "mock.patch('other.pkg.mod.name.attr')",
    ],
)
def test_is_not_patched_through(sources):
    assert not _is_patched_through('pkg.mod', 'name', sources)
