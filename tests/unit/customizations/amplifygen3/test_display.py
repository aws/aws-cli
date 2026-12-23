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
"""Human output on a stream whose encoding lacks amplifygen3's marks.

Windows writes a piped or redirected stdout in the ANSI code page (cp1252
and the like), which has no check mark. The streams here are built the
same way: a ``TextIOWrapper`` over bytes, in that encoding.
"""

import argparse
import io
import sys
import unittest
from unittest.mock import MagicMock, patch

from awscli.customizations.amplifygen3 import display, multi_env
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.display import (
    ASCII_FALLBACKS,
    displayable,
    human_output,
    strict,
    strict_stdout,
    write_utf8,
)
from awscli.customizations.amplifygen3.logs.logs import LogPrinter
from awscli.customizations.amplifygen3.output import write_structured


def _stream(encoding):
    return io.TextIOWrapper(io.BytesIO(), encoding=encoding, newline='')


def _written(stream):
    stream.flush()
    return stream.buffer.getvalue()


class TestDisplayable(unittest.TestCase):
    def test_text_the_encoding_can_show_is_unchanged(self):
        text = '\u2713 App created \u2192 deploy next \u2026'
        self.assertEqual(displayable(text, 'utf-8'), text)
        self.assertEqual(displayable('plain', 'ascii'), 'plain')

    def test_a_mark_the_encoding_lacks_becomes_its_fallback(self):
        # cp1252 has the em dash and the ellipsis, so those stay.
        self.assertEqual(
            displayable('\u2713 Done \u2014 next \u2026', 'cp1252'),
            'OK Done \u2014 next \u2026',
        )

    def test_every_mark_has_an_ascii_fallback(self):
        marks = ''.join(ASCII_FALLBACKS)
        self.assertEqual(
            displayable(marks, 'ascii'),
            ''.join(ASCII_FALLBACKS.values()),
        )
        for fallback in ASCII_FALLBACKS.values():
            self.assertTrue(fallback.isascii(), fallback)

    def test_any_other_character_the_encoding_lacks_becomes_a_question_mark(
        self,
    ):
        self.assertEqual(
            displayable('\U0001f680 \u2713 caf\u00e9', 'cp1252'),
            '? OK caf\u00e9',
        )

    def test_an_unknown_encoding_leaves_the_text_alone(self):
        self.assertEqual(displayable('\u2713', None), '\u2713')
        self.assertEqual(displayable('\u2713', 'no-such-codec'), '\u2713')

    def test_the_command_marks_all_have_fallbacks(self):
        for mark in (
            multi_env.CHECK_MARK,
            multi_env.CROSS_MARK,
            multi_env.PENDING_MARK,
            multi_env.IN_PROGRESS_MARK,
        ):
            with self.subTest(mark=mark):
                self.assertIn(mark, ASCII_FALLBACKS)


class TestHumanOutput(unittest.TestCase):
    def test_human_output_on_cp1252_is_written_in_ascii(self):
        stdout, stderr = _stream('cp1252'), _stream('cp1252')
        with patch.object(sys, 'stdout', stdout):
            with patch.object(sys, 'stderr', stderr):
                with human_output():
                    print("\u2713 App 'my-app' created successfully.")
                    sys.stderr.write('\u2192 Uploading files\n')
                self.assertIs(sys.stdout, stdout)
                self.assertIs(sys.stderr, stderr)
        self.assertEqual(
            _written(stdout), b"OK App 'my-app' created successfully.\n"
        )
        self.assertEqual(_written(stderr), b'-> Uploading files\n')

    def test_a_stream_that_can_show_the_marks_is_not_wrapped(self):
        for stdout in (_stream('utf-8'), io.StringIO()):
            with self.subTest(stream=type(stdout).__name__):
                with patch.object(sys, 'stdout', stdout):
                    with human_output():
                        self.assertIs(sys.stdout, stdout)

    def test_the_wrapper_is_the_stream_for_everything_but_writing(self):
        stdout = _stream('cp1252')
        with patch.object(sys, 'stdout', stdout):
            with human_output():
                self.assertIsNot(sys.stdout, stdout)
                self.assertIs(sys.stdout.buffer, stdout.buffer)
                self.assertEqual(sys.stdout.encoding, 'cp1252')
                self.assertIs(sys.stdout.isatty(), False)
                self.assertIs(strict(sys.stdout), stdout)
                self.assertIs(strict_stdout(), stdout)
        self.assertIs(strict(stdout), stdout)

    def test_a_stream_replaced_during_the_block_is_left_in_place(self):
        stdout, replacement = _stream('cp1252'), io.StringIO()
        with patch.object(sys, 'stdout', stdout):
            with human_output():
                sys.stdout = replacement
            self.assertIs(sys.stdout, replacement)

    def test_the_stream_is_restored_when_the_block_raises(self):
        stdout = _stream('cp1252')
        with patch.object(sys, 'stdout', stdout):
            with self.assertRaises(RuntimeError):
                with human_output():
                    raise RuntimeError('boom')
            self.assertIs(sys.stdout, stdout)


class TestDataOutputStaysStrict(unittest.TestCase):
    """A document the encoding cannot show must fail rather than reach a
    script altered."""

    def test_a_structured_document_is_not_rewritten(self):
        stdout = _stream('cp1252')
        parsed_globals = argparse.Namespace(output='json', query=None)
        with patch.object(sys, 'stdout', stdout):
            with human_output():
                with self.assertRaises(UnicodeEncodeError):
                    write_structured(
                        {'Status': '\u2713'},
                        parsed_globals,
                        session=MagicMock(),
                    )

    def test_a_structured_document_the_encoding_can_show_is_written(self):
        stdout = _stream('cp1252')
        parsed_globals = argparse.Namespace(output='json', query=None)
        with patch.object(sys, 'stdout', stdout):
            with human_output():
                write_structured(
                    {'Name': 'caf\u00e9'}, parsed_globals, session=MagicMock()
                )
        self.assertIn('"caf\u00e9"'.encode('cp1252'), _written(stdout))


class TestLogEventsAreWrittenAsUtf8(unittest.TestCase):
    """A log event holds whatever the build or server printed, so it is
    written as UTF-8 bytes: not lost, not altered, and not a failure."""

    # What a Next.js build prints, with characters cp1252 lacks.
    BUILD_LINE = (
        '\u2713 Compiled \u2500\u2500 \u25cb (Static) \u25b2 Next.js\n'
    )

    def test_a_log_event_reaches_a_cp1252_stdout_unaltered(self):
        stdout = _stream('cp1252')
        with patch.object(sys, 'stdout', stdout):
            with human_output():
                LogPrinter().print_event({'message': self.BUILD_LINE})
        self.assertEqual(_written(stdout), self.BUILD_LINE.encode())

    def test_an_event_without_a_newline_gets_one(self):
        stdout = _stream('cp1252')
        with patch.object(sys, 'stdout', stdout):
            LogPrinter().print_event({'message': '{"status": 200}'})
        self.assertEqual(_written(stdout), b'{"status": 200}\n')

    def test_text_written_before_stays_before(self):
        stdout = _stream('cp1252')
        stdout.write('Build logs:\n')
        write_utf8('\u2713 done\n', stdout)
        self.assertEqual(
            _written(stdout),
            b'Build logs:\n' + '\u2713 done\n'.encode(),
        )

    def test_a_stream_without_a_buffer_gets_the_text(self):
        stream = io.StringIO()
        write_utf8('\u2713 done\n', stream, flush=True)
        self.assertEqual(stream.getvalue(), '\u2713 done\n')

    def test_the_default_stream_is_stdout_under_the_wrapper(self):
        stdout = _stream('cp1252')
        with patch.object(sys, 'stdout', stdout):
            with human_output():
                write_utf8('\u2713\n', flush=True)
        self.assertEqual(_written(stdout), '\u2713\n'.encode())


class _PrintingCommand(AmplifyBaseCommand):
    NAME = 'printing'
    DESCRIPTION = 'prints a line with a check mark'
    ARG_TABLE = []

    def __init__(self):
        self._session = MagicMock()
        self._session.get_config_variable.return_value = None

    @property
    def lineage_names(self):
        return ['aws', 'amplifygen3', 'printing']

    def _execute(self, parsed_args, parsed_globals):
        sys.stdout.write("\n\u2713 App 'my-app' created successfully.\n")
        return 0


class TestCommandsWriteHumanOutputTheStreamCanShow(unittest.TestCase):
    def test_a_command_succeeds_on_a_cp1252_stdout(self):
        stdout = _stream('cp1252')
        with (
            patch.object(sys, 'stdout', stdout),
            patch('awscli.customizations.amplifygen3.base.TelemetryRecorder'),
            patch('awscli.customizations.amplifygen3.base.ApiCallTracker'),
        ):
            rc = _PrintingCommand()._run_main(MagicMock(), MagicMock())
            self.assertIs(sys.stdout, stdout)
        self.assertEqual(rc, 0)
        self.assertEqual(
            _written(stdout), b"\nOK App 'my-app' created successfully.\n"
        )

    def test_the_fallback_table_is_cached_per_encoding(self):
        display._fallback_table.cache_clear()
        displayable('\u2713', 'cp1252')
        displayable('\u2713 \u2192', 'cp1252')
        self.assertEqual(display._fallback_table.cache_info().misses, 1)


if __name__ == '__main__':
    unittest.main()
