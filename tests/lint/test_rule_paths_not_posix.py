# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import pytest
from lint.testing import check_snippet

RULE = 'paths-not-hardcoded-posix'
PATH = 'awscli/customizations/agenttoolkit/agents.py'


def check(source, path=PATH):
    return [(v.line, v.message) for v in check_snippet(RULE, path, source)]


def test_pr_10985_shown_cache_path_constant():
    source = """\
    # Where a sign-in with files keeps the SSO token, as lines show it.
    _SSO_CACHE_SHOWN = '~/.aws/sso/cache'
    """
    assert check(source, 'awscli/customizations/sso/file_move.py') == [
        (2, "`_SSO_CACHE_SHOWN` hard-codes the POSIX path '~/.aws/sso/cache'")
    ]


def test_pr_10917_display_label_with_slashes():
    source = '''\
    class DetectedAgent:
        @property
        def _display_skills_path(self):
            return f'~/{self.skills_paths[0]}'.rstrip('/')
    '''
    assert check(source) == [
        (4, "f-string builds a '~/...' path label with '/' separators")
    ]


def test_pr_10985_style_hard_coded_aws_dir_argument():
    source = '''\
    import os

    CACHE = os.path.expanduser('~/.aws/agent-registry/cache')
    '''
    assert check(source, 'awscli/customizations/sso/file_move.py') == [
        (
            3,
            "hard-coded POSIX path '~/.aws/agent-registry/cache' passed to "
            '`os.path.expanduser`',
        )
    ]


@pytest.mark.parametrize(
    'source',
    [
        "open('~/.aws/config')\n",
        "os.path.join(home, 'x/.aws/cli')\n",
        "os.makedirs('~/.kube')\n",
        "pathlib.Path('~/.aws/sso')\n",
        "Path('~/x')\n",
        "os.path.exists('~/.aws/credentials')\n",
        "label = f'~/{name}/skills'\n",
        "STATE_PATH = '~/.aws/cli/agent-toolkit/state.json'\n",
        "path: str = '~/.kube/config'\n",
    ],
)
def test_bad(source):
    assert len(check(source)) == 1


@pytest.mark.parametrize(
    'source',
    [
        "os.path.join(os.path.expanduser('~'), '.aws', 'sso', 'cache')\n",
        "os.path.expanduser('~')\n",
        # Prose and help text are not paths.
        "NOTE = 'Tokens are cached in ~/.aws/sso/cache.'\n",
        "arg = dict(help_text=f'~/{name} is used')\n",
        "DESCRIPTION = f'~/{name} holds the cache'\n",
        "open('https://example.com/.aws/x')\n",
        "label = f'{home}/{name}'\n",
        "label = f'~/fixed'\n",
        "USAGE = '~/.aws/config'\n",
        "agent = Agent(detection_path='~/.claude/')\n",
    ],
)
def test_good(source):
    assert check(source) == []
