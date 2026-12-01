# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The credential names and tags the CLI gives the credentials it creates
in the credential daemon."""

import hashlib
import re

from botocore.credential_daemon.config import (
    CREDENTIAL_NAME_MAX_LENGTH,
    is_valid_credential_name,
)

from awscli.customizations.credential_daemon.model import Source

# The credential daemon has one name space for every type of credential, so
# the names the CLI makes start with a tag for what's stored. Today each type
# has its own place on disk, and [profile acme] and [sso-session acme] don't
# clash.
LOGIN_TAG = 'login.'
KEYS_TAG = 'keys.'
SSO_TAG = 'sso.'

_HASH_LENGTH = 8
DISALLOWED_NAME_CHARACTER = re.compile(r'[^A-Za-z0-9._-]')

# The tags the CLI adds with credential/tag to each credential it creates
# or signs in, after the bootstrap. aws logout --all and aws sso logout
# clear only credentials that carry them.
CREATED_BY_TAG = 'created-by'
CLI_TAGS = {CREATED_BY_TAG: 'aws-cli'}


def created_by_cli(row):
    """Whether credential daemon ``row`` (``model.CredentialRow``) has the
    CLI's tags (``CLI_TAGS``)."""
    return isinstance(row.tags, dict) and CLI_TAGS.items() <= row.tags.items()


def is_cli_keys_row(row):
    """Whether credential daemon ``row`` holds access keys the CLI stored:
    an ``aws_iam_user`` credential with the CLI's tags. Only those are
    replaced or removed by aws configure."""
    return row.source == Source.IAM_USER and created_by_cli(row)


def is_cli_sso_row(row):
    """Whether credential/list ``row`` holds an SSO session, the kind of
    credential the CLI signs an SSO group in to. Its source decides, never
    its name."""
    # For example, a hand edit that left credential_daemon = sso.acme on
    # [profile dev] after aws login made sso.acme an aws login credential:
    # its source is aws_login, so aws sso login won't sign the session in
    # over it.
    return row.source == Source.SSO


def tagged_credential_name(tag, name):
    """The credential name the CLI makes for ``name`` under ``tag``.

    ``name`` is a profile or sso-session name, so it's always a string.
    ``tag`` (``login.``, ``keys.`` or ``sso.``) goes in front of it, and a
    valid result is returned unchanged: ``login.`` and ``dev`` give
    ``login.dev``. Otherwise each disallowed character becomes ``-``, and
    the name is cut to its first 55 characters.
    Then ``-`` and the first 8 hex digits of the SHA-256 of the tagged
    name are added, so names that convert to the same text (``me@corp``
    and ``me-corp``) stay different: ``login.`` and ``me@corp`` give
    ``login.me-corp-`` and 8 hex digits.

    Two profiles can still get the same name, though it's unlikely: a
    profile named ``me-corp-`` plus those 8 hex digits gives the same
    name as ``me@corp``. Nothing prevents this, and both profiles then
    share one daemon credential.
    """
    _check_name(name)
    tagged = tag + name
    if is_valid_credential_name(tagged):
        return tagged
    converted = DISALLOWED_NAME_CHARACTER.sub('-', tagged)
    digest = hashlib.sha256(tagged.encode('utf-8')).hexdigest()
    kept = CREDENTIAL_NAME_MAX_LENGTH - _HASH_LENGTH - 1
    return f'{converted[:kept]}-{digest[:_HASH_LENGTH]}'


# A URL's scheme, such as https://, which a start URL's credential name
# leaves out.
_URL_SCHEME = re.compile(r'^[A-Za-z][A-Za-z0-9+.-]*://')


def start_url_credential_name(start_url):
    """The credential name the CLI makes for the legacy SSO profiles that
    sign in at ``start_url`` (``sso_start_url`` with no ``sso_session``).

    ``https://acme.awsapps.com/start`` gives
    ``sso.acme.awsapps.com-start-66ae158b``: ``sso.``, the URL without its
    scheme with each disallowed character turned into ``-``, then ``-`` and
    the first 8 hex digits of the SHA-256 of the whole URL. The URL part is
    cut so the name fits. The hash is always there, so URLs that differ
    only in their scheme or a trailing slash get different names, as their
    token files do.
    """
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
