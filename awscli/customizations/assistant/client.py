# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

import logging

from botocore.config import Config
from botocore.endpoint import DEFAULT_TIMEOUT
from botocore.exceptions import ClientError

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
# AWS Assistant Lite answers from AWS documentation only. It is one global
# endpoint, signed for us-east-1, and its endpoint rules ignore the Region.
# The client is still given one, because botocore can't create a client
# without a Region, and with --lite none need be configured.
LITE_SERVICE_NAME = 'qlite'
LITE_REGION = 'us-east-1'
LITE_MAX_PROMPT = 4000
# The probe asks only whether the caller may use the full assistant, so its
# message is a placeholder the server does not read.
_PROBE_CONTENT = '-'
# How the full assistant's AccessDeniedException starts when the
# credentials, not the permissions, are the problem: "... is invalid." or
# "... is expired."
_BAD_CREDENTIALS_MESSAGE = 'The security token included in the request is '
# Asks the assistant to answer with one JSON document and nothing else.
JSON_OUTPUT_CONTEXT = {
    'name': 'json-output-requested',
    'description': 'The client wants the answer as one JSON document.',
    'innerContext': 'true',
}

LOG = logging.getLogger(__name__)


def resolve_assistant_region(session, parsed_globals, target_region=None):
    """The region the assistant runs in: the endpoint and signing region.

    This is the CLI's region (``--region`` or configuration), which must be
    one the assistant runs in, or us-east-1 when none is configured.
    ``target_region`` is ``--target-region``, if given.
    """
    region = parsed_globals.region or session.get_config_variable('region')
    if not region:
        return DEFAULT_REGION
    if region in SUPPORTED_REGIONS or parsed_globals.endpoint_url:
        return region

    others = ' or '.join(f'--region {r}' for r in SUPPORTED_REGIONS[1:])
    message = (
        f'The AWS assistant does not run in {region}. Pass --region '
        f'{SUPPORTED_REGIONS[0]} (or {others}).'
    )
    if not target_region:
        # --region would also move the resources looked at, so keep them.
        message += (
            f' To keep looking at resources in {region}, also pass '
            f'--target-region {region}.'
        )
    raise ParamValidationError(message)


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

    def send_message(
        self,
        message,
        target_region,
        conversation_id=None,
        *,
        dry_run=False,
        json_output=False,
    ):
        """Send one message and return the response event stream.

        The request is made before this returns; iterating the stream
        reads the rest of the turn.
        """
        context = {'consoleState': {'region': target_region}}
        if json_output:
            context['additionalContext'] = [JSON_OUTPUT_CONTEXT]
        conversation_state = {
            'chatTriggerType': 'MANUAL',
            'currentMessage': {
                'userInputMessage': {
                    'content': message,
                    'userInputMessageContext': context,
                }
            },
        }
        if conversation_id:
            conversation_state['conversationId'] = conversation_id
        request = {'source': SOURCE, 'conversationState': conversation_state}
        if dry_run:
            request['dryRun'] = True
        try:
            response = self._client.send_message(**request)
        except ClientError as e:
            # Lite can't give a structured answer, so it isn't suggested.
            if not dry_run and not json_output and is_access_denied(e):
                add_error_hint(
                    e,
                    'To ask from AWS documentation only, start a new '
                    'conversation with --lite.',
                )
            elif conversation_id and is_unknown_conversation(e):
                add_error_hint(
                    e,
                    f'No conversation {conversation_id} was found in '
                    f'{self._client.meta.region_name}. Check the id, and '
                    'pass the --region the conversation was started in.',
                )
            raise
        return response['sendMessageResponse']

    def probe(self, target_region):
        """Return the access denial, or None to try the full assistant.

        A ``dryRun`` SendMessage is answered before any conversation is
        made. Surface other 403s and bad requests. Let the real turn
        report transient failures such as throttling or timeouts.
        """
        try:
            stream = self.send_message(
                _PROBE_CONTENT, target_region, dry_run=True
            )
        except ClientError as e:
            if is_access_denied(e):
                return e
            status = e.response.get('ResponseMetadata', {}).get(
                'HTTPStatusCode'
            )
            if status in (400, 403):
                raise
            LOG.debug('The probe failed; trying the full assistant: %s', e)
        except Exception:
            LOG.debug(
                'The probe failed; trying the full assistant', exc_info=True
            )
        else:
            stream.close()
        return None


def is_access_denied(error):
    """Whether the full assistant refused the caller.

    It also answers bad credentials with ``AccessDeniedException``, telling
    them apart only by the message. Those aren't a refusal: Lite would
    fail on them too.
    """
    response = error.response
    return (
        response.get('ResponseMetadata', {}).get('HTTPStatusCode') == 403
        and response.get('Error', {}).get('Code') == 'AccessDeniedException'
        and not response.get('Error', {})
        .get('Message', '')
        .startswith(_BAD_CREDENTIALS_MESSAGE)
    )


def is_unknown_conversation(error):
    """Whether ``error`` says the conversation asked for doesn't exist, at
    least not in this Region."""
    return isinstance(error, ClientError) and (
        error.response.get('Error', {}).get('Code')
        == 'ResourceNotFoundException'
    )


def add_error_hint(error, hint):
    # Human-readable output uses str(error). Structured formats read
    # error.response and should retain the service's original fields.
    error.args = (f'{error}\n{hint}',)


class LiteClient:
    """AWS Assistant Lite: answers from AWS documentation, keeping no
    conversation of its own."""

    def __init__(self, session, parsed_globals):
        self._session = session
        self._parsed_globals = parsed_globals
        self._client = None

    def _get_client(self):
        # Made on first use, since most commands that might fall back to
        # Lite never do.
        if self._client is None:
            self._client = create_client_from_parsed_globals(
                self._session,
                LITE_SERVICE_NAME,
                self._parsed_globals,
                overrides={
                    'region_name': LITE_REGION,
                    'config': Config(
                        read_timeout=_read_timeout(self._parsed_globals)
                    ),
                },
            )
        return self._client

    def send_message(self, message, history, target_region):
        """Send one message, with the earlier turns, and return the
        response event stream."""
        if len(message) > LITE_MAX_PROMPT:
            raise ParamValidationError(
                'Questions to the documentation-only assistant must be at '
                f'most {LITE_MAX_PROMPT:,} characters.'
            )
        kwargs = {'prompt': message, 'regionContext': target_region}
        if history:
            kwargs['conversationHistory'] = history
        response = self._get_client().send_message_lite(**kwargs)
        return response['converseStreamOutput']
