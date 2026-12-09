# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Collects the events of one turn into its final state."""


class Turn:
    """A turn is one question and the assistant's answer. We parse all of the
    events from the SendMessage response stream into a single ``Turn``
    instance, which then drives the display.
    """

    def __init__(self):
        self.conversation_id = None
        self.utterance_id = None
        # The answer as plain Markdown deltas, used when no component text
        # was sent.
        self.response_text = ''
        self.links = []
        # Components by id, in the order each id was first seen. A later
        # entry with a seen id replaces that component in place.
        self._components = {}

    def add_event(self, event):
        for event_type, data in event.items():
            handler = getattr(self, f'_on_{event_type}', None)
            if handler is not None:
                handler(data)

    @property
    def components(self):
        return list(self._components.values())

    def _on_messageMetadataEvent(self, data):
        self.conversation_id = data.get('conversationId')
        self.utterance_id = data.get('utteranceId')

    def _on_assistantResponseEvent(self, data):
        self.response_text += data.get('content', '')

    def _on_interactionComponentsEvent(self, data):
        for entry in data.get('interactionComponentEntries', []):
            component_id = entry.get('interactionComponentId')
            if not component_id:
                # An entry without an id can never be updated, so it gets
                # a key of its own.
                component_id = object()
            self._components[component_id] = entry.get(
                'interactionComponent', {}
            )

    def _on_supplementaryWebLinksEvent(self, data):
        self.links.extend(data.get('supplementaryWebLinks', []))
