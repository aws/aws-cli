#!/usr/bin/env python
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Entry point: ``python scripts/lint/run.py [--all | --diff BASE]``.

Exit status: 0 clean, 1 violations found, 2 usage or git error.
"""

import os
import sys

_SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _SCRIPTS_DIR)

from lint.cli import main  # noqa: E402

if __name__ == '__main__':
    sys.exit(main())
