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
"""gen_types_format: each layout rule against what Prettier 3 prints.

Every expected string is Prettier 3.8.3's output (``--parser typescript
--no-semi``) for the same input, so a rule that drifts from Prettier fails here.
"""

import unittest

from awscli.customizations.amplifygen3.backend_core import (
    gen_types_format as fmt,
)


# (rule, unformatted type, what Prettier prints for "export type T = <type>")
TYPE_CASES = [
    (
        'quoted keys lose their quotes only when they are identifiers',
        '{\n  "ok": string,"needs-quote": number,"123": string,"café": boolean,"has space"?: null\n}',
        'export type T = {\n  ok: string\n  "needs-quote": number\n  "123": string\n  café: boolean\n  "has space"?: null\n}\n',
    ),
    (
        'an object with no newline after its brace stays inline when it fits',
        '{ "Args": { "p_id": string }; "Returns": number }',
        'export type T = { Args: { p_id: string }; Returns: number }\n',
    ),
    (
        'an inline object breaks when it does not fit',
        '{ Args: { "p_id": string,"p_name"?: string,"p_other_long_name": number }; Returns: { "aaaaaaa": string }[] }',
        'export type T = {\n  Args: { p_id: string; p_name?: string; p_other_long_name: number }\n  Returns: { aaaaaaa: string }[]\n}\n',
    ),
    (
        'a union breaks one member per line',
        '{\n  "status": "ONLINE"|"OFFLINE"|"AWAY_FROM_KEYBOARD_FOR_A_LONG_TIME"|"SOMETHING_ELSE_ENTIRELY"|"MORE"\n}',
        'export type T = {\n  status:\n    | "ONLINE"\n    | "OFFLINE"\n    | "AWAY_FROM_KEYBOARD_FOR_A_LONG_TIME"\n    | "SOMETHING_ELSE_ENTIRELY"\n    | "MORE"\n}\n',
    ),
    (
        'an object type unioned with null hugs',
        '{\n  "cc": { "a": string,"b": number,"cccccccccccccccccccc": string,"ddddddddddddddddddddddddd": number } | null\n}',
        'export type T = {\n  cc: {\n    a: string\n    b: number\n    cccccccccccccccccccc: string\n    ddddddddddddddddddddddddd: number\n  } | null\n}\n',
    ),
    (
        'a generic reference unioned with null hugs',
        '{\n  "very_long_column_name_that_goes_on_and_on_and_on_and_on": Record<string, unknown> | null\n}',
        'export type T = {\n  very_long_column_name_that_goes_on_and_on_and_on_and_on: Record<\n    string,\n    unknown\n  > | null\n}\n',
    ),
    (
        'a union inside an array keeps its parentheses and breaks inside them',
        '{\n  "arr": ("ONLINE"|"OFFLINE"|"AWAY_FROM_KEYBOARD_FOR_A_LONG_TIME"|"SOMETHING_ELSE_ENTIRELY")[] | null\n}',
        'export type T = {\n  arr:\n    | (\n        | "ONLINE"\n        | "OFFLINE"\n        | "AWAY_FROM_KEYBOARD_FOR_A_LONG_TIME"\n        | "SOMETHING_ELSE_ENTIRELY"\n      )[]\n    | null\n}\n',
    ),
    (
        'parentheses around a single type in an array go',
        '{\n  "u": (string)[],"t": ("a"|"b")[] | null\n}',
        'export type T = {\n  u: string[]\n  t: ("a" | "b")[] | null\n}\n',
    ),
    (
        'indexed access takes double quotes',
        '{\n  "s": Database["public"][\'Enums\']["user_status"] | null\n}',
        'export type T = {\n  s: Database["public"]["Enums"]["user_status"] | null\n}\n',
    ),
    (
        'tuples of objects break with a trailing comma, and empty ones collapse',
        '{\n  Relationships: [\n    {\n      foreignKeyName: "a_fkey"\n      columns: ["user_id"]\nisOneToOne: false\n    }\n  ]\n  Empty: [\n    \n  ]\n}',
        'export type T = {\n  Relationships: [\n    {\n      foreignKeyName: "a_fkey"\n      columns: ["user_id"]\n      isOneToOne: false\n    },\n  ]\n  Empty: []\n}\n',
    ),
    (
        'an object and a string intersect',
        '{\n  "e": { error: true } & "Could not choose the best candidate function between: public.f(), public.f( => text)."\n  "e2": { error: true } & "short"\n}',
        'export type T = {\n  e: {\n    error: true\n  } & "Could not choose the best candidate function between: public.f(), public.f( => text)."\n  e2: { error: true } & "short"\n}\n',
    ),
    (
        'a mapped never member and comments stay',
        '{\n  // a comment\n  [_ in never]: never\n}',
        'export type T = {\n  // a comment\n  [_ in never]: never\n}\n',
    ),
    (
        'strings with a double quote take single quotes',
        '{\n  "x": "b\\"c"|"d\'e"|"\\"\'"\n}',
        'export type T = {\n  x: \'b"c\' | "d\'e" | "\\"\'"\n}\n',
    ),
    (
        'wide characters count double',
        '{\n  "k": "漢字テキスト漢字テキスト"|"漢字テキスト漢字テキスト"|"漢字テキ"\n}',
        'export type T = {\n  k: "漢字テキスト漢字テキスト" | "漢字テキスト漢字テキスト" | "漢字テキ"\n}\n',
    ),
    (
        'function overloads that fit stay on one line each',
        '{\n  "fn": { Args: never; Returns: number } | { Args: { "x": number }; Returns: string } | { Args: { "y": string }; Returns: string }\n}',
        'export type T = {\n  fn:\n    | { Args: never; Returns: number }\n    | { Args: { x: number }; Returns: string }\n    | { Args: { y: string }; Returns: string }\n}\n',
    ),
    (
        'a union keeps its parentheses under indexed access',
        '{\n  "a": (Aaa | Bbb)["k"]\n}',
        'export type T = {\n  a: (Aaa | Bbb)["k"]\n}\n',
    ),
    (
        'an intersection keeps its parentheses under keyof',
        '{\n  "a": keyof (Aaa & Bbb)\n}',
        'export type T = {\n  a: keyof (Aaa & Bbb)\n}\n',
    ),
    (
        'a union keeps its parentheses inside an intersection',
        '{\n  "a": (Aaa | Bbb) & Ccc\n}',
        'export type T = {\n  a: (Aaa | Bbb) & Ccc\n}\n',
    ),
    (
        'parentheses that change nothing go',
        '{\n  "a": (Aaa | Bbb),"b": ((string))[]\n}',
        'export type T = {\n  a: Aaa | Bbb\n  b: string[]\n}\n',
    ),
    (
        'a trailing comment leaves no empty line',
        '{\n  "a": string\n  // tail\n}',
        'export type T = {\n  a: string\n  // tail\n}\n',
    ),
    (
        'one empty line between members stays',
        '{\n  "a": string\n\n\n  "b": string\n}',
        'export type T = {\n  a: string\n\n  b: string\n}\n',
    ),
    (
        'an object type unioned with undefined does not hug',
        '{\n  "xxxxxxxxxxxxxxxxxxxxxxxxxx": { "aaaaaaaaaaaaa": string,"bbbbbbbbbbbbbbbbb": number } | undefined\n}',
        'export type T = {\n  xxxxxxxxxxxxxxxxxxxxxxxxxx:\n    | { aaaaaaaaaaaaa: string; bbbbbbbbbbbbbbbbb: number }\n    | undefined\n}\n',
    ),
    (
        'a union in a tuple of several types breaks inside parentheses',
        '{\n  "t": ["ONLINE"|"OFFLINE"|"AWAY_FROM_KEYBOARD_FOR_A_LONG_TIME"|"SOMETHING_ELSE_ENTIRELY", string]\n}',
        'export type T = {\n  t: [\n    (\n      | "ONLINE"\n      | "OFFLINE"\n      | "AWAY_FROM_KEYBOARD_FOR_A_LONG_TIME"\n      | "SOMETHING_ELSE_ENTIRELY"\n    ),\n    string,\n  ]\n}\n',
    ),
    (
        'an emoji sequence counts as two columns',
        '{\n  "k": "👨\u200d👩\u200d👧👨\u200d👩\u200d👧👨\u200d👩\u200d👧xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx" | "yy"\n}',
        'export type T = {\n  k: "👨\u200d👩\u200d👧👨\u200d👩\u200d👧👨\u200d👩\u200d👧xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx" | "yy"\n}\n',
    ),
    (
        'a combining mark outside U+0300-U+036F counts',
        '{\n  "k": "กุกุกุกุกุกุกุกุกุกุกุxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx" | "yy"\n}',
        'export type T = {\n  k: "กุกุกุกุกุกุกุกุกุกุกุxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx" | "yy"\n}\n',
    ),
    (
        'a key with a character outside the BMP keeps its quotes',
        '{\n  "𠀀": string,"été": string\n}',
        'export type T = {\n  "𠀀": string\n  été: string\n}\n',
    ),
]

CONST_CASES = [
    (
        'constants break arrays that do not fit, with trailing commas',
        '{\n  "public": {\n          Enums: {\n            "mood": ["happy", "sad"],"long_enum_name_here": ["AAAAAAAAAAAA", "BBBBBBBBBBBBBBBB", "CCCCCCCCCCCCCC", "DDDD"]\n          }\n        },"other": {\n          Enums: {\n            \n          }\n        }\n}',
        'export const C = {\n  public: {\n    Enums: {\n      mood: ["happy", "sad"],\n      long_enum_name_here: [\n        "AAAAAAAAAAAA",\n        "BBBBBBBBBBBBBBBB",\n        "CCCCCCCCCCCCCC",\n        "DDDD",\n      ],\n    },\n  },\n  other: {\n    Enums: {},\n  },\n} as const\n',
    ),
]


class TestPrettierRules(unittest.TestCase):
    def test_type_alias_rules(self):
        for rule, source, expected in TYPE_CASES:
            with self.subTest(rule=rule):
                self.assertEqual(
                    fmt.format_type_alias("export type T = ", source), expected
                )

    def test_const_object_rules(self):
        for rule, source, expected in CONST_CASES:
            with self.subTest(rule=rule):
                self.assertEqual(
                    fmt.format_const_object(
                        "export const C = ", source, " as const"
                    ),
                    expected,
                )

    def test_text_it_cannot_read_is_an_error(self):
        for source in (
            "{ a: }",
            "{ a: string",
            "{ a: string } }",
            "{ @: x }",
            "{ [_ in never",
            "[",
        ):
            with self.subTest(source=source):
                with self.assertRaises(fmt.FormatError):
                    fmt.format_type_alias("export type T = ", source)


if __name__ == "__main__":
    unittest.main()
