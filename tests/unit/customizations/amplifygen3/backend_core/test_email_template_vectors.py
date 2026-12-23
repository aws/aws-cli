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
"""`templates validate` gives the service's answer for every shared template case.

`testdata/email_template_vectors.json` is a byte-for-byte copy of the service's own case file
(its auth config validator's `testdata/email_template_vectors.json`), whose answers come from
the auth server that sends the emails. The service's validator runs the same file. When the
service's file changes, copy it here again: this package cannot read it.
"""

import json
import unittest
from pathlib import Path

from awscli.customizations.amplifygen3.backend_core.email_templates import (
    FLOW_SPECS,
    _referenced_vars,
    _split_subject_directive,
    validate_template,
)

VECTORS = Path(__file__).parent / "testdata" / "email_template_vectors.json"


class TestSharedTemplateVectors(unittest.TestCase):
    def test_every_case_gets_the_service_answer(self):
        cases = json.loads(VECTORS.read_text(encoding="utf-8"))["cases"]
        self.assertTrue(cases, "the case file must not be empty")
        disagreements = []
        for case in cases:
            self.assertIn(case["flow"], FLOW_SPECS, case["name"])
            subject, rest = _split_subject_directive(case["template"])
            got = {
                # A set: a case may list its placeholders in any order.
                "placeholders": sorted(_referenced_vars(rest)),
                "subject": subject,
                "accepted": validate_template(case["flow"], case["template"])
                == [],
            }
            want = {
                "placeholders": sorted(case["placeholders"]),
                "subject": case["subject"],
                "accepted": case["accepted"],
            }
            if got != want:
                disagreements.append(f"{case['name']}: got {got}, want {want}")
        self.assertEqual(
            disagreements,
            [],
            f"{len(disagreements)} of {len(cases)} cases disagree",
        )


if __name__ == "__main__":
    unittest.main()
