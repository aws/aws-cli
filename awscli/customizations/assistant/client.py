# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from botocore.config import Config
from botocore.endpoint import DEFAULT_TIMEOUT

from awscli.customizations.exceptions import ParamValidationError
from awscli.customizations.utils import create_client_from_parsed_globals

SERVICE_NAME = 'qdeveloperstreaming'
SOURCE = 'AWS_CLI'
TARGET_HEADER = 'x-amz-q-dev-tgt'
TARGET_HEADER_VALUE = 'gk'
# A turn can be silent for minutes while the assistant runs tools, so the
# CLI's 60 second default read timeout would cut it off.
READ_TIMEOUT = 300
SUPPORTED_REGIONS = ('us-east-1', 'eu-central-1')
DEFAULT_REGION = 'us-east-1'


def resolve_assistant_region(session, parsed_globals):
    """The region the assistant runs in: the endpoint and signing region.

    This is the CLI's region (``--region`` or configuration), which must be
    one the assistant runs in, or us-east-1 when none is configured.
    """
    region = parsed_globals.region or session.get_config_variable('region')
    if not region:
        return DEFAULT_REGION
    if region in SUPPORTED_REGIONS or parsed_globals.endpoint_url:
        return region

    raise ParamValidationError(
        f'The AWS assistant does not support {region}. Use --region with '
        f'one of: {", ".join(SUPPORTED_REGIONS)}. To ask about resources in '
        f'{region}, also pass --target-region {region}.'
    )


def resolve_target_region(session, target_region):
    """The region whose resources the assistant looks at.

    ``--target-region`` if given, otherwise the CLI's region (``--region``
    or configuration), otherwise us-east-1.
    """
    return (
        target_region
        or session.get_config_variable('region')
        or DEFAULT_REGION
    )


def _read_timeout(parsed_globals):
    """``--cli-read-timeout``, or ``READ_TIMEOUT`` when it was not given.

    The CLI has already replaced a missing value with its 60 second
    default, so 60 is taken to mean not given. ``None`` (from 0) means no
    timeout.
    """
    timeout = parsed_globals.read_timeout
    if timeout == DEFAULT_TIMEOUT:
        return READ_TIMEOUT
    return timeout


def _add_target_header(request, **kwargs):
    request.headers[TARGET_HEADER] = TARGET_HEADER_VALUE


class AssistantClient:
    def __init__(self, session, parsed_globals, region):
        self._client = create_client_from_parsed_globals(
            session,
            SERVICE_NAME,
            parsed_globals,
            overrides={
                'region_name': region,
                'config': Config(read_timeout=_read_timeout(parsed_globals)),
            },
        )
        self._client.meta.events.register_first(
            f'before-sign.{SERVICE_NAME}.SendMessage', _add_target_header
        )

    def send_message(self, message, target_region, conversation_id=None):
        """Send one message and return the response event stream.

        The request is made before this returns; iterating the stream
        reads the rest of the turn.
        """
        conversation_state = {
            'chatTriggerType': 'MANUAL',
            'currentMessage': {
                'userInputMessage': {
                    'content': message,
                    'userInputMessageContext': {
                        'consoleState': {'region': target_region},
                    },
                }
            },
        }
        if conversation_id:
            conversation_state['conversationId'] = conversation_id
        response = self._client.send_message(
            source=SOURCE, conversationState=conversation_state
        )
        return response['sendMessageResponse']
