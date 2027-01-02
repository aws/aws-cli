# Copyright 2026 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
from docutils.core import publish_string

from awscli.bcdoc.textwriter import TextWriter


def render(contents):
    return publish_string(
        contents,
        writer=TextWriter(),
        settings_overrides={'report_level': 5},
    ).decode('utf-8')


def test_image_with_alt_text():
    output = render('.. image:: foo.png\n   :alt: Foo\n')
    assert '[image: Foo]' in output


def test_image_without_alt_text():
    output = render('.. image:: foo.png\n')
    assert '[image]' in output
