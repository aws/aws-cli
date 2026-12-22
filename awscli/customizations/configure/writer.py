# Copyright 2016 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import re

from . import SectionNotFoundError, warn_if_permissive


class ConfigFileWriter:
    SECTION_REGEX = re.compile(r'^\s*\[(?P<header>[^]]+)\]')
    OPTION_REGEX = re.compile(
        r'(?P<option>[^:=][^:=]*)'
        r'\s*(?P<vi>[:=])\s*'
        r'(?P<value>.*)$'
    )  # fmt: skip

    def __init__(self, localfs=None, session=None):
        # Callers pass a LocalFS or the session to look one up from; with
        # neither, the default policy applies. The lookup waits for the
        # first file access, because commands build a writer up front
        # whether or not they write.
        self._localfs = localfs
        self._session = session

    @property
    def _fs(self):
        # getattr: subclasses written before __init__ existed may not
        # call it.
        if getattr(self, '_localfs', None) is None:
            # Imported here: sso and login import this module on every
            # command.
            from awscli.localfs import get_localfs

            self._localfs = get_localfs(getattr(self, '_session', None))
        return self._localfs

    def _validate_no_newlines_or_carriage_returns(
        self,
        value,
        label='value',
        msg_override=None,
    ):
        if isinstance(value, str) and ('\n' in value or '\r' in value):
            err_msg = msg_override if msg_override is not None else (
                f"Invalid {label}: newline "
                f"characters and carriage returns are not allowed: {value!r}"
            )
            raise ValueError(err_msg)

    def update_config(self, new_values, config_filename, check_permissions=False):
        """Update config file with new values.

        This method will update a section in a config file with
        new key value pairs.

        This method provides a few conveniences:

        * If the ``config_filename`` does not exist, it will
          be created.  Any parent directories will also be created
          if necessary.
        * If the section to update does not exist, it will be created.
        * Any existing lines that are specified by ``new_values``
          **will not be touched**.  This ensures that commented out
          values are left unaltered.

        :type new_values: dict
        :param new_values: The values to update.  There is a special
            key ``__section__``, that specifies what section in the INI
            file to update.  If this key is not present, then the
            ``default`` section will be updated with the new values.

        :type config_filename: str
        :param config_filename: The config filename where values will be
            written.

        :type check_permissions: bool
        :param check_permissions: If True, warn if the file has
            permissions more permissive than 0o600.

        """
        section_name = new_values.pop('__section__', 'default')
        self._validate_no_newlines_or_carriage_returns(
            section_name,
            'section name'
        )
        for k, v in new_values.items():
            self._validate_no_newlines_or_carriage_returns(k, 'key')
            if not isinstance(v, dict):
                # Override error msg to prevent
                # leaking sensitive config values to stderr.
                self._validate_no_newlines_or_carriage_returns(
                    v,
                    'value',
                    msg_override=(
                        f"Invalid value for key {k}: "
                        f"newline characters and carriage "
                        f"returns are not allowed."
                    )
                )
            else:
                for sk, sv in v.items():
                    # Override error msg to prevent
                    # leaking sensitive config values to stderr.
                    self._validate_no_newlines_or_carriage_returns(sk, 'key')
                    self._validate_no_newlines_or_carriage_returns(
                        sv,
                        'value',
                        msg_override=(
                            f"Invalid value for key {k}: "
                            f"newline characters and carriage "
                            f"returns are not allowed."
                        )
                    )
        fs = self._fs
        # Opened as given (not normalized to an absolute path), so the
        # file and the error messages are the same as with open().
        from awscli.localfs import PathKind

        config_path = fs.resolve(config_filename, kind=PathKind.OUTPUT_FILE)
        if not fs.is_file(config_path):
            self._create_file(config_path)
            self._write_new_section(section_name, new_values, config_path)
            return
        with fs.open_read(
            config_path, binary=False
        ) as f:
            contents = f.readlines()
        # We can only update a single section at a time so we first need
        # to find the section in question
        try:
            self._update_section_contents(contents, section_name, new_values)
            # In-place truncate and rewrite (not atomic), through a
            # symlinked config file.
            # open_write resolves a symlink itself; errors name the path
            # given, as open() did.
            with fs.open_write(
                config_path,
                binary=False,
            ) as f:
                f.write(''.join(contents))
        except SectionNotFoundError:
            self._write_new_section(section_name, new_values, config_path)
        if check_permissions:
            warn_if_permissive(config_filename)

    def _create_file(self, config_filename):
        # Create the file as well as the parent dir if needed.
        fs = self._fs
        dirname = os.path.split(os.fspath(config_filename))[0]
        # The parent of the path as given (not of a symlink's target) is
        # created, with the default mode, so open_write(create_parents=)
        # is not used here.
        if not fs.is_dir(dirname):
            # A bare relative file name fails here, as before.
            fs.makedirs(dirname, exist_ok=False)
        # O_WRONLY|O_CREAT, 0600 at creation, no truncation.
        with fs.open_write(
            config_filename, mode=0o600, truncate=False
        ):
            pass

    def _check_file_needs_newline(self, filename):
        # check if the last byte is a newline
        with self._fs.open_read(filename) as f:
            # check if the file is empty
            f.seek(0, os.SEEK_END)
            if not f.tell():
                return False
            f.seek(-1, os.SEEK_END)
            last = f.read()
            return last != b'\n'

    def _write_new_section(self, section_name, new_values, config_filename):
        needs_newline = self._check_file_needs_newline(config_filename)
        with self._fs.open_write(
            config_filename,
            binary=False,
            append=True,
        ) as f:
            if needs_newline:
                f.write('\n')
            f.write(f'[{section_name}]\n')
            contents = []
            self._insert_new_values(
                line_number=0, contents=contents, new_values=new_values
            )
            f.write(''.join(contents))

    def _find_section_start(self, contents, section_name):
        for i in range(len(contents)):
            line = contents[i]
            if line.strip().startswith(('#', ';')):
                # This is a comment, so we can safely ignore this line.
                continue
            match = self.SECTION_REGEX.search(line)
            if match is not None and self._matches_section(
                match, section_name
            ):
                return i
        raise SectionNotFoundError(section_name)

    def _update_section_contents(self, contents, section_name, new_values):
        # First, find the line where the section_name is defined.
        # This will be the value of i.
        new_values = new_values.copy()
        # ``contents`` is a list of file line contents.
        section_start_line_num = self._find_section_start(
            contents, section_name
        )
        # If we get here, then we've found the section.  We now need
        # to figure out if we're updating a value or adding a new value.
        # There's 2 cases.  Either we're setting a normal scalar value
        # of, we're setting a nested value.
        last_matching_line = section_start_line_num
        j = last_matching_line + 1
        while j < len(contents):
            line = contents[j]
            if self.SECTION_REGEX.search(line) is not None:
                # We've hit a new section which means the config key is
                # not in the section.  We need to add it here.
                self._insert_new_values(
                    line_number=last_matching_line,
                    contents=contents,
                    new_values=new_values,
                )
                return
            match = self.OPTION_REGEX.search(line)
            if match is not None:
                last_matching_line = j
                key_name = match.group(1).strip()
                if key_name in new_values:
                    # We've found the line that defines the option name.
                    # if the value is not a dict, then we can write the line
                    # out now.
                    if not isinstance(new_values[key_name], dict):
                        option_value = new_values[key_name]
                        if option_value is None:
                            # Remove the line by replacing with empty string
                            contents[j] = ''
                        else:
                            new_line = f'{key_name} = {option_value}\n'
                            contents[j] = new_line
                        del new_values[key_name]
                    else:
                        j = self._update_subattributes(
                            j,
                            contents,
                            new_values[key_name],
                            len(match.group(1)) - len(match.group(1).lstrip()),
                        )
                        return
            j += 1

        if new_values:
            if not contents[-1].endswith('\n'):
                contents.append('\n')
            self._insert_new_values(
                line_number=last_matching_line + 1,
                contents=contents,
                new_values=new_values,
            )

    def _update_subattributes(self, index, contents, values, starting_indent):
        index += 1
        for i in range(index, len(contents)):
            line = contents[i]
            match = self.OPTION_REGEX.search(line)
            if match is not None:
                current_indent = len(match.group(1)) - len(
                    match.group(1).lstrip()
                )
                key_name = match.group(1).strip()
                if key_name in values:
                    option_value = values[key_name]
                    new_line = (
                        f"{' ' * current_indent}{key_name} = {option_value}\n"
                    )
                    contents[i] = new_line
                    del values[key_name]
            if (
                starting_indent == current_indent
                or self.SECTION_REGEX.search(line) is not None
            ):
                # We've arrived at the starting indent level so we can just
                # write out all the values now.
                self._insert_new_values(i - 1, contents, values, '    ')
                break
        else:
            if starting_indent != current_indent:
                # The option is the last option in the file
                self._insert_new_values(i, contents, values, '    ')
        return i

    def _insert_new_values(self, line_number, contents, new_values, indent=''):
        new_contents = []
        for key, value in list(new_values.items()):
            if isinstance(value, dict):
                subindent = indent + '    '
                new_contents.append(f'{indent}{key} =\n')
                for subkey, subval in list(value.items()):
                    new_contents.append(f'{subindent}{subkey} = {subval}\n')
            elif value is not None:
                new_contents.append(f'{indent}{key} = {value}\n')
            del new_values[key]
        if new_contents:
            contents.insert(line_number + 1, ''.join(new_contents))

    def _matches_section(self, match, section_name):
        parts = section_name.split(' ')
        unquoted_match = match.group(0) == f'[{section_name}]'
        if len(parts) > 1:
            quoted_match = (
                match.group(0) == f'[{parts[0]} "{" ".join(parts[1:])}"]'
            )
            return unquoted_match or quoted_match
        return unquoted_match
