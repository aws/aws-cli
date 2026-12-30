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
import textwrap

import pytest
from review_checks.rules.environ_copy_case import EnvironCopyUpperCaseKeys
from review_checks.testing import check_snippet

RULE_ID = EnvironCopyUpperCaseKeys.id


def check(source, path='awscli/customizations/mod.py'):
    return [
        (v.line, v.col, v.rule_id)
        for v in check_snippet(
            EnvironCopyUpperCaseKeys, path, textwrap.dedent(source)
        )
    ]


@pytest.mark.parametrize(
    'use, col',
    [
        ("env.pop('PSModulePath', None)", 5),
        ("env.get('Path')", 5),
        ("env.setdefault('PSModulePath', '')", 5),
        ("x = env['PSModulePath']", 9),
        ("del env['PSModulePath']", 9),
        ("x = 'PSModulePath' in env", 9),
        ("x = 'psmodulepath' not in env", 9),
    ],
)
def test_flags_non_upper_case_key_use(use, col):
    source = f'import os\n\ndef f():\n    env = os.environ.copy()\n    {use}\n'
    assert check(source) == [(5, col, RULE_ID)]


@pytest.mark.parametrize(
    'copy',
    [
        'os.environ.copy()',
        'dict(os.environ)',
        '{**os.environ}',
        'copy.copy(os.environ)',
    ],
)
def test_flags_every_way_to_copy(copy):
    source = f"""\
    import copy
    import os
    env = {copy}
    env.pop('PSModulePath', None)
    """
    assert check(source) == [(4, 1, RULE_ID)]


@pytest.mark.parametrize(
    'source, where',
    [
        # ``import os.path`` binds ``os`` too.
        (
            "import os.path\nenv = os.environ.copy()\nenv.pop('Path')\n",
            (3, 1),
        ),
        (
            "import os\nenv: dict = os.environ.copy()\nenv.pop('Path')\n",
            (3, 1),
        ),
        (
            "import os\nif (env := os.environ.copy()):\n    env.pop('Path')\n",
            (3, 5),
        ),
        # Rebinding to a copy again restarts tracking.
        (
            "import os\nenv = {}\nenv = os.environ.copy()\nenv.pop('Path')\n",
            (4, 1),
        ),
        # A binding takes effect after its value is evaluated.
        (
            "import os\nenv = os.environ.copy()\nenv = env.get('Path')\n",
            (3, 7),
        ),
    ],
)
def test_flags_other_bindings(source, where):
    assert check(source) == [(*where, RULE_ID)]


def test_flags_in_class_body_and_lambda():
    source = """\
    import os

    class A:
        env = os.environ.copy()
        path = env.get('Path')
        get = lambda: env.get('Path')
    """
    assert check(source) == [(5, 12, RULE_ID), (6, 19, RULE_ID)]


def test_reports_line_and_column():
    source = """\
    import os

    def f():
        env = os.environ.copy()
        value = env.get('Path')
    """
    assert check(source) == [(5, 13, RULE_ID)]


def test_message_suggests_upper_case_key():
    source = "import os\nenv = os.environ.copy()\nenv.pop('PSModulePath')\n"
    [violation] = check_snippet(
        EnvironCopyUpperCaseKeys, 'awscli/mod.py', source
    )
    assert "'PSMODULEPATH'" in violation.message


def test_follows_aliases_and_copies_of_copies():
    source = """\
    import os as _os
    from os import environ as e

    def f():
        a = _os.environ.copy()
        b = a.copy()
        c = dict(e)
        b.pop('Path')
        c.pop('Path')
    """
    assert check(source) == [(8, 5, RULE_ID), (9, 5, RULE_ID)]


def test_tracks_attribute_targets():
    source = """\
    import os

    class A:
        def f(self):
            self.env = os.environ.copy()
            self.env.pop('PSModulePath')
    """
    assert check(source) == [(6, 9, RULE_ID)]


@pytest.mark.parametrize(
    'source',
    [
        # Upper-case keys are what the copy holds.
        "import os\nenv = os.environ.copy()\nenv.pop('PSMODULEPATH')\n",
        "import os\nenv = os.environ.copy()\nx = env['AWS_PROFILE']\n",
        "import os\nenv = dict(os.environ)\nx = 'NO_PROXY' in env\n",
        # Setting a key is not a lookup.
        "import os\nenv = os.environ.copy()\nenv['PSModulePath'] = ''\n",
        # os.environ itself is case-insensitive on Windows.
        "import os\nos.environ.pop('PSModulePath', None)\n",
        "import os\nx = os.environ.get('Path')\n",
        "import os\nx = 'Path' in os.environ\n",
        # The fixed pattern from awscli/customizations/update.py.
        "import os\n"
        'env = {k: v for k, v in os.environ.items()\n'
        "       if k.upper() != 'PSMODULEPATH'}\n",
        # Non-constant keys and other dicts are not checked.
        "import os\nenv = os.environ.copy()\nenv.pop(name)\n",
        "import os\nenv = {}\nenv.pop('Path')\n",
        "import os\nenv = os.environ.copy(extra)\nenv.pop('Path')\n",
        "import os\nenv = dict(os.environ, A='1')\nenv.pop('Path')\n",
        # No os import: environ is something else.
        "env = environ.copy()\nenv.pop('Path')\n",
        # Tracking follows source order and stops at a rebinding.
        "import os\nenv = os.environ.copy()\nenv = {}\nenv.pop('Path')\n",
        "import os\nenv = os.environ.copy()\ndel env\nenv = {}\n"
        "env.pop('Path')\n",
        "import os\nenv = os.environ.copy()\nenv, x = {}, 1\n"
        "env.pop('Path')\n",
        "import os\nenv.pop('Path')\nenv = os.environ.copy()\n",
        "import os\nenv: dict = {}\nenv.pop('Path')\n",
        # ``import os.path as p`` does not bind ``os``.
        "import os.path as p\nenv = os.environ.copy()\nenv.pop('Path')\n",
        # Digits and underscores have no case.
        "import os\nenv = os.environ.copy()\nenv.pop('AWS_1_X')\n",
        # A loop or with target rebinds the name.
        "import os\nenv = os.environ.copy()\n"
        "for env in [{}]:\n    env.pop('Path')\n",
        "import os\nenv = os.environ.copy()\n"
        "with open(x) as env:\n    env.pop('Path')\n",
    ],
)
def test_allowed(source):
    assert check(source) == []


def test_copies_do_not_leak_across_functions():
    source = """\
    import os

    def f():
        env = os.environ.copy()
        return env

    def g(env):
        env.pop('Path')
    """
    assert check(source) == []


def test_nested_function_is_its_own_scope():
    source = """\
    import os

    def f():
        env = os.environ.copy()

        def g():
            env = {}
            env.pop('Path')

        env.pop('Path')
    """
    assert check(source) == [(10, 5, RULE_ID)]


def test_suppressed():
    source = """\
    import os
    env = os.environ.copy()
    # review-check: allow environ-copy-upper-case-keys
    env.pop('http_proxy')
    env.pop('no_proxy')  # review-check: allow environ-copy-upper-case-keys
    """
    assert check(source) == []


def test_applies_to_extensionless_python_scripts():
    source = "#!/usr/bin/env python\nimport os\nenv = dict(os.environ)\n" + (
        "env.pop('Path')\n"
    )
    assert check(source, path='scripts/ci/run-thing') == [(4, 1, RULE_ID)]


def test_skips_non_python_files():
    assert check("env.pop('Path')\n", path='docs/notes.txt') == []
