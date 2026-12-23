# Copyright (c) 2012-2013 Mitch Garnaat http://garnaat.org/
# Copyright 2012-2014 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
# http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.

import logging
import os
import re

__version__ = '2.0.0dev155'


class NullHandler(logging.Handler):
    def emit(self, record):
        pass


# Configure default logger to do nothing
log = logging.getLogger('botocore')
log.addHandler(NullHandler())


_first_cap_regex = re.compile('(.)([A-Z][a-z]+)')
_end_cap_regex = re.compile('([a-z0-9])([A-Z])')
# The regex below handles the special case where some acronym
# name is pluralized, e.g GatewayARNs, ListWebACLs, SomeCNAMEs.
_special_case_transform = re.compile('[A-Z]{2,}s$')
# Prepopulate the cache with special cases that don't match
# our regular transformation.
_xform_cache = {
    ('CreateCachediSCSIVolume', '_'): 'create_cached_iscsi_volume',
    ('CreateCachediSCSIVolume', '-'): 'create-cached-iscsi-volume',
    ('DescribeCachediSCSIVolumes', '_'): 'describe_cached_iscsi_volumes',
    ('DescribeCachediSCSIVolumes', '-'): 'describe-cached-iscsi-volumes',
    ('DescribeStorediSCSIVolumes', '_'): 'describe_stored_iscsi_volumes',
    ('DescribeStorediSCSIVolumes', '-'): 'describe-stored-iscsi-volumes',
    ('CreateStorediSCSIVolume', '_'): 'create_stored_iscsi_volume',
    ('CreateStorediSCSIVolume', '-'): 'create-stored-iscsi-volume',
    ('ListHITsForQualificationType', '_'): 'list_hits_for_qualification_type',
    ('ListHITsForQualificationType', '-'): 'list-hits-for-qualification-type',
    ('ExecutePartiQLStatement', '_'): 'execute_partiql_statement',
    ('ExecutePartiQLStatement', '-'): 'execute-partiql-statement',
    ('ExecutePartiQLTransaction', '_'): 'execute_partiql_transaction',
    ('ExecutePartiQLTransaction', '-'): 'execute-partiql-transaction',
    ('ExecutePartiQLBatch', '_'): 'execute_partiql_batch',
    ('ExecutePartiQLBatch', '-'): 'execute-partiql-batch',
    (
        'AssociateWhatsAppBusinessAccount',
        '_',
    ): 'associate_whatsapp_business_account',
    (
        'AssociateWhatsAppBusinessAccount',
        '-',
    ): 'associate-whatsapp-business-account',
    ('CreateWhatsAppDataset', '_'): 'create_whatsapp_dataset',
    ('CreateWhatsAppDataset', '-'): 'create-whatsapp-dataset',
    ('CreateWhatsAppFlow', '_'): 'create_whatsapp_flow',
    ('CreateWhatsAppFlow', '-'): 'create-whatsapp-flow',
    ('CreateWhatsAppMessageTemplate', '_'): 'create_whatsapp_message_template',
    ('CreateWhatsAppMessageTemplate', '-'): 'create-whatsapp-message-template',
    (
        'CreateWhatsAppMessageTemplateFromLibrary',
        '_',
    ): 'create_whatsapp_message_template_from_library',
    (
        'CreateWhatsAppMessageTemplateFromLibrary',
        '-',
    ): 'create-whatsapp-message-template-from-library',
    (
        'CreateWhatsAppMessageTemplateMedia',
        '_',
    ): 'create_whatsapp_message_template_media',
    (
        'CreateWhatsAppMessageTemplateMedia',
        '-',
    ): 'create-whatsapp-message-template-media',
    ('DeleteWhatsAppFlow', '_'): 'delete_whatsapp_flow',
    ('DeleteWhatsAppFlow', '-'): 'delete-whatsapp-flow',
    ('DeleteWhatsAppMessageMedia', '_'): 'delete_whatsapp_message_media',
    ('DeleteWhatsAppMessageMedia', '-'): 'delete-whatsapp-message-media',
    ('DeleteWhatsAppMessageTemplate', '_'): 'delete_whatsapp_message_template',
    ('DeleteWhatsAppMessageTemplate', '-'): 'delete-whatsapp-message-template',
    ('DeleteWhatsAppUsername', '_'): 'delete_whatsapp_username',
    ('DeleteWhatsAppUsername', '-'): 'delete-whatsapp-username',
    ('DeprecateWhatsAppFlow', '_'): 'deprecate_whatsapp_flow',
    ('DeprecateWhatsAppFlow', '-'): 'deprecate-whatsapp-flow',
    (
        'DisassociateWhatsAppBusinessAccount',
        '_',
    ): 'disassociate_whatsapp_business_account',
    (
        'DisassociateWhatsAppBusinessAccount',
        '-',
    ): 'disassociate-whatsapp-business-account',
    (
        'GetLinkedWhatsAppBusinessAccount',
        '_',
    ): 'get_linked_whatsapp_business_account',
    (
        'GetLinkedWhatsAppBusinessAccount',
        '-',
    ): 'get-linked-whatsapp-business-account',
    (
        'GetLinkedWhatsAppBusinessAccountPhoneNumber',
        '_',
    ): 'get_linked_whatsapp_business_account_phone_number',
    (
        'GetLinkedWhatsAppBusinessAccountPhoneNumber',
        '-',
    ): 'get-linked-whatsapp-business-account-phone-number',
    ('GetWhatsAppBusinessPublicKey', '_'): 'get_whatsapp_business_public_key',
    ('GetWhatsAppBusinessPublicKey', '-'): 'get-whatsapp-business-public-key',
    ('GetWhatsAppCallPermission', '_'): 'get_whatsapp_call_permission',
    ('GetWhatsAppCallPermission', '-'): 'get-whatsapp-call-permission',
    ('GetWhatsAppFlow', '_'): 'get_whatsapp_flow',
    ('GetWhatsAppFlow', '-'): 'get-whatsapp-flow',
    ('GetWhatsAppFlowPreview', '_'): 'get_whatsapp_flow_preview',
    ('GetWhatsAppFlowPreview', '-'): 'get-whatsapp-flow-preview',
    ('GetWhatsAppMessageMedia', '_'): 'get_whatsapp_message_media',
    ('GetWhatsAppMessageMedia', '-'): 'get-whatsapp-message-media',
    ('GetWhatsAppMessageTemplate', '_'): 'get_whatsapp_message_template',
    ('GetWhatsAppMessageTemplate', '-'): 'get-whatsapp-message-template',
    (
        'ListLinkedWhatsAppBusinessAccounts',
        '_',
    ): 'list_linked_whatsapp_business_accounts',
    (
        'ListLinkedWhatsAppBusinessAccounts',
        '-',
    ): 'list-linked-whatsapp-business-accounts',
    ('ListWhatsAppFlowAssets', '_'): 'list_whatsapp_flow_assets',
    ('ListWhatsAppFlowAssets', '-'): 'list-whatsapp-flow-assets',
    ('ListWhatsAppFlows', '_'): 'list_whatsapp_flows',
    ('ListWhatsAppFlows', '-'): 'list-whatsapp-flows',
    ('ListWhatsAppMessageTemplates', '_'): 'list_whatsapp_message_templates',
    ('ListWhatsAppMessageTemplates', '-'): 'list-whatsapp-message-templates',
    ('ListWhatsAppTemplateLibrary', '_'): 'list_whatsapp_template_library',
    ('ListWhatsAppTemplateLibrary', '-'): 'list-whatsapp-template-library',
    (
        'ListWhatsAppUsernameSuggestions',
        '_',
    ): 'list_whatsapp_username_suggestions',
    (
        'ListWhatsAppUsernameSuggestions',
        '-',
    ): 'list-whatsapp-username-suggestions',
    ('PostWhatsAppMessageMedia', '_'): 'post_whatsapp_message_media',
    ('PostWhatsAppMessageMedia', '-'): 'post-whatsapp-message-media',
    ('PublishWhatsAppFlow', '_'): 'publish_whatsapp_flow',
    ('PublishWhatsAppFlow', '-'): 'publish-whatsapp-flow',
    ('PutWhatsAppBusinessPublicKey', '_'): 'put_whatsapp_business_public_key',
    ('PutWhatsAppBusinessPublicKey', '-'): 'put-whatsapp-business-public-key',
    (
        'PutWhatsAppBusinessAccountEventDestinations',
        '_',
    ): 'put_whatsapp_business_account_event_destinations',
    (
        'PutWhatsAppBusinessAccountEventDestinations',
        '-',
    ): 'put-whatsapp-business-account-event-destinations',
    ('SendWhatsAppConversionEvent', '_'): 'send_whatsapp_conversion_event',
    ('SendWhatsAppConversionEvent', '-'): 'send-whatsapp-conversion-event',
    ('SendWhatsAppMessage', '_'): 'send_whatsapp_message',
    ('SendWhatsAppMessage', '-'): 'send-whatsapp-message',
    ('SendWhatsAppCallEvent', '_'): 'send_whatsapp_call_event',
    ('SendWhatsAppCallEvent', '-'): 'send-whatsapp-call-event',
    (
        'UpdateLinkedWhatsAppBusinessAccountPhoneNumber',
        '_',
    ): 'update_linked_whatsapp_business_account_phone_number',
    (
        'UpdateLinkedWhatsAppBusinessAccountPhoneNumber',
        '-',
    ): 'update-linked-whatsapp-business-account-phone-number',
    ('UpdateOTelEnrichment', '_'): 'update_otel_enrichment',
    ('UpdateOTelEnrichment', '-'): 'update-otel-enrichment',
    ('UpdateWhatsAppFlow', '_'): 'update_whatsapp_flow',
    ('UpdateWhatsAppFlow', '-'): 'update-whatsapp-flow',
    ('UpdateWhatsAppFlowAssets', '_'): 'update_whatsapp_flow_assets',
    ('UpdateWhatsAppFlowAssets', '-'): 'update-whatsapp-flow-assets',
    ('UpdateWhatsAppMessageTemplate', '_'): 'update_whatsapp_message_template',
    ('UpdateWhatsAppMessageTemplate', '-'): 'update-whatsapp-message-template',
    ('UpdateWhatsAppUsername', '_'): 'update_whatsapp_username',
    ('UpdateWhatsAppUsername', '-'): 'update-whatsapp-username',
}
ScalarTypes = ('string', 'integer', 'boolean', 'timestamp', 'float', 'double')

BOTOCORE_ROOT = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))


# Used to specify anonymous (unsigned) request signature
class UNSIGNED:
    def __copy__(self):
        return self

    def __deepcopy__(self, memodict):
        return self


UNSIGNED = UNSIGNED()


def xform_name(name, sep='_', _xform_cache=_xform_cache):
    """Convert camel case to a "pythonic" name.

    If the name contains the ``sep`` character, then it is
    returned unchanged.

    """
    if sep in name:
        # If the sep is in the name, assume that it's already
        # transformed and return the string unchanged.
        return name
    key = (name, sep)
    if key not in _xform_cache:
        if _special_case_transform.search(name) is not None:
            is_special = _special_case_transform.search(name)
            matched = is_special.group()
            # Replace something like ARNs, ACLs with _arns, _acls.
            name = name[: -len(matched)] + sep + matched.lower()
        s1 = _first_cap_regex.sub(r'\1' + sep + r'\2', name)
        transformed = _end_cap_regex.sub(r'\1' + sep + r'\2', s1).lower()
        _xform_cache[key] = transformed
    return _xform_cache[key]
