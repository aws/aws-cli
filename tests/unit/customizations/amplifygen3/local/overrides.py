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
import os
import subprocess
import sys


def override_read_at_import(module, attr, env):
    """``amplifygen3.<module>.<attr>`` as a fresh interpreter imports it under
    ``env`` (the overrides are read once, at import); ``module`` is dotted
    below ``amplifygen3``, e.g. ``local._shared``."""
    package, _, name = (
        f"awscli.customizations.amplifygen3.{module}".rpartition(".")
    )
    clean = {
        k: v for k, v in os.environ.items() if not k.startswith("AWS_AMPLIFY_")
    }
    return subprocess.run(
        [
            sys.executable,
            "-c",
            f"from {package} import {name}; print({name}.{attr})",
        ],
        env={**clean, **env},
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
