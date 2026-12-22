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
import collections
import os

from awscli.customizations.amplifygen3 import _localfs
from awscli.customizations.amplifygen3.exceptions import (
    ConfigError,
    ValidationError,
)
from awscli.localfs import PathKind

_FILE_URI_PREFIX = 'file://'

DeploymentSource = collections.namedtuple(
    'DeploymentSource', ['type', 'value']
)


def prebuilt_path(prebuilt):
    """The local path a named ``--prebuilt`` value refers to.

    A ``file://`` value is read the way the AWS CLI reads one for any other
    parameter (``awscli.paramfile.get_file``): the text after the prefix,
    with ``~`` and environment variables expanded. ``file:///abs/dist`` is
    ``/abs/dist``, and ``file://dist`` is ``dist`` in the current directory.
    Any other value is already a path and is returned as it is.
    """
    if prebuilt.startswith(_FILE_URI_PREFIX):
        return os.path.expandvars(
            os.path.expanduser(prebuilt[len(_FILE_URI_PREFIX) :])
        )
    return prebuilt


# type: 'source' — upload cwd (no --prebuilt)
# type: 'output' — zip a directory (--prebuilt with no value uses the config's
#                  output_directory; --prebuilt <dir> uses <dir>)
# type: 'zip'    — local file path (--prebuilt ./file.zip or file:///...)


def resolve_deployment_source(prebuilt, config_data, config_dir=None):
    """Resolve the deployment source from the --prebuilt flag value and config.

    prebuilt=None   → upload current directory as source
    prebuilt=''     → zip deploy.output_directory from config
    prebuilt='<dir>' or 'file://<dir>' → zip the named directory
    prebuilt='<path>' or 'file://...' → upload local zip file

    *config_dir* is the folder the config file lives in. output_directory is
    written inside that file, so it is relative to the config's folder -- not
    the directory the command was run from. When --config (or --filter) points
    at a config in another folder, config_dir is joined on so ``dist`` resolves
    next to the config. It defaults to None (config in cwd), which leaves the
    path unchanged.
    """
    if prebuilt is None:
        return DeploymentSource(type='source', value=None)
    fs = _localfs.localfs()

    if prebuilt == '':
        output_dir = config_data.get('deploy', {}).get(
            'output_directory'
        ) or config_data.get('build', {}).get('output_directory')
        if not output_dir:
            raise ConfigError(
                'No deploy.output_directory found in config. '
                'Specify a path: --prebuilt <path>'
            )
        if config_dir:
            output_dir = os.path.join(config_dir, output_dir)
        if not fs.is_dir(output_dir):
            raise ConfigError(
                f'Output directory not found: {output_dir}. '
                'Run your build step first.'
            )
        return DeploymentSource(type='output', value=output_dir)

    path = fs.resolve(
        prebuilt_path(prebuilt), kind=PathKind.INPUT_ANY, normalize=True
    ).path
    if fs.is_dir(path):
        return DeploymentSource(type='output', value=path)
    if fs.is_file(path):
        return DeploymentSource(type='zip', value=path)
    raise ValidationError(f'Path not found: {path}')
