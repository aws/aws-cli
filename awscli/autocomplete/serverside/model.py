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
"""Placeholder module for fleshing out the server side model interface."""

import json


class DBCompletionLookup:
    _QUERY = """\
        SELECT apicall_data from apicall_table
        INNER JOIN param_table
        ON apicall_table.param_id = param_table.param_id
        WHERE
          argname = :argname AND
          command = :command AND
          parent = :parent
    """

    def __init__(self, db_connection):
        self._db_connection = db_connection

    def get_server_completion_data(self, lineage, command_name, param_name):
        parent = '.'.join(lineage)
        results = self._db_connection.execute(
            self._QUERY,
            argname=param_name,
            command=command_name,
            parent=parent,
        )
        match = results.fetchone()
        if match is not None:
            return json.loads(match[0])
