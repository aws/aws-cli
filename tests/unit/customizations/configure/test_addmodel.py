# Copyright 2015 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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

import pytest
from botocore.loaders import Loader
from botocore.session import get_session

from awscli.customizations.configure.addmodel import (
    ServiceNameConflictError,
    get_model_location,
)
from awscli.testutils import FileCreator, unittest


class TestGetModelLocation(unittest.TestCase):
    def setUp(self):
        self.session = get_session()
        self.files = FileCreator()

        # Create our own loader for the unit test and not rely on the
        # customer's actual ~/.aws/models nor the builtin botocore data
        # directory.
        self.customer_data_root = os.path.join(self.files.rootdir, 'customer')
        os.mkdir(self.customer_data_root)

        self.builtin_data_root = os.path.join(self.files.rootdir, 'builtin')
        os.mkdir(self.builtin_data_root)

        self.data_loader = Loader(
            [self.customer_data_root, self.builtin_data_root],
            include_default_search_paths=False,
        )
        self.data_loader.CUSTOMER_DATA_PATH = self.customer_data_root
        self.session.register_component('data_loader', self.data_loader)

        # Add some models into the builtin model directory
        # We are going to add two models. One with a matching service name
        # and endpoint and another without.
        self.matching_service = 'matching'
        self.non_matching_service = 'nonmatching'
        self.non_matching_prefix = 'nonmatching-prefix'
        self.default_api_version = '2015-10-01'

        matching_service_path = os.path.join(
            self.builtin_data_root,
            self.matching_service,
            self.default_api_version,
            'service-2.json',
        )
        os.makedirs(os.path.dirname(matching_service_path))

        non_matching_service_path = os.path.join(
            self.builtin_data_root,
            self.non_matching_service,
            self.default_api_version,
            'service-2.json',
        )
        os.makedirs(os.path.dirname(non_matching_service_path))

        # Write the models to the builtin directory
        with open(matching_service_path, 'w') as f:
            json.dump(
                self._create_service_definition(
                    self.matching_service, self.default_api_version
                ),
                f,
            )

        with open(non_matching_service_path, 'w') as f:
            json.dump(
                self._create_service_definition(
                    self.non_matching_prefix, self.default_api_version
                ),
                f,
            )

    def tearDown(self):
        self.files.remove_all()

    def _create_service_definition(self, endpoint_prefix, api_version):
        return {
            "version": "2.0",
            "metadata": {
                "apiVersion": api_version,
                "endpointPrefix": endpoint_prefix,
            },
            "operations": {},
            "shapes": {},
        }

    def test_get_model_location_for_matching_prefix_and_name(self):
        model_location = get_model_location(
            self.session,
            self._create_service_definition(
                self.matching_service, self.default_api_version
            ),
        )
        self.assertEqual(
            os.path.join(
                self.data_loader.CUSTOMER_DATA_PATH,
                self.matching_service,
                self.default_api_version,
                'service-2.json',
            ),
            model_location,
        )

    def test_get_model_location_with_nonmatching_prefix_and_name(self):
        model_location = get_model_location(
            self.session,
            self._create_service_definition(
                self.non_matching_prefix, self.default_api_version
            ),
        )
        self.assertEqual(
            os.path.join(
                self.data_loader.CUSTOMER_DATA_PATH,
                self.non_matching_service,
                self.default_api_version,
                'service-2.json',
            ),
            model_location,
        )

    def test_get_model_location_of_nonexistent_service(self):
        model_location = get_model_location(
            self.session,
            self._create_service_definition(
                'nonexistent', self.default_api_version
            ),
        )
        self.assertEqual(
            os.path.join(
                self.data_loader.CUSTOMER_DATA_PATH,
                'nonexistent',
                self.default_api_version,
                'service-2.json',
            ),
            model_location,
        )

    def test_get_model_location_when_service_name_provided(self):
        model_location = get_model_location(
            self.session,
            self._create_service_definition(
                'nonexistent', self.default_api_version
            ),
            'override',
        )
        self.assertEqual(
            os.path.join(
                self.data_loader.CUSTOMER_DATA_PATH,
                'override',
                self.default_api_version,
                'service-2.json',
            ),
            model_location,
        )

    def test_get_model_location_with_non_v2(self):
        service_definition = self._create_service_definition(
            'existent', self.default_api_version
        )
        service_definition['version'] = '3.0'
        model_location = get_model_location(self.session, service_definition)
        self.assertEqual(
            os.path.join(
                self.data_loader.CUSTOMER_DATA_PATH,
                'existent',
                self.default_api_version,
                'service-3.json',
            ),
            model_location,
        )

    def test_get_model_location_with_missing_version(self):
        service_definition = self._create_service_definition(
            'existent', self.default_api_version
        )
        service_definition.pop('version')
        model_location = get_model_location(self.session, service_definition)
        self.assertEqual(
            os.path.join(
                self.data_loader.CUSTOMER_DATA_PATH,
                'existent',
                self.default_api_version,
                'service-2.json',
            ),
            model_location,
        )


class TestGetModelLocationWithServiceId:
    API_VERSION = '2015-10-01'

    @pytest.fixture
    def roots(self, tmp_path):
        customer = tmp_path / 'customer'
        builtin = tmp_path / 'builtin'
        customer.mkdir()
        builtin.mkdir()
        return customer, builtin

    @pytest.fixture
    def session(self, roots):
        customer, builtin = roots
        session = get_session()
        loader = Loader(
            [str(customer), str(builtin)], include_default_search_paths=False
        )
        loader.CUSTOMER_DATA_PATH = str(customer)
        session.register_component('data_loader', loader)
        return session

    def _definition(self, endpoint_prefix, service_id=None):
        metadata = {
            'apiVersion': self.API_VERSION,
            'endpointPrefix': endpoint_prefix,
        }
        if service_id is not None:
            metadata['serviceId'] = service_id
        return {
            'version': '2.0',
            'metadata': metadata,
            'operations': {},
            'shapes': {},
        }

    def _write(self, root, name, endpoint_prefix, service_id=None):
        path = root / name / self.API_VERSION / 'service-2.json'
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps(self._definition(endpoint_prefix, service_id))
        )

    def _location(self, session, roots, name):
        return os.path.join(
            str(roots[0]), name, self.API_VERSION, 'service-2.json'
        )

    def test_new_service_keeps_endpoint_prefix_name(self, session, roots):
        # Matches the name add-model used before serviceId was considered.
        definition = self._definition('eventsv2', 'EventBridgeV2')
        assert get_model_location(session, definition) == self._location(
            session, roots, 'eventsv2'
        )

    def test_matches_builtin_service_by_service_id(self, session, roots):
        self._write(roots[1], 'elbv2', 'elasticloadbalancing', 'ELB V2')
        self._write(roots[1], 'elb', 'elasticloadbalancing', 'ELB')
        definition = self._definition('elasticloadbalancing', 'ELB V2')
        assert get_model_location(session, definition) == self._location(
            session, roots, 'elbv2'
        )

    def test_does_not_replace_service_sharing_endpoint_prefix(
        self, session, roots
    ):
        self._write(roots[1], 'lambda', 'lambda', 'Lambda')
        definition = self._definition('lambda', 'Lambda Web')
        assert get_model_location(session, definition) == self._location(
            session, roots, 'lambda-web'
        )

    def test_reuses_custom_model_with_same_service_id(self, session, roots):
        self._write(roots[0], 'my-alias', 'myservice', 'My Service')
        definition = self._definition('myservice', 'My Service')
        assert get_model_location(session, definition) == self._location(
            session, roots, 'my-alias'
        )

    def test_reuses_custom_model_written_into_other_service(
        self, session, roots
    ):
        # Models already in ~/.aws/models keep their name.
        self._write(roots[1], 'rds', 'rds', 'RDS')
        self._write(roots[0], 'rds', 'rds', 'DocDB')
        definition = self._definition('rds', 'DocDB')
        assert get_model_location(session, definition) == self._location(
            session, roots, 'rds'
        )

    def test_prefers_endpoint_prefix_name_among_custom_matches(
        self, session, roots
    ):
        self._write(roots[0], 'a-copy', 'myservice', 'My Service')
        self._write(roots[0], 'myservice', 'myservice', 'My Service')
        definition = self._definition('myservice', 'My Service')
        assert get_model_location(session, definition) == self._location(
            session, roots, 'myservice'
        )

    def test_custom_model_without_service_id_is_replaced(self, session, roots):
        self._write(roots[0], 'myservice', 'myservice')
        definition = self._definition('myservice', 'My Service')
        assert get_model_location(session, definition) == self._location(
            session, roots, 'myservice'
        )

    def test_service_name_overrides_service_id(self, session, roots):
        self._write(roots[1], 'lambda', 'lambda', 'Lambda')
        definition = self._definition('lambda', 'Lambda Web')
        assert get_model_location(
            session, definition, 'override'
        ) == self._location(session, roots, 'override')

    def test_raises_when_both_names_are_taken(self, session, roots):
        self._write(roots[1], 'lambda', 'lambda', 'Lambda')
        self._write(roots[1], 'lambda-web', 'lambda-web', 'Other')
        definition = self._definition('lambda', 'Lambda Web')
        with pytest.raises(ServiceNameConflictError, match='--service-name'):
            get_model_location(session, definition)
