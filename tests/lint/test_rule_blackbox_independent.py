# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.engine import load_rules
from lint.testing import check_snippet, lines_of

RULE = 'blackbox-implementation-independent'
PATH = 'tests/blackbox/utils.py'


def messages(source, path=PATH):
    return [v.message for v in check_snippet(RULE, path, source)]


def test_pr_10591_model_dir_and_service_json_are_flagged():
    # The code the reviewer objected to in PR 10591.
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import json
        from pathlib import Path

        _MODEL_DIR = (
            Path(__file__).resolve().parents[2] / "awscli" / "botocore" / "data"
        )


        def _load_model(service):
            service_dir = _MODEL_DIR / service
            latest = sorted(service_dir.iterdir())[-1]
            with open(latest / "service-2.json") as f:
                return json.load(f)
        ''',
    )
    assert [(v.line, v.message) for v in vs] == [
        (
            5,
            "string 'botocore' reaches into the implementation or its "
            'service models',
        ),
        (
            12,
            "string 'service-2.json' reaches into the implementation or its "
            'service models',
        ),
    ]


@pytest.mark.parametrize(
    'source, expected',
    [
        (
            'import importlib\nm = importlib.import_module("awscli.clidriver")\n',
            'dynamically imports implementation module `awscli.clidriver`',
        ),
        (
            'm = __import__("botocore")\n',
            'dynamically imports implementation module `botocore`',
        ),
        (
            'RULES = "x/endpoint-rule-set-1.json"\n',
            "string 'endpoint-rule-set' reaches into the implementation or "
            'its service models',
        ),
        (
            'DATA = f"{root}/botocore/data/s3"\n',
            "string 'botocore/data' reaches into the implementation or its "
            'service models',
        ),
    ],
)
def test_bad(source, expected):
    assert expected in messages(source)


@pytest.mark.parametrize(
    'source',
    [
        # Wire-level expectations are the blackbox way.
        'EXPECTED_TARGET = "DynamoDB_20120810.ListTables"\n',
        # Static imports are ruff TID251 (tests/blackbox/ruff.toml).
        'import awscli\n',
        'from botocore.session import Session\n',
        'from localstub.server import AsyncHTTPTestServer\n',
        'from tests.blackbox.utils import run_cli\n',
        'from . import utils\n',
        # Docstrings may describe what the suite avoids.
        '"""Never read botocore/data or service-2.json here."""\n',
        'def f():\n    """Unlike botocore, ..."""\n',
        'class A:\n    """See endpoint-rule-set docs."""\n',
        # Mentions inside comments are not code.
        '# botocore/data is off limits\nX = 1\n',
        'NOTE = "the botocore library"\n',
        'import awscliv2_helper\n',
    ],
)
def test_good(source):
    assert messages(source) == []


def test_inline_allow_for_planted_model_files():
    vs = check_snippet(
        RULE,
        'tests/blackbox/test_working_directory.py',
        '''\
        # lint: allow blackbox-implementation-independent -- plants a fake
        PLANTED = "service-2.json"
        ''',
    )
    assert vs == []


@pytest.mark.parametrize(
    'path',
    [
        'tests/adversarial/catalog.py',
        'tests/adversarial/harness/wire.py',
        'tests/blackbox/adversarial/gen.py',
        'tests/functional/test_x.py',
    ],
)
def test_adversarial_and_other_suites_are_out_of_scope(path):
    rule = load_rules()[RULE]()
    assert not rule.applies_to(path)


def test_always_enforced_on_touched_files():
    # diff_only=False: an old violation in a touched file is reported.
    vs = check_snippet(
        RULE,
        PATH,
        'm = __import__("botocore.session")\nX = 1\n',
        mode='diff',
        status='M',
        added_lines={2},
    )
    assert lines_of(vs) == [1]
