# Copyright 2012-2013 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import importlib
import logging
import os
import sys
from functools import singledispatch

from botocore.hooks import HierarchicalEmitter

from awscli.handlers_registry import PLUGIN_REGISTRY
from awscli.lazy_emitter import LazyInitEmitter

log = logging.getLogger('awscli.plugin')

CLI_LEGACY_PLUGIN_PATH = 'cli_legacy_plugin_path'


def load_plugins(plugin_mapping, event_hooks=None, include_builtins=True):
    """

    :type plugin_mapping: dict
    :param plugin_mapping: A dict of plugin name to import path,
        e.g. ``{"plugingName": "package.modulefoo"}``.

    :type event_hooks: ``EventHooks``
    :param event_hooks: Event hook emitter.  If one if not provided,
        a LazyInitEmitter will be created and returned.  Otherwise, the
        passed in ``event_hooks`` will be used to initialize plugins.

    :type include_builtins: bool
    :param include_builtins: If True, the built-in plugin registry will be
        loaded into the emitter.

    :rtype: LazyInitEmitter
    :return: An event emitter object.

    """
    if event_hooks is None:
        event_hooks = LazyInitEmitter()
    if include_builtins:
        _load_registry(event_hooks)
    plugin_path = plugin_mapping.pop(CLI_LEGACY_PLUGIN_PATH, None)
    if plugin_path is not None:
        _add_plugin_path_to_sys_path(plugin_path)
        _load_plugins(plugin_mapping, event_hooks)
    else:
        log.debug(
            "cli_legacy_plugin_path not defined in plugin section. Not "
            "importing additional plugins."
        )
    return event_hooks


@singledispatch
def _load_registry(event_hooks):
    raise NotImplementedError(
        f'No _load_registry implementation for '
        f'{type(event_hooks).__name__}'
    )


@_load_registry.register
def _(event_hooks: HierarchicalEmitter):
    seen = set()
    for event_pattern, entries in PLUGIN_REGISTRY.items():
        for entry in entries:
            if entry not in seen:
                seen.add(entry)
                module_path, fn_name = entry
                mod = importlib.import_module(module_path)
                fn = getattr(mod, fn_name)
                fn(event_hooks)


@_load_registry.register
def _(event_hooks: LazyInitEmitter):
    event_hooks.load_registry(PLUGIN_REGISTRY)


def _load_plugins(plugin_mapping, event_hooks):
    modules = _import_plugins(plugin_mapping)
    for name, plugin in zip(plugin_mapping.keys(), modules):
        log.debug("Initializing plugin %s: %s", name, plugin)
        plugin.awscli_initialize(event_hooks)


def _import_plugins(plugin_mapping):
    plugins = []
    for name, path in plugin_mapping.items():
        log.debug("Importing plugin %s: %s", name, path)
        if '.' not in path:
            plugins.append(__import__(path))
        else:
            package, module = path.rsplit('.', 1)
            module = __import__(path, fromlist=[module])
            plugins.append(module)
    return plugins


def _add_plugin_path_to_sys_path(plugin_path):
    from awscli.localfs import get_localfs

    # Bootstrap: plugins load while the session is created, before
    # command options exist, so only the environment's default policy
    # applies. The folders are handed to Python's import system, which
    # follows links and is outside the policy.
    fs = get_localfs(None)
    for dirname in plugin_path.split(os.pathsep):
        log.debug(
            "Adding additional path from cli_legacy_plugin_path "
            "configuration: %s",
            dirname,
        )
        sys.path.append(
            fs.for_native(dirname, consumer='the Python import system')
        )
