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
import io

from botocore.hooks import HierarchicalEmitter

from awscli.customizations.stsglobalendpoint import (
    STSGlobalEndpointFallbackWarning,
    register_sts_global_endpoint_warning,
)


def test_warns_with_resolved_hostname():
    stderr = io.StringIO()
    warning = STSGlobalEndpointFallbackWarning(stderr=stderr)
    warning(hostname='sts-fips.aws-global.amazonaws.com')
    output = stderr.getvalue()
    assert output.startswith('warning: No AWS Region is configured')
    assert 'global endpoint (sts-fips.aws-global.amazonaws.com)' in output
    assert 'sts_disallow_global_endpoint' in output
    assert 'AWS_STS_DISALLOW_GLOBAL_ENDPOINT' in output
    assert output.endswith('\n')


def test_warns_only_once():
    stderr = io.StringIO()
    warning = STSGlobalEndpointFallbackWarning(stderr=stderr)
    warning(hostname='sts.amazonaws.com')
    warning(hostname='sts.amazonaws.com')
    assert stderr.getvalue().count('warning:') == 1


def test_registers_for_sts_fallback_event(capsys):
    emitter = HierarchicalEmitter()
    register_sts_global_endpoint_warning(emitter)
    emitter.emit('global-endpoint-fallback.sts', hostname='sts.amazonaws.com')
    emitter.emit('global-endpoint-fallback.sts', hostname='sts.amazonaws.com')
    assert capsys.readouterr().err.count('warning:') == 1
