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
from review_checks.engine import load_rules
from review_checks.testing import check_snippet

RULE = 'blackbox-no-model-paths'
PATH = 'tests/blackbox/utils.py'


def found(text, path=PATH):
    return [
        (v.line, v.rule_id, v.message) for v in check_snippet(RULE, path, text)
    ]


def messages(text):
    return [message for _, _, message in found(text)]


def test_model_loading_from_pr_10591_is_flagged():
    text = (
        'import json\n'
        'from pathlib import Path\n'
        '\n'
        '_MODEL_DIR = (\n'
        '    Path(__file__).resolve().parents[2] / "awscli" / "botocore"'
        ' / "data"\n'
        ')\n'
        '\n'
        '\n'
        'def _load_model(service):\n'
        '    latest = sorted((_MODEL_DIR / service).iterdir())[-1]\n'
        '    with open(latest / "service-2.json") as f:\n'
        '        return json.load(f)\n'
    )
    assert [(line, msg.split(';')[0]) for line, _, msg in found(text)] == [
        (
            5,
            "string 'botocore' reaches into the implementation or its "
            'service models',
        ),
        (
            11,
            "string 'service-2.json' reaches into the implementation or "
            'its service models',
        ),
    ]


@pytest.mark.parametrize(
    'text, expected',
    [
        (
            'import importlib\nm = importlib.import_module("awscli.clidriver")\n',
            "dynamically imports implementation module 'awscli.clidriver'",
        ),
        (
            'from importlib import import_module\n'
            'm = import_module(name="s3transfer")\n',
            "dynamically imports implementation module 's3transfer'",
        ),
        (
            'm = __import__("botocore.session")\n',
            "dynamically imports implementation module 'botocore.session'",
        ),
        ('X = "s3transfer"\n', "string 's3transfer'"),
        (
            'RULES = "x/endpoint-rule-set-1.json"\n',
            "string 'endpoint-rule-set'",
        ),
        ('P = "data/s3/paginators-1.json"\n', "string 'paginators-1.json'"),
        ('W = "waiters-2.json"\n', "string 'waiters-2.json'"),
        ('DATA = f"{root}/botocore/data/s3"\n', "string 'botocore/data'"),
        (
            'DATA = "C:\\\\x\\\\botocore\\\\data"\n',
            "string 'botocore\\\\data'",
        ),
    ],
)
def test_flagged(text, expected):
    assert [m for m in messages(text) if expected in m]


@pytest.mark.parametrize(
    'text',
    [
        # Hard-coded wire values are the blackbox way.
        'EXPECTED_TARGET = "DynamoDB_20120810.ListTables"\n',
        # Static imports are left to ruff TID251.
        'import awscli\n',
        'from botocore.session import Session\n',
        # Unrelated dynamic imports.
        'import importlib\nm = importlib.import_module("tests.blackbox.utils")\n',
        'm = __import__("awscliv2_helper")\n',
        'm = __import__(name)\n',
        # Docstrings and comments may describe what the suite avoids.
        '"""Never read botocore/data or service-2.json here."""\n',
        'def f():\n    """Unlike botocore, s3transfer retries."""\n',
        'class A:\n    """See the endpoint-rule-set docs."""\n',
        '# botocore/data is off limits\nX = 1\n',
        # Only the whole package name is a path component.
        'NOTE = "the botocore library"\n',
        'NAME = "awscli"\n',
        'NAME = "my-service-2.yaml"\n',
    ],
)
def test_allowed(text):
    assert found(text) == []


def test_dynamic_import_is_reported_once():
    text = 'import importlib\nm = importlib.import_module("botocore")\n'
    assert messages(text) == [
        "dynamically imports implementation module 'botocore'"
    ]


def test_suppressed():
    text = (
        '# review-check: allow blackbox-no-model-paths -- plants a fake\n'
        'PLANTED = "service-2.json"\n'
    )
    assert found(text) == []


def test_unused_suppression_is_reported():
    text = 'X = 1  # review-check: allow blackbox-no-model-paths -- stale\n'
    assert [rule_id for _, rule_id, _ in found(text)] == ['unused-suppression']


@pytest.mark.parametrize(
    'path',
    [
        'tests/functional/test_x.py',
        'tests/unit/test_y.py',
        'tests/blackbox/README.md',
        'awscli/clidriver.py',
    ],
)
def test_other_files_are_out_of_scope(path):
    assert not load_rules()[RULE]().applies_to(path)


def test_nested_blackbox_files_are_in_scope():
    assert load_rules()[RULE]().applies_to('tests/blackbox/sub/test_x.py')
