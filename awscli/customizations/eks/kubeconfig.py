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

import errno
import os

import ruamel.yaml as yaml
from botocore.compat import OrderedDict

from awscli.compat import getpreferredencoding
from awscli.customizations.configure import (
    get_session_localfs,
)
from awscli.customizations.eks.exceptions import EKSError
from awscli.customizations.eks.ordered_yaml import (
    ordered_yaml_dump,
    ordered_yaml_load,
)
from awscli.localfs import PathKind


def localfs_of(obj):
    """Return ``obj._localfs``, or the default ``LocalFS`` if unset."""
    # getattr: instances may come from subclasses that skip __init__.
    fs = getattr(obj, '_localfs', None)
    return fs if fs is not None else get_session_localfs(None)


class KubeconfigError(EKSError):
    """Base class for all kubeconfig errors."""


class KubeconfigCorruptedError(KubeconfigError):
    """Raised when a kubeconfig cannot be parsed."""


class KubeconfigInaccessableError(KubeconfigError):
    """Raised when a kubeconfig cannot be opened for read/writing."""


def _get_new_kubeconfig_content():
    return OrderedDict(
        [
            ("apiVersion", "v1"),
            ("clusters", []),
            ("contexts", []),
            ("current-context", ""),
            ("kind", "Config"),
            ("preferences", OrderedDict()),
            ("users", []),
        ]
    )


class Kubeconfig:
    def __init__(self, path, content=None):
        self.path = path
        if content is None:
            content = _get_new_kubeconfig_content()
        self.content = content

    def dump_content(self):
        """Return the stored content in yaml format."""
        return ordered_yaml_dump(self.content)

    def has_cluster(self, name):
        """
        Return true if this kubeconfig contains an entry
        For the passed cluster name.
        """
        if self.content.get('clusters') is None:
            return False
        return name in [
            cluster['name']
            for cluster in self.content['clusters']
            if 'name' in cluster
        ]

    def __eq__(self, other):
        return (
            isinstance(other, Kubeconfig)
            and self.path == other.path
            and self.content == other.content
        )


class KubeconfigValidator:
    def __init__(self):
        # Validation_content is an empty Kubeconfig
        # It is used as a way to know what types different entries should be
        self._validation_content = Kubeconfig(None, None).content

    def validate_config(self, config):
        """
        Raises KubeconfigCorruptedError if the passed content is invalid

        :param config: The config to validate
        :type config: Kubeconfig
        """
        if not isinstance(config, Kubeconfig):
            raise KubeconfigCorruptedError(
                f"Internal error: Not a {Kubeconfig}."
            )
        self._validate_config_types(config)
        self._validate_list_entry_types(config)

    def _validate_config_types(self, config):
        """
        Raises KubeconfigCorruptedError if any of the entries in config
        are the wrong type

        :param config: The config to validate
        :type config: Kubeconfig
        """
        if not isinstance(config.content, dict):
            raise KubeconfigCorruptedError(f"Content not a {dict}.")
        for key, value in self._validation_content.items():
            if (
                key in config.content
                and config.content[key] is not None
                and not isinstance(config.content[key], type(value))
            ):
                raise KubeconfigCorruptedError(
                    f"{key} is wrong type: {type(config.content[key])} "
                    f"(Should be {type(value)})"
                )

    def _validate_list_entry_types(self, config):
        """
        Raises KubeconfigCorruptedError if any lists in config contain objects
        which are not dictionaries

        :param config: The config to validate
        :type config: Kubeconfig
        """
        for key, value in self._validation_content.items():
            if key in config.content and type(config.content[key]) == list:
                for element in config.content[key]:
                    if not isinstance(element, OrderedDict):
                        raise KubeconfigCorruptedError(
                            f"Entry in {key} not a {dict}. "
                        )


class KubeconfigLoader:
    def __init__(self, validator=None, localfs=None):
        if validator is None:
            validator = KubeconfigValidator()
        self._validator = validator
        self._localfs = localfs

    def load_kubeconfig(self, path):
        """
        Loads the kubeconfig found at the given path.
        If no file is found at the given path,
        Generate a new kubeconfig to write back.
        If the kubeconfig is valid, loads the content from it.
        If the kubeconfig is invalid, throw the relevant exception.

        :param path: The path to load a kubeconfig from
        :type path: string

        :raises KubeconfigInaccessableError: if the kubeconfig can't be opened
        :raises KubeconfigCorruptedError: if the kubeconfig is invalid

        :return: The loaded kubeconfig
        :rtype: Kubeconfig
        """
        fs = localfs_of(self)
        try:
            # Opened as given, with compat_open's encoding; OSErrors name
            # the path as open() did (a folder fails on read, not open).
            with fs.open_read(
                fs.resolve(path, kind=PathKind.INPUT_FILE),
                binary=False,
                encoding=getpreferredencoding(),
            ) as stream:
                loaded_content = ordered_yaml_load(stream)
        except OSError as e:
            if e.errno == errno.ENOENT:
                loaded_content = None
            else:
                raise KubeconfigInaccessableError(
                    f"Can't open kubeconfig for reading: {e}"
                )
        except yaml.YAMLError as e:
            raise KubeconfigCorruptedError(
                f"YamlError while loading kubeconfig: {e}"
            )

        loaded_config = Kubeconfig(path, loaded_content)
        self._validator.validate_config(loaded_config)

        return loaded_config


class KubeconfigWriter:
    def __init__(self, localfs=None):
        self._localfs = localfs

    def write_kubeconfig(self, config):
        """
        Write config to disk.
        OK if the file doesn't exist.

        :param config: The kubeconfig to write
        :type config: Kubeconfig

        :raises KubeconfigInaccessableError: if the kubeconfig
        can't be opened for writing
        """
        fs = localfs_of(self)
        directory = os.path.dirname(config.path)

        try:
            # exist_ok=False keeps the EEXIST check below as it was.
            fs.makedirs(directory, exist_ok=False)
        except OSError as e:
            if e.errno != errno.EEXIST:
                raise KubeconfigInaccessableError(
                    f"Can't create directory for writing: {e}"
                )
        try:
            # In place (truncate and rewrite, through a symlink), 0600 at
            # creation, as compat_open("w+", access_permissions=0o600).
            with fs.open_write(
                fs.resolve(config.path, kind=PathKind.OUTPUT_FILE),
                binary=False,
                encoding=getpreferredencoding(),
                secret=True,
            ) as stream:
                ordered_yaml_dump(config.content, stream)
        except OSError as e:
            raise KubeconfigInaccessableError(
                f"Can't open kubeconfig for writing: {e}"
            )


class KubeconfigAppender:
    def insert_entry(self, config, key, new_entry):
        """
        Insert entry into the entries list at content[key]
        Overwrite an existing entry if they share the same name

        :param config: The kubeconfig to insert an entry into
        :type config: Kubeconfig
        """
        entries = self._setdefault_existing_entries(config, key)
        same_name_index = self._index_same_name(entries, new_entry)
        if same_name_index is None:
            entries.append(new_entry)
        else:
            entries[same_name_index] = new_entry
        return config

    def _setdefault_existing_entries(self, config, key):
        config.content[key] = config.content.get(key) or []
        entries = config.content[key]
        if not isinstance(entries, list):
            raise KubeconfigError(
                f"Tried to insert into {key}, "
                f"which is a {type(entries)} "
                f"not a {list}"
            )
        return entries

    def _index_same_name(self, entries, new_entry):
        if "name" in new_entry:
            name_to_search = new_entry["name"]
            for i, entry in enumerate(entries):
                if "name" in entry and entry["name"] == name_to_search:
                    return i
        return None

    def _make_context(self, cluster, user, alias=None):
        """Generate a context to associate cluster and user with a given alias."""
        return OrderedDict(
            [
                (
                    "context",
                    OrderedDict(
                        [("cluster", cluster["name"]), ("user", user["name"])]
                    ),
                ),
                ("name", alias or user["name"]),
            ]
        )

    def insert_cluster_user_pair(self, config, cluster, user, alias=None):
        """
        Insert the passed cluster entry and user entry,
        then make a context to associate them
        and set current-context to be the new context.
        Returns the new context

        :param config: the Kubeconfig to insert the pair into
        :type config: Kubeconfig

        :param cluster: the cluster entry
        :type cluster: OrderedDict

        :param user: the user entry
        :type user: OrderedDict

        :param alias: the alias for the context; defaults top user entry name
        :type context: str

        :return: The generated context
        :rtype: OrderedDict
        """
        context = self._make_context(cluster, user, alias=alias)
        self.insert_entry(config, "clusters", cluster)
        self.insert_entry(config, "users", user)
        self.insert_entry(config, "contexts", context)

        config.content["current-context"] = context["name"]

        return context
