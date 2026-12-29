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

from review_checks.core import BOM, Rule, register

# The long form used across the repository and the SPDX short form.
_MARKER_RE = re.compile(
    r'Licensed under the Apache License, Version 2\.0'
    r'|SPDX-License-Identifier: Apache-2\.0',
    re.IGNORECASE,
)


def leading_comment_block(lines):
    """The comment lines that open the file, before any code or
    docstring.  Blank lines (and a shebang or coding line) may appear
    among them."""
    block = []
    for line in lines:
        stripped = line.lstrip(BOM).strip()
        if stripped.startswith('#'):
            block.append(stripped)
        elif stripped:
            break
    return block


@register
class LicenseHeader(Rule):
    id = 'license-header'
    title = 'Python files start with the Apache-2.0 license header'
    scope = (
        'awscli/**/*.py',
        'backends/**/*.py',
        'exe/**/*.py',
        'scripts/**/*.py',
        'tests/**/*.py',
    )
    exclude = (
        # Vendored botocore modules that, like upstream botocore, have no
        # header; adding one would make them diverge from upstream.
        'awscli/botocore/httpsession.py',
        'awscli/botocore/retries/*.py',
        'awscli/botocore/validate.py',
        # Files under another license (BSD, derived from Sphinx, or the
        # MIT-style license of the original botocore and CLI files).
        'awscli/botocore/vendored/**',
        'awscli/bcdoc/textwriter.py',
        'awscli/topictags.py',
        'tests/unit/bcdoc/test_docstringparser.py',
        'tests/unit/bcdoc/test_document.py',
        'tests/unit/bcdoc/test_style.py',
        'tests/unit/botocore/docs/bcdoc/test_docstringparser.py',
        'tests/unit/botocore/docs/bcdoc/test_document.py',
        'tests/unit/botocore/docs/bcdoc/test_style.py',
        'tests/unit/botocore/test_loaders.py',
        'tests/unit/test_table.py',
        'tests/unit/test_text.py',
        'tests/unit/test_topictags.py',
    )

    def check(self, ctx):
        block = leading_comment_block(ctx.lines)
        if not any(_MARKER_RE.search(line) for line in block):
            yield ctx.violation(
                1,
                'missing the Apache-2.0 license header; start the file '
                'with the header used in awscli/__init__.py',
            )
