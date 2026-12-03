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
"""The repeatable ``--tag KEY=VALUE`` option of the commands that create a
taggable resource.

Each of ``app create``, ``env create``, ``deploy``, ``domain add``,
``network create`` and ``integration connect`` creates one resource whose
Create API takes a ``Tags`` map. They share this option, so its help and
its checks are the same everywhere.

These are AWS resource tags. They are not the cache tags that
``cache revalidate --tag`` and ``cache purge --tag`` match.
"""

import re

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.exceptions import ValidationError

# The service's TagMap limits. It checks the same rules, but only at the
# Create call, after a command has made IAM roles or uploaded a source.
_MAX_KEY_LENGTH = 128
_MAX_VALUE_LENGTH = 256
_ALLOWED_CHARACTERS = re.compile(r'[a-zA-Z0-9 _.:/=+\-@]*')
_ALLOWED_CHARACTERS_TEXT = (
    'letters (a-z, A-Z), digits, spaces, and _ . : / = + - @'
)
# API Gateway refuses system tags from callers on a tagged create.
_RESERVED_KEY_PREFIX = 'aws:'
_EXAMPLE = '--tag team=web'


def build_tag_argument(resource, note=''):
    """Return the repeatable ``--tag`` argument for a command that creates
    *resource*.

    *note* is appended to the help, for what the shared text cannot know,
    such as which other resources the tags reach.

    ``argument_model`` is cleared for the same reason as the other
    ``action='append'`` options (see ``build_repeatable_env_argument`` in
    ``multi_env``): the list would otherwise fail the scalar schema check
    before the command runs.
    """
    help_text = (
        f'Tag to add to the {resource}, as KEY=VALUE, for example '
        f'``{_EXAMPLE}``. Repeat the flag for more tags. A key is 1 to '
        f'{_MAX_KEY_LENGTH} characters and a value is 0 to '
        f'{_MAX_VALUE_LENGTH}, using {_ALLOWED_CHARACTERS_TEXT}. A key '
        f'cannot contain = or start with {_RESERVED_KEY_PREFIX}.'
    )
    if note:
        help_text = f'{help_text} {note}'
    argument = CustomArgument(
        name='tag',
        action='append',
        help_text=help_text,
        required=False,
    )
    argument.argument_model = None
    return argument


def parse_tag_args(values):
    """Return the ``Tags`` map that ``--tag`` asks for, or ``None`` when
    the flag was not passed, so no ``Tags`` member is sent.

    Each value is split at its first ``=``, so a tag value can contain
    ``=`` but a key cannot. Every rule the service applies to a tag is
    checked here, so a bad tag fails before the command makes anything.

    Raises :class:`ValidationError` for the first value that breaks a rule.
    """
    if values is None:
        return None
    tags = {}
    for value in values:
        key, separator, tag_value = value.partition('=')
        if not separator:
            raise ValidationError(
                f"--tag '{value}' has no '='. Pass each tag as KEY=VALUE, "
                f'for example {_EXAMPLE}.'
            )
        if not key:
            raise ValidationError(
                f"--tag '{value}' has no key. Pass each tag as KEY=VALUE, "
                f'for example {_EXAMPLE}.'
            )
        _check_key(key)
        _check_value(key, tag_value)
        if key in tags:
            raise ValidationError(
                f"Tag key '{key}' is given more than once. Pass each key "
                f'once.'
            )
        tags[key] = tag_value
    return tags


def _check_key(key):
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
