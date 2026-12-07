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
import os
import unittest
from io import StringIO
from unittest.mock import MagicMock

from awscli.customizations.amplifygen3.logs.logs import (
    LogPrinter,
    OutputClosed,
)
from awscli.testutils import skip_if_windows


class TestLogPrinter(unittest.TestCase):
    def test_prints_message_with_newline(self):
        stream = StringIO()
        printer = LogPrinter(stream=stream)
        printer.print_event({'message': 'hello world', 'timestamp': 123})
        self.assertEqual(stream.getvalue(), 'hello world\n')

    def test_prints_multiple_events(self):
        stream = StringIO()
        printer = LogPrinter(stream=stream)
        printer.print_event({'message': 'line 1'})
        printer.print_event({'message': 'line 2'})
        self.assertEqual(stream.getvalue(), 'line 1\nline 2\n')

    def test_empty_message_prints_blank_line(self):
        stream = StringIO()
        printer = LogPrinter(stream=stream)
        printer.print_event({'message': ''})
        self.assertEqual(stream.getvalue(), '\n')

    def test_missing_message_key_prints_blank_line(self):
        stream = StringIO()
        printer = LogPrinter(stream=stream)
        printer.print_event({'timestamp': 123})
        self.assertEqual(stream.getvalue(), '\n')

    def test_message_with_trailing_newline_is_not_double_spaced(self):
        # Build events arrive with their own trailing newline. Adding one
        # unconditionally put a blank line between every build log line.
        stream = StringIO()
        printer = LogPrinter(stream=stream)
        printer.print_event({'message': 'building...\n'})
        self.assertEqual(stream.getvalue(), 'building...\n')

    def test_consecutive_events_with_trailing_newlines_stay_single_spaced(
        self,
    ):
        stream = StringIO()
        printer = LogPrinter(stream=stream)
        printer.print_event({'message': 'line 1\n'})
        printer.print_event({'message': 'line 2\n'})
        self.assertEqual(stream.getvalue(), 'line 1\nline 2\n')
        self.assertNotIn('\n\n', stream.getvalue())

    def test_crlf_terminated_message_is_not_double_spaced(self):
        stream = StringIO()
        printer = LogPrinter(stream=stream)
        printer.print_event({'message': 'line 1\r\n'})
        self.assertEqual(stream.getvalue(), 'line 1\r\n')

    def test_embedded_blank_lines_are_preserved(self):
        # A multi-line event's own internal spacing is the log's content,
        # not spacing we introduced, so it is written verbatim.
        stream = StringIO()
        printer = LogPrinter(stream=stream)
        printer.print_event({'message': 'phase 1\n\nphase 2\n'})
        self.assertEqual(stream.getvalue(), 'phase 1\n\nphase 2\n')

    def test_no_formatting_applied(self):
        stream = StringIO()
        printer = LogPrinter(stream=stream)
        raw = '{"level":"ERROR","msg":"something broke"}'
        printer.print_event({'message': raw})
        self.assertEqual(stream.getvalue(), raw + '\n')

    def test_flushes_after_each_event(self):
        # The event goes to the binary buffer as UTF-8, so that is flushed.
        stream = MagicMock()
        printer = LogPrinter(stream=stream)
        printer.print_event({'message': 'test'})
        stream.buffer.write.assert_called_once_with(b'test\n')
        stream.buffer.flush.assert_called_once()

    def test_flushes_after_every_event(self):
        stream = MagicMock()
        printer = LogPrinter(stream=stream)
        printer.print_event({'message': 'a'})
        printer.print_event({'message': 'b'})
        self.assertEqual(stream.buffer.flush.call_count, 2)

    def test_defaults_to_stdout(self):
        printer = LogPrinter()
        import sys

        self.assertIs(printer._stream, sys.stdout)

    def test_closed_pipe_raises_output_closed(self):
        # Every call that reaches the pipe: the flush of text written before,
        # and the write and flush of the event's bytes.
        for failing in ('flush', 'buffer.write', 'buffer.flush'):
            with self.subTest(failing=failing):
                stream = MagicMock()
                stream.fileno.side_effect = OSError('no descriptor')
                target = stream
                for name in failing.split('.'):
                    target = getattr(target, name)
                target.side_effect = BrokenPipeError(32, 'Broken pipe')
                with self.assertRaises(OutputClosed):
                    LogPrinter(stream=stream).print_event({'message': 'a'})

    @skip_if_windows('A closed pipe raises EINVAL, not EPIPE, on Windows')
    def test_closed_pipe_points_the_descriptor_at_the_null_device(self):
        # The buffered lines are flushed again at exit; with the pipe still
        # behind the descriptor that flush prints "Exception ignored".
        # Python ignores SIGPIPE, so the write fails with EPIPE.
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        stream = os.fdopen(write_fd, 'w')
        self.addCleanup(stream.close)
        with self.assertRaises(OutputClosed):
            LogPrinter(stream=stream).print_event({'message': 'a'})
        # Now the null device: writing and flushing again succeed.
        stream.write('more\n')
        stream.flush()

    def test_stream_without_a_descriptor_still_raises_output_closed(self):
        stream = StringIO()
        stream.write = MagicMock(side_effect=BrokenPipeError(32, 'x'))
        with self.assertRaises(OutputClosed):
            LogPrinter(stream=stream).print_event({'message': 'a'})


if __name__ == '__main__':
    unittest.main()
