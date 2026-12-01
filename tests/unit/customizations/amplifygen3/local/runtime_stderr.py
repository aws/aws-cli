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
"""What each registered container runtime prints when a command names a container
or volume that is not there, a container name that is taken, or a stopped
container to exec in, captured from the real CLIs (Docker 25.0.14; Finch 1.19.0),
and a login whose macOS keychain store lost to a concurrent login (Finch's from a
macOS run; Docker 25.0.14's own text around that keychain message, on Linux).

A runtime added to ``_runtime.RUNTIMES`` needs an entry here: test_runtime
checks that the keys match, and the destroy, stop, run and logs tests feed every
entry to the command, so a command that decides from one runtime's wording fails
for the others.
"""

STDERR = {
    "docker": {
        "volume_rm": "Error response from daemon: get {name}: no such volume",
        "stop": "Error response from daemon: No such container: {name}",
        # `logs` and `exec` print the same.
        "logs": "Error response from daemon: No such container: {name}",
        "exec_stopped": "Error response from daemon: container {name} is not running",
        "name_taken": (
            'docker: Error response from daemon: Conflict. The container name '
            '"/{name}" is already in use by container "0123abcd". You have to '
            'remove (or rename) that container to be able to reuse that name.'
        ),
        "login_store_race": (
            "Error saving credentials: error storing credentials - err: exit status 1, "
            "out: `The specified item already exists in the keychain. (-25299)`"
        ),
    },
    "finch": {
        "volume_rm": (
            'time="2026-11-05T11:46:48Z" level=warning msg="volume \\"{name}\\": not found"\n'
            'time="2026-11-05T11:46:48Z" level=fatal msg="some volumes could not be removed"'
        ),
        "stop": 'time="2026-11-05T17:03:42Z" level=fatal msg="1 errors:\\nno such container: {name}"',
        # `logs` and `exec` print the same.
        "logs": 'time="2026-11-05T17:03:42Z" level=fatal msg="no such container {name}"',
        "exec_stopped": 'time="2026-11-05T17:30:05Z" level=fatal msg="cannot exec in a stopped state"',
        "name_taken": (
            'time="2026-11-05T17:06:18Z" level=fatal msg="name-store error\\n'
            'name \\"{name}\\" is already used by ID \\"a9f01dfe356e\\""'
        ),
        "login_store_race": (
            'time="2026-10-30T08:08:51-07:00" level=fatal msg="error saving credentials: '
            "unable to store credentials\\nerror storing credentials - err: exit status 1, "
            'out: `The specified item already exists in the keychain. (-25299)`"'
        ),
    },
}


def stderr(runtime, kind, name):
    """``runtime``'s ``kind`` message for the object ``name``."""
    return STDERR[runtime][kind].format(name=name)
