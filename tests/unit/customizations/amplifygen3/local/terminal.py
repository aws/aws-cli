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
import io


class Terminal:
    """What a pipe reader such as `2>&1 | tail` receives: stdout is block-buffered
    and reaches it only on flush; stderr reaches it at once."""

    def __init__(self):
        self.received = []
        self._pending = []
        terminal = self

        class _Stdout(io.StringIO):
            def write(self, text):
                terminal._pending.append(text)
                return len(text)

            def flush(self):
                terminal.received.extend(terminal._pending)
                terminal._pending = []

        class _Stderr(io.StringIO):
            def write(self, text):
                terminal.received.append(text)
                return len(text)

        self.stdout = _Stdout()
        self.stderr = _Stderr()
