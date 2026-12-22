# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from lint.testing import check_snippet, lines_of

RULE = 'literal-regex-replacement'
PATH = 'awscli/redaction.py'


def test_pr_10713_registry_replacement_is_flagged():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import re

        _REDACTIONS = []

        def register_redaction(pattern, replacement):
            _REDACTIONS.append((re.compile(pattern), replacement))

        def _redact_text(text):
            for pattern, replacement in _REDACTIONS:
                text = pattern.sub(replacement, text)
            return text
        ''',
    )
    assert lines_of(vs) == [10]
    assert '`replacement`' in vs[0].message


def test_opaque_forms():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import re

        class RegexFilter:
            def filter_text(self, text, repls):
                regex = self._get_regex()
                a = regex.subn(self._replacement, text)
                b = re.sub(r'x', repls[0], text)
                c = re.sub(r'x', repl=self.r, string=text)
                return a, b, c
        ''',
    )
    assert lines_of(vs) == [6, 7, 8]


def test_visible_replacements_are_fine():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import functools
        import re

        _REDACTED = '<redacted>'
        _HOST_RE = re.compile(r'h')

        def replacement(match):
            return 'x'

        def f(text, name, value):
            repl = functools.partial(str.upper)
            text = re.sub(r'a', 'literal \\\\1', text)
            text = re.sub(r'a', rf'\\g<1>{name}', text)
            text = re.sub(r'a', '\\\\1' + name, text)
            text = re.sub(r'a', lambda _: value, text)
            text = _HOST_RE.sub(_REDACTED, text)
            text = _HOST_RE.sub(replacement, text)
            text = _HOST_RE.sub(repl, text)
            text = other.sub(value, text)
            return text
        ''',
    )
    assert vs == []


def test_name_bound_to_template_with_backslash_is_opaque():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import re
        _BACKREF = '\\\\1'

        def f(text):
            return re.sub(r'(a)', _BACKREF, text)
        ''',
    )
    assert lines_of(vs) == [5]


def test_diff_and_suppression():
    src = '''\
    import re
    def f(pattern, r, t):
        a = pattern.sub(r, t)
        return pattern.sub(r, t)  # lint: allow literal-regex-replacement -- r is a callable
    '''
    vs = check_snippet(
        RULE, PATH, src, mode='diff', status='M', added_lines={4}
    )
    assert vs == []
    assert lines_of(check_snippet(RULE, PATH, src)) == [3]
