# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Where an SSO group's token file is, named as upstream names it."""

import os


def token_file(group, directory):
    """The path of ``group``'s token file in ``directory`` (the SSO token
    cache, ~/.aws/sso/cache), from ``group.cache_key()``."""
    # The caller passes the directory: the sso commands read it from
    # their own setting each time, so this and the files they write never
    # disagree.
    return os.path.join(directory, f'{group.cache_key()}.json')


def token_file_exists(group, directory):
    """Whether ``group`` has a token file in ``directory``."""
    return os.path.isfile(token_file(group, directory))
