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
"""Record the order of the steps a command takes.

A test that pins which error wins when several apply makes each step's
mock append its name to one list, then asserts on the list: a check that
needs no call must come before the steps that make one.
"""


def step(order, name, result=None, error=None):
    """A mock ``side_effect`` that appends ``name`` to ``order``, then
    raises ``error`` when one is given, else returns ``result``."""

    def record(*_args, **_kwargs):
        order.append(name)
        if error is not None:
            raise error
        return result

    return record
