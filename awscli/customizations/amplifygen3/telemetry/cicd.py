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
import os


_CICD_ENV_VARS = [
    ("CODEBUILD_BUILD_ID", "CodeBuild"),
    ("GITHUB_ACTIONS", "GitHubActions"),
    ("GITLAB_CI", "GitLabCI"),
    ("CIRCLECI", "CircleCI"),
    ("JENKINS_URL", "Jenkins"),
    ("BITBUCKET_BUILD_NUMBER", "Bitbucket"),
]


def detect_execution_environment() -> str:
    try:
        for env_var, platform in _CICD_ENV_VARS:
            if os.environ.get(env_var):
                return platform
        if os.environ.get("CI") == "true":
            return "CI/CD"
        return "Local"
    except Exception:
        return "Local"
