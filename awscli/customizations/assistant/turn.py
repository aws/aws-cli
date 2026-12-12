# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Collects the events of one turn into its final state."""

import time


class Turn:
    """A turn is one question and the assistant's answer. We parse all of the
    events from the SendMessage response stream into a single ``Turn``
    instance, which then drives the display.
    """

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self.started_at = clock()
        # When the first answer text arrived and when the last event did.
        self.first_text_at = None
        self.last_event_at = None
        self.conversation_id = None
        self.utterance_id = None
        # The answer as plain Markdown deltas, used when no component text
        # was sent for the answer itself.
        self.response_text = ''
        self.links = []
        self.access_notices = {
            'account_access_required': '',
            'account_access_try_again': '',
        }
        # Components by id, in the order each id was first seen. A later
        # entry with a seen id replaces that component in place.
        self._components = {}

    def add_event(self, event):
        self.last_event_at = self._clock()
        for event_type, data in event.items():
            handler = getattr(self, f'_on_{event_type}', None)
            if handler is not None:
                handler(data)

    @property
    def time_to_first_text(self):
        """Seconds from the start of the turn to the first answer text."""
        if self.first_text_at is None:
            return None
        return self.first_text_at - self.started_at

    @property
    def total_time(self):
        """Seconds from the start of the turn to its last event."""
        if self.last_event_at is None:
            return None
        return self.last_event_at - self.started_at

    def _text_arrived(self):
        if self.first_text_at is None:
            self.first_text_at = self.last_event_at

    @property
    def components(self):
        return list(self._components.values())

    def _on_messageMetadataEvent(self, data):
        self.conversation_id = data.get('conversationId')
        self.utterance_id = data.get('utteranceId')

    def _on_assistantResponseEvent(self, data):
        content = data.get('content', '')
        if content:
            self._text_arrived()
        self.response_text += content

    def _on_interactionComponentsEvent(self, data):
        for entry in data.get('interactionComponentEntries', []):
            component_id = entry.get('interactionComponentId')
            if not component_id:
                # An entry without an id can never be updated, so it gets
                # a key of its own.
                component_id = object()
            component = entry.get('interactionComponent', {})
            text = (component.get('text') or {}).get('content') or ''
            if text:
                self._text_arrived()
            if component_id in self.access_notices:
                self.access_notices[component_id] = text
                # Text notices surround the answer. An alert with the same
                # id goes through the regular component renderer.
                if 'text' in component:
                    self._components.pop(component_id, None)
                    continue
            self._components[component_id] = component

    def _on_supplementaryWebLinksEvent(self, data):
        self.links.extend(data.get('supplementaryWebLinks', []))
