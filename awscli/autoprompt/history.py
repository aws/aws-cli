# Copyright 2020 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import json
import logging
import os

from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.history import FileHistory

from awscli.autocomplete.completer import CompletionResult
from awscli.autocomplete.filters import fuzzy_filter

LOG = logging.getLogger(__name__)


class HistoryDriver(FileHistory):
    HISTORY_VERSION = 1

    def __init__(self, filename, max_commands=500, fs=None):
        super().__init__(filename)
        self._max_commands = max_commands
        if fs is None:
            from awscli.localfs import get_localfs

            # The prompt is built without a session; the default policy
            # applies.
            fs = get_localfs(None)
        self._fs = fs

    def _open_read(self):
        return self._fs.open_read(
            self.filename, binary=False
        )

    def load_history_strings(self):
        try:
            with self._open_read() as f:
                commands = json.load(f).get('commands', [])
            return reversed(commands)
        except Exception as e:
            LOG.debug(
                'Exception on loading prompt history: %s' % e, exc_info=True
            )
            return []

    def store_string(self, string):
        history = {'version': self.HISTORY_VERSION, 'commands': []}
        try:
            if self._fs.exists(self.filename):
                with self._open_read() as f:
                    history = json.load(f)
            elif not self._fs.exists(os.path.dirname(self.filename)):
                self._fs.makedirs(os.path.dirname(self.filename), exist_ok=False)
            history['commands'].append(string)
            history['commands'] = history['commands'][-self._max_commands :]
            # Truncated in place with umask permissions, then chmod 0600,
            # as before. (``secret=True`` would create it 0600 from the
            # start; not done here to keep behavior identical.)
            with self._fs.open_write(
                self.filename,
                binary=False,
                atomic=False,
            ) as f:
                json.dump(history, f)
            try:
                self._fs.chmod(self.filename, 0o600)
            except OSError as e:
                LOG.debug('Unable to set file permissions for autoprompt history file: %s', e)
        except Exception as e:
            LOG.debug('Unable to save autoprompt history (check file permissions): %s', e)


class HistoryCompleter(Completer):
    def __init__(self, buffer):
        self.buffer = buffer

    def get_completions(self, document, *args):
        working_lines = self.buffer.history.get_strings()
        found_completions = set()
        completions = []
        current_line = document.current_line_before_cursor.lstrip()
        try:
            # going backwards from newest commands to oldest
            for line in working_lines[::-1]:
                s_line = line.strip()
                if s_line and s_line not in found_completions:
                    found_completions.add(s_line)
                    completions.append(
                        CompletionResult(
                            s_line, starting_index=-len(current_line)
                        )
                    )
            if current_line:
                completions = fuzzy_filter(current_line, completions)
            yield from (
                Completion(c.name, start_position=c.starting_index)
                for c in completions
            )
        except Exception:
            LOG.debug('Exception on loading prompt history:', exc_info=True)
