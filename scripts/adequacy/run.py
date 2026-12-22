#!/usr/bin/env python
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Entry point: ``python scripts/adequacy/run.py --base REF [--head REF]``.

Exit status: 0 adequate, 1 inadequate or broken tests, 2 usage, git or
harness error.
"""

import os
import sys

_SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _SCRIPTS_DIR)

from adequacy.cli import main  # noqa: E402

if __name__ == '__main__':
    sys.exit(main())
