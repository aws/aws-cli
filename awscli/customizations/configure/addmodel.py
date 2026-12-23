# Copyright 2016 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import json
import os

from botocore.model import ServiceModel

from awscli.customizations.commands import BasicCommand


def _get_endpoint_prefix_to_name_mappings(session):
    # Get the mappings of endpoint prefixes to service names from the
    # available service models.
    prefixes_to_services = {}
    for service_name in session.get_available_services():
        service_model = session.get_service_model(service_name)
        prefixes_to_services[service_model.endpoint_prefix] = service_name
    return prefixes_to_services


def _get_service_name(session, endpoint_prefix):
    if endpoint_prefix in session.get_available_services():
        # Check if the endpoint prefix is a pre-existing service.
        # If it is, use that endpoint prefix as the service name.
        return endpoint_prefix
    else:
        # The service may have a different endpoint prefix than its name
        # So we need to determine what the correct mapping may be.

        # Figure out the mappings of endpoint prefix to service names.
        name_mappings = _get_endpoint_prefix_to_name_mappings(session)
        # Determine the service name from the mapping.
        # If it does not exist in the mapping, return the original endpoint
        # prefix.
        return name_mappings.get(endpoint_prefix, endpoint_prefix)


class ServiceNameConflictError(Exception):
    pass


def _get_latest_service_id(file_loader, service_dir):
    # Return the serviceId of the latest API version of the service model
    # in ``service_dir``, or None if there is none.
    api_versions = sorted(
        (
            name
            for name in os.listdir(service_dir)
            if os.path.isdir(os.path.join(service_dir, name))
        ),
        reverse=True,
    )
    for api_version in api_versions:
        model = file_loader.load_file(
            os.path.join(service_dir, api_version, 'service-2')
        )
        if model is not None:
            return model.get('metadata', {}).get('serviceId')
    return None


def _get_service_ids(data_loader, search_path):
    # Map each service directory in ``search_path`` to its serviceId.
    service_ids = {}
    if not os.path.isdir(search_path):
        return service_ids
    for name in sorted(os.listdir(search_path)):
        service_dir = os.path.join(search_path, name)
        if os.path.isdir(service_dir):
            service_ids[name] = _get_latest_service_id(
                data_loader.file_loader, service_dir
            )
    return service_ids


def _resolve_service_name(session, service_model):
    """Determine the service name for a model added without --service-name.

    The name is chosen, in order, from:

    1. A directory in ~/.aws/models that already holds a model with the
       same serviceId, so that reloading a custom model replaces it.
    2. A built-in service with the same serviceId.
    3. The name derived from the endpoint prefix (the original behavior),
       unless that name belongs to a service with a different serviceId.
    4. The hyphenized serviceId.

    Models without a serviceId always use the original behavior.
    """
    legacy_name = _get_service_name(session, service_model.endpoint_prefix)
    service_id = service_model.metadata.get('serviceId')
    if not service_id:
        return legacy_name

    data_loader = session.get_component('data_loader')
    customer_path = data_loader.CUSTOMER_DATA_PATH
    custom_ids = _get_service_ids(data_loader, customer_path)
    builtin_ids = {}
    for search_path in data_loader.search_paths:
        if os.path.abspath(search_path) == os.path.abspath(customer_path):
            continue
        for name, sid in _get_service_ids(data_loader, search_path).items():
            builtin_ids.setdefault(name, sid)

    custom_matches = [
        name for name, sid in custom_ids.items() if sid == service_id
    ]
    if custom_matches:
        if legacy_name in custom_matches:
            return legacy_name
        return custom_matches[0]
    for name, sid in builtin_ids.items():
        if sid == service_id:
            return name

    # The model is not one we know about. Keep the original name unless it
    # belongs to a different service, which would replace that service's
    # commands.
    existing_id = custom_ids.get(legacy_name) or builtin_ids.get(legacy_name)
    if not existing_id:
        return legacy_name

    name = service_model.service_id.hyphenize()
    if name in custom_ids or name in builtin_ids:
        raise ServiceNameConflictError(
            f'Unable to determine a service name for serviceId '
            f'"{service_id}": "{legacy_name}" and "{name}" are already used '
            f'by other services. Use --service-name to choose a name.'
        )
    return name


def get_model_location(session, service_definition, service_name=None):
    """Gets the path of where a service-2.json file should go in ~/.aws/models

    :type session: botocore.session.Session
    :param session: A session object

    :type service_definition: dict
    :param service_definition: The json loaded service definition

    :type service_name: str
    :param service_name: The service name to use. If this not provided,
        this will be determined from a combination of available services
        and the service definition.

    :returns: The path to where are model should be placed based on
        the service definition and the current services in botocore.
    """
    # Add the ServiceModel abstraction over the service json definition to
    # make it easier to work with.
    service_model = ServiceModel(service_definition)

    # Determine the service_name if not provided
    if service_name is None:
        service_name = _resolve_service_name(session, service_model)
    api_version = service_model.api_version

    # For the model location we only want the custom data path (~/.aws/models
    # not the one set by AWS_DATA_PATH)
    data_path = session.get_component('data_loader').CUSTOMER_DATA_PATH
    # Use the version of the model to determine the file's naming convention.
    service_model_name = 'service-%d.json' % int(
        float(service_definition.get('version', '2.0'))
    )
    return os.path.join(
        data_path, service_name, api_version, service_model_name
    )


class AddModelCommand(BasicCommand):
    NAME = 'add-model'
    DESCRIPTION = (
        'Adds a service JSON model to the appropriate location in '
        '~/.aws/models. Once the model gets added, CLI commands and Boto3 '
        'clients will be immediately available for the service JSON model '
        'provided.'
    )
    ARG_TABLE = [
        {
            'name': 'service-model',
            'required': True,
            'help_text': ('The contents of the service JSON model.'),
        },
        {
            'name': 'service-name',
            'help_text': (
                'Overrides the default name used by the service JSON '
                'model to generate CLI service commands and Boto3 clients.'
            ),
        },
    ]

    def _run_main(self, parsed_args, parsed_globals):
        service_definition = json.loads(parsed_args.service_model)

        # Get the path to where the model should be written
        model_location = get_model_location(
            self._session, service_definition, parsed_args.service_name
        )

        # If the service_name/api_version directories do not exist,
        # then create them.
        model_directory = os.path.dirname(model_location)
        if not os.path.exists(model_directory):
            os.makedirs(model_directory)

        # Write the model to the specified location
        with open(model_location, 'wb') as f:
            f.write(parsed_args.service_model.encode('utf-8'))

        return 0
