import os
import tempfile

import botocore.session
import pytest
from botocore.stub import Stubber

from awscli.customizations.cloudformation import exceptions
from awscli.customizations.cloudformation.deployer import (
    ChangeSetResult,
    Deployer,
)
from awscli.testutils import mock
from tests.unit.customizations.cloudformation import BaseYAMLTest


class TestDeployer(BaseYAMLTest):
    def setUp(self):
        super(TestDeployer, self).setUp()
        client = botocore.session.get_session().create_client(
            'cloudformation', region_name="us-east-1"
        )
        self.stub_client = Stubber(client)

        self.changeset_prefix = "some-changeset-prefix"
        self.deployer = Deployer(client, self.changeset_prefix)

    def test_has_stack_success(self):
        stack_name = "stack_name"

        expected_params = {"StackName": stack_name}

        response = {"Stacks": [make_stack_obj(stack_name)]}

        self.stub_client.add_response(
            'describe_stacks', response, expected_params
        )

        with self.stub_client:
            response = self.deployer.has_stack(stack_name)
            self.assertTrue(response)

    def test_has_stack_no_stack(self):
        stack_name = "stack_name"
        expected_params = {"StackName": stack_name}

        # Response contains NO stack
        no_stack_response = {"Stacks": []}
        self.stub_client.add_response(
            'describe_stacks', no_stack_response, expected_params
        )
        with self.stub_client:
            response = self.deployer.has_stack(stack_name)
            self.assertFalse(response)

        # Response is a ClientError with a message that the stack does not exist
        self.stub_client.add_client_error(
            'describe_stacks',
            "ClientError",
            f"Stack with id {stack_name} does not exist",
        )
        with self.stub_client:
            response = self.deployer.has_stack(stack_name)
            self.assertFalse(response)

    def test_has_stack_review_in_progress(self):
        stack_name = "stack_name"
        expected_params = {"StackName": stack_name}

        # Response contains NO stack
        review_in_progress_response = {
            "Stacks": [make_stack_obj(stack_name, "REVIEW_IN_PROGRESS")]
        }
        self.stub_client.add_response(
            'describe_stacks', review_in_progress_response, expected_params
        )
        with self.stub_client:
            response = self.deployer.has_stack(stack_name)
            self.assertFalse(response)

    def test_has_stack_exception(self):
        self.stub_client.add_client_error(
            'describe_stacks', "ValidationError", "Service is bad"
        )
        with self.stub_client:
            with self.assertRaises(botocore.exceptions.ClientError):
                self.deployer.has_stack("stack_name")

    def test_create_changeset_success(self):
        stack_name = "stack_name"
        template = "template"
        parameters = [
            {"ParameterKey": "Key1", "ParameterValue": "Value"},
            {"ParameterKey": "Key2", "UsePreviousValue": True},
            {"ParameterKey": "Key3", "UsePreviousValue": False},
        ]
        # Parameters that Use Previous Value will be removed on stack creation
        # to either force CloudFormation to use the Default value, or ask user to specify a parameter
        filtered_parameters = [
            {"ParameterKey": "Key1", "ParameterValue": "Value"},
            {"ParameterKey": "Key3", "UsePreviousValue": False},
        ]
        capabilities = ["capabilities"]
        role_arn = "arn:aws:iam::1234567890:role"
        notification_arns = ["arn:aws:sns:region:1234567890:notify"]
        s3_uploader = None

        tags = [{"Key": "key1", "Value": "val1"}]

        # Case 1: Stack DOES NOT exist
        self.deployer.has_stack = mock.Mock()
        self.deployer.has_stack.return_value = False

        expected_params = {
            "ChangeSetName": botocore.stub.ANY,
            "StackName": stack_name,
            "TemplateBody": template,
            "ChangeSetType": "CREATE",
            "Parameters": filtered_parameters,
            "Capabilities": capabilities,
            "Description": botocore.stub.ANY,
            "RoleARN": role_arn,
            "NotificationARNs": notification_arns,
            "Tags": tags,
        }

        response = {"Id": "changeset ID"}

        self.stub_client.add_response(
            "create_change_set", response, expected_params
        )
        with self.stub_client:
            result = self.deployer.create_changeset(
                stack_name,
                template,
                parameters,
                capabilities,
                role_arn,
                notification_arns,
                s3_uploader,
                tags,
            )
            self.assertEqual(response["Id"], result.changeset_id)
            self.assertEqual("CREATE", result.changeset_type)

        # Case 2: Stack exists. We are updating it
        self.deployer.has_stack.return_value = True
        self.stub_client.add_response(
            "get_template_summary",
            {
                "Parameters": [
                    {"ParameterKey": parameter["ParameterKey"]}
                    for parameter in parameters
                ]
            },
            {"StackName": stack_name},
        )
        expected_params["ChangeSetType"] = "UPDATE"
        expected_params["Parameters"] = parameters
        self.stub_client.add_response(
            "create_change_set", response, expected_params
        )
        # template has new parameter but should not be included in
        # expected_params as no previous value
        parameters = list(parameters) + [
            {"ParameterKey": "New", "UsePreviousValue": True}
        ]
        with self.stub_client:
            result = self.deployer.create_changeset(
                stack_name,
                template,
                parameters,
                capabilities,
                role_arn,
                notification_arns,
                s3_uploader,
                tags,
            )
            self.assertEqual(response["Id"], result.changeset_id)
            self.assertEqual("UPDATE", result.changeset_type)

    def test_create_changeset_success_s3_bucket(self):
        stack_name = "stack_name"
        template = "template"
        template_url = "https://s3.amazonaws.com/bucket/file"
        parameters = [
            {"ParameterKey": "Key1", "ParameterValue": "Value"},
            {"ParameterKey": "Key2", "UsePreviousValue": True},
            {"ParameterKey": "Key3", "UsePreviousValue": False},
        ]
        # Parameters that Use Previous Value will be removed on stack creation
        # to either force CloudFormation to use the Default value, or ask user to specify a parameter
        filtered_parameters = [
            {"ParameterKey": "Key1", "ParameterValue": "Value"},
            {"ParameterKey": "Key3", "UsePreviousValue": False},
        ]
        capabilities = ["capabilities"]
        role_arn = "arn:aws:iam::1234567890:role"
        notification_arns = ["arn:aws:sns:region:1234567890:notify"]

        s3_uploader = mock.Mock()

        def to_path_style_s3_url(some_string, Version=None):
            return "https://s3.amazonaws.com/bucket/file"

        s3_uploader.to_path_style_s3_url = to_path_style_s3_url

        def upload_with_dedup(filename, extension):
            return "s3://bucket/file"

        s3_uploader.upload_with_dedup = upload_with_dedup

        # Case 1: Stack DOES NOT exist
        self.deployer.has_stack = mock.Mock()
        self.deployer.has_stack.return_value = False

        expected_params = {
            "ChangeSetName": botocore.stub.ANY,
            "StackName": stack_name,
            "TemplateURL": template_url,
            "ChangeSetType": "CREATE",
            "Parameters": filtered_parameters,
            "Capabilities": capabilities,
            "Description": botocore.stub.ANY,
            "RoleARN": role_arn,
            "Tags": [],
            "NotificationARNs": notification_arns,
        }

        response = {"Id": "changeset ID"}

        self.stub_client.add_response(
            "create_change_set", response, expected_params
        )
        with self.stub_client:
            result = self.deployer.create_changeset(
                stack_name,
                template,
                parameters,
                capabilities,
                role_arn,
                notification_arns,
                s3_uploader,
                [],
            )
            self.assertEqual(response["Id"], result.changeset_id)
            self.assertEqual("CREATE", result.changeset_type)

        # Case 2: Stack exists. We are updating it
        self.deployer.has_stack.return_value = True
        self.stub_client.add_response(
            "get_template_summary",
            {
                "Parameters": [
                    {"ParameterKey": parameter["ParameterKey"]}
                    for parameter in parameters
                ]
            },
            {"StackName": stack_name},
        )
        expected_params["ChangeSetType"] = "UPDATE"
        expected_params["Parameters"] = parameters
        # template has new parameter but should not be included in
        # expected_params as no previous value
        parameters = list(parameters) + [
            {"ParameterKey": "New", "UsePreviousValue": True}
        ]
        self.stub_client.add_response(
            "create_change_set", response, expected_params
        )
        with self.stub_client:
            result = self.deployer.create_changeset(
                stack_name,
                template,
                parameters,
                capabilities,
                role_arn,
                notification_arns,
                s3_uploader,
                [],
            )
            self.assertEqual(response["Id"], result.changeset_id)
            self.assertEqual("UPDATE", result.changeset_type)

    def test_create_changeset_exception(self):
        stack_name = "stack_name"
        template = "template"
        parameters = [
            {
                "ParameterKey": "Key1",
                "ParameterValue": "Value",
                "UsePreviousValue": True,
            }
        ]
        capabilities = ["capabilities"]
        role_arn = "arn:aws:iam::1234567890:role"
        notification_arns = ["arn:aws:sns:region:1234567890:notify"]
        s3_uploader = None
        tags = [{"Key": "key1", "Value": "val1"}]

        self.deployer.has_stack = mock.Mock()
        self.deployer.has_stack.return_value = False

        self.stub_client.add_client_error(
                'create_change_set', "Something is wrong", "Service is bad")
        with self.stub_client:
            with self.assertRaises(botocore.exceptions.ClientError):
                self.deployer.create_changeset(
                    stack_name,
                    template,
                    parameters,
                    capabilities,
                    role_arn,
                    notification_arns,
                    None,
                    tags,
                )

    def test_execute_changeset(self):
        stack_name = "stack_name"
        changeset_id = "changeset_id"

        expected_params = {
            "ChangeSetName": changeset_id,
            "StackName": stack_name,
            "DisableRollback": False,
        }

        self.stub_client.add_response(
            "execute_change_set", {}, expected_params
        )
        with self.stub_client:
            self.deployer.execute_changeset(changeset_id, stack_name)

    def test_execute_changeset_disable_rollback(self):
        stack_name = "stack_name"
        changeset_id = "changeset_id"
        disable_rollback = True

        expected_params = {
            "ChangeSetName": changeset_id,
            "StackName": stack_name,
            "DisableRollback": disable_rollback,
        }

        self.stub_client.add_response(
            "execute_change_set", {}, expected_params
        )
        with self.stub_client:
            self.deployer.execute_changeset(
                changeset_id, stack_name, disable_rollback
            )

    def test_execute_changeset_exception(self):
        stack_name = "stack_name"
        changeset_id = "changeset_id"

        self.stub_client.add_client_error(
                'execute_change_set', "Something is wrong", "Service is bad")
        with self.stub_client:
            with self.assertRaises(botocore.exceptions.ClientError):
                self.deployer.execute_changeset(changeset_id, stack_name)

    def test_create_and_wait_for_changeset_successful(self):
        stack_name = "stack_name"
        template = "template"
        parameters = [
            {
                "ParameterKey": "Key1",
                "ParameterValue": "Value",
                "UsePreviousValue": True,
            }
        ]
        capabilities = ["capabilities"]
        changeset_id = "changeset id"
        changeset_type = "changeset type"
        role_arn = "arn:aws:iam::1234567890:role"
        notification_arns = ["arn:aws:sns:region:1234567890:notify"]
        s3_uploader = None
        tags = [{"Key": "key1", "Value": "val1"}]

        self.deployer.create_changeset = mock.Mock()
        self.deployer.create_changeset.return_value = ChangeSetResult(
            changeset_id, changeset_type
        )

        self.deployer.wait_for_changeset = mock.Mock()

        result = self.deployer.create_and_wait_for_changeset(
            stack_name,
            template,
            parameters,
            capabilities,
            role_arn,
            notification_arns,
            s3_uploader,
            tags,
        )
        self.assertEqual(result.changeset_id, changeset_id)
        self.assertEqual(result.changeset_type, changeset_type)

    def test_create_and_wait_for_changeset_error_waiting_for_changeset(self):
        stack_name = "stack_name"
        template = "template"
        parameters = [
            {
                "ParameterKey": "Key1",
                "ParameterValue": "Value",
                "UsePreviousValue": True,
            }
        ]
        capabilities = ["capabilities"]
        changeset_id = "changeset id"
        changeset_type = "changeset type"
        role_arn = "arn:aws:iam::1234567890:role"
        notification_arns = ["arn:aws:sns:region:1234567890:notify"]
        s3_uploader = None
        tags = [{"Key": "key1", "Value": "val1"}]

        self.deployer.create_changeset = mock.Mock()
        self.deployer.create_changeset.return_value = ChangeSetResult(
            changeset_id, changeset_type
        )

        self.deployer.wait_for_changeset = mock.Mock()
        self.deployer.wait_for_changeset.side_effect = RuntimeError

        with self.assertRaises(RuntimeError):
            result = self.deployer.create_and_wait_for_changeset(
                stack_name,
                template,
                parameters,
                capabilities,
                role_arn,
                notification_arns,
                s3_uploader,
                tags,
            )

    def test_wait_for_changeset_no_changes(self):
        stack_name = "stack_name"
        changeset_id = "changeset-id"

        mock_client = mock.Mock()
        mock_deployer = Deployer(mock_client)
        mock_waiter = mock.Mock()
        mock_client.get_waiter.return_value = mock_waiter

        response = {
            "Status": "FAILED",
            "StatusReason": "The submitted information didn't contain changes.",
        }

        waiter_error = botocore.exceptions.WaiterError(
            name="name", reason="reason", last_response=response
        )
        mock_waiter.wait.side_effect = waiter_error

        with self.assertRaises(exceptions.ChangeEmptyError):
            mock_deployer.wait_for_changeset(changeset_id, stack_name)

        waiter_config = {'Delay': 5}
        mock_waiter.wait.assert_called_once_with(
            ChangeSetName=changeset_id,
            StackName=stack_name,
            WaiterConfig=waiter_config,
        )

        mock_client.get_waiter.assert_called_once_with(
            "change_set_create_complete"
        )

    def test_wait_for_changeset_no_changes_with_another_error_msg(self):
        stack_name = "stack_name"
        changeset_id = "changeset-id"

        mock_client = mock.Mock()
        mock_deployer = Deployer(mock_client)
        mock_waiter = mock.Mock()
        mock_client.get_waiter.return_value = mock_waiter

        response = {
            "Status": "FAILED",
            "StatusReason": "No updates are to be performed",
        }

        waiter_error = botocore.exceptions.WaiterError(
            name="name", reason="reason", last_response=response
        )
        mock_waiter.wait.side_effect = waiter_error

        with self.assertRaises(exceptions.ChangeEmptyError):
            mock_deployer.wait_for_changeset(changeset_id, stack_name)

        waiter_config = {'Delay': 5}
        mock_waiter.wait.assert_called_once_with(
            ChangeSetName=changeset_id,
            StackName=stack_name,
            WaiterConfig=waiter_config,
        )

        mock_client.get_waiter.assert_called_once_with(
            "change_set_create_complete"
        )

    def test_wait_for_changeset_failed_to_create_changeset(self):
        stack_name = "stack_name"
        changeset_id = "changeset-id"

        mock_client = mock.Mock()
        mock_deployer = Deployer(mock_client)
        mock_waiter = mock.Mock()
        mock_client.get_waiter.return_value = mock_waiter

        response = {"Status": "FAILED", "StatusReason": "some reason"}

        waiter_error = botocore.exceptions.WaiterError(
            name="name", reason="reason", last_response=response
        )
        mock_waiter.wait.side_effect = waiter_error

        with self.assertRaises(RuntimeError):
            mock_deployer.wait_for_changeset(changeset_id, stack_name)

        waiter_config = {'Delay': 5}
        mock_waiter.wait.assert_called_once_with(
            ChangeSetName=changeset_id,
            StackName=stack_name,
            WaiterConfig=waiter_config,
        )

        mock_client.get_waiter.assert_called_once_with(
            "change_set_create_complete"
        )

    def test_wait_for_execute_no_changes(self):
        stack_name = "stack_name"
        changeset_type = "CREATE"

        mock_client = mock.Mock()
        mock_deployer = Deployer(mock_client)
        mock_waiter = mock.Mock()
        mock_client.get_waiter.return_value = mock_waiter

        waiter_error = botocore.exceptions.WaiterError(
            name="name", reason="reason", last_response={}
        )
        mock_waiter.wait.side_effect = waiter_error

        with self.assertRaises(exceptions.DeployFailedError):
            mock_deployer.wait_for_execute(stack_name, changeset_type)

        waiter_config = {
            'Delay': 30,
            'MaxAttempts': 120,
        }
        mock_waiter.wait.assert_called_once_with(
            StackName=stack_name, WaiterConfig=waiter_config
        )

        mock_client.get_waiter.assert_called_once_with("stack_create_complete")


def make_stack_obj(stack_name, status="CREATE_COMPLETE"):
    return {
        "StackId": stack_name,
        "StackName": stack_name,
        "CreationTime": "2013-08-23T01:02:15.422Z",
        "StackStatus": status,
    }


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_create_changeset_s3_bucket_uses_file_encoding(monkeypatch, encoding):
    monkeypatch.setenv("AWS_CLI_FILE_ENCODING", encoding)
    client = botocore.session.get_session().create_client(
        "cloudformation", region_name="us-east-1"
    )
    stub_client = Stubber(client)
    deployer = Deployer(client, "some-changeset-prefix")
    deployer.has_stack = mock.Mock(return_value=False)

    template = (
        "AWSTemplateFormatVersion: '2010-09-09'\n# 日本語コメント \U0002000b\n"
    )
    uploaded_bytes = []

    def capture_upload(filename, extension):
        with open(filename, "rb") as fp:
            uploaded_bytes.append(fp.read())
        return "s3://bucket/file"

    s3_uploader = mock.Mock()
    s3_uploader.upload_with_dedup.side_effect = capture_upload
    s3_uploader.to_path_style_s3_url.return_value = (
        "https://s3.amazonaws.com/bucket/file"
    )

    stub_client.add_response(
        "create_change_set",
        {"Id": "changeset ID"},
        {
            "ChangeSetName": botocore.stub.ANY,
            "StackName": "stack_name",
            "TemplateURL": "https://s3.amazonaws.com/bucket/file",
            "ChangeSetType": "CREATE",
            "Parameters": [],
            "Capabilities": [],
            "Description": botocore.stub.ANY,
            "Tags": [],
        },
    )

    with stub_client:
        deployer.create_changeset(
            "stack_name",
            template,
            [],
            [],
            None,
            None,
            s3_uploader,
            [],
        )

    assert len(uploaded_bytes) == 1
    expected = template.replace("\n", os.linesep).encode(encoding)
    assert uploaded_bytes[0] == expected


def test_create_changeset_s3_bucket_cp932_dual_key_rejects_lossy_encoding(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AWS_CLI_FILE_ENCODING", "cp932")
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))

    client = botocore.session.get_session().create_client(
        "cloudformation", region_name="us-east-1"
    )
    stub_client = Stubber(client)
    deployer = Deployer(client, "some-changeset-prefix")
    deployer.has_stack = mock.Mock(return_value=False)

    template = (
        '{"Resources":{"B":{"Type":"AWS::S3::Bucket",'
        '"Metadata":{"\u301c":"a","\uff5e":"b"}}}}'
    )
    s3_uploader = mock.Mock()

    with stub_client:
        with pytest.raises(UnicodeEncodeError) as exc_info:
            deployer.create_changeset(
                "stack_name",
                template,
                [],
                [],
                None,
                None,
                s3_uploader,
                [],
            )

    assert "cp932" in str(exc_info.value)
    assert "utf-8" in str(exc_info.value)
    assert (
        exc_info.value.object[exc_info.value.start : exc_info.value.end]
        == "\u301c"
    )
    assert s3_uploader.upload_with_dedup.call_count == 0
    assert list(tmp_path.iterdir()) == []


def test_create_changeset_s3_bucket_cp932_lossless_japanese(monkeypatch):
    monkeypatch.setenv("AWS_CLI_FILE_ENCODING", "cp932")
    client = botocore.session.get_session().create_client(
        "cloudformation", region_name="us-east-1"
    )
    stub_client = Stubber(client)
    deployer = Deployer(client, "some-changeset-prefix")
    deployer.has_stack = mock.Mock(return_value=False)

    template = "AWSTemplateFormatVersion: '2010-09-09'\n# テスト\n"
    uploaded_bytes = []

    def capture_upload(filename, extension):
        with open(filename, "rb") as fp:
            uploaded_bytes.append(fp.read())
        return "s3://bucket/file"

    s3_uploader = mock.Mock()
    s3_uploader.upload_with_dedup.side_effect = capture_upload
    s3_uploader.to_path_style_s3_url.return_value = (
        "https://s3.amazonaws.com/bucket/file"
    )

    stub_client.add_response(
        "create_change_set",
        {"Id": "changeset ID"},
        {
            "ChangeSetName": botocore.stub.ANY,
            "StackName": "stack_name",
            "TemplateURL": "https://s3.amazonaws.com/bucket/file",
            "ChangeSetType": "CREATE",
            "Parameters": [],
            "Capabilities": [],
            "Description": botocore.stub.ANY,
            "Tags": [],
        },
    )

    with stub_client:
        deployer.create_changeset(
            "stack_name",
            template,
            [],
            [],
            None,
            None,
            s3_uploader,
            [],
        )

    assert len(uploaded_bytes) == 1
    expected = template.replace("\n", os.linesep).encode("cp932")
    assert uploaded_bytes[0] == expected
