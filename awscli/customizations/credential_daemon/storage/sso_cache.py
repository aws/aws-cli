# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Paths of SSO group token files."""

import os


def token_file(group, directory):
    """The path of ``group``'s token file in ``directory``."""
    return os.path.join(directory, f'{group.cache_key()}.json')
