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
"""A Next section says what each step is for on its own line, with the
command under it, so the command can be copied and run as it is."""

import json
import pathlib
import unittest

import awscli.customizations.amplifygen3 as amplifygen3
from awscli.customizations.amplifygen3.output import (
    NextStep,
    format_next_steps,
    json_next_steps,
    json_only,
    next_steps_text,
)


class TestNextStep(unittest.TestCase):
    def test_its_text_is_the_command(self):
        step = NextStep('Start it again', 'aws amplifygen3 local run')
        self.assertEqual(step, 'aws amplifygen3 local run')
        self.assertEqual(
            (step.why, step.command),
            ('Start it again', 'aws amplifygen3 local run'),
        )

    def test_json_carries_json_text_when_given(self):
        step = NextStep(
            'Start it again',
            'aws amplifygen3 local run',
            json_text='aws amplifygen3 local run  (restart)',
        )
        self.assertEqual(
            json.dumps({'next_steps': [step]}),
            '{"next_steps": ["aws amplifygen3 local run  (restart)"]}',
        )

    def test_json_only_keeps_the_text_and_prints_nothing(self):
        step = json_only(
            NextStep(
                'Open the GUI',
                'open http://localhost:1',
                json_text='open http://localhost:1  # local GUI',
            )
        )
        self.assertEqual(step, 'open http://localhost:1  # local GUI')
        # No step prints, so there is no empty "Next:" either.
        self.assertEqual(format_next_steps([step]), [])

    def test_a_terminal_only_step_is_left_out_of_json(self):
        steps = [
            NextStep('Start it again', 'aws amplifygen3 local run'),
            NextStep(
                'Check it', 'aws amplifygen3 local status', in_json=False
            ),
            'aws amplifygen3 local destroy',
        ]
        self.assertEqual(
            json_next_steps(steps),
            ['aws amplifygen3 local run', 'aws amplifygen3 local destroy'],
        )
        self.assertIn(
            '    aws amplifygen3 local status', format_next_steps(steps)
        )


class TestFormatNextSteps(unittest.TestCase):
    def test_each_step_says_what_it_is_for_then_the_command(self):
        self.assertEqual(
            format_next_steps(
                [
                    NextStep('Start it again', 'aws amplifygen3 local run'),
                    NextStep(
                        'Delete its data', 'aws amplifygen3 local destroy'
                    ),
                ]
            ),
            [
                'Next:',
                '  Start it again:',
                '    aws amplifygen3 local run',
                '  Delete its data:',
                '    aws amplifygen3 local destroy',
            ],
        )

    def test_a_step_that_is_only_json_text_is_left_out(self):
        self.assertEqual(
            format_next_steps(
                [
                    NextStep(None, None, json_text='Edit x.sql with your SQL'),
                    NextStep(
                        'Edit x.sql with your SQL, then apply it',
                        'aws amplifygen3 local migration apply',
                    ),
                ]
            ),
            [
                'Next:',
                '  Edit x.sql with your SQL, then apply it:',
                '    aws amplifygen3 local migration apply',
            ],
        )

    def test_a_plain_string_prints_as_it_is(self):
        self.assertEqual(
            format_next_steps(['aws amplifygen3 local status']),
            ['Next:', '  aws amplifygen3 local status'],
        )

    def test_text_ends_every_line_with_a_newline(self):
        self.assertEqual(
            next_steps_text([NextStep('Check it', 'aws amplifygen3 app get')]),
            'Next:\n  Check it:\n    aws amplifygen3 app get\n',
        )


class TestEveryNextSectionUsesTheHelper(unittest.TestCase):
    def test_no_module_writes_its_own_next_heading(self):
        # One format for every command: a "Next:" written by hand drifts.
        root = pathlib.Path(amplifygen3.__file__).parent
        found = []
        for path in sorted(root.rglob('*.py')):
            if path.name == 'output.py' and path.parent == root:
                continue
            for number, line in enumerate(
                path.read_text(encoding='utf-8').splitlines(), 1
            ):
                if 'Next:' in line and not line.lstrip().startswith('#'):
                    found.append(
                        f'{path.relative_to(root)}:{number}: {line.strip()}'
                    )
        self.assertEqual(found, [], '\n'.join(found))


if __name__ == '__main__':
    unittest.main()
