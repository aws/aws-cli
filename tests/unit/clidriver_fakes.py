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
import botocore.model
from botocore.compat import OrderedDict
from botocore.configprovider import (
    ConfigChainFactory,
    ConfigValueStore,
    create_botocore_default_config_mapping,
)
from botocore.hooks import HierarchicalEmitter

from awscli.customizations.commands import BasicCommand
from awscli.testutils import mock

GET_DATA = {
    'cli': {
        'description': 'description',
        'synopsis': 'usage: foo',
        'options': {
            "debug": {"action": "store_true", "help": "Turn on debug logging"},
            "output": {
                "choices": ["json", "text", "table"],
                "metavar": "output_format",
            },
            "query": {"help": ""},
            "profile": {"help": "", "metavar": "profile_name"},
            "region": {"metavar": "region_name"},
            "endpoint-url": {"help": "", "metavar": "endpoint_url"},
            "no-verify-ssl": {
                "action": "store_false",
                "dest": "verify_ssl",
                "help": "",
            },
            "no-paginate": {
                "action": "store_false",
                "help": "",
                "dest": "paginate",
            },
            "page-size": {
                "type": "int",
                "help": "",
            },
            "read-timeout": {"type": "int", "help": ""},
            "connect-timeout": {"type": "int", "help": ""},
        },
    },
}

GET_VARIABLE = {
    'provider': 'aws',
    'output': 'json',
    'api_versions': {},
    'pager': 'less',
}


MINI_SERVICE = {
    "metadata": {
        "apiVersion": "2006-03-01",
        "endpointPrefix": "s3",
        "globalEndpoint": "s3.amazonaws.com",
        "signatureVersion": "s3",
        "protocol": "rest-xml",
    },
    "operations": {
        "ListObjects": {
            "name": "ListObjects",
            "http": {"method": "GET", "requestUri": "/{Bucket}"},
            "input": {"shape": "ListObjectsRequest"},
            "output": {"shape": "ListObjectsOutput"},
        },
        "IdempotentOperation": {
            "name": "IdempotentOperation",
            "http": {"method": "GET", "requestUri": "/{Bucket}"},
            "input": {"shape": "IdempotentOperationRequest"},
            "output": {"shape": "ListObjectsOutput"},
        },
    },
    "shapes": {
        "ListObjectsOutput": {
            "type": "structure",
            "members": {
                "IsTruncated": {"shape": "IsTruncated", "documentation": ""},
                "NextMarker": {
                    "shape": "NextMarker",
                },
                "Contents": {"shape": "Contents"},
            },
        },
        "IdempotentOperationRequest": {
            "type": "structure",
            "required": "token",
            "members": {
                "token": {
                    "shape": "Token",
                    "idempotencyToken": True,
                },
            },
        },
        "ListObjectsRequest": {
            "type": "structure",
            "required": ["Bucket"],
            "members": OrderedDict(
                [
                    (
                        "Bucket",
                        {
                            "shape": "BucketName",
                            "location": "uri",
                            "locationName": "Bucket",
                        },
                    ),
                    (
                        "Marker",
                        {
                            "shape": "Marker",
                            "location": "querystring",
                            "locationName": "marker",
                        },
                    ),
                    (
                        "MaxKeys",
                        {
                            "shape": "MaxKeys",
                            "location": "querystring",
                            "locationName": "max-keys",
                        },
                    ),
                ]
            ),
        },
        "BucketName": {"type": "string"},
        "MaxKeys": {"type": "integer"},
        "Marker": {"type": "string"},
        "IsTruncated": {"type": "boolean"},
        "NextMarker": {"type": "string"},
        "Contents": {"type": "string"},
        "Token": {"type": "string"},
    },
}


class FakeSession:
    def __init__(self, emitter=None):
        self.operation = None
        if emitter is None:
            emitter = HierarchicalEmitter()
        self.emitter = emitter
        self.profile = None
        self.stream_logger_args = None
        self.credentials = 'fakecredentials'
        self.session_vars = {}
        self.config_store = self._register_config_store()
        self.user_agent_name = 'aws-cli'
        self.user_agent_version = '100.100.100'

    def _register_config_store(self):
        chain_builder = ConfigChainFactory(session=self)
        config_store = ConfigValueStore(
            mapping=create_botocore_default_config_mapping(chain_builder)
        )
        return config_store

    def register(self, event_name, handler):
        self.emitter.register(event_name, handler)

    def emit(self, event_name, **kwargs):
        return self.emitter.emit(event_name, **kwargs)

    def emit_first_non_none_response(self, event_name, **kwargs):
        responses = self.emitter.emit(event_name, **kwargs)
        for _, response in responses:
            if response is not None:
                return response

    def get_component(self, name):
        if name == 'event_emitter':
            return self.emitter
        if name == 'config_store':
            return self.config_store

    def create_client(self, *args, **kwargs):
        client = mock.Mock()
        client.list_objects.return_value = {}
        client.can_paginate.return_value = False
        return client

    def get_available_services(self):
        return ['s3']

    def get_data(self, name):
        return GET_DATA[name]

    def get_config_variable(self, name):
        if name in GET_VARIABLE:
            return GET_VARIABLE[name]
        return self.session_vars[name]

    def get_service_model(self, name, api_version=None):
        return botocore.model.ServiceModel(MINI_SERVICE, service_name='s3')

    def user_agent(self):
        return 'user_agent'

    def set_stream_logger(self, *args, **kwargs):
        self.stream_logger_args = (args, kwargs)

    def get_credentials(self):
        return self.credentials

    def set_config_variable(self, name, value):
        if name == 'profile':
            self.profile = value
        else:
            self.session_vars[name] = value

    def get_scoped_config(self):
        return GET_VARIABLE.copy()


class FakeCommand(BasicCommand):
    def _run_main(self, args, parsed_globals):
        # We just return success. If this code is reached, it means that
        # all the logic in the __call__ method has sucessfully been run.
        # We subclass it here because the default implementation raises
        # an exception and we don't want that behavior.
        return 0
