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
"""Lay out the ``gen-types`` TypeScript the way Prettier does.

postgres-meta builds its ``Database`` type as unformatted text and runs it
through Prettier (``parser: "typescript"``, ``semi: false``, every other
option at its default) before serving it. :mod:`gen_types_core` ports the
text; this module ports the Prettier step for the TypeScript that text holds,
so ``gen-types`` writes what postgres-meta serves with no Node dependency.

It parses the subset of TypeScript :mod:`gen_types_core` writes -- object type
literals, tuples, unions, intersections, array types, indexed access, type
references, string/number/keyword types, and the ``Constants`` object
literal -- and prints it with Prettier's layout algorithm (Wadler-style
groups that break when they do not fit in 80 columns) and Prettier's rules
for those nodes: an object that has a newline after its ``{`` in the source
stays expanded, a member key loses its quotes when it is an identifier,
strings take double quotes unless that means more escapes, a union that
breaks puts each member on a ``| `` line, and an object type unioned only with
``null`` hugs. The tests hold the output to Prettier 3's.
"""

import re
import unicodedata

__all__ = ['format_type_alias', 'format_const_object', 'WIDTH']

WIDTH = 80


class FormatError(ValueError):
    """The text is not TypeScript of the shape :mod:`gen_types_core` writes."""


# --- docs + printer (Prettier's algorithm, cut to what these nodes use) ------


class _Group:
    __slots__ = ('contents', 'brk')

    def __init__(self, contents, brk=False):
        self.contents = contents
        self.brk = brk


class _Indent:
    __slots__ = ('contents', 'by')

    def __init__(self, contents, by=None):
        self.contents = contents
        self.by = by  # None: one indentation level (2); n: align by n spaces


class _IfBreak:
    __slots__ = ('broken', 'flat')

    def __init__(self, broken, flat=''):
        self.broken = broken
        self.flat = flat


class _Line:
    __slots__ = ('soft', 'hard')

    def __init__(self, soft=False, hard=False):
        self.soft = soft
        self.hard = hard


class _BreakParent:
    """Breaks the groups around it and prints nothing."""


LINE = _Line()
SOFTLINE = _Line(soft=True)
HARDLINE = _Line(hard=True)
BREAK_PARENT = _BreakParent()


def _join(sep, docs):
    out = []
    for i, doc in enumerate(docs):
        if i:
            out.append(sep)
        out.append(doc)
    return out


def _propagate_breaks(doc):
    """Mark every group holding a hard line or a broken group as broken."""
    if isinstance(doc, list):
        return any([_propagate_breaks(d) for d in doc])
    if isinstance(doc, _Group):
        if _propagate_breaks(doc.contents):
            doc.brk = True
        return doc.brk
    if isinstance(doc, _Indent):
        return _propagate_breaks(doc.contents)
    if isinstance(doc, _IfBreak):
        return any(
            [_propagate_breaks(doc.broken), _propagate_breaks(doc.flat)]
        )
    if isinstance(doc, _Line):
        return doc.hard
    return isinstance(doc, _BreakParent)


# An emoji and what joins or modifies it (ZWJ sequences, VS16, skin tones):
# Prettier's getStringWidth counts each such sequence as 2 columns.
_EMOJI = (
    '[\u2600-\u27bf\u2b00-\u2bff\U0001f000-\U0001faff]'
    '(?:\ufe0f|[\U0001f3fb-\U0001f3ff])*'
)
_EMOJI_SEQUENCE = re.compile(f'{_EMOJI}(?:\u200d{_EMOJI})*')


def _width(text):
    """Display width, as Prettier's getStringWidth: an emoji sequence is 2,
    a C0/C1 control or a U+0300-U+036F combining mark is 0, an East Asian
    wide or fullwidth character is 2, anything else 1."""
    if text.isascii():
        return len(text)
    text = _EMOJI_SEQUENCE.sub('  ', text)
    width = 0
    for c in text:
        code = ord(c)
        if code <= 0x1F or 0x7F <= code <= 0x9F or 0x300 <= code <= 0x36F:
            continue
        width += 2 if unicodedata.east_asian_width(c) in ('W', 'F') else 1
    return width


_BREAK, _FLAT = 1, 0


def _fits(next_cmd, rest, width):
    """Whether ``next_cmd`` fits in ``width`` columns, read flat up to the
    first line break that the remaining commands would print."""
    cmds = [next_cmd]
    rest_idx = len(rest)
    while width >= 0:
        if not cmds:
            if rest_idx == 0:
                return True
            rest_idx -= 1
            cmds.append(rest[rest_idx])
            continue
        ind, mode, doc = cmds.pop()
        if isinstance(doc, str):
            width -= _width(doc)
        elif isinstance(doc, list):
            for d in reversed(doc):
                cmds.append((ind, mode, d))
        elif isinstance(doc, _Indent):
            cmds.append((ind, mode, doc.contents))
        elif isinstance(doc, _Group):
            cmds.append((ind, _BREAK if doc.brk else mode, doc.contents))
        elif isinstance(doc, _IfBreak):
            cmds.append(
                (ind, mode, doc.broken if mode == _BREAK else doc.flat)
            )
        elif isinstance(doc, _Line):
            if mode == _BREAK or doc.hard:
                return True
            if not doc.soft:
                width -= 1
    return False


def _print(doc):
    _propagate_breaks(doc)
    out = []
    pos = 0
    cmds = [(0, _BREAK, doc)]
    while cmds:
        ind, mode, d = cmds.pop()
        if isinstance(d, str):
            out.append(d)
            pos += _width(d)
        elif isinstance(d, list):
            for x in reversed(d):
                cmds.append((ind, mode, x))
        elif isinstance(d, _Indent):
            cmds.append(
                (ind + (2 if d.by is None else d.by), mode, d.contents)
            )
        elif isinstance(d, _Group):
            if mode == _FLAT and not d.brk:
                cmds.append((ind, _FLAT, d.contents))
            elif not d.brk and _fits(
                (ind, _FLAT, d.contents), cmds, WIDTH - pos
            ):
                cmds.append((ind, _FLAT, d.contents))
            else:
                cmds.append((ind, _BREAK, d.contents))
        elif isinstance(d, _IfBreak):
            cmds.append((ind, mode, d.broken if mode == _BREAK else d.flat))
        elif isinstance(d, _Line):
            if mode == _FLAT and not d.hard:
                if not d.soft:
                    out.append(' ')
                    pos += 1
                continue
            # Trim the trailing whitespace a broken line leaves, as Prettier does.
            while out and out[-1].endswith(' '):
                out[-1] = out[-1].rstrip(' ')
                if out[-1]:
                    break
                out.pop()
            out.append('\n' + ' ' * ind)
            pos = ind
    return ''.join(out)


# --- tokens ------------------------------------------------------------------

_TOKEN = re.compile(
    r'''(?P<ws>\s+)'''
    r'''|(?P<comment>//[^\n]*)'''
    r'''|(?P<string>"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')'''
    r'''|(?P<number>-?\d+(?:\.\d+)?)'''
    r'''|(?P<ident>[A-Za-z_$][A-Za-z0-9_$]*)'''
    r'''|(?P<punct>[{}\[\]()<>|&:;,?=])'''
)


class _Tok:
    __slots__ = ('kind', 'text', 'start')

    def __init__(self, kind, text, start):
        self.kind = kind
        self.text = text
        self.start = start


def _tokenize(text):
    toks = []
    pos = 0
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m:
            raise FormatError(
                f'unexpected text at {pos}: {text[pos : pos + 20]!r}'
            )
        kind = m.lastgroup
        if kind != 'ws':
            toks.append(_Tok(kind, m.group(), pos))
        pos = m.end()
    toks.append(_Tok('eof', '', len(text)))
    return toks


# --- strings + keys (Prettier's printString / quoteProps "as-needed") --------

# ES5 IdentifierName, as Prettier's isEs5IdentifierName: a Unicode letter, $ or _,
# then those, combining marks, digits, connector punctuation, ZWNJ or ZWJ.
_ID_START = ('Lu', 'Ll', 'Lt', 'Lm', 'Lo', 'Nl')
_ID_PART = _ID_START + ('Mn', 'Mc', 'Nd', 'Pc')


def _is_identifier(text):
    # Prettier's ES5 regex holds no character outside the Basic Multilingual Plane.
    if not text or any(ord(c) > 0xFFFF for c in text):
        return False
    first, rest = text[0], text[1:]
    if not (first in '$_' or unicodedata.category(first) in _ID_START):
        return False
    return all(
        c in '$_\u200c\u200d' or unicodedata.category(c) in _ID_PART
        for c in rest
    )


_KEPT_ESCAPE = re.compile(r'''^[^\n\r"'0-7\\bfnrt-vx\u2028\u2029]$''')


def _string(raw):
    """A string literal re-quoted as Prettier quotes it."""
    content = raw[1:-1]
    doubles, singles = content.count('"'), content.count("'")
    quote = "'" if doubles > singles else '"'
    alternate = '"' if quote == "'" else "'"

    def fix(m):
        escaped, bare = m.group(1), m.group(2)
        if escaped == alternate:
            return escaped
        if bare == quote:
            return '\\' + bare
        if bare:
            return bare
        return escaped if _KEPT_ESCAPE.match(escaped) else '\\' + escaped

    return (
        quote + re.sub(r'''\\(.)|(["'])''', fix, content, flags=re.S) + quote
    )


def _string_value(raw):
    """The text a JSON-style string literal stands for (for key unquoting)."""
    import json

    if raw[0] == '"':
        return json.loads(raw)
    return json.loads(
        '"' + raw[1:-1].replace('\\\'', "'").replace('"', '\\"') + '"'
    )


def _key(tok):
    if tok.kind == 'ident':
        return tok.text
    value = _string_value(tok.text)
    if _is_identifier(value):
        return value
    return _string(tok.text)


# --- type nodes ----------------------------------------------------------------
# ('object', members, newline_after_brace)   member: ('member', key, optional, type)
#                                            | ('mapped', text) | ('comment', text)
# ('tuple', elements)  ('union', types)  ('inter', types)  ('array', type)
# ('index', type, index_type)  ('ref', name, args)  ('lit', text)  ('paren', type)


class _Parser:
    def __init__(self, text):
        self.text = text
        self.toks = _tokenize(text)
        self.i = 0

    def peek(self, offset=0):
        return self.toks[self.i + offset]

    def next(self):
        tok = self.toks[self.i]
        if tok.kind == 'eof':
            raise FormatError('unexpected end of text')
        self.i += 1
        return tok

    def expect(self, text):
        tok = self.next()
        if tok.text != text:
            raise FormatError(
                f'expected {text!r} at {tok.start}, got {tok.text!r}'
            )
        return tok

    def newline_between(self, a, b):
        return '\n' in self.text[a:b]

    def _blank_line_before(self, tok):
        """Whether an empty line separates ``tok`` from the token before it
        (Prettier keeps one empty line between members)."""
        prev = self.toks[self.i - 1]
        between = self.text[prev.start + len(prev.text) : tok.start]
        return re.search(r'\n[ \t]*\n', between) is not None

    # types
    def type_(self):
        if self.peek().text == '|':
            self.next()
        types = [self.intersection()]
        while self.peek().text == '|':
            self.next()
            types.append(self.intersection())
        return types[0] if len(types) == 1 else ('union', types)

    def intersection(self):
        types = [self.postfix()]
        while self.peek().text == '&':
            self.next()
            types.append(self.postfix())
        return types[0] if len(types) == 1 else ('inter', types)

    def postfix(self):
        node = self.primary()
        while self.peek().text == '[':
            self.next()
            if self.peek().text == ']':
                self.next()
                node = ('array', node)
            else:
                index = self.type_()
                self.expect(']')
                node = ('index', node, index)
        return node

    def primary(self):
        tok = self.peek()
        if tok.text == '{':
            return self.object_type()
        if tok.text == '[':
            return self.tuple_type()
        if tok.text == '(':
            self.next()
            inner = self.type_()
            self.expect(')')
            return ('paren', inner)
        if tok.kind == 'string':
            self.next()
            return ('lit', _string(tok.text))
        if tok.text == 'keyof':
            self.next()
            return ('keyof', self.postfix())
        if tok.kind in ('number', 'ident'):
            self.next()
            if tok.kind == 'ident' and self.peek().text == '<':
                self.next()
                args = [self.type_()]
                while self.peek().text == ',':
                    self.next()
                    args.append(self.type_())
                self.expect('>')
                return ('ref', tok.text, args)
            return ('lit', tok.text)
        raise FormatError(f'unexpected {tok.text!r} at {tok.start}')

    def object_type(self):
        open_ = self.expect('{')
        newline = self.newline_between(open_.start, self.peek().start)
        members = []
        while self.peek().text != '}':
            tok = self.peek()
            if members and self._blank_line_before(tok):
                members.append(('blank',))
            if tok.kind == 'comment':
                self.next()
                members.append(('comment', tok.text))
                continue
            if tok.text == '[':
                start = self.next().start
                while self.next().text != ']':
                    pass
                self.expect(':')
                self.type_()
                last = self.toks[self.i - 1]
                text = self.text[start : last.start + len(last.text)]
                members.append(('mapped', re.sub(r'\s+', ' ', text)))
                continue
            key = self.next()
            if key.kind not in ('string', 'ident'):
                raise FormatError(f'unexpected {key.text!r} at {key.start}')
            optional = False
            if self.peek().text == '?':
                self.next()
                optional = True
            self.expect(':')
            members.append(('member', _key(key), optional, self.type_()))
            if self.peek().text in (',', ';'):
                self.next()
        self.expect('}')
        return ('object', members, newline)

    def tuple_type(self):
        self.expect('[')
        elements = []
        while self.peek().text != ']':
            elements.append(self.type_())
            if self.peek().text == ',':
                self.next()
        self.expect(']')
        return ('tuple', elements)

    # value literals (Constants)
    def value(self):
        tok = self.peek()
        if tok.text == '{':
            open_ = self.next()
            newline = self.newline_between(open_.start, self.peek().start)
            props = []
            while self.peek().text != '}':
                key = self.next()
                self.expect(':')
                props.append((_key(key), self.value()))
                if self.peek().text == ',':
                    self.next()
            self.expect('}')
            return ('vobject', props, newline)
        if tok.text == '[':
            self.next()
            items = []
            while self.peek().text != ']':
                items.append(self.value())
                if self.peek().text == ',':
                    self.next()
            self.expect(']')
            return ('varray', items)
        if tok.kind == 'string':
            self.next()
            return ('lit', _string(tok.text))
        if tok.kind in ('number', 'ident'):
            self.next()
            return ('lit', tok.text)
        raise FormatError(f'unexpected {tok.text!r} at {tok.start}')


def _is_object(node):
    return node[0] == 'object'


def _hugs(node):
    """Prettier's shouldHugType for a union: one object type, or one type
    reference with type arguments (``Record<string, unknown>``), and
    otherwise only ``null``/``void``. It prints inline, and the one
    member breaks instead."""
    if node[0] != 'union':
        return False
    nulls = sum(1 for t in node[1] if t in (('lit', 'null'), ('lit', 'void')))
    return nulls == len(node[1]) - 1 and any(
        _is_object(t) or t[0] == 'ref' for t in node[1]
    )


# Where a union or intersection keeps the parentheses around it: under an
# array, an indexed access, keyof, or (a union) inside an intersection.
_PARENS_NEEDED = {
    'union': ('array', 'index', 'keyof', 'inter'),
    'inter': ('array', 'index', 'keyof'),
}


def _doc(node, parent=None):
    kind = node[0]
    if kind == 'lit':
        return node[1]
    if kind == 'paren':
        inner = node[1]
        if inner[0] == 'paren':
            return _doc(inner, parent)
        if inner[0] in ('union', 'inter') and parent in _PARENS_NEEDED.get(
            inner[0], ()
        ):
            if parent == 'array' and inner[0] == 'union':
                return ['(', _doc(inner, 'paren-array'), ')']
            return ['(', _doc(inner, 'paren'), ')']
        return _doc(inner, parent)
    if kind == 'keyof':
        return ['keyof ', _doc(node[1], 'keyof')]
    if kind == 'array':
        return [_doc(node[1], 'array'), '[]']
    if kind == 'index':
        return [_doc(node[1], 'index'), '[', _doc(node[2]), ']']
    if kind == 'ref':
        args = [_doc(a, 'typeargs') for a in node[2]]
        return _Group(
            [
                node[1],
                '<',
                _Indent([SOFTLINE, _join([',', LINE], args)]),
                SOFTLINE,
                '>',
            ]
        )
    if kind == 'object':
        members = node[1]
        if not members:
            return '{}'
        parts = []
        last = max(i for i, m in enumerate(members) if m[0] != 'blank')
        for i, member in enumerate(members):
            if member[0] == 'blank':
                # An empty line between members stays (one at most).
                parts.append(HARDLINE)
                continue
            if member[0] == 'comment':
                # A comment owns its line, so the object breaks.
                parts.append(
                    [member[1], HARDLINE]
                    if i < last
                    else [member[1], BREAK_PARENT]
                )
                continue
            if member[0] == 'mapped':
                parts.append(member[1])
            else:
                _, key, optional, type_ = member
                parts.append(
                    [key, '?' if optional else '', ': ', _doc(type_, 'member')]
                )
            if i < last:
                parts.append([_IfBreak('', ';'), LINE])
        return _Group(['{', _Indent([LINE, parts]), LINE, '}'], brk=node[2])
    if kind == 'tuple':
        if not node[1]:
            return '[]'
        parent_kind = 'tuple' if len(node[1]) == 1 else 'tuple-many'
        items = [_doc(e, parent_kind) for e in node[1]]
        return _Group(
            [
                '[',
                _Indent([SOFTLINE, _join([',', LINE], items)]),
                _IfBreak(','),
                SOFTLINE,
                ']',
            ]
        )
    if kind == 'union':
        if _hugs(node):
            return _join(' | ', [_doc(t) for t in node[1]])
        printed = [_Indent(_doc(t, 'union'), by=2) for t in node[1]]
        should_indent = parent not in ('typeargs', 'tuple', 'tuple-many')
        code = [
            _IfBreak([LINE if should_indent else '', '| ']),
            _join([LINE, '| '], printed),
        ]
        if parent == 'paren-array':
            return _Group([_Indent(code), SOFTLINE])
        if parent == 'tuple-many':
            return _Group(
                [
                    _Indent([_IfBreak(['(', SOFTLINE]), code]),
                    SOFTLINE,
                    _IfBreak(')'),
                ]
            )
        return _Group(_Indent(code) if should_indent else code)
    if kind == 'inter':
        types = node[1]
        parts = []
        indented = False
        for i, t in enumerate(types):
            doc = _doc(t, 'inter')
            if i == 0:
                parts.append(doc)
            elif not _is_object(types[i - 1]) and not _is_object(t):
                parts.append(_Indent([' &', LINE, doc]))
            elif _is_object(types[i - 1]) and _is_object(t):
                parts.append([' & ', _Indent(doc) if indented else doc])
            else:
                if i > 1:
                    indented = True
                parts.append([' & ', _Indent(doc) if i > 1 else doc])
        return _Group(parts)
    if kind == 'vobject':
        props = node[1]
        if not props:
            return '{}'
        items = [[key, ': ', _doc(value)] for key, value in props]
        return _Group(
            [
                '{',
                _Indent([LINE, _join([',', LINE], items)]),
                _IfBreak(','),
                LINE,
                '}',
            ],
            brk=node[2],
        )
    if kind == 'varray':
        if not node[1]:
            return '[]'
        items = [_doc(v) for v in node[1]]
        return _Group(
            [
                '[',
                _Indent([SOFTLINE, _join([',', LINE], items)]),
                _IfBreak(','),
                SOFTLINE,
                ']',
            ]
        )
    raise FormatError(f'unknown node {kind}')


def format_type_alias(prefix, type_text):
    """``prefix`` (e.g. ``"export type Database = "``) and the type in
    ``type_text`` laid out as Prettier does, ending with a newline."""
    parser = _Parser(type_text)
    node = parser.type_()
    if parser.peek().kind != 'eof':
        raise FormatError(f'trailing text at {parser.peek().start}')
    return _print([prefix, _doc(node, 'alias')]) + '\n'


def format_const_object(prefix, value_text, suffix=''):
    """``prefix``, the object literal in ``value_text`` and ``suffix``
    (``" as const"``) laid out as Prettier does, ending with a newline."""
    parser = _Parser(value_text)
    node = parser.value()
    if parser.peek().kind != 'eof':
        raise FormatError(f'trailing text at {parser.peek().start}')
    return _print([prefix, _doc(node), suffix]) + '\n'
