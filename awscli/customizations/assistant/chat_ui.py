# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The interactive screen for ``aws chat``.

The screen is drawn inline, at the bottom of the terminal, not full
screen. It holds the answer in progress, any questions waiting their
turn, and the input line, so the next question can be typed while an
answer streams. A finished turn is printed above it once and becomes
ordinary scrollback, so the terminal's own scrolling, search and copy
keep working, and the conversation stays on screen after quitting.

Each turn runs in its own thread, which only reads the stream and posts
snapshots of the rendered turn to the event loop. All screen state is
owned by the event loop. Cancelling a turn closes its connection in the
background so a blocked read can't hold up the conversation.
"""

import logging
import sys
import threading
import time

from prompt_toolkit.application import Application, run_in_terminal
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.filters import Condition
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import (
    ConditionalContainer,
    HSplit,
    Layout,
    VSplit,
    Window,
    WindowAlign,
)
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.processors import BeforeInput
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth

from awscli.customizations.assistant import styles
from awscli.customizations.assistant.markdown import render, render_markdown
from awscli.customizations.assistant.render import (
    NOT_SHOWN_NOTE,
    active_step_index,
    progress_steps,
    render_footer,
    render_turn,
)
from awscli.customizations.assistant.turn import Turn
from awscli.customizations.utils import uni_print

PROMPT = '> '
EXIT_WORDS = ('exit', 'quit')
THINKING = 'Thinking'
WRITING = 'Writing'
# How long after the answer text last grew the status still says it is
# being written. The text arrives in bursts about 0.2 s apart.
WRITING_GRACE = 1.0
# The status line is drawn by the client alone: the service sends nothing
# while a tool runs, which can take minutes, so the spinner and timer show
# the turn is still alive.
SPINNER_FRAMES = '⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
SPINNER_INTERVAL = 0.1
CANCELLED = 'Cancelled.'
HINT = 'Ctrl+C to stop, Ctrl+D to quit'
# Ctrl+C at an empty prompt asks for a second press within this many
# seconds before quitting, so a habitual Ctrl+C can't end the chat.
QUIT_WINDOW = 2.0
QUIT_HINT = 'Press Ctrl+C again to quit'
# Rows kept for the status, input and toolbar lines below the answer in
# progress.
_RESERVED_ROWS = 4
# Steps shown while a turn streams; earlier ones are counted instead. The
# finished turn lists them all.
MAX_LIVE_STEPS = 6

# Step state to (glyph, role). An unknown state gets a dash, so a state
# added on the server never draws a blank glyph.
STEP_GLYPHS = {
    'SUCCEEDED': ('✓', 'ok'),
    'FAILED': ('✗', 'error'),
    'STOPPED': ('■', 'muted'),
    'PENDING': ('○', 'muted'),
    'PAUSED': ('‖', 'muted'),
    'LOADING': ('•', 'busy'),
    'IN_PROGRESS': ('•', 'busy'),
}
_UNKNOWN_STEP = ('-', 'muted')
# Colours for each role, on the screen and in scrollback.
ROLE_STYLES = {
    'ok': 'fg:ansigreen',
    'error': 'fg:ansired',
    'busy': 'fg:ansiyellow',
    'muted': 'fg:ansibrightblack',
}
ROLE_ANSI = {
    'ok': '\x1b[32m',
    'error': '\x1b[31m',
    'busy': '\x1b[33m',
    'muted': '\x1b[90m',
}
_ANSI_RESET = '\x1b[0m'
# The screen's version of the Markdown styles in scrollback. The screen
# can't draw dim text, so dim roles are grey.
MARKDOWN_STYLES = {
    styles.HEADING: 'bold underline',
    styles.BOLD: 'bold',
    styles.ITALIC: 'italic',
    styles.CODE: 'fg:ansicyan',
    styles.CODEBLOCK: 'fg:ansicyan',
    # Plain, as in scrollback; see styles.ROLE_ANSI.
    styles.LINK: '',
    styles.URL: 'fg:ansibrightblack',
    styles.BULLET: 'bold',
    styles.RULE: 'fg:ansibrightblack',
    styles.QUOTE: 'italic fg:ansibrightblack',
    styles.MUTED: 'fg:ansibrightblack',
}
_EXIT = object()
LITE_LABEL = 'AWS documentation only'

LOG = logging.getLogger(__name__)


class TurnRun:
    """One turn, read in a background thread.

    ``post(callback, *args)`` runs a callback on the event loop. The
    thread posts ``on_update(run, snapshot)`` after each event and
    ``on_done(run, snapshot, error)`` at the end.
    """

    def __init__(self, send, question):
        # ``send(question)`` makes the request and returns the stream.
        self._send = send
        self.question = question
        self._stream_lock = threading.Lock()
        self._stream = None
        self._cancelled = False

    def start(self, post, on_update, on_done):
        thread = threading.Thread(
            target=self._run, args=(post, on_update, on_done), daemon=True
        )
        thread.start()

    def cancel(self):
        """Stop the turn locally. The service may still finish and store it."""
        with self._stream_lock:
            if self._cancelled:
                return
            self._cancelled = True
            stream = self._stream
        if stream is not None:
            # Closing an HTTP response can wait for an in-flight read.
            threading.Thread(
                target=self._close_stream, args=(stream,), daemon=True
            ).start()

    @staticmethod
    def _close_stream(stream):
        try:
            stream.close()
        except Exception:
            pass

    def _run(self, post, on_update, on_done):
        turn = Turn()
        error = None
        try:
            stream = self._send(self.question)
            with self._stream_lock:
                self._stream = stream
                cancelled = self._cancelled
            if cancelled:
                # Cancellation happened before the stream was available.
                self._close_stream(stream)
                return
            for event in stream:
                if self._cancelled:
                    return
                turn.add_event(event)
                post(on_update, self, Snapshot.of(turn))
        except Exception as e:
            # Any failure must end the turn, or the screen would wait on
            # it forever. The error is shown, not raised, so log the
            # traceback for --debug.
            LOG.debug('The turn failed', exc_info=True)
            error = e
        if not self._cancelled:
            post(on_done, self, Snapshot.of(turn), error)


class Snapshot:
    """A turn rendered for the screen, safe to hand between threads."""

    def __init__(
        self,
        answer='',
        not_shown=False,
        steps=(),
        conversation_id=None,
        total_time=None,
        reply='',
        footer='',
    ):
        self.answer = answer
        # Show sources and the closing notice when the turn finishes.
        self.footer = footer
        self.not_shown = not_shown
        self.steps = steps
        # The step the status line names, left out of the live list.
        self.active = active_step_index(steps)
        self.conversation_id = conversation_id
        self.total_time = total_time
        # The assistant's own text, for a conversation the client holds.
        self.reply = reply

    @classmethod
    def of(cls, turn):
        answer, not_shown = render_turn(turn, include_footer=False)
        return cls(
            answer=answer,
            not_shown=not_shown,
            steps=tuple(progress_steps(turn)),
            conversation_id=turn.conversation_id,
            total_time=turn.total_time,
            reply=turn.response_text,
            footer=render_footer(turn),
        )

    @property
    def active_step(self):
        return None if self.active is None else self.steps[self.active][0]


class ChatUI:
    def __init__(self, conversation, use_color=True, first_question=None):
        self._use_color = use_color
        self._conversation = conversation
        self._pending = []
        if first_question and first_question.strip():
            self._pending.append(first_question.strip())
        self._current = None
        self._snapshot = Snapshot()
        self._turn_started = None
        self._text_grew_at = None
        self._last_timing = None
        self._quit_armed_at = None
        self._buffer = Buffer(
            multiline=False,
            history=InMemoryHistory(),
            accept_handler=self._accept,
        )
        self._buffer.on_text_changed += self._disarm_quit
        self._app = self._build_application()

    def run(self):
        # Starts a question given on the command line once the screen is up.
        self._app.run(pre_run=self._start_next)

    @property
    def conversation_id(self):
        conversation = self._conversation
        return (
            conversation.service_conversation_id
            or conversation.user_conversation_id
        )

    # Layout

    def _build_application(self):
        is_busy = Condition(lambda: self._current is not None)
        has_steps = Condition(lambda: bool(self._live_steps()))
        has_answer = Condition(lambda: bool(self._snapshot.answer.strip()))
        has_pending = Condition(lambda: bool(self._pending))
        body = HSplit(
            [
                ConditionalContainer(
                    Window(
                        FormattedTextControl(self._steps_fragments),
                        dont_extend_height=True,
                    ),
                    filter=is_busy & has_steps,
                ),
                ConditionalContainer(
                    Window(
                        FormattedTextControl(self._answer_text),
                        dont_extend_height=True,
                    ),
                    filter=is_busy & has_answer,
                ),
                ConditionalContainer(
                    Window(
                        FormattedTextControl(self._status_text),
                        height=1,
                        style='class:status',
                    ),
                    filter=is_busy,
                ),
                ConditionalContainer(
                    Window(
                        FormattedTextControl(self._pending_text),
                        dont_extend_height=True,
                        style='class:pending',
                    ),
                    filter=has_pending,
                ),
                Window(
                    BufferControl(
                        buffer=self._buffer,
                        input_processors=[BeforeInput(PROMPT)],
                    ),
                    height=1,
                ),
                VSplit(
                    [
                        Window(
                            FormattedTextControl(self._hint_text),
                            height=1,
                            width=len(HINT),
                        ),
                        Window(
                            FormattedTextControl(self._toolbar_info),
                            height=1,
                            align=WindowAlign.RIGHT,
                        ),
                    ],
                    style='class:hint',
                ),
            ]
        )
        style = {f'step.{role}': s for role, s in ROLE_STYLES.items()}
        style.update({f'md.{role}': s for role, s in MARKDOWN_STYLES.items()})
        style.update({'hint': 'fg:ansibrightblack', 'status': 'fg:ansiyellow'})
        return Application(
            layout=Layout(body, focused_element=self._buffer),
            key_bindings=self._key_bindings(),
            style=Style.from_dict(style),
            full_screen=False,
            color_depth=(
                ColorDepth.DEPTH_4_BIT
                if self._use_color
                else ColorDepth.DEPTH_1_BIT
            ),
            erase_when_done=True,
            # Redraw on a timer so the spinner and elapsed time move while
            # the service is silent. A redraw that changes nothing writes
            # nothing to the terminal.
            refresh_interval=SPINNER_INTERVAL,
        )

    def _live_steps(self):
        """The steps the live list shows: all but the one the status line
        names."""
        snapshot = self._snapshot
        return [
            step
            for i, step in enumerate(snapshot.steps)
            if i != snapshot.active
        ]

    def _steps_fragments(self):
        steps = self._live_steps()
        lines = []
        hidden = len(steps) - MAX_LIVE_STEPS
        if hidden > 0:
            noun = 'step' if hidden == 1 else 'steps'
            lines.append([('class:step.muted', f'  {hidden} earlier {noun}')])
            steps = steps[hidden:]
        for label, state in steps:
            glyph, role = STEP_GLYPHS.get(state, _UNKNOWN_STEP)
            lines.append([(f'class:step.{role}', f'{glyph} '), ('', label)])
        fragments = []
        for i, line in enumerate(lines):
            if i:
                fragments.append(('', '\n'))
            fragments.extend(line)
        return fragments

    def _answer_text(self):
        size = self._app.output.get_size()
        # Lines that scroll off the top of the screen can't be redrawn, so
        # only the last ones that fit are shown while the turn streams.
        rows = _to_rows(
            _markdown_fragments(self._snapshot.answer.strip()), size.columns
        )
        steps = self._live_steps()
        step_rows = min(len(steps), MAX_LIVE_STEPS + 1)
        if steps:
            rows.insert(0, [])
        room = size.rows - _RESERVED_ROWS - len(self._pending) - step_rows
        fragments = []
        for i, row in enumerate(rows[-max(room, 1) :]):
            if i:
                fragments.append(('', '\n'))
            fragments.extend(row)
        return fragments

    def _toolbar_info(self):
        room = self._app.output.get_size().columns - len(HINT) - 2
        return toolbar_info(
            self.conversation_id,
            self._last_timing,
            room,
            lite=self._conversation.lite,
        )

    def _status_text(self):
        elapsed = time.monotonic() - self._turn_started
        frame = SPINNER_FRAMES[
            int(elapsed / SPINNER_INTERVAL) % len(SPINNER_FRAMES)
        ]
        note = status_note(
            self._snapshot.active_step, self._text_grew_at, time.monotonic()
        )
        return f'{frame} {note}... {elapsed:.0f}s'

    def _pending_text(self):
        return '\n'.join(
            f'Queued: {q}' for q in self._pending if q is not _EXIT
        )

    def _hint_text(self):
        return QUIT_HINT if self._quit_armed() else HINT

    def _quit_armed(self):
        armed_at = self._quit_armed_at
        return (
            armed_at is not None and time.monotonic() - armed_at < QUIT_WINDOW
        )

    def _disarm_quit(self, buffer=None):
        self._quit_armed_at = None

    def _key_bindings(self):
        kb = KeyBindings()

        @kb.add('c-c')
        def _(event):
            if self._current is not None:
                self._cancel_current()
            elif self._buffer.text:
                # Like a shell, Ctrl+C on a typed line clears it.
                self._buffer.reset()
            elif self._quit_armed():
                event.app.exit()
            else:
                self._quit_armed_at = time.monotonic()

        @kb.add('c-d', filter=Condition(lambda: not self._buffer.text))
        def _(event):
            if self._current is not None:
                self._pending.clear()
                self._cancel_current()
            event.app.exit()

        return kb

    # Turns, all on the event loop

    def _accept(self, buffer):
        question = buffer.text.strip()
        if question.lower() in EXIT_WORDS:
            self._pending.append(_EXIT)
        elif question:
            self._pending.append(question)
        self._start_next()
        return False

    def _start_next(self):
        if self._current is not None or not self._pending:
            return
        question = self._pending.pop(0)
        if question is _EXIT:
            self._app.exit()
            return
        self._print(f'{PROMPT}{question}\n')
        self._snapshot = Snapshot()
        self._turn_started = time.monotonic()
        self._text_grew_at = None
        self._current = TurnRun(self._conversation.send, question)
        self._current.start(self._post, self._on_update, self._on_done)

    def _post(self, callback, *args):
        self._app.loop.call_soon_threadsafe(callback, *args)

    def _on_update(self, run, snapshot):
        if run is not self._current:
            return
        if snapshot.answer != self._snapshot.answer:
            self._text_grew_at = time.monotonic()
        self._snapshot = snapshot
        self._app.invalidate()

    def _on_done(self, run, snapshot, error):
        if run is not self._current:
            return
        self._snapshot = snapshot
        message = None if error is None else str(error) or type(error).__name__
        if self._conversation.cannot_continue(error):
            # End the chat; queued questions would fail the same way.
            self._pending[:] = [_EXIT]
        self._finish(message)

    def _cancel_current(self):
        self._current.cancel()
        self._finish(CANCELLED)

    def _finish(self, message):
        snapshot = self._snapshot
        self._conversation.record(
            self._current.question,
            snapshot.conversation_id,
            snapshot.reply,
            failed=bool(message),
        )
        if snapshot.total_time is not None:
            self._last_timing = f'took {snapshot.total_time:.1f}s'
        notes = []
        if snapshot.not_shown:
            notes.append(NOT_SHOWN_NOTE)
        if message:
            notes.append(message)
        answer = '\n\n'.join(
            p for p in (snapshot.answer.strip(), snapshot.footer) if p
        )
        parts = [
            p
            for p in (
                _checklist(snapshot.steps, self._use_color),
                render(answer, color=self._use_color),
            )
            if p
        ]
        self._print('\n'.join(parts) + '\n', notes)
        self._current = None
        self._start_next()

    def _print(self, text, notes=()):
        """Print above the screen, into scrollback."""

        def write():
            if text.strip():
                uni_print(text, sys.stdout)
            for note in notes:
                uni_print(f'{note}\n', sys.stderr)

        run_in_terminal(write)


def toolbar_info(conversation_id, timing, room, lite=False):
    """The right side of the toolbar: as much as fits in ``room`` columns.

    The timing goes first when space runs short, then the label, so the
    conversation id, which is needed to resume, is the last to go. A
    documentation-only conversation has no id, and says so instead.
    """
    candidates = []
    if lite:
        if timing:
            candidates.append(f'{LITE_LABEL}  {timing}')
        candidates.append(LITE_LABEL)
    elif conversation_id:
        if timing:
            candidates.append(f'conversation {conversation_id}  {timing}')
        candidates.append(f'conversation {conversation_id}')
        candidates.append(conversation_id)
    for text in candidates:
        if len(text) <= room:
            return text
    return ''


def _checklist(steps, use_color=True):
    """The steps of a finished turn, one per line, for scrollback."""
    lines = []
    for label, state in steps:
        glyph, role = STEP_GLYPHS.get(state, _UNKNOWN_STEP)
        if use_color:
            glyph = f'{ROLE_ANSI[role]}{glyph}{_ANSI_RESET}'
        lines.append(f'{glyph} {label}\n')
    return ''.join(lines)


def status_note(active_step, text_grew_at, now):
    """What the status line says the assistant is doing.

    A running step names itself. Otherwise the assistant is writing if
    the answer text grew recently, and thinking if not; the service sends
    nothing that says which.
    """
    if active_step:
        return active_step
    if text_grew_at is not None and now - text_grew_at < WRITING_GRACE:
        return WRITING
    return THINKING


def _markdown_fragments(text):
    """``text`` rendered as Markdown, as fragments for the screen."""
    return [
        (f'class:md.{role}' if role else '', text)
        for role, text in render_markdown(text)
    ]


def _to_rows(fragments, width):
    """Split ``(style, text)`` fragments into the terminal rows they fill
    at ``width``. Each row is a list of fragments."""
    width = max(width, 1)
    rows = [[]]
    row_width = 0
    for style, text in fragments:
        for char in text.replace('\t', '    '):
            if char == '\n':
                rows.append([])
                row_width = 0
                continue
            char_width = get_cwidth(char)
            if row_width + char_width > width:
                rows.append([])
                row_width = 0
            row = rows[-1]
            if row and row[-1][0] == style:
                row[-1] = (style, row[-1][1] + char)
            else:
                row.append((style, char))
            row_width += char_width
    return rows
