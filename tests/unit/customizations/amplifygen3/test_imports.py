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
"""Every module of the customization must be importable on its own.

An import cycle inside the package stays invisible for as long as something
else is always imported first: the whole command tree is reachable from
``amplify_command``, so by the time a leaf is imported through the CLI every
module it needs is already in ``sys.modules``. The cycle only surfaces when a
module is the FIRST one imported -- a test module that imports it directly, a
script, or a debugging session -- and then it fails with "cannot import name X
from partially initialized module", naming a symbol that has nothing to do with
the caller.

This pins the property so a cycle is caught where it is introduced rather than
by whoever next tries to import a module by itself.

The imports run in a separate interpreter. Dropping the package from
``sys.modules`` and importing it again replaces the module objects the parent
packages point at, and restoring ``sys.modules`` afterwards does not put those
attributes back; ``mock.patch`` on Python 3.9 resolves its target through them,
so doing this in the test process broke every later test in the same worker.
"""

import json
import pathlib
import subprocess
import sys
import unittest

PACKAGE = 'awscli.customizations.amplifygen3'
_PACKAGE_DIR = (
    pathlib.Path(__file__).resolve().parents[4]
    / 'awscli'
    / 'customizations'
    / 'amplifygen3'
)
# Marks the child's result line, so output a module prints on import cannot
# be mistaken for it.
_RESULT_MARKER = 'AMPLIFYGEN3_IMPORT_CHECK_RESULT '
# Run by the child: for each module, drop the whole package from the module
# cache so the import is a genuine first import, then import it.
_CHILD = r"""
import importlib
import json
import sys

spec = json.load(sys.stdin)
sys.path[:] = spec['path']
package = spec['package']
failures = []
for name in spec['names']:
    for loaded in [
        n for n in sys.modules if n == package or n.startswith(package + '.')
    ]:
        del sys.modules[loaded]
    try:
        importlib.import_module(name)
    except ImportError as e:
        failures.append([name, str(e)])
print()
print(spec['marker'] + json.dumps(failures))
"""
_CHILD_TIMEOUT_SECS = 300


def _module_names():
    """Every module and subpackage of the customization, dotted."""
    names = set()
    for path in _PACKAGE_DIR.rglob('*.py'):
        relative = path.relative_to(_PACKAGE_DIR).with_suffix('')
        parts = [part for part in relative.parts if part != '__init__']
        names.add('.'.join([PACKAGE] + parts))
    return sorted(names)


def _first_import_failures(names):
    """``[(module, error)]`` for each of ``names`` that cannot be imported
    first, checked in a child interpreter with this one's ``sys.path``."""
    result = subprocess.run(
        [sys.executable, '-c', _CHILD],
        input=json.dumps(
            {
                'path': sys.path,
                'package': PACKAGE,
                'names': names,
                'marker': _RESULT_MARKER,
            }
        ),
        capture_output=True,
        text=True,
        timeout=_CHILD_TIMEOUT_SECS,
    )
    for line in reversed(result.stdout.splitlines()):
        if line.startswith(_RESULT_MARKER):
            return json.loads(line[len(_RESULT_MARKER) :])
    raise AssertionError(
        f'the import check did not finish (exit {result.returncode}):\n'
        f'{result.stderr}'
    )


class TestEveryModuleCanBeImportedFirst(unittest.TestCase):
    def test_no_module_needs_another_one_imported_first(self):
        names = _module_names()
        self.assertGreater(
            len(names), 100, 'the package walk found almost nothing'
        )
        failures = [
            f'  {name}\n      {error}'
            for name, error in _first_import_failures(names)
        ]
        if failures:
            # fail() rather than assertEqual: the list of modules and their
            # errors IS the report, and assertEqual abbreviates a long diff.
            self.fail(
                f'{len(failures)} module(s) cannot be imported first, so they '
                'are in an import cycle:\n' + '\n'.join(failures) + '\n\n'
                'The cause is usually a package __init__.py that eagerly '
                'imports its command classes: importing any module of that '
                'package then drags in the whole command tree, and one of '
                'those commands imports back into the package the first '
                'import came from. Keep the subpackage __init__.py files free '
                'of imports and import command classes from the modules that '
                'define them.'
            )


if __name__ == '__main__':
    unittest.main()
