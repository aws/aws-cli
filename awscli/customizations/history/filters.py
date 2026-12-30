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
import re


class RegexFilter:
    def __init__(self, pattern, replacement):
        self._pattern = pattern
        self._replacement = replacement
        self._regex = None

    def filter_text(self, text):
        regex = self._get_regex()
        filtered_text = regex.subn(self._replacement, text)
        return filtered_text[0]

    def _get_regex(self):
        if self._regex is None:
            self._regex = re.compile(self._pattern)
        return self._regex
