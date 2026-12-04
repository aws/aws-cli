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
"""Tests for :mod:`awscli.customizations.amplifygen3.var.dotenv`.

Covers:

* round-trip of a known dict
* comments stripped on parse
* single-quote literal preservation
* double-quote escape handling (``\\n``, ``\\t``, ``\\\\``, ``\\"``)
* malformed line raises :class:`AmplifyError` with ``path:line_no``
* empty file returns ``{}``
* sensitive entries (``Type == 'SENSITIVE'``) are written as ``KEY=``
* mixed user-Variable / integration variable input produces no marker
  bytes
"""

import os
import shutil
import stat
import tempfile
import unittest

from awscli.customizations.amplifygen3.exceptions import (
    ConfigError,
    AmplifyError,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CONFIGURATION_ERROR_RC,
    GENERAL_ERROR_RC,
)
from awscli.customizations.amplifygen3.var.dotenv import (
    parse_dotenv,
    write_dotenv,
)


class _TempfileMixin:
    """Adds a per-test tempdir for filesystem round-trips."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmpdir = self._tmp.name

    def _path(self, name='.env'):
        return os.path.join(self.tmpdir, name)

    def _write(self, name, content):
        path = self._path(name)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(content)
        return path

    def _read(self, name):
        with open(self._path(name), 'r', encoding='utf-8') as f:
            return f.read()


class TestParseDotenvHappyPath(_TempfileMixin, unittest.TestCase):
    def test_empty_file_returns_empty_dict(self):
        path = self._write('.env', '')
        self.assertEqual(parse_dotenv(path), {})

    def test_only_comments_and_blanks_returns_empty_dict(self):
        path = self._write(
            '.env',
            '# leading comment\n\n   \n   # indented comment\n',
        )
        self.assertEqual(parse_dotenv(path), {})

    def test_simple_assignments_preserve_order(self):
        path = self._write(
            '.env',
            'A=1\nB=2\nC=3\n',
        )
        result = parse_dotenv(path)
        self.assertEqual(
            list(result.items()), [('A', '1'), ('B', '2'), ('C', '3')]
        )

    def test_comments_are_stripped(self):
        path = self._write(
            '.env',
            '# header comment\n'
            'API_KEY=abc123  # trailing comment for the key\n'
            '\n'
            'NODE_ENV=production\n',
        )
        self.assertEqual(
            parse_dotenv(path),
            {'API_KEY': 'abc123', 'NODE_ENV': 'production'},
        )

    def test_bare_value_strips_trailing_whitespace(self):
        path = self._write('.env', 'A=hello   \n')
        self.assertEqual(parse_dotenv(path), {'A': 'hello'})

    def test_empty_value_is_preserved(self):
        path = self._write('.env', 'EMPTY=\n')
        self.assertEqual(parse_dotenv(path), {'EMPTY': ''})

    def test_last_assignment_wins_for_duplicate_keys(self):
        # The dict's first-seen position is preserved; only the value
        # is overwritten by the later assignment.
        path = self._write(
            '.env',
            'A=first\nB=2\nA=second\n',
        )
        result = parse_dotenv(path)
        self.assertEqual(list(result.items()), [('A', 'second'), ('B', '2')])

    def test_leading_whitespace_on_assignment_is_allowed(self):
        path = self._write('.env', '   KEY=value\n')
        self.assertEqual(parse_dotenv(path), {'KEY': 'value'})


class TestParseDotenvSingleQuoted(_TempfileMixin, unittest.TestCase):
    def test_single_quotes_preserve_literal_content(self):
        path = self._write(
            '.env',
            "A='hello world'\n"
            "B='# not a comment'\n"
            "C='has \"double\" quotes'\n",
        )
        self.assertEqual(
            parse_dotenv(path),
            {
                'A': 'hello world',
                'B': '# not a comment',
                'C': 'has "double" quotes',
            },
        )

    def test_single_quotes_have_no_escape_sequences(self):
        # Inside single quotes \\n is two literal characters, not a
        # newline. This matches POSIX shell single-quote semantics.
        path = self._write('.env', r"A='line\nstill same line'" + '\n')
        self.assertEqual(parse_dotenv(path), {'A': r'line\nstill same line'})

    def test_unclosed_single_quote_raises(self):
        path = self._write('.env', "A='unterminated\n")
        with self.assertRaises(AmplifyError) as cm:
            parse_dotenv(path)
        self.assertIn(':1:', str(cm.exception))


class TestParseDotenvDoubleQuoted(_TempfileMixin, unittest.TestCase):
    def test_double_quote_escapes_decode_correctly(self):
        path = self._write(
            '.env',
            r'A="line1\nline2"' + '\n'
            r'B="tab\there"' + '\n'
            r'C="back\\slash"' + '\n'
            r'D="say \"hi\""' + '\n'
            r'E="cr\rhere"' + '\n',
        )
        self.assertEqual(
            parse_dotenv(path),
            {
                'A': 'line1\nline2',
                'B': 'tab\there',
                'C': 'back\\slash',
                'D': 'say "hi"',
                'E': 'cr\rhere',
            },
        )

    def test_double_quoted_hash_is_literal(self):
        path = self._write('.env', 'A="value with #hash"\n')
        self.assertEqual(parse_dotenv(path), {'A': 'value with #hash'})

    def test_double_quoted_value_followed_by_comment_is_allowed(self):
        path = self._write('.env', 'A="value"  # trailing\n')
        self.assertEqual(parse_dotenv(path), {'A': 'value'})

    def test_unclosed_double_quote_raises_with_line_number(self):
        path = self._write('.env', 'A="unterminated\n')
        with self.assertRaises(AmplifyError) as cm:
            parse_dotenv(path)
        self.assertIn(':1:', str(cm.exception))


class TestParseDotenvExportPrefix(_TempfileMixin, unittest.TestCase):
    """A shell-style ``export KEY=VALUE`` parses like ``KEY=VALUE``, so a
    file a shell can ``source`` also uploads; the prefix is only stripped
    when an assignment follows it."""

    def _parse(self, content):
        return parse_dotenv(self._write('.env', content))

    def test_export_prefix_is_stripped(self):
        self.assertEqual(self._parse('export A=a\n'), {'A': 'a'})

    def test_export_prefix_with_every_value_form(self):
        self.assertEqual(
            self._parse(
                'export BARE=plain   # comment\n'
                "export SINGLE='lit $x'\n"
                'export DOUBLE="tab\\there"\n'
                'export EMPTY=\n'
            ),
            {
                'BARE': 'plain',
                'SINGLE': 'lit $x',
                'DOUBLE': 'tab\there',
                'EMPTY': '',
            },
        )

    def test_whitespace_around_the_prefix(self):
        self.assertEqual(
            self._parse('   export A=1\nexport\tB=2\nexport    C = 3\n'),
            {'A': '1', 'B': '2', 'C': '3'},
        )

    def test_mixed_with_plain_assignments_keeps_order_and_last_wins(self):
        self.assertEqual(
            self._parse('A=1\nexport B=2\nexport A=3\n'),
            {'A': '3', 'B': '2'},
        )
        self.assertEqual(
            list(self._parse('A=1\nexport B=2\nexport A=3\n')),
            ['A', 'B'],
        )

    def test_a_variable_named_export_is_unchanged(self):
        self.assertEqual(self._parse('export=1\n'), {'export': '1'})
        self.assertEqual(self._parse('export = 1\n'), {'export': '1'})
        self.assertEqual(
            self._parse('export export=1\n'),
            {'export': '1'},
        )

    def test_keys_starting_with_export_are_unchanged(self):
        self.assertEqual(
            self._parse('exportA=1\nexport_B=2\nEXPORTED=3\n'),
            {'exportA': '1', 'export_B': '2', 'EXPORTED': '3'},
        )

    def test_export_without_an_assignment_is_still_malformed(self):
        # ``export A`` exports an existing shell variable; there is no
        # value to read, so it stays an error naming the original line.
        for line in ('export A', 'export', 'export 1A=x', 'export A B=x'):
            with self.subTest(line=line):
                with self.assertRaises(AmplifyError) as cm:
                    self._parse(line + '\n')
                self.assertIn(':1:', str(cm.exception))
                self.assertIn(repr(line), str(cm.exception))

    def test_prefix_is_case_sensitive_like_the_shell(self):
        with self.assertRaises(AmplifyError):
            self._parse('EXPORT A=1\n')

    def test_writer_never_emits_the_prefix(self):
        path = self._path('.env')
        write_dotenv(path, {'A': 'a', 'export': 'x'})
        self.assertNotIn('export ', self._read('.env'))
        self.assertEqual(parse_dotenv(path), {'A': 'a', 'export': 'x'})


class TestParseDotenvErrors(_TempfileMixin, unittest.TestCase):
    def test_missing_file_raises(self):
        path = os.path.join(self.tmpdir, 'does-not-exist.env')
        with self.assertRaises(AmplifyError) as cm:
            parse_dotenv(path)
        self.assertIn('not found', str(cm.exception))

    def test_malformed_line_raises_with_path_and_line_number(self):
        path = self._write(
            '.env',
            'GOOD=1\nthis is not an assignment\nSTILL_GOOD=2\n',
        )
        with self.assertRaises(AmplifyError) as cm:
            parse_dotenv(path)
        message = str(cm.exception)
        self.assertIn(path, message)
        self.assertIn(':2:', message)

    def test_assignment_starting_with_digit_is_malformed(self):
        path = self._write('.env', '1KEY=value\n')
        with self.assertRaises(AmplifyError) as cm:
            parse_dotenv(path)
        self.assertIn(':1:', str(cm.exception))

    def test_unreadable_file_raises_amplify_error(self):
        path = self._write('.env', 'A=1\n')
        os.chmod(path, 0o000)
        try:
            if os.access(path, os.R_OK):
                self.skipTest(
                    'chmod 000 is ineffective on this fs '
                    '(likely running as root or on Windows)'
                )
            with self.assertRaises(AmplifyError):
                parse_dotenv(path)
        finally:
            os.chmod(path, 0o600)

    def test_invalid_utf8_raises_amplify_error_with_path(self):
        # UnicodeDecodeError is a ValueError, not an OSError, so it
        # would otherwise bypass the OSError handler in parse_dotenv
        # and surface as a raw traceback. This pins the
        # user-friendly translation: a dotenv file with an isolated
        # 0xFF byte (never valid UTF-8 in any position) raises
        # AmplifyError naming the path.
        path = os.path.join(self.tmpdir, '.env')
        with open(path, 'wb') as f:
            f.write(b'GOOD=1\nBAD=\xff\xfe\n')
        with self.assertRaises(AmplifyError) as cm:
            parse_dotenv(path)
        message = str(cm.exception)
        self.assertIn(path, message)
        self.assertIn('UTF-8', message)


class TestWriteDotenvHappyPath(_TempfileMixin, unittest.TestCase):
    def test_simple_dict_writes_bare_assignments(self):
        path = self._path('.env')
        write_dotenv(path, {'A': '1', 'B': 'two'})
        self.assertEqual(self._read('.env'), 'A=1\nB=two\n')

    def test_empty_value_written_as_key_equals(self):
        path = self._path('.env')
        write_dotenv(path, {'EMPTY': ''})
        self.assertEqual(self._read('.env'), 'EMPTY=\n')

    def test_value_with_whitespace_is_double_quoted(self):
        path = self._path('.env')
        write_dotenv(path, {'A': 'hello world'})
        self.assertEqual(self._read('.env'), 'A="hello world"\n')

    def test_value_with_hash_is_double_quoted(self):
        path = self._path('.env')
        write_dotenv(path, {'A': 'val#with#hash'})
        self.assertEqual(self._read('.env'), 'A="val#with#hash"\n')

    def test_value_with_quote_and_backslash_is_escaped(self):
        path = self._path('.env')
        write_dotenv(path, {'A': 'say "hi"\nfolks\\here'})
        self.assertEqual(
            self._read('.env'),
            'A="say \\"hi\\"\\nfolks\\\\here"\n',
        )

    def test_empty_input_produces_empty_file(self):
        path = self._path('.env')
        write_dotenv(path, {})
        self.assertEqual(self._read('.env'), '')

    @unittest.skipIf(
        os.name != 'posix',
        'POSIX file permission bits do not apply on this platform',
    )
    def test_new_file_is_created_with_0600_permissions(self):
        path = self._path('.env')
        write_dotenv(path, {'A': '1'})
        mode = stat.S_IMODE(os.stat(path).st_mode)
        self.assertEqual(mode, 0o600)

    @unittest.skipIf(
        os.name != 'posix',
        'POSIX file permission bits do not apply on this platform',
    )
    def test_existing_world_readable_file_is_tightened_to_0600(self):
        # A pre-existing dotenv (e.g. created by another tool with a
        # permissive umask) must be tightened, not left world-readable.
        path = self._path('.env')
        with open(path, 'w', encoding='utf-8') as f:
            f.write('OLD=value\n')
        os.chmod(path, 0o644)
        write_dotenv(path, {'A': '1'})
        mode = stat.S_IMODE(os.stat(path).st_mode)
        self.assertEqual(mode, 0o600)


class TestWriteDotenvSensitive(_TempfileMixin, unittest.TestCase):
    def test_sensitive_entry_written_with_empty_value(self):
        # SENSITIVE entries always emit KEY= even when an
        # in-memory Value is present (defense-in-depth — masks
        # any value that snuck through the backend adapter).
        path = self._path('.env')
        write_dotenv(
            path,
            [
                {
                    'Key': 'API_KEY',
                    'Value': 'should-not-leak',
                    'Type': 'SENSITIVE',
                },
                {
                    'Key': 'NODE_ENV',
                    'Value': 'production',
                    'Type': 'PLAINTEXT',
                },
            ],
        )
        self.assertEqual(
            self._read('.env'),
            'API_KEY=\nNODE_ENV=production\n',
        )

    def test_sensitive_value_does_not_appear_in_output_bytes(self):
        path = self._path('.env')
        secret = 'super-secret-token'
        write_dotenv(
            path,
            [
                {'Key': 'API_KEY', 'Value': secret, 'Type': 'SENSITIVE'},
            ],
        )
        self.assertNotIn(secret, self._read('.env'))


class TestWriteDotenvUniformOutput(_TempfileMixin, unittest.TestCase):
    def test_no_marker_bytes_for_integration_variables(self):
        # Integration variables and user Variables share
        # the same line format. The writer doesn't know about the
        # distinction; this test pins the absence of any annotation
        # bytes so a future regression that adds a `# integration:`
        # comment prefix would trip immediately.
        path = self._path('.env')
        write_dotenv(
            path,
            [
                {'Key': 'API_KEY', 'Value': 'abc', 'Type': 'PLAINTEXT'},
                {
                    'Key': 'DATABASE_HOST',
                    'Value': 'db.local',
                    'Type': 'PLAINTEXT',
                },
                {'Key': 'DATABASE_PORT', 'Value': '5432', 'Type': 'PLAINTEXT'},
            ],
        )
        content = self._read('.env')
        self.assertEqual(
            content,
            'API_KEY=abc\nDATABASE_HOST=db.local\nDATABASE_PORT=5432\n',
        )
        # Spot-check the absence of marker bytes (no comments, no
        # extra annotation characters beyond the canonical KEY=VALUE
        # form).
        self.assertNotIn('#', content)
        self.assertNotIn('integration', content.lower())


class TestRoundTrip(_TempfileMixin, unittest.TestCase):
    def test_round_trip_of_a_known_dict_preserves_keys_and_values(self):
        # Round-trip: parse_dotenv(write_dotenv(d)) == d for
        # a hand-picked example exercising every quoting rule.
        original = {
            'BARE': 'simple',
            'WITH_SPACE': 'hello world',
            'WITH_HASH': 'a#b',
            'WITH_QUOTE': 'say "hi"',
            'WITH_NEWLINE': 'line1\nline2',
            'WITH_TAB': 'col1\tcol2',
            'WITH_BACKSLASH': r'C:\path\to\thing',
            'EMPTY': '',
        }
        path = self._path('.env')
        write_dotenv(path, original)
        round_tripped = parse_dotenv(path)
        self.assertEqual(round_tripped, original)

    def test_round_trip_preserves_values_starting_with_single_quote(self):
        # Bare-emitting a value
        # like ``'abc`` produces ``KEY='abc`` on disk, which the
        # parser then reads as the start of a single-quoted string
        # literal and either fails (``'abc``) or silently strips
        # the delimiters (``'abc'``). The writer must double-quote
        # any value containing ``'`` to keep the round-trip
        # identity true.
        original = {
            'LEADING_SQUOTE': "'abc",
            'WRAPPED_SQUOTES': "'abc'",
            'INNER_SQUOTE': "ab'c",
            'TRAILING_SQUOTE': "abc'",
            'JUST_SQUOTE': "'",
        }
        path = self._path('.env')
        write_dotenv(path, original)
        round_tripped = parse_dotenv(path)
        self.assertEqual(round_tripped, original)

    def test_round_trip_preserves_carriage_return_values(self):
        # ``\r`` is matched by
        # ``\s`` in ``_NEEDS_QUOTING`` so the writer would emit a
        # literal CR inside the double-quoted region, and the next
        # parse would either split mid-value (``str.splitlines()``
        # splits on CR) or collapse the CR to LF (universal-newline
        # text-mode read). Both corrupt the round-trip; escaping
        # ``\r`` as ``\\r`` keeps the on-disk bytes free of any
        # line-terminator codepoint inside a value.
        original = {
            'BARE_CR': 'a\rb',
            'CRLF': 'a\r\nb',
            'TRAILING_CR': 'value\r',
            'LEADING_CR': '\rvalue',
            'ONLY_CR': '\r',
        }
        path = self._path('.env')
        write_dotenv(path, original)
        round_tripped = parse_dotenv(path)
        self.assertEqual(round_tripped, original)


class TestWriteDotenvSingleQuoteHandling(_TempfileMixin, unittest.TestCase):
    def test_value_containing_single_quote_is_double_quoted(self):
        # Pins the on-disk shape: any value containing a single
        # quote is emitted as ``KEY="..."`` (no special escaping
        # for ``'`` inside double quotes is needed -- the parser
        # treats a bare ``'`` as a literal character inside a
        # double-quoted value).
        path = self._path('.env')
        write_dotenv(path, {'A': "'abc'"})
        self.assertEqual(self._read('.env'), 'A="\'abc\'"\n')


class TestWriteDotenvCarriageReturnHandling(_TempfileMixin, unittest.TestCase):
    def test_carriage_return_is_escaped_not_emitted_literal(self):
        # Pins the on-disk shape: a value containing ``\r`` is
        # emitted as the two-character escape ``\r`` (backslash +
        # ``r``) rather than a literal CR byte. A literal CR would
        # be (a) split mid-value by ``str.splitlines()`` during the
        # next parse and (b) collapsed to ``\n`` by Python's
        # universal-newline text-mode read, either of which
        # corrupts the round-trip.
        path = self._path('.env')
        write_dotenv(path, {'A': 'a\rb'})
        # On-disk content is read with newline='' so universal
        # newlines doesn't translate anything; the assertion checks
        # the literal bytes the writer emitted.
        with open(self._path('.env'), 'r', encoding='utf-8', newline='') as f:
            content = f.read()
        self.assertEqual(content, 'A="a\\rb"\n')
        self.assertNotIn('\r', content)


class TestWriteDotenvErrors(_TempfileMixin, unittest.TestCase):
    def test_write_to_unwritable_path_raises_amplify_error(self):
        # The writer wraps the underlying ``OSError`` (raised by
        # ``open(... 'w' ...)`` when the path's parent directory
        # doesn't exist) into an ``AmplifyError`` naming the path so
        # the user can locate the problem. This pins the
        # error-translation branch in :func:`write_dotenv`.
        path = os.path.join(
            self.tmpdir,
            'does',
            'not',
            'exist',
            '.env',
        )
        with self.assertRaises(AmplifyError) as cm:
            write_dotenv(path, {'A': '1'})
        self.assertIn(path, str(cm.exception))
        self.assertIn('Failed to write', str(cm.exception))


class TestWriteDotenvNullValues(_TempfileMixin, unittest.TestCase):
    def test_plaintext_entry_with_none_value_writes_empty(self):
        # PLAINTEXT entries with ``Value=None`` project to ``''`` --
        # this matches the display semantics of
        # :func:`mask_value` and keeps the writer free of any
        # ``None``-typed value reaching the line formatter.
        path = self._path('.env')
        write_dotenv(
            path,
            [
                {'Key': 'EMPTY_PLAIN', 'Value': None, 'Type': 'PLAINTEXT'},
                {'Key': 'NO_VALUE_KEY', 'Type': 'PLAINTEXT'},
            ],
        )
        self.assertEqual(
            self._read('.env'),
            'EMPTY_PLAIN=\nNO_VALUE_KEY=\n',
        )


class TestParseDotenvDoubleQuotedEdgeCases(_TempfileMixin, unittest.TestCase):
    def test_unfinished_escape_sequence_raises_with_line_number(self):
        # A backslash with no following character inside a
        # double-quoted value -- the parser must reject this with
        # a ``path:line_no`` :class:`AmplifyError`.
        path = self._write('.env', 'A="trailing\\\n')
        with self.assertRaises(AmplifyError) as cm:
            parse_dotenv(path)
        self.assertIn(':1:', str(cm.exception))

    def test_dollar_escape_decodes_literally(self):
        # ``\$`` is a recognized escape in the grammar (see the
        # design's dotenv specification) and decodes to a literal
        # ``$``. The escape exists so a future "interpolation"
        # extension would not silently pick up bare ``$`` syntax.
        path = self._write('.env', r'A="cost is \$5"' + '\n')
        self.assertEqual(parse_dotenv(path), {'A': 'cost is $5'})

    def test_unknown_escape_decodes_to_literal_next_character(self):
        # The catch-all in :func:`_decode_double_quoted` keeps
        # unrecognized escapes (``\x``, ``\!``, ``\;`` etc.) as the
        # literal next character, so a grammar extension can claim any
        # unused letter without changing how existing inputs parse.
        path = self._write('.env', r'A="\x \! \;"' + '\n')
        self.assertEqual(parse_dotenv(path), {'A': 'x ! ;'})

    def test_garbage_after_quoted_value_raises(self):
        # ``KEY="value"oops`` is rejected: anything after the
        # closing quote that isn't whitespace or a comment is a
        # parser error.
        path = self._write('.env', 'A="value"oops\n')
        with self.assertRaises(AmplifyError) as cm:
            parse_dotenv(path)
        self.assertIn(':1:', str(cm.exception))


class TestParseFailuresAreConfigFailures(unittest.TestCase):
    """Every way ``parse_dotenv`` can fail reports 253.

    The path is a positional with a ``.env`` default, so the
    common invocation supplies no value at all -- there is nothing from
    argv to reject, only a file that is missing or unusable.
    """

    def setUp(self):
        self._dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._dir)

    def _write(self, data):
        path = os.path.join(self._dir, '.env')
        mode = 'wb' if isinstance(data, bytes) else 'w'
        kwargs = {} if isinstance(data, bytes) else {'encoding': 'utf-8'}
        with open(path, mode, **kwargs) as handle:
            handle.write(data)
        return path

    def test_missing_file(self):
        with self.assertRaises(ConfigError) as ctx:
            parse_dotenv(os.path.join(self._dir, 'absent.env'))
        self.assertEqual(ctx.exception.exit_code, CONFIGURATION_ERROR_RC)

    def test_unreadable_file(self):
        path = self._write('KEY=value\n')
        os.chmod(path, 0o000)
        self.addCleanup(os.chmod, path, 0o600)
        if os.access(path, os.R_OK):
            self.skipTest('running as a user that ignores file modes')
        with self.assertRaises(ConfigError) as ctx:
            parse_dotenv(path)
        self.assertEqual(ctx.exception.exit_code, CONFIGURATION_ERROR_RC)

    def test_invalid_utf8(self):
        path = self._write(b'KEY=\xff\xfe\n')
        with self.assertRaises(ConfigError) as ctx:
            parse_dotenv(path)
        self.assertEqual(ctx.exception.exit_code, CONFIGURATION_ERROR_RC)

    def test_malformed_line(self):
        path = self._write('KEY=value\nnot an assignment\n')
        with self.assertRaises(ConfigError) as ctx:
            parse_dotenv(path)
        self.assertEqual(ctx.exception.exit_code, CONFIGURATION_ERROR_RC)

    def test_write_failure_stays_unclassified(self):
        """``write_dotenv`` is an output failure, not a configuration one.

        253 names invalid configuration or credentials, and a failed
        write to an output path is neither. Left where it was rather
        than moved to the nearest code that does not fit.
        """
        with self.assertRaises(AmplifyError) as ctx:
            write_dotenv(
                os.path.join(self._dir, 'no', 'such', 'dir', '.env'),
                {'KEY': 'value'},
            )
        self.assertIs(type(ctx.exception), AmplifyError)
        self.assertEqual(ctx.exception.exit_code, GENERAL_ERROR_RC)


class TestLineSeparatorsInsideValues(_TempfileMixin, unittest.TestCase):
    """Characters ``str.splitlines()`` treats as line breaks, but a dotenv file does not."""

    # What ``splitlines()`` splits on, beyond \n, \r and \r\n.
    SEPARATORS = {
        'U+2028 line separator': '\u2028',
        'U+2029 paragraph separator': '\u2029',
        'U+0085 next line': '\x85',
        'vertical tab': '\x0b',
        'form feed': '\x0c',
        'file separator': '\x1c',
        'group separator': '\x1d',
        'record separator': '\x1e',
    }

    def test_each_separator_round_trips_through_write_and_parse(self):
        for name, char in self.SEPARATORS.items():
            with self.subTest(name):
                value = 'a' + char + 'b'
                write_dotenv(self._path(), {'K': value, 'AFTER': 'x'})
                self.assertEqual(
                    parse_dotenv(self._path()), {'K': value, 'AFTER': 'x'}
                )

    def test_a_value_made_only_of_separators_round_trips(self):
        value = ''.join(self.SEPARATORS.values())
        write_dotenv(self._path(), {'K': value})
        self.assertEqual(parse_dotenv(self._path()), {'K': value})

    def test_the_file_var_download_wrote_for_a_u2028_value_parses(self):
        path = self._write(
            'test.env', 'ADV66_LS="a\u2028b"\nCMT_VAR=VAR_VALUE1\n'
        )
        self.assertEqual(
            parse_dotenv(path), {'ADV66_LS': 'a\u2028b', 'CMT_VAR': 'VAR_VALUE1'}
        )

    def test_a_separator_inside_single_quotes_or_a_bare_value_is_kept(self):
        path = self._write('.env', "S='a\u2029b'\nB=a\u2028b\n")
        self.assertEqual(
            parse_dotenv(path), {'S': 'a\u2029b', 'B': 'a\u2028b'}
        )

    def test_a_comment_is_not_cut_at_a_separator(self):
        path = self._write('.env', '# note\u2028HIDDEN=1\nK=1\n')
        self.assertEqual(parse_dotenv(path), {'K': '1'})

    def test_error_line_numbers_count_newlines_only(self):
        path = self._write(
            '.env', 'A="x\u2028y"\nB=ok\nthis is not an assignment\n'
        )
        with self.assertRaises(AmplifyError) as cm:
            parse_dotenv(path)
        self.assertIn(':3:', str(cm.exception))

    def test_carriage_returns_still_end_a_line(self):
        path = self._write('.env', 'A=1\rB=2\r\nC=3\n')
        with open(path, 'w', encoding='utf-8', newline='') as f:
            f.write('A=1\rB=2\r\nC=3\n')
        self.assertEqual(parse_dotenv(path), {'A': '1', 'B': '2', 'C': '3'})


if __name__ == '__main__':
    unittest.main()
