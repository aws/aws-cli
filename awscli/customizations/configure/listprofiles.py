# Copyright 2018 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import sys

from awscli.customizations.commands import BasicCommand
from awscli.customizations.utils import uni_print
from awscli.formatter import get_formatter


class ListProfilesCommand(BasicCommand):
    NAME = 'list-profiles'
    DESCRIPTION = 'List the profiles available to the AWS CLI.'
    EXAMPLES = 'aws configure list-profiles\n\n'

    def __init__(self, session, out_stream=None):
        super(ListProfilesCommand, self).__init__(session)

        if out_stream is None:
            out_stream = sys.stdout
        self._out_stream = out_stream

    def _run_main(self, parsed_args, parsed_globals):
        profiles = self._session.available_profiles
        output = getattr(parsed_globals, 'output', None)
        if output is None or output == 'text':
            # Keep the historical plain-text output (one profile per
            # line), which is the default, unchanged for backwards
            # compatibility. Note that the CLI's default output
            # format is json, so only an explicitly requested
            # non-text ``--output`` switches to the rendered
            # response below.
            for profile in profiles:
                uni_print('%s\n' % profile, out_file=self._out_stream)
        else:
            # Honor the documented --output option for all other
            # formats (json, yaml, yaml-stream, table, off) by
            # rendering the profile list exactly like a service
            # command response, which also honors --query.
            formatter = get_formatter(output, parsed_globals)
            formatter(
                self.NAME, {'profiles': profiles}, stream=self._out_stream
            )
        return 0
