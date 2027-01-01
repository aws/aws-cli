# Copyright 2018 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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

from botocore.exceptions import ClientError

from awscli.customizations.ecs.deploy import (
    TIMEOUT_BUFFER_MIN,
    CodeDeployValidator,
)
from awscli.customizations.ecs.exceptions import (
    InvalidPlatformError,
    InvalidProperyError,
    InvalidTrafficRoutingConfigurationError,
    ServiceClientError,
)
from awscli.testutils import mock, unittest


class TestCodeDeployValidator(unittest.TestCase):
    TEST_RESOURCES = {
        'service': 'test-service',
        'service_arn': 'arn:aws:ecs:::service/test-service',
        'cluster': 'test-cluster',
        'cluster_arn': 'arn:aws:ecs:::cluster/test-cluster',
        'app_name': 'test-application',
        'deployment_group_name': 'test-deployment-group',
    }

    TEST_APP_DETAILS = {
        'application': {
            'applicationId': '876uyh6-45tdfg',
            'applicationName': 'test-application',
            'computePlatform': 'ECS',
        }
    }

    TEST_DEPLOYMENT_GROUP_DETAILS = {
        'deploymentGroupInfo': {
            'applicationName': 'test-application',
            'deploymentGroupName': 'test-deployment-group',
            'computePlatform': 'ECS',
            'blueGreenDeploymentConfiguration': {
                'deploymentReadyOption': {'waitTimeInMinutes': 5},
                'terminateBlueInstancesOnDeploymentSuccess': {
                    'terminationWaitTimeInMinutes': 10
                },
            },
            'ecsServices': [
                {'serviceName': 'test-service', 'clusterName': 'test-cluster'}
            ],
        }
    }

    def setUp(self):
        self.validator = CodeDeployValidator(None, self.TEST_RESOURCES)
        self.validator.app_details = self.TEST_APP_DETAILS
        self.validator.deployment_group_details = (
            self.TEST_DEPLOYMENT_GROUP_DETAILS
        )

    def test_get_deployment_wait_time(self):
        expected_wait = 5 + 10 + TIMEOUT_BUFFER_MIN
        actual_wait = self.validator.get_deployment_wait_time()
        self.assertEqual(expected_wait, actual_wait)

    def test_get_deployment_wait_time_with_canary_reroute(self):
        self.validator.deployment_config_details = {
            'deploymentConfigInfo': {
                'trafficRoutingConfig': {
                    'type': 'TimeBasedCanary',
                    'timeBasedCanary': {
                        'canaryPercentage': 10,
                        'canaryInterval': 15,
                    },
                }
            }
        }

        actual_wait = self.validator.get_deployment_wait_time(
            include_traffic_reroute=True
        )

        self.assertEqual(5 + 10 + 15 + TIMEOUT_BUFFER_MIN, actual_wait)

    def test_get_deployment_wait_time_with_all_at_once_reroute(self):
        self.validator.deployment_config_details = {
            'deploymentConfigInfo': {
                'trafficRoutingConfig': {'type': 'AllAtOnce'}
            }
        }

        actual_wait = self.validator.get_deployment_wait_time(
            include_traffic_reroute=True
        )

        self.assertEqual(5 + 10 + TIMEOUT_BUFFER_MIN, actual_wait)

    def test_get_deployment_wait_time_with_linear_reroute(self):
        self.validator.deployment_config_details = {
            'deploymentConfigInfo': {
                'trafficRoutingConfig': {
                    'type': 'TimeBasedLinear',
                    'timeBasedLinear': {
                        'linearPercentage': 10,
                        'linearInterval': 3,
                    },
                }
            }
        }

        actual_wait = self.validator.get_deployment_wait_time(
            include_traffic_reroute=True
        )

        self.assertEqual(5 + 10 + 27 + TIMEOUT_BUFFER_MIN, actual_wait)

    def test_get_deployment_wait_time_with_custom_linear_reroute(self):
        self.validator.deployment_config_details = {
            'deploymentConfigInfo': {
                'trafficRoutingConfig': {
                    'type': 'TimeBasedLinear',
                    'timeBasedLinear': {
                        'linearPercentage': 30,
                        'linearInterval': 4,
                    },
                }
            }
        }

        actual_wait = self.validator.get_deployment_wait_time(
            include_traffic_reroute=True
        )

        self.assertEqual(5 + 10 + 12 + TIMEOUT_BUFFER_MIN, actual_wait)

    def test_get_traffic_rerouting_time_missing_configuration(self):
        self.validator.deployment_config_details = {
            'deploymentConfigInfo': {}
        }

        with self.assertRaises(InvalidTrafficRoutingConfigurationError):
            self.validator.get_traffic_rerouting_time()

    def test_get_traffic_rerouting_time_unsupported_type(self):
        self.validator.deployment_config_details = {
            'deploymentConfigInfo': {
                'trafficRoutingConfig': {'type': 'UnknownType'}
            }
        }

        with self.assertRaises(InvalidTrafficRoutingConfigurationError):
            self.validator.get_traffic_rerouting_time()

    def test_get_traffic_rerouting_time_invalid_linear_percentage(self):
        for percentage in (0, 100):
            with self.subTest(percentage=percentage):
                self.validator.deployment_config_details = {
                    'deploymentConfigInfo': {
                        'trafficRoutingConfig': {
                            'type': 'TimeBasedLinear',
                            'timeBasedLinear': {
                                'linearPercentage': percentage,
                                'linearInterval': 3,
                            },
                        }
                    }
                }

                with self.assertRaises(
                    InvalidTrafficRoutingConfigurationError
                ):
                    self.validator.get_traffic_rerouting_time()

    def test_describe_cd_resources_traffic_reroute_error(self):
        client = mock.Mock()
        client.get_application.return_value = self.TEST_APP_DETAILS
        client.get_deployment_group.return_value = {
            'deploymentGroupInfo': {'deploymentConfigName': 'custom-config'}
        }
        client.get_deployment_config.side_effect = ClientError(
            {'Error': {'Code': 'AccessDeniedException', 'Message': 'denied'}},
            'GetDeploymentConfig',
        )
        validator = CodeDeployValidator(client, self.TEST_RESOURCES)

        with self.assertRaises(ServiceClientError) as context:
            validator.describe_cd_resources(include_traffic_reroute=True)

        self.assertEqual(
            'describe Code Deploy deployment config',
            context.exception.kwargs['action'],
        )

    def test_describe_cd_resources_missing_deployment_config_name(self):
        client = mock.Mock()
        client.get_application.return_value = self.TEST_APP_DETAILS
        client.get_deployment_group.return_value = {
            'deploymentGroupInfo': {}
        }
        validator = CodeDeployValidator(client, self.TEST_RESOURCES)

        with self.assertRaises(InvalidTrafficRoutingConfigurationError):
            validator.describe_cd_resources(include_traffic_reroute=True)

        client.get_deployment_config.assert_not_called()

    def test_get_deployment_wait_time_no_dgp(self):
        empty_validator = CodeDeployValidator(None, self.TEST_RESOURCES)
        actual_wait = empty_validator.get_deployment_wait_time()
        self.assertEqual(None, actual_wait)

    def test_validations(self):
        self.validator.validate_application()
        self.validator.validate_deployment_group()
        self.validator.validate_all()

    def test_validate_application_error_compute_platform(self):
        invalid_app = {
            'application': {
                'applicationName': 'test-application',
                'computePlatform': 'Server',
            }
        }

        bad_validator = CodeDeployValidator(None, self.TEST_RESOURCES)
        bad_validator.app_details = invalid_app

        with self.assertRaises(InvalidPlatformError):
            bad_validator.validate_application()

    def test_validate_deployment_group_error_compute_platform(self):
        invalid_dgp = {'deploymentGroupInfo': {'computePlatform': 'Lambda'}}
        bad_validator = CodeDeployValidator(None, self.TEST_RESOURCES)
        bad_validator.deployment_group_details = invalid_dgp

        with self.assertRaises(InvalidPlatformError):
            bad_validator.validate_deployment_group()

    def test_validate_deployment_group_error_service(self):
        invalid_dgp = {
            'deploymentGroupInfo': {
                'computePlatform': 'ECS',
                'ecsServices': [
                    {
                        'serviceName': 'the-wrong-test-service',
                        'clusterName': 'test-cluster',
                    }
                ],
            }
        }
        bad_validator = CodeDeployValidator(None, self.TEST_RESOURCES)
        bad_validator.deployment_group_details = invalid_dgp

        with self.assertRaises(InvalidProperyError):
            bad_validator.validate_deployment_group()

    def test_validate_deployment_group_error_cluster(self):
        invalid_dgp = {
            'deploymentGroupInfo': {
                'computePlatform': 'ECS',
                'ecsServices': [
                    {
                        'serviceName': 'test-service',
                        'clusterName': 'the-wrong-test-cluster',
                    }
                ],
            }
        }
        bad_validator = CodeDeployValidator(None, self.TEST_RESOURCES)
        bad_validator.deployment_group_details = invalid_dgp

        with self.assertRaises(InvalidProperyError):
            bad_validator.validate_deployment_group()
