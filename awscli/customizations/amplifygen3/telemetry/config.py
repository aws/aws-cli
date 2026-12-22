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
import json
import os
import threading
import uuid
from typing import Optional

from awscli.customizations.amplifygen3 import _localfs
from awscli.telemetry import is_telemetry_disabled

# Tokens accepted for AWS_AMPLIFY_TELEMETRY. The variable is tri-state --
# disable, enable, or defer to the persisted config -- so it cannot go through
# botocore's ensure_boolean, which recognizes only 'true' and reports
# everything else, including '1' and an unset value, as False.
_FALSEY_VALUES = frozenset({'0', 'false', 'no', 'off'})
_TRUTHY_VALUES = frozenset({'1', 'true', 'yes', 'on'})


def _env_override(value: Optional[str]) -> Optional[bool]:
    """Resolve AWS_AMPLIFY_TELEMETRY to an explicit choice.

    Returns True or False for a recognized token, or None when the caller
    should defer to the persisted config: the variable is unset, empty, or
    holds something unrecognized. A typo is not an opt-out signal, so it
    leaves the configured value in charge rather than silently disabling.
    """
    if value is None:
        return None
    token = value.strip().lower()
    if token in _FALSEY_VALUES:
        return False
    if token in _TRUTHY_VALUES:
        return True
    return None


class TelemetryConfig:
    _instance: Optional['TelemetryConfig'] = None
    _lock: threading.Lock = threading.Lock()

    _ENV_VAR = 'AWS_AMPLIFY_TELEMETRY'
    _CONFIG_DIR = os.path.join('~', '.aws', 'amplify')
    _CONFIG_FILENAME = 'telemetry.json'

    def __init__(self):
        # Read-only on purpose. Callers construct this in order to ask
        # is_enabled(), and that includes users who have opted out, so
        # construction must not create telemetry.json or mint an
        # installation_id. Answering is_enabled() needs no writes; the file is
        # written on first use of installation_id, which only the emit path
        # reaches.
        self._config = self._read_config()
        self._file_existed = os.path.exists(self.config_path)

    @classmethod
    def get_instance(cls) -> 'TelemetryConfig':
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    @classmethod
    def _reset(cls):
        """Reset singleton for testing purposes."""
        with cls._lock:
            cls._instance = None

    def is_enabled(self) -> bool:
        """Whether telemetry may be collected for this invocation.

        Fails closed. If consent cannot be determined -- anything unexpected
        raising below -- the answer is no: collecting data because a check
        broke is worse than losing a metric. Note this is about failure, not
        absence: a user who has expressed no preference at all still gets the
        documented opt-in default from the config file.
        """
        try:
            # `is False` / `is True`, not truthiness: None means the variable
            # expressed no preference, which must fall through to the config
            # rather than read as an opt-out.
            override = _env_override(os.environ.get(self._ENV_VAR))
            if override is False:
                return False
            # Respect the CLI-wide telemetry opt-out
            # (AWS_CLI_SESSION_ID_DISABLED) too, so it silences Amplify
            # collection rather than leaving a loophole. Any opt-out wins,
            # so this is checked before the AWS_AMPLIFY_TELEMETRY=1 and
            # persisted-config enables below.
            if is_telemetry_disabled():
                return False
            if override is True:
                return True
            return self._config.get('telemetry_enabled', True)
        except Exception:
            return False

    @property
    def installation_id(self) -> str:
        """The persisted installation id, minted and stored on first use.

        Only the emit path reads this, after is_enabled() returned True, so a
        user who has opted out never has an identifier generated for them or
        written to disk. Deferring the write to here is also what keeps the
        file from contradicting an active opt-out: it is created only once
        telemetry is actually on.
        """
        existing = self._config.get('installation_id')
        if isinstance(existing, str) and existing:
            return existing
        new_id = str(uuid.uuid4())
        self._config['installation_id'] = new_id
        # Record the preference next to the id so the file a user discovers is
        # one they can edit. Safe to default to True here: this line is only
        # reached while telemetry is enabled.
        self._config.setdefault('telemetry_enabled', True)
        self._write_config(self.config_path, self._config)
        return new_id

    def initialize(self) -> bool:
        """Create telemetry.json on the first enabled run.

        Returns True only when this call created the file, which is the
        signal to show the one-time telemetry notice. Like installation_id,
        call this only after is_enabled() returned True. A failed write
        returns False, so an unwritable home directory does not repeat the
        notice on every command.
        """
        if self._file_existed:
            return False
        self.installation_id  # noqa: B018 -- mints the id and writes the file
        self._file_existed = os.path.exists(self.config_path)
        return self._file_existed

    def set_enabled(self, enabled: bool) -> None:
        """Persist the user's telemetry preference.

        Raises OSError when the file cannot be written, so an explicit
        enable/disable request never silently fails. Disabling does not mint
        an installation_id; one is created only once telemetry is used.
        """
        self._config['telemetry_enabled'] = enabled
        self._write_config_strict(self.config_path, self._config)
        self._file_existed = True

    def env_override(self) -> Optional[bool]:
        """Return the explicit choice set by environment variables, if any.

        False when AWS_AMPLIFY_TELEMETRY or the CLI-wide opt-out disables
        telemetry, True when AWS_AMPLIFY_TELEMETRY enables it, otherwise
        None (the persisted preference decides).
        """
        override = _env_override(os.environ.get(self._ENV_VAR))
        if override is False or is_telemetry_disabled():
            return False
        return override

    @property
    def config_path(self) -> str:
        return os.path.expanduser(
            os.path.join(self._CONFIG_DIR, self._CONFIG_FILENAME)
        )

    def _read_config(self) -> dict:
        """The persisted config, or an empty dict when there is none to read.

        Missing, unreadable, corrupt and non-object files are all reported the
        same way -- no recorded preference -- so is_enabled() applies the
        default and nothing is rewritten unless telemetry turns out to be on.
        """
        # No session reaches the telemetry singleton, so this reads through
        # the default file-system policy.
        try:
            with _localfs.open_read(
                _localfs.localfs(),
                self.config_path,
                binary=False,
                encoding='utf-8',
            ) as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError, ValueError, TypeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write_config(self, path: str, data: dict) -> None:
        try:
            self._write_config_strict(path, data)
        except OSError:
            pass

    def _write_config_strict(self, path: str, data: dict) -> None:
        directory = os.path.dirname(path)
        fs = _localfs.localfs()
        fs.makedirs(directory)
        # telemetry.json holds only a random installation_id and an
        # enabled flag -- no secrets -- so create it with an explicit,
        # non-restrictive mode (like ~/.aws/config) rather than relying
        # on the ambient umask. os.open still honors a stricter umask.
        with _localfs.open_write(
            fs, path, binary=False, encoding='utf-8', atomic=False, mode=0o644
        ) as f:
            json.dump(data, f, indent=2)
