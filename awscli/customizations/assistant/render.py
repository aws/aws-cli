# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Renders a finished turn as plain text.

The answer arrives twice: as ``text`` components and as plain Markdown
deltas. Component text is preferred, because the service can rewrite it
after sending it; the deltas are the fallback when there is none.

Only ``text`` and ``alert`` components are shown. ``progress`` rows report
what the assistant did rather than what it found, so ``render_turn``
leaves them out and ``progress_steps`` returns them for a display that
lists them. Any other kind is counted as not shown.
"""

import re

_CONTROL_RE = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]')

SHOWN_KINDS = ('text', 'alert', 'progress')
NOT_SHOWN_NOTE = 'This answer includes content this command cannot show.'


def render_turn(turn, include_footer=True):
    """Return ``(answer, not_shown)`` for a finished turn.

    ``include_footer`` includes the sources and any closing access notice.
    ``not_shown`` is true when an unsupported component was left out.
    """
    parts = []
    has_text = False
    not_shown = False
    for component in turn.components:
        kind = _kind(component)
        if kind == 'text':
            content = component['text'].get('content', '').strip()
            if content:
                parts.append(content)
                has_text = True
        elif kind == 'alert':
            alert = _render_alert(component['alert'])
            if alert:
                parts.append(alert)
        elif kind is None:
            not_shown = True
    if not has_text and turn.response_text.strip():
        parts.insert(0, turn.response_text.strip())
    notice = turn.access_notices['account_access_required'].strip()
    if notice:
        parts.insert(0, notice)
    footer = render_footer(turn) if include_footer else ''
    if footer:
        parts.append(footer)
    answer = _CONTROL_RE.sub('', '\n\n'.join(parts))
    return (answer + '\n' if answer else ''), not_shown


def answer_text(turn):
    """The answer's text alone, without notices, alerts or sources."""
    parts = [
        component['text'].get('content', '').strip()
        for component in turn.components
        if _kind(component) == 'text'
    ]
    text = '\n\n'.join(part for part in parts if part)
    return _CONTROL_RE.sub('', text or turn.response_text.strip())


ACTIVE_STATES = ('LOADING', 'IN_PROGRESS')


def progress_steps(turn):
    """``(label, state)`` for each labelled step, in order."""
    steps = []
    for component in turn.components:
        if _kind(component) != 'progress':
            continue
        for item in component['progress'].get('content') or []:
            step = item.get('step') or {}
            # Some labels end in an ellipsis of their own ("Planning...").
            label = (step.get('label') or '').strip().rstrip('.…').strip()
            if label:
                steps.append((label, step.get('state')))
    return steps


def active_step_index(steps):
    """The index of the last step in ``steps`` still running, or None."""
    for i in reversed(range(len(steps))):
        if steps[i][1] in ACTIVE_STATES:
            return i
    return None


def _kind(component):
    """The first member that this command shows, or None.

    The service sets exactly one member per component, but the model
    allows several, so the first one shown wins.
    """
    for kind in SHOWN_KINDS:
        if component.get(kind):
            return kind
    return None


def _render_alert(alert):
    lines = [
        item['text'].get('content', '')
        for item in alert.get('content') or []
        if item.get('text')
    ]
    body = '\n'.join(line for line in lines if line).strip()
    if not body:
        return ''
    label = alert.get('type', 'INFO').capitalize()
    return f'{label}: {body}'


def render_footer(turn):
    """The sources and closing account-access notice, in display order."""
    lines = []
    for link in turn.links:
        title = link.get('title') or link.get('url', '')
        url = link.get('url', '')
        if not url:
            continue
        lines.append(f'- {title}: {url}' if title != url else f'- {url}')
    parts = []
    if lines:
        parts.append('Sources:\n' + '\n'.join(lines))
    notice = turn.access_notices['account_access_try_again'].strip()
    if notice:
        parts.append(notice)
    return _CONTROL_RE.sub('', '\n\n'.join(parts))
