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
"""The ``--tags`` option of the commands that create a taggable resource.

Each of ``app create``, ``env create``, ``deploy``, ``domain add``,
``network create`` and ``integration connect`` creates one resource whose
Create API takes a ``Tags`` map. They share this option, so its help and
its checks are the same everywhere.

``--tags`` is a map argument, as it is for the other AWS CLI commands,
so the CLI parses both its shorthand (``KeyName1=string,KeyName2=string``)
and its JSON (``{"string": "string"}``) syntax before the command runs.

These are AWS resource tags. They are not the cache tags that
``cache revalidate --tag`` and ``cache purge --tag`` match.
"""

import re

from awscli.arguments import CustomArgument, create_argument_model_from_schema
from awscli.customizations.amplifygen3.exceptions import ValidationError

_TAGS_SCHEMA = {
    'type': 'map',
    'key': {'type': 'string'},
    'value': {'type': 'string'},
}
# The service's TagMap limits. It checks the same rules, but only at the
# Create call, after a command has made IAM roles or uploaded a source.
# 50 is the limit on user tags that every AWS resource shares, IAM roles
# included.
_MAX_TAGS = 50
_MAX_KEY_LENGTH = 128
_MAX_VALUE_LENGTH = 256
_ALLOWED_CHARACTERS = re.compile(r'[a-zA-Z0-9 _.:/=+\-@]*')
_ALLOWED_CHARACTERS_TEXT = (
    'letters (a-z, A-Z), digits, spaces, and _ . : / = + - @'
)
# AWS reserves this prefix for the tags it adds itself, so the service
# refuses a key that starts with it.
_RESERVED_KEY_PREFIX = 'aws:'
_EXAMPLE = '--tags team=web,stage=qa'


def build_tags_argument(resource, note=''):
    """Return the ``--tags`` argument for a command that creates
    *resource*.

    *note* is appended to the help, for what the shared text cannot know,
    such as which other resources the tags reach.

    The help is one ``<p>``, as a service model's is, so the map's
    ``key``/``value`` lines and syntax that the help renderer adds after
    it start on a line of their own.
    """
    help_text = (
        f'Tags to add to the {resource}, for example ``{_EXAMPLE}``. You '
        f'can give up to {_MAX_TAGS} tags. A key '
        f'is 1 to {_MAX_KEY_LENGTH} characters and a value is 0 to '
        f'{_MAX_VALUE_LENGTH}, using {_ALLOWED_CHARACTERS_TEXT}. A key '
        f'cannot start with {_RESERVED_KEY_PREFIX}.'
    )
    if note:
        help_text = f'{help_text} {note}'
    return CustomArgument(
        name='tags',
        help_text=f'<p>{help_text}</p>',
        argument_model=create_argument_model_from_schema(_TAGS_SCHEMA),
        required=False,
    )


def validate_tags(tags):
    """Return the ``Tags`` map that ``--tags`` asks for, or ``None`` when
    the flag was not passed, so no ``Tags`` member is sent.

    *tags* is the map the CLI parsed from the shorthand or JSON syntax.
    Every rule the service applies to a tag is checked here, so a bad tag
    fails before the command makes anything.

    Raises :class:`ValidationError` for too many tags, or for the first
    tag that breaks a rule.
    """
    if tags is None:
        return None
    if len(tags) > _MAX_TAGS:
        raise ValidationError(
            f'--tags gives {len(tags)} tags. A resource can have up to '
            f'{_MAX_TAGS} tags.'
        )
    for key, value in tags.items():
        _check_key(key)
        _check_value(key, value)
    return dict(tags)


def _check_key(key):
    if not key:
        raise ValidationError(
            f'A tag key is empty. Pass each tag as KEY=VALUE, for example '
            f'{_EXAMPLE}.'
        )
    if key != key.strip():
        raise ValidationError(
            f"Tag key '{key}' starts or ends with a space. Remove the space."
        )
    if len(key) > _MAX_KEY_LENGTH:
        raise ValidationError(
            f"Tag key '{key}' is {len(key)} characters long. A key can be "
            f'up to {_MAX_KEY_LENGTH} characters.'
        )
    if key.lower().startswith(_RESERVED_KEY_PREFIX):
        raise ValidationError(
            f"Tag key '{key}' starts with {_RESERVED_KEY_PREFIX}, which is "
            f'reserved for AWS. Use a different key.'
        )
    if not _ALLOWED_CHARACTERS.fullmatch(key):
        raise ValidationError(
            f"Tag key '{key}' has a character that tags cannot use. Use "
            f'{_ALLOWED_CHARACTERS_TEXT}.'
        )


def _check_value(key, value):
    if len(value) > _MAX_VALUE_LENGTH:
        raise ValidationError(
            f"The value of tag '{key}' is {len(value)} characters long. A "
            f'value can be up to {_MAX_VALUE_LENGTH} characters.'
        )
    if not _ALLOWED_CHARACTERS.fullmatch(value):
        raise ValidationError(
            f"The value of tag '{key}' has a character that tags cannot "
            f'use. Use {_ALLOWED_CHARACTERS_TEXT}.'
        )
