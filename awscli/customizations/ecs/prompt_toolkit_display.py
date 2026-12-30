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

from prompt_toolkit.application import Application
from prompt_toolkit.formatted_text import ANSI
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import HSplit, Layout, ScrollablePane, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.widgets import Frame


def _get_visual_line_length(line):
    """Get the visual length of a line, excluding ANSI escape codes."""
    ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
    return len(ansi_escape.sub('', line))


class Display:
    def __init__(self):
        self.control = FormattedTextControl(text="")
        self.window = ScrollablePane(
            Window(
                content=self.control, wrap_lines=True, dont_extend_width=False
            ),
            show_scrollbar=True,
        )
        self.status_control = FormattedTextControl(
            text="up/down to scroll, q to quit"
        )
        self.content_lines = 0
        self.raw_text = ""
        kb = KeyBindings()

        @kb.add('q')
        @kb.add('c-c')
        def quit_app(event):
            event.app.exit()

        @kb.add('up')
        def scroll_up(event):
            if self.window.vertical_scroll > 0:
                self.window.vertical_scroll -= 1

        @kb.add('down')
        def scroll_down(event):
            # Frame top, frame bottom, status bar
            window_height = event.app.output.get_size().rows - 3
            # Account for frame borders and scrollbar
            window_width = event.app.output.get_size().columns - 4

            total_display_lines = self._calculate_display_lines(window_width)
            max_scroll = max(0, total_display_lines - window_height)
            if self.window.vertical_scroll < max_scroll:
                self.window.vertical_scroll += 1

        self.app = Application(
            layout=Layout(
                HSplit(
                    [
                        Frame(self.window),
                        Window(content=self.status_control, height=1),
                    ]
                )
            ),
            key_bindings=kb,
            full_screen=True,
        )

    def display(self, text, status_text=""):
        """Update display with ANSI colored text."""
        self.raw_text = text
        self.control.text = ANSI(text)
        self.content_lines = len(text.split('\n'))

        self._validate_scroll_position()

        if status_text:
            self.status_control.text = status_text
        self.app.invalidate()

    def _calculate_display_lines(self, window_width):
        """Calculate total display lines accounting for line wrapping."""
        total_display_lines = 0
        for line in self.raw_text.split('\n'):
            visual_length = _get_visual_line_length(line)
            if visual_length == 0:
                total_display_lines += 1
            else:
                # Calculate how many display lines this text line will occupy
                # when wrapped: ceil(visual_length / window_width)
                # Using integer math: (visual_length + window_width - 1) // window_width
                total_display_lines += max(
                    1, (visual_length + window_width - 1) // window_width
                )
        return total_display_lines

    def _validate_scroll_position(self):
        """Ensure scroll position is valid for current content."""
        if not getattr(self.app, 'output', None):
            return

        try:
            window_height = self.app.output.get_size().rows - 3
            window_width = self.app.output.get_size().columns - 4

            total_display_lines = self._calculate_display_lines(window_width)
            max_scroll = max(0, total_display_lines - window_height)
            if self.window.vertical_scroll > max_scroll:
                self.window.vertical_scroll = max_scroll
        except (AttributeError, OSError):
            # If we can't determine terminal size, leave scroll position unchanged
            pass

    async def run(self):
        """Run the display app."""
        await self.app.run_async()
