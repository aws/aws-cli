# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The credential names and tags the CLI gives the credentials it creates."""

import hashlib
import re

from botocore.credential_daemon.config import (
    CREDENTIAL_NAME_MAX_LENGTH,
    is_valid_credential_name,
)

from awscli.customizations.credential_daemon.model import Source

# The daemon has one name space for every credential type, so the names the
# CLI makes start with a tag for what's stored.
LOGIN_TAG = 'login.'
KEYS_TAG = 'keys.'
SSO_TAG = 'sso.'

_HASH_LENGTH = 8
DISALLOWED_NAME_CHARACTER = re.compile(r'[^A-Za-z0-9._-]')

# The tags the CLI adds with credential/tag to each credential it creates or
# signs in.
CREATED_BY_TAG = 'created-by'
CLI_TAGS = {CREATED_BY_TAG: 'aws-cli'}


def created_by_cli(row):
    """Whether ``row`` has the CLI's tags (``CLI_TAGS``)."""
    return isinstance(row.tags, dict) and CLI_TAGS.items() <= row.tags.items()


def is_cli_keys_row(row):
    """Whether ``row`` holds access keys the CLI stored: an ``aws_iam_user`` credential with its tags."""
    return row.source == Source.IAM_USER and created_by_cli(row)


def is_cli_sso_row(row):
    """Whether ``row`` holds an SSO session, by its source and never its name."""
    return row.source == Source.SSO


def tagged_credential_name(tag, name):
    """The credential name the CLI makes for ``name`` under ``tag``."""
    _check_name(name)
    tagged = tag + name
    if is_valid_credential_name(tagged):
        return tagged
    # The hash keeps names that convert to the same text different.
    converted = DISALLOWED_NAME_CHARACTER.sub('-', tagged)
    digest = hashlib.sha256(tagged.encode('utf-8')).hexdigest()
    kept = CREDENTIAL_NAME_MAX_LENGTH - _HASH_LENGTH - 1
    return f'{converted[:kept]}-{digest[:_HASH_LENGTH]}'


# A URL's scheme, which the credential name leaves out.
_URL_SCHEME = re.compile(r'^[A-Za-z][A-Za-z0-9+.-]*://')


def start_url_credential_name(start_url):
    """The credential name for legacy SSO profiles that sign in at ``start_url``."""
    _check_name(start_url)
    readable = DISALLOWED_NAME_CHARACTER.sub(
        '-', _URL_SCHEME.sub('', start_url)
    )
    digest = hashlib.sha256(start_url.encode('utf-8')).hexdigest()
    kept = CREDENTIAL_NAME_MAX_LENGTH - len(SSO_TAG) - _HASH_LENGTH - 1
    return f'{SSO_TAG}{readable[:kept]}-{digest[:_HASH_LENGTH]}'


def _check_name(name):
    # Callers pass profile and sso-session names, which are always strings.
    if not isinstance(name, str):
        raise TypeError(
            f'A credential name must be a string, not {type(name).__name__}'
        )
    if not name:
        raise ValueError('A credential name can\'t be empty')
