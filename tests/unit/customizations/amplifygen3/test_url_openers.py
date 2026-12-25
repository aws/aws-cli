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
"""An https call the customization makes itself goes through an opener that
trusts the CLI's CA bundle: ``local/_registry.py`` ``https_opener`` or
``deploy/readiness.py`` ``opener_for``. Never ``urllib.request.urlopen`` or a
bare ``build_opener``, which read Python's default store: the AWS CLI
installer's Python has no CA there, so such a call fails with
CERTIFICATE_VERIFY_FAILED on a customer's machine while every test passes on
a developer's.
"""

import ast
import pathlib
import unittest

_PACKAGE_DIR = (
    pathlib.Path(__file__).resolve().parents[4]
    / 'awscli'
    / 'customizations'
    / 'amplifygen3'
)
# What opens a connection with Python's default store. A plain `from urllib.request
# import urlopen` counts too, so an alias cannot hide a call. urllib3 and botocore's
# session are not counted: their callers pass the CLI's CA bundle themselves.
_OPENERS = ('urlopen', 'build_opener', 'OpenerDirector', 'HTTPSConnection')

# Calls per file, relative to the package. The CA openers themselves:
ALLOWED = {
    'local/_registry.py': 1,  # https_opener
    'deploy/readiness.py': 1,  # opener_for
    # Plain http to the local stack on loopback, where no CA is read.
    # TODO: they go through the user's http_proxy (urlopen honours it for
    # 127.0.0.1 too); route them through one opener with no proxy and drop
    # these entries.
    'local/_db.py': 1,  # _GATEWAY_OPENER, already without a proxy
    'local/_health.py': 1,  # _response
    'local/_shared.py': 1,  # the Mailpit delete
    'local/run.py': 1,  # _poll_stack
    'backend_core/mgmt_http.py': 1,  # request_json
}


def _opener_calls():
    """{relative path: number of calls to, and imports by name of, `_OPENERS`}."""
    found = {}
    for path in sorted(_PACKAGE_DIR.rglob('*.py')):
        tree = ast.parse(path.read_text(encoding='utf-8'), str(path))
        count = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                count += sum(alias.name in _OPENERS for alias in node.names)
                continue
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = (
                func.attr
                if isinstance(func, ast.Attribute)
                else getattr(func, 'id', None)
            )
            if name in _OPENERS:
                count += 1
        if count:
            found[path.relative_to(_PACKAGE_DIR).as_posix()] = count
    return found


class TestHttpsCallsTrustTheCliCaBundle(unittest.TestCase):
    def test_no_new_urlopen_or_build_opener(self):
        found = _opener_calls()
        extra = {
            path: count
            for path, count in found.items()
            if count > ALLOWED.get(path, 0)
        }
        self.assertEqual(
            extra,
            {},
            'Open https through local/_registry.py https_opener(ca_bundle), '
            "with the CLI's ca_bundle setting (run.py _ca_bundle), not "
            'urllib.request.urlopen or a new build_opener: the AWS CLI '
            "installer's Python has no CA in its default store.",
        )

    def test_the_allowed_list_is_not_stale(self):
        # A call removed takes its entry with it, so the list only shrinks.
        found = _opener_calls()
        stale = {
            path: count
            for path, count in ALLOWED.items()
            if found.get(path, 0) < count
        }
        self.assertEqual(stale, {}, 'Lower or drop these ALLOWED entries.')


if __name__ == '__main__':
    unittest.main()
