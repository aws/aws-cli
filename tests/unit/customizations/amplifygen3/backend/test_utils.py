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
import re
import unittest
from unittest.mock import MagicMock

from awscli.bcdoc.restdoc import ReSTDocument
from awscli.customizations.amplifygen3.backend.utils import (
    branch_arn_from,
    build_branch_arg_table,
    build_target_arg_table,
    single_branch_arn,
)
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
    ValidationError,
)


_PLACEHOLDER = re.compile(r'<[a-z][a-z0-9 _-]*>')

_EXAMPLE_ARN = (
    'arn:aws:amplifygen3:<region>:<account>:app/<app>/environment/<env>/'
    'branch/<name>'
)


def _rendered(text):
    """``text`` as the help renderer emits it.

    ``help_text`` does not reach the terminal verbatim: the doc pipeline
    feeds it to bcdoc's ``DocStringParser``, which is an ``HTMLParser``.
    """
    doc = ReSTDocument()
    doc.include_doc_string(text)
    value = doc.getvalue()
    return value.decode('utf-8') if isinstance(value, bytes) else value


class TestBranchTargetingHelpSurvivesTheRenderer(unittest.TestCase):
    """The branch-targeting help these tables build is shared by every
    publishable-key, backend user and database leaf, so one unescaped
    placeholder here is wrong in ~17 help pages.

    Written bare, ``<region>`` and friends are each read as a start tag by
    the HTMLParser and dropped, which rendered the example as
    ``arn:aws:amplifygen3:::app//environment//branch/``.
    """

    TABLES = (
        ('build_branch_arg_table', build_branch_arg_table),
        ('build_target_arg_table', build_target_arg_table),
    )

    def test_the_example_arn_keeps_its_placeholders(self):
        for name, build in self.TABLES:
            with self.subTest(table=name):
                help_text = build('env help')['branch-arn'].documentation
                self.assertIn(_EXAMPLE_ARN, _rendered(help_text))

    def test_no_help_text_here_leaves_a_placeholder_unescaped(self):
        # The rule, not just this one example: a bare <...> anywhere in
        # these help strings is silently eaten, so write &lt;...&gt;.
        for name, build in self.TABLES:
            for arg_name, arg in build('env help').items():
                text = arg.documentation or ''
                with self.subTest(table=name, arg=arg_name):
                    found = _PLACEHOLDER.findall(text)
                    self.assertEqual(
                        found,
                        [],
                        f'--{arg_name} writes {found} bare; the help '
                        'renderer parses help text as HTML and drops it. '
                        'Write &lt;...&gt; instead.',
                    )

    def test_the_renderer_really_does_drop_a_bare_placeholder(self):
        # Pins the mechanism the other two tests rely on, so a future
        # reader can see why the escaping is there rather than deleting it.
        self.assertEqual(
            _rendered('app/<app>/environment/<env>'), 'app//environment/'
        )
        self.assertEqual(
            _rendered('app/&lt;app&gt;/environment/&lt;env&gt;'),
            'app/<app>/environment/<env>',
        )


class TestBranchArnFrom(unittest.TestCase):
    """The pick of the one branch, which takes the branches already listed so
    a caller that listed them does not list them again."""

    ARN = 'arn:aws:amplifygen3:us-east-1:123456789012:app/myapp/environment/preview/branch/'

    def _branches(self, *names):
        return [{'BranchArn': self.ARN + name} for name in names]

    def test_the_one_branch(self):
        self.assertEqual(
            branch_arn_from(self._branches('b1'), 'myapp', 'preview'),
            self.ARN + 'b1',
        )

    def test_no_branch_says_the_app_may_have_no_backend(self):
        with self.assertRaises(AmplifyResourceNotFoundError) as raised:
            branch_arn_from([], 'myapp', 'preview')
        message = str(raised.exception)
        self.assertIn(
            "No branch found for environment 'preview' of app 'myapp'", message
        )
        self.assertIn('no backend', message)

    def test_several_branches_are_named_with_their_git_branches(self):
        branches = self._branches('b1', 'b2')
        branches[1]['GitBranchName'] = 'feature'
        with self.assertRaises(ValidationError) as raised:
            branch_arn_from(branches, 'myapp', 'preview')
        lines = str(raised.exception).splitlines()
        self.assertEqual(
            lines[0],
            "The environment 'preview' of app 'myapp' has 2 branches. "
            'Pass --branch-arn with one of:',
        )
        self.assertEqual(lines[1], f'  {self.ARN}b1')
        self.assertEqual(lines[2], f'  {self.ARN}b2 (git branch feature)')

    def test_single_branch_arn_lists_once_and_picks_the_same_way(self):
        api = MagicMock()
        api.list_branches.return_value = self._branches('b1')
        self.assertEqual(
            single_branch_arn(api, 'myapp', 'preview'),
            self.ARN + 'b1',
        )
        api.list_branches.assert_called_once_with('myapp', 'preview')
        api.list_branches.return_value = self._branches('b1', 'b2')
        with self.assertRaises(ValidationError):
            single_branch_arn(api, 'myapp', 'preview')


if __name__ == '__main__':
    unittest.main()
