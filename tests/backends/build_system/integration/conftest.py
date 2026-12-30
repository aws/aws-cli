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
import pytest

from tests.backends.build_system.integration import VEnvWorkspace


@pytest.fixture
def workspace(tmp_path) -> VEnvWorkspace:
    return VEnvWorkspace(tmp_path)


@pytest.fixture(scope='module')
def exe_deps(tmpdir_factory):
    workspace = VEnvWorkspace(tmpdir_factory.mktemp('build_exe'))
    workspace.call_build_system("portable-exe", download_deps=True)
    return workspace


@pytest.fixture(scope='module')
def exe_no_deps(tmpdir_factory):
    workspace = VEnvWorkspace(tmpdir_factory.mktemp('build_exe'))
    workspace.install_dependencies()
    workspace.install_pyinstaller()
    workspace.call_build_system("portable-exe", download_deps=False)
    return workspace


@pytest.fixture(scope='module')
def sdist_deps(tmpdir_factory):
    workspace = VEnvWorkspace(tmpdir_factory.mktemp('system-sandbox'))
    workspace.call_build_system("system-sandbox", download_deps=True)
    return workspace


@pytest.fixture(scope='module')
def sdist_no_deps(tmpdir_factory):
    workspace = VEnvWorkspace(tmpdir_factory.mktemp('system-sandbox'))
    workspace.install_dependencies()
    workspace.call_build_system("system-sandbox", download_deps=False)
    return workspace
