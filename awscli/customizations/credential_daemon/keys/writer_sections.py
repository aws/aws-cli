# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What aws configure's file writer would edit in a profile's section."""

import configparser
from dataclasses import dataclass

from awscli.customizations.configure import SectionNotFoundError
from awscli.customizations.configure.writer import ConfigFileWriter


@dataclass(frozen=True)
class WrittenSection:
    """The key names in a section as written: ``names`` on lines of their
    own, ``nested`` on indented lines, such as ``region`` under ``s3 =``,
    or a value's continuation line, and ``continued``, the ``names`` whose
    value goes on to an indented line."""

    names: tuple
    nested: tuple = ()
    continued: tuple = ()

    def leaves(self, names):
        """Whether removing ``names`` (lowercase) with the writer would
        leave one of them, or edit another line: a name written in another
        case, such as ``AWS_ACCESS_KEY_ID``, which the session reads as the
        same key but the writer doesn't match, a name on an indented line,
        which the writer edits instead of the key's own line, or a name
        whose value goes on to an indented line, which the writer leaves
        behind."""
        return (
            bool(self.not_lowercase(names))
            or any(name in names for name in self.nested)
            or any(name in names for name in self.continued)
        )

    def not_lowercase(self, names):
        """The names on lines of their own that are one of ``names`` in
        another case, as written."""
        return tuple(
            name
            for name in self.names
            if name.lower() in names and name not in names
        )


def section_as_written(path, section, writer=None):
    """The ``WrittenSection`` for ``section`` of the file at ``path``, when
    ``writer`` (a ``ConfigFileWriter``) edits the header the session read
    for that section; None when it would edit another header or none.
    Raises the ``OSError`` or ``UnicodeDecodeError`` of a file it can't
    read."""
    # ConfigFileWriter has no public way to say which header it edits, so
    # this is the one place that calls its _find_section_start (and reads
    # its SECTION_REGEX and OPTION_REGEX). It edits the first header it
    # matches, and matches some the session reads as another section, or
    # misses some it reads. For example, for profile 'my dev' it matches
    # [my "dev"], a different profile in ~/.aws/credentials; for profile
    # dev it matches [dev]], which the session reads as profile 'dev]';
    # and it misses an indented [dev].
    writer = writer or ConfigFileWriter()
    with open(path) as f:
        contents = f.readlines()
    try:
        start = writer._find_section_start(contents, section)
    except SectionNotFoundError:
        return None
    line = contents[start]
    # The header as the session's parser reads it: up to the last ], so
    # [dev]] is 'dev]', where the writer's pattern stops at the first.
    header = configparser.RawConfigParser.SECTCRE.match(line.strip())
    if not line.startswith('[') or header.group('header') != section:
        return None
    names, nested, continued = [], [], []
    for line in contents[start + 1 :]:
        if writer.SECTION_REGEX.search(line) is not None:
            if line[:1].isspace():
                # The writer stops at an indented header, but the session
                # may read it as a value's next line, with keys after it
                # still in this section. For example, in
                #   [dev]
                #   foo = bar
                #     [other]
                #   aws_access_key_id = AKIAOLD
                # the key is dev's, and the writer can't reach it.
                return None
            break
        if not line.strip() or line.strip().startswith(('#', ';')):
            continue
        if line[:1].isspace() and names and names[-1] not in continued:
            # The session reads an indented line as the value's next line,
            # and the writer removes only the key's own line. For example,
            # a wrapped token
            #   aws_session_token = IQoJb3JpZ2lu
            #     ZXIQoJb3JpZ2lu
            # would leave ZXIQoJb3JpZ2lu behind.
            continued.append(names[-1])
        option = writer.OPTION_REGEX.search(line)
        if option is None:
            continue
        name = option.group('option')
        (nested if name[:1].isspace() else names).append(name.strip())
    return WrittenSection(tuple(names), tuple(nested), tuple(continued))
