# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.testing import check_snippet, lines_of

RULE = 'import-layering-contracts'


@pytest.mark.parametrize(
    'path, src',
    [
        (
            'awscli/botocore/credentials.py',
            'from awscli.customizations.credential_daemon import STORAGE\n',
        ),
        ('awscli/botocore/credentials.py', 'import awscli.clidriver\n'),
        ('awscli/botocore/credentials.py', 'import awscli\n'),
        ('awscli/botocore/credentials.py', 'from awscli import utils\n'),
        # Relative imports are resolved.
        ('awscli/botocore/credentials.py', 'from ..customizations import x\n'),
        ('awscli/botocore/docs/client.py', 'from ...clidriver import Y\n'),
        ('awscli/botocore/__init__.py', 'from .. import compat\n'),
        # Function-level imports count.
        (
            'awscli/botocore/utils.py',
            'def f():\n    from awscli.customizations import utils\n',
        ),
        (
            'awscli/botocore/utils.py',
            "import importlib\nm = importlib.import_module('awscli.utils')\n",
        ),
        (
            'awscli/s3transfer/manager.py',
            'from awscli.customizations import s3\n',
        ),
        ('awscli/s3transfer/manager.py', 'from ..compat import x\n'),
    ],
)
def test_bad(path, src):
    vs = check_snippet(RULE, path, src, dedent=False)
    assert len(vs) == 1, vs
    assert 'may only import' in vs[0].message


@pytest.mark.parametrize(
    'path, src',
    [
        # The vendored code's normal style: bare botocore/s3transfer.
        ('awscli/botocore/client.py', 'from botocore.utils import x\n'),
        ('awscli/botocore/client.py', 'import botocore.session\n'),
        ('awscli/botocore/client.py', 'from awscli.botocore import utils\n'),
        ('awscli/botocore/client.py', 'from . import utils\n'),
        ('awscli/botocore/docs/client.py', 'from ..utils import x\n'),
        ('awscli/s3transfer/manager.py', 'from awscli.s3transfer import x\n'),
        ('awscli/s3transfer/manager.py', 'from awscli.botocore import x\n'),
        ('awscli/s3transfer/manager.py', 'from s3transfer.utils import x\n'),
        ('awscli/s3transfer/manager.py', 'from .utils import x\n'),
        ('awscli/botocore/client.py', 'import awscrt\n'),
    ],
)
def test_good(path, src):
    assert check_snippet(RULE, path, src, dedent=False) == []


def test_out_of_scope_layers():
    with pytest.raises(AssertionError):
        check_snippet(RULE, 'awscli/clidriver.py', 'import awscli.utils\n')
    with pytest.raises(AssertionError):
        check_snippet(RULE, 'awscli/botocore/data/x.py', 'import awscli\n')


def test_enforced_on_whole_changed_file():
    src = 'import awscli.clidriver\nx = 1\n'
    vs = check_snippet(
        RULE,
        'awscli/botocore/x.py',
        src,
        mode='diff',
        status='M',
        added_lines={2},
    )
    assert lines_of(vs) == [1]
