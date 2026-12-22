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
"""``get_localfs`` for modules that load on every command.

``from awscli.localfs import get_localfs`` at module level imports the
whole layer. Modules on the startup path import this one instead; the
layer is loaded the first time a command actually touches a local file.
"""


def get_localfs(session=None):
    """Same as :func:`awscli.localfs.get_localfs`, imported on first call."""
    from awscli.localfs.arguments import get_localfs as _get_localfs

    return _get_localfs(session)
