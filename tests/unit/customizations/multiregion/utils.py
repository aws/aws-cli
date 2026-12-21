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
import argparse
from unittest import mock


def operation_model(session, service_name, operation_name):
    return session.get_service_model(service_name).operation_model(
        operation_name
    )


def globals_with(**kwargs):
    defaults = {'region': None, 'endpoint_url': None}
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


def args_with(**kwargs):
    defaults = {'starting_token': None, 'generate_cli_skeleton': None}
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


class FakeOperationCommand:
    """Stand-in for :class:`awscli.clidriver.ServiceOperation`.

    ``building-argument-table`` is emitted with the command object
    itself; the customization reads the command's name, its parent
    (service) name, and the operation and caller it runs in every region.
    """

    def __init__(self, parent_name, name):
        self.name = name
        self._parent_name = parent_name
        self._operation_model = mock.Mock()
        self._operation_caller = mock.Mock()
