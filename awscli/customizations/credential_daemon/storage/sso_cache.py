# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Where an SSO group's token file is, named as upstream names it."""

import os


def token_file(group, directory):
    """The path of ``group``'s token file in the SSO cache ``directory``."""
    return os.path.join(directory, f'{group.cache_key()}.json')
