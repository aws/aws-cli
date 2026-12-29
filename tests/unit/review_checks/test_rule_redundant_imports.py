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
from review_checks.rules.redundant_imports import NoRedundantFunctionImports
from review_checks.testing import check_snippet

RULE_ID = NoRedundantFunctionImports.id
PATH = 'awscli/customizations/example/module.py'


def run(text, path=PATH):
    return check_snippet(
        NoRedundantFunctionImports, path, textwrap.dedent(text)
    )


def flagged(text, path=PATH):
    return [(v.line, v.col) for v in run(text, path) if v.rule_id == RULE_ID]


@pytest.mark.parametrize(
    'text, expected',
    [
        # The research example: hoist the name into the existing import.
        (
            """
            from awscli.compat import ensure_text_type

            def f():
                from awscli.compat import StringIO
            """,
            [(5, 5)],
        ),
        (
            """
            import json

            def f():
                import json
            """,
            [(5, 5)],
        ),
        (
            """
            import os.path

            def f():
                import os.path as osp
            """,
            [(5, 5)],
        ),
        # A capitalized name is a class or constant, not a submodule.
        (
            """
            import ctypes

            def f():
                from ctypes import Structure
            """,
            [(5, 5)],
        ),
        (
            """
            from awscli.compat import StringIO

            class C:
                async def f(self):
                    from awscli.compat import ensure_text_type
            """,
            [(6, 9)],
        ),
        (
            """
            import json

            def f():
                try:
                    import json
                except ImportError:
                    pass
            """,
            [(6, 9)],
        ),
    ],
)
def test_flags_redundant_function_import(text, expected):
    assert flagged(text) == expected


def test_reports_line_column_and_message():
    violations = run(
        """
        from awscli.compat import ensure_text_type

        def f():
            from awscli.compat import StringIO
        """
    )
    assert [(v.line, v.col, v.rule_id) for v in violations] == [
        (5, 5, RULE_ID)
    ]
    assert 'line 2' in violations[0].message
    assert '`awscli.compat`' in violations[0].message


def test_relative_import_matches_absolute_import():
    text = """
    from awscli.customizations.example._config import load

    def f():
        from ._config import CONFIG_FILENAME
    """
    assert flagged(text) == [(5, 5)]


def test_relative_import_from_package_init():
    text = """
    from .exceptions import BaseError

    def f():
        from awscli.customizations.example.exceptions import OtherError
    """
    path = 'awscli/customizations/example/__init__.py'
    assert flagged(text, path) == [(5, 5)]


def test_parent_relative_import():
    text = """
    from awscli.customizations.exceptions import ParamValidationError

    def f():
        from ..exceptions import ConfigurationError
    """
    assert flagged(text) == [(5, 5)]


def test_nested_function_reported_once():
    text = """
    import json

    def outer():
        def inner():
            import json
        return inner
    """
    assert flagged(text) == [(6, 9)]


def test_lowercase_name_from_first_party_plain_module_is_flagged():
    # awscli/compat.py is a file, so nothing imported from it is a
    # submodule.
    text = """
    from awscli.compat import StringIO

    def f():
        from awscli.compat import ensure_text_type
    """
    assert flagged(text) == [(5, 5)]


@pytest.mark.parametrize(
    'text',
    [
        # Different module, even if it is a submodule of a top import.
        """
        import botocore

        def f():
            import botocore.session
        """,
        """
        from awscli.compat import StringIO

        def f():
            from awscli.utils import write_exception
        """,
        # A lowercase name from a package may be a lazily loaded submodule.
        """
        import ctypes

        def f():
            from ctypes import wintypes
        """,
        """
        from awscli.customizations.amplifygen3.local import _db

        def f():
            from awscli.customizations.amplifygen3.local import run
        """,
        """
        from . import sibling

        def f():
            from . import other
        """,
        # Conditional top-level imports do not count.
        """
        from typing import TYPE_CHECKING

        if TYPE_CHECKING:
            from awscli.compat import StringIO

        def f():
            from awscli.compat import StringIO
        """,
        """
        try:
            import json
        except ImportError:
            json = None

        def f():
            import json
        """,
        # Imports outside functions.
        """
        import json

        class C:
            import json
        """,
        # Nothing at the top.
        """
        def f():
            import json

        def g():
            import json
        """,
    ],
)
def test_allows(text):
    assert flagged(text) == []


def test_top_level_import_after_function_still_counts():
    text = """
    def f():
        import json

    import json
    """
    assert flagged(text) == [(3, 5)]


def test_suppressed():
    text = """
    import json

    def f():
        import json  # review-check: allow no-redundant-function-imports
    """
    assert run(text) == []


def test_scope_excludes_tests():
    rule = NoRedundantFunctionImports()
    assert rule.applies_to('awscli/customizations/s3/utils.py')
    assert rule.applies_to('awscli/botocore/session.py')
    assert rule.applies_to('awscli/s3transfer/manager.py')
    assert not rule.applies_to('tests/unit/test_clidriver.py')
