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
from unittest.mock import patch

import pytest

from awscli.customizations.amplifygen3.telemetry.cicd import (
    detect_execution_environment,
)


# ------------------------------------------------------------------
# Individual platform detection
# ------------------------------------------------------------------


@pytest.mark.parametrize(
    "env_vars, expected",
    [
        ({"CODEBUILD_BUILD_ID": "build:123"}, "CodeBuild"),
        ({"GITHUB_ACTIONS": "true"}, "GitHubActions"),
        ({"GITLAB_CI": "true"}, "GitLabCI"),
        ({"CIRCLECI": "true"}, "CircleCI"),
        ({"JENKINS_URL": "http://jenkins.example.com"}, "Jenkins"),
        ({"BITBUCKET_BUILD_NUMBER": "42"}, "Bitbucket"),
    ],
)
def test_individual_platform_detection(env_vars, expected):
    with patch.dict("os.environ", env_vars, clear=True):
        assert detect_execution_environment() == expected


# ------------------------------------------------------------------
# Priority ordering
# ------------------------------------------------------------------


@pytest.mark.parametrize(
    "env_vars, expected",
    [
        (
            {
                "CODEBUILD_BUILD_ID": "build:123",
                "GITHUB_ACTIONS": "true",
                "GITLAB_CI": "true",
                "CIRCLECI": "true",
                "JENKINS_URL": "http://j.example.com",
                "BITBUCKET_BUILD_NUMBER": "1",
            },
            "CodeBuild",
        ),
        (
            {
                "GITHUB_ACTIONS": "true",
                "GITLAB_CI": "true",
                "CIRCLECI": "true",
                "JENKINS_URL": "http://j.example.com",
                "BITBUCKET_BUILD_NUMBER": "1",
            },
            "GitHubActions",
        ),
        (
            {
                "GITLAB_CI": "true",
                "CIRCLECI": "true",
                "JENKINS_URL": "http://j.example.com",
                "BITBUCKET_BUILD_NUMBER": "1",
            },
            "GitLabCI",
        ),
        (
            {
                "CIRCLECI": "true",
                "JENKINS_URL": "http://j.example.com",
                "BITBUCKET_BUILD_NUMBER": "1",
            },
            "CircleCI",
        ),
        (
            {
                "JENKINS_URL": "http://j.example.com",
                "BITBUCKET_BUILD_NUMBER": "1",
            },
            "Jenkins",
        ),
    ],
)
def test_priority_ordering(env_vars, expected):
    with patch.dict("os.environ", env_vars, clear=True):
        assert detect_execution_environment() == expected


# ------------------------------------------------------------------
# Generic CI fallback
# ------------------------------------------------------------------


@pytest.mark.parametrize(
    "env_vars, expected",
    [
        ({"CI": "true"}, "CI/CD"),
        ({"CI": "false"}, "Local"),
        ({"CI": "1"}, "Local"),
    ],
)
def test_generic_ci_fallback(env_vars, expected):
    with patch.dict("os.environ", env_vars, clear=True):
        assert detect_execution_environment() == expected


# ------------------------------------------------------------------
# No CI/CD vars → Local
# ------------------------------------------------------------------


def test_no_env_vars_returns_local():
    with patch.dict("os.environ", {}, clear=True):
        assert detect_execution_environment() == "Local"


# ------------------------------------------------------------------
# Never raises
# ------------------------------------------------------------------


def test_never_raises_with_clean_env():
    with patch.dict("os.environ", {}, clear=True):
        result = detect_execution_environment()
        assert isinstance(result, str)
        assert len(result) > 0
