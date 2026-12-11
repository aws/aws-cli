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
import configparser
import copy
import os
import re
import shlex

from . import SectionNotFoundError, warn_if_permissive


class OptionsNotRemovedError(Exception):
    """``ConfigFileWriter.remove_options`` can't remove every one of the
    names, so it wrote nothing. ``other_case`` has the names written in
    another case, such as ``AWS_ACCESS_KEY_ID``; ``left`` has the names
    the edit would leave. Both are empty when the section can't be edited
    as it's written."""

    def __init__(self, section_name, other_case=(), left=()):
        super().__init__(section_name, other_case, left)
        self.section_name = section_name
        self.other_case = other_case
        self.left = left


class ConfigFileWriter:
    SECTION_REGEX = re.compile(r'^\s*\[(?P<header>[^]]+)\]')
    _CONFIGPARSER_SECTION_REGEX = re.compile(r'\[(?P<header>.+)\]')
    _TYPED_SECTIONS = ('profile', 'sso-session', 'services')
    OPTION_REGEX = re.compile(
        r'(?P<option>[^:=][^:=]*)'
        r'\s*(?P<vi>[:=])\s*'
        r'(?P<value>.*)$'
    )  # fmt: skip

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

    def update_config(
        self,
        new_values,
        config_filename,
        check_permissions=False,
        remove_empty_section=False,
    ):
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

        :type remove_empty_section: bool
        :param remove_empty_section: If True, and the section has no
            options left after the update, remove its header too. Comments
            and blank lines stay where they are, and a comment after the
            header on its line stays as a line of its own.

        """
        section_name = new_values.pop('__section__', 'default')
        self._validate_new_values(section_name, new_values)
        is_new_file = not os.path.isfile(config_filename)
        if is_new_file:
            self._create_file(config_filename)
            contents = []
        else:
            with open(config_filename) as f:
                contents = f.readlines()
        section_found = self.find_section(contents, section_name) is not None
        lines = self.render_sections(contents, {section_name: new_values})
        if section_found and remove_empty_section:
            self.remove_section_if_empty(lines, section_name)
        rendered = ''.join(lines)
        if section_found:
            with open(config_filename, 'w') as f:
                f.write(rendered)
        else:
            # render_sections() only adds a new section at the end, so
            # append those lines and leave the rest of the file as it is.
            with open(config_filename, 'a') as f:
                f.write(rendered[len(''.join(contents)) :])
        if check_permissions and not is_new_file:
            warn_if_permissive(config_filename)

    def _validate_new_values(self, section_name, new_values):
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

    def render_sections(self, lines, edits):
        """Return ``lines`` with ``edits`` applied.

        ``lines`` is a list of the file's lines as ``readlines()`` returns
        them, and isn't changed. ``edits`` maps each section name to the
        values to write to it, in the form ``update_config`` takes,
        without ``__section__``. A section that isn't found is added at
        the end. Nothing is read from or written to disk. Raises
        ValueError for a name or value with a newline in it, as
        ``update_config`` does.
        """
        lines = list(lines)
        for section_name, new_values in edits.items():
            self._validate_new_values(section_name, new_values)
            # The helpers below consume the values as they write them.
            new_values = copy.deepcopy(new_values)
            try:
                self._update_section_contents(lines, section_name, new_values)
            except SectionNotFoundError:
                self._append_section(lines, section_name, new_values)
            # The helpers insert several lines as one string; split them
            # so the next edit, and the caller, see one line per item.
            lines = self._split_lines(''.join(lines))
        return lines

    def _split_lines(self, text):
        # Split only on "\n", as readlines() does on a file opened in
        # text mode, not on the other line breaks str.splitlines() uses.
        lines = [line + '\n' for line in text.split('\n')]
        lines[-1] = lines[-1][:-1]
        if not lines[-1]:
            lines.pop()
        return lines

    def remove_options(
        self,
        names,
        section_name,
        config_filename,
        check_permissions=False,
        remove_empty_section=False,
        check_only=False,
    ):
        """Remove the options ``names`` (lowercase) from ``section_name``
        of ``config_filename``: every one of them, or none.

        The edit is checked on the file's contents in memory before
        anything is written. It must edit the header a config parser reads
        as ``section_name``, find each name on a line of its own in
        lowercase, and leave none of them as the parser reads the result.
        Otherwise it raises ``OptionsNotRemovedError`` and writes nothing.
        With ``check_only`` it only checks. ``check_permissions`` and
        ``remove_empty_section`` are as for ``update_config``. Raises the
        ``OSError`` or ``UnicodeDecodeError`` of a file it can't read or
        write; it never creates one.
        """
        with open(config_filename) as f:
            contents = f.readlines()
        self._check_removable(contents, names, section_name)
        self._update_section_contents(
            contents, section_name, {name: None for name in names}
        )
        if remove_empty_section:
            self.remove_section_if_empty(contents, section_name)
        left = self._options_left(contents, names, section_name)
        if left:
            raise OptionsNotRemovedError(section_name, left=left)
        if check_only:
            return
        with open(config_filename, 'w') as f:
            f.write(''.join(contents))
        if check_permissions:
            warn_if_permissive(config_filename)

    def _check_removable(self, contents, names, section_name):
        # Raises OptionsNotRemovedError when the line edits of
        # _update_section_contents wouldn't remove ``names`` from the
        # section as a config parser reads it.
        start = self.find_section(contents, section_name)
        if start is None:
            raise OptionsNotRemovedError(section_name)
        line = contents[start]
        # The header as the parser reads it: up to the last ], so [dev]]
        # is 'dev]', where SECTION_REGEX stops at the first. And an
        # indented header, which the parser reads as a value's next line.
        # For example, for 'my dev' the writer also matches [my "dev"],
        # another section to the parser.
        header = configparser.RawConfigParser.SECTCRE.match(line.strip())
        if not line.startswith('[') or header.group('header') != section_name:
            raise OptionsNotRemovedError(section_name)
        own, nested, continued = [], [], []
        for line in contents[start + 1 :]:
            if self.SECTION_REGEX.search(line) is not None:
                if line[:1].isspace():
                    # The writer stops at an indented header, but the
                    # parser may read it as a value's next line, with
                    # options after it still in this section. For example,
                    # in
                    #   [dev]
                    #   foo = bar
                    #     [other]
                    #   aws_access_key_id = AKIAOLD
                    # the key is dev's, and the writer can't reach it.
                    raise OptionsNotRemovedError(section_name)
                break
            stripped = line.strip()
            if not stripped or stripped.startswith(('#', ';')):
                continue
            if line[:1].isspace() and own:
                # The parser reads an indented line as the value's next
                # line, and the edit blanks only the option's own line.
                continued.append(own[-1])
            option = self.OPTION_REGEX.search(line)
            if option is None:
                continue
            name = option.group('option')
            (nested if name[:1].isspace() else own).append(name.strip())
        other_case = tuple(
            name for name in own if name.lower() in names and name not in names
        )
        if other_case:
            # The parser matches names without case, the edit with it. For
            # example, AWS_ACCESS_KEY_ID = A would stay.
            raise OptionsNotRemovedError(section_name, other_case=other_case)
        if any(name in names for name in nested + continued):
            # A name on an indented line, such as
            #   s3 =
            #       aws_access_key_id = x
            # above the option's own line: the edit would blank that line
            # instead. Or a name whose value goes on to an indented line,
            # such as a wrapped token
            #   aws_session_token = IQoJb3JpZ2lu
            #     ZXIQoJb3JpZ2lu
            # where ZXIQoJb3JpZ2lu would stay.
            raise OptionsNotRemovedError(section_name)

    def _options_left(self, contents, names, section_name):
        # The names still in the section once ``contents`` is written, as
        # a config parser reads it, in case an edit missed one the checks
        # above didn't catch.
        parser = configparser.RawConfigParser()
        try:
            parser.read_string(''.join(contents))
        except configparser.Error:
            # Such contents would fail the next command that reads them.
            return tuple(names)
        if not parser.has_section(section_name):
            return ()
        return tuple(
            name for name in names if parser.has_option(section_name, name)
        )

    def _create_file(self, config_filename):
        # Create the file as well as the parent dir if needed.
        dirname = os.path.split(config_filename)[0]
        if not os.path.isdir(dirname):
            os.makedirs(dirname)
        with os.fdopen(
            os.open(config_filename, os.O_WRONLY | os.O_CREAT, 0o600), 'w'
        ):
            pass

    def _append_section(self, lines, section_name, new_values):
        if lines and not lines[-1].endswith('\n'):
            lines.append('\n')
        lines.append(f'[{section_name}]\n')
        self._insert_new_values(
            line_number=len(lines) - 1, contents=lines, new_values=new_values
        )

    def find_section(self, contents, section_name):
        """Return the index of the header line for ``section_name``.

        ``contents`` is a list of the file's lines. When several headers
        name the section, this is the one botocore reads. Returns None
        when the section isn't in ``contents``.
        """
        typed_section = self._split_typed_section(section_name)
        section_start = None
        for i in range(len(contents)):
            line = contents[i]
            if line.strip().startswith(('#', ';')):
                # This is a comment, so we can safely ignore this line.
                continue
            match = self.SECTION_REGEX.search(line)
            if match is None:
                continue
            if typed_section is None:
                if self._matches_section(match, section_name):
                    return i
            elif self._split_header(match, typed_section[0]) == typed_section:
                # When a file has more than one header for the same
                # profile, such as [profile "my dev"] and
                # [profile 'my dev'], botocore uses the last one, so
                # update that one.
                section_start = i
        return section_start

    def _update_section_contents(self, contents, section_name, new_values):
        # First, find the line where the section_name is defined.
        # This will be the value of i.
        new_values = new_values.copy()
        # ``contents`` is a list of file line contents.
        section_start_line_num = self.find_section(contents, section_name)
        if section_start_line_num is None:
            raise SectionNotFoundError(section_name)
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

    def remove_section_if_empty(self, contents, section_name):
        """In ``contents``, a list of the file's lines as edited, remove
        ``section_name``'s header if nothing but comments and blank lines
        is left under it. Comments and blank lines stay where they are,
        and a comment after the header on its line stays as a line of its
        own."""
        start = self.find_section(contents, section_name)
        for entry in contents[start + 1 :]:
            if self.SECTION_REGEX.search(entry) is not None:
                break
            # An entry is a line, a removed line ('') or inserted lines.
            for line in entry.splitlines():
                stripped = line.strip()
                if stripped and not stripped.startswith(('#', ';')):
                    return
        header = self.SECTION_REGEX.search(contents[start])
        rest = contents[start][header.end() :].strip()
        if rest.startswith(('#', ';')):
            # Keep a comment that follows the header on its line.
            contents[start] = f'{rest}\n'
        else:
            contents[start] = ''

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

    def _split_typed_section(self, section_name):
        # botocore splits the headers of typed sections with shlex, so
        # [profile "my dev"], [profile 'my dev'] and [profile my\ dev]
        # all name the profile "my dev". For a section name such as
        # "profile 'my dev'" from get_section_header(), compare the split
        # parts instead of the header text so any of those forms match.
        try:
            parts = shlex.split(section_name)
        except ValueError:
            return None
        if len(parts) != 2 or parts[0] not in self._TYPED_SECTIONS:
            return None
        # Only use the split parts when they name the same section as
        # the given text. "profile a\b" splits to "ab", a different
        # profile from the one named a\b, so it keeps the old matching.
        section_type, name = parts
        if section_name not in (
            f'{section_type} {name}',
            f'{section_type} {shlex.quote(name)}',
        ):
            return None
        return parts

    def _split_header(self, match, section_type):
        # Match only unindented headers, as before. Read the header the
        # way configparser does, up to the last "]" on the line, so that
        # [profile dev]x] is the profile "dev]x", not "dev".
        if not match.group(0).startswith('['):
            return None
        header = self._CONFIGPARSER_SECTION_REGEX.match(
            match.string.strip()
        ).group('header')
        # botocore only reads a header as a typed section if it starts
        # with the section type.
        if not header.startswith(section_type):
            return None
        try:
            return shlex.split(header)
        except ValueError:
            return None
