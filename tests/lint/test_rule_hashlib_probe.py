# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.testing import check_snippet

RULE = 'hashlib-probe-catches-attributeerror'


def check(source, path='awscli/customizations/s3/x.py'):
    return [(v.line, v.message) for v in check_snippet(RULE, path, source)]


# compat.py before PR 10735.
BEFORE_10735 = '''\
import hashlib

try:
    hashlib.md5()
    MD5_AVAILABLE = True
except ValueError:
    MD5_AVAILABLE = False
'''


def test_pr_10735_probe_catching_only_valueerror():
    assert check(BEFORE_10735, 'awscli/botocore/compat.py') == [
        (
            6,
            'probe of `hashlib.md5()` catches ValueError but not '
            'AttributeError (hashlib without md5 on FIPS builds)',
        )
    ]


def test_pr_10735_fix_passes():
    fixed = BEFORE_10735.replace(
        'except ValueError:', 'except (AttributeError, ValueError):'
    )
    assert check(fixed, 'awscli/botocore/compat.py') == []


@pytest.mark.parametrize(
    'source',
    [
        'import hashlib\n\ndef f(b):\n    return hashlib.md5(b).hexdigest()\n',
        'import hashlib\ntry:\n    h = hashlib.md5()\nexcept ValueError:\n'
        '    h = None\n',
        'from hashlib import md5\n',
    ],
)
def test_direct_md5_outside_compat_is_flagged(source):
    assert check(source)


@pytest.mark.parametrize(
    'source',
    [
        'from awscli.botocore.compat import get_md5\nh = get_md5()\n',
        'import hashlib\nh = hashlib.sha256(b"x")\n',
        'import hashlib\ntry:\n    h = hashlib.md5()\n'
        'except (AttributeError, ValueError):\n    h = None\n',
        'import hashlib\ntry:\n    h = hashlib.md5()\nexcept Exception:\n'
        '    h = None\n',
        # Hashing real data inside a parser's try is not a probe.
        'import hashlib\ntry:\n    d = hashlib.sha384(data).digest()\n'
        '    parse(d)\nexcept (IndexError, ValueError):\n    raise\n',
        'from hashlib import sha1\n',
    ],
)
def test_good(source):
    assert check(source) == []


def test_compat_may_call_md5_directly():
    source = (
        'import hashlib\n\ndef get_md5(*args, **kwargs):\n'
        '    return hashlib.md5(*args, **kwargs)\n'
    )
    assert check(source, 'awscli/botocore/compat.py') == []


def test_probe_of_other_algorithm_also_needs_attributeerror():
    source = (
        'import hashlib\ntry:\n    hashlib.new("sha3_256")\n'
        'except ValueError:\n    pass\n'
    )
    assert [line for line, _ in check(source)] == [4]
