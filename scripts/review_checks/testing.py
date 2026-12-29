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
"""Helpers for rule tests: run a rule on an in-memory file."""

from review_checks.core import FileContext
from review_checks.engine import check_file, load_rules


def check_snippet(rule, path, text):
    """The violations ``rule`` (a class or id) reports for ``text`` at
    ``path``, after suppressions, including suppression problems.

    Fails if the rule's scope does not cover ``path``, so a test cannot
    silently check nothing.
    """
    all_rules = load_rules()
    if isinstance(rule, str):
        rule = all_rules[rule]
    instance = rule()
    assert instance.applies_to(path), f'{rule.id} does not apply to {path}'
    known_ids = set(all_rules) | {rule.id}
    return check_file(FileContext(path, text), [instance], known_ids)
