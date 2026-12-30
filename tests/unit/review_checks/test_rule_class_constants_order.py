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

from review_checks.testing import check_snippet

RULE = 'class-constants-before-methods'
PATH = 'awscli/customizations/foo/command.py'


def check(text, path=PATH):
    return check_snippet(RULE, path, textwrap.dedent(text))


def lines_of(violations):
    return [v.line for v in violations]


def test_constant_after_method_that_uses_it():
    # PR 11015: _TAG_HELP_NOTE was defined after _build_arg_table.
    vs = check(
        """\
        class DeployCommand(BasicCommand):
            NAME = 'deploy'

            def _build_arg_table(self):
                return build_tag_argument(note=self._TAG_HELP_NOTE)

            _TAG_HELP_NOTE = (
                'Tags ...'
            )
            _LIMIT: int = 5
            A = B = 1
        """
    )
    assert lines_of(vs) == [7, 10, 11]
    assert all(v.rule_id == RULE for v in vs)
    assert '`_TAG_HELP_NOTE` in `DeployCommand`' in vs[0].message
    assert '`_build_arg_table` (line 4)' in vs[0].message
    assert vs[0].col == 5


def test_nested_and_async_classes():
    vs = check(
        """\
        class Outer:
            async def run(self):
                pass

            class Inner:
                def m(self):
                    pass

                LATE = 1

            LATE_TOO = 2
        """
    )
    assert lines_of(vs) == [9, 11]


def test_constants_before_methods_are_allowed():
    vs = check(
        """\
        class Cmd:
            NAME = 'x'
            _HELP: str = 'help'

            class Inner:
                pass

            def m(self):
                pass
        """
    )
    assert vs == []


def test_constants_using_later_definitions_are_allowed():
    # Moving these above the first method would raise NameError or
    # change what they refer to.
    vs = check(
        """\
        class Cmd:
            def _a(self):
                pass

            class Inner:
                pass

            helper = staticmethod(len)

            _DISPATCH = {'a': _a}
            _BY_SELF = lambda self: self._a
            _NESTED = Inner
            _HELPER = helper
            _CHAINED = _DISPATCH
        """
    )
    assert vs == []


def test_other_statements_after_methods_are_allowed():
    vs = check(
        """\
        class Cmd:
            def m(self):
                pass

            not_constant = 1
            Mixed_Case = 2
            A, B = 1, 2
            self_attr.X = 3
            ANNOTATED_ONLY: int
            COUNTER += 1
            PLAIN = 1
            if TYPE_CHECKING:
                TYPE_ONLY = 1
        """
    )
    # Only ``PLAIN = 1`` is a plain constant assignment.
    assert lines_of(vs) == [11]


def test_enum_members_are_not_checked():
    vs = check(
        """\
        import enum

        class Color(enum.Enum):
            def label(self):
                return self.name

            RED = 1

        class Size(str, IntEnum):
            def label(self):
                return self.name

            SMALL = 1
        """
    )
    assert vs == []


def test_ordered_fields_are_not_checked():
    # Moving a field above a method reorders the generated __init__ or
    # tuple positions, so annotated names in these classes are fields.
    vs = check(
        """\
        import dataclasses
        from typing import NamedTuple

        class P(NamedTuple):
            A: int = 1
            def m(self):
                pass
            B: int = 2

        class T(typing.TypedDict):
            def m(self):
                pass
            B: int = 2

        @dataclass
        class D:
            def m(self):
                pass
            B: int = 2

        @dataclasses.dataclass(frozen=True)
        class F:
            def m(self):
                pass
            B: int = 2

        @attr.s
        class S:
            def m(self):
                pass
            B: int = 2

        @dataclass
        class Plain:
            def m(self):
                pass
            B: int = 2
            LIMIT = 3
        """
    )
    # A plain (unannotated) assignment in a dataclass is not a field.
    assert lines_of(vs) == [38]


def test_module_level_constants_are_not_checked():
    vs = check(
        """\
        def f():
            pass

        LATE = 1
        """
    )
    assert vs == []


def test_scope():
    from review_checks.engine import load_rules

    rule = load_rules()[RULE]()
    assert rule.applies_to('awscli/customizations/foo.py')
    assert rule.applies_to('awscli/botocore/client.py')
    assert rule.applies_to('awscli/s3transfer/manager.py')
    assert not rule.applies_to('tests/unit/test_foo.py')


def test_suppression():
    vs = check(
        """\
        class C:
            def m(self):
                pass

            LATE = 1  # review-check: allow class-constants-before-methods
            # review-check: allow class-constants-before-methods
            LATER = 2
        """
    )
    assert vs == []


def test_unused_suppression_is_reported():
    vs = check(
        """\
        class C:
            EARLY = 1  # review-check: allow class-constants-before-methods

            def m(self):
                pass
        """
    )
    assert [v.rule_id for v in vs] == ['bad-suppression']
