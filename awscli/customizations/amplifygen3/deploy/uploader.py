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
import base64
import functools
import hashlib
import io
import os
import posixpath
import re
import shutil
import zipfile

from awscli.customizations.amplifygen3 import _localfs
from awscli.customizations.amplifygen3.email_templates import TEMPLATES_DIRNAME
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.migration_core import MIGRATIONS_DIR
from awscli.localfs import PolicyViolation, get_localfs

#: Most symlinks listed under one heading of :func:`format_symlink_notice`.
#: The rest are summarised as a count so a tree with many links cannot
#: flood the terminal.
SYMLINK_NOTICE_LIMIT = 20

#: The archive name the service reads the app config from (under
#: ``--filter``'s directory for a monorepo app), whatever ``--config`` named
#: the local file.
CONFIG_ARCNAME = 'amplify.jsonc'


class SymlinkReport:
    """File symlinks that needed a decision while building one archive.

    Each list holds ``(rel_path, target)`` pairs in walk order, where
    *rel_path* is the link's forward-slash path in the archive and
    *target* is what is shown to the user:

    * ``skipped_outside`` -- the link resolves to a file outside the upload
      root and ``follow_symlinks`` was off, so the link was left out.
      *target* is the resolved absolute path.
    * ``followed_outside`` -- the same kind of link with ``follow_symlinks``
      on, so the target's contents were uploaded under the link's name.
      *target* is the resolved absolute path.
    * ``skipped_broken`` -- the target is missing or is not a regular file
      (a directory, a device, a loop). Left out whether or not
      ``follow_symlinks`` is on, because there is nothing to upload.
      *target* is the link text as written.
    * ``skipped_excluded`` -- the target is a file inside the upload root
      that the upload itself leaves out (``.git``, a source upload's
      ``node_modules`` or build output directory, or an ignore pattern).
      Left out whether or not ``follow_symlinks`` is on, so a link cannot
      publish a file the exclusion rules keep back. *target* is the
      target's path relative to the upload root.

    * ``skipped_directories`` -- a link to a directory outside the upload
      root, or to a directory that contains the link. Left out whether or
      not ``follow_symlinks`` is on. *target* is the resolved absolute path
      for an outside directory, and the path relative to the upload root
      for one that contains the link.

    A link to a directory that the upload excludes is recorded in
    ``skipped_excluded``, with the directory as *target*.

    A link that resolves to a file the upload includes is not recorded: it
    is uploaded as the file it points at. Nor is a link to a directory
    inside the upload root: it is uploaded as a copy of that directory.

    ``outside_ignore_rules`` holds the *rel_path* of each link met in a
    folder added outside the ignore rules (a prebuilt upload's migrations
    folder). An ignore file cannot silence a warning about such a link.
    """

    def __init__(self, root_dir='.'):
        self.root_dir = root_dir
        self.skipped_outside = []
        self.followed_outside = []
        self.skipped_broken = []
        self.skipped_excluded = []
        self.skipped_directories = []
        self.outside_ignore_rules = set()


def format_symlink_notice(report):
    """Render *report* as the stderr text printed after an upload.

    Returns an empty string when nothing was skipped or followed. The
    warning for skipped outside links names both ways forward on purpose:
    ``.amplifyignore`` to drop the link knowingly, ``--follow-symlinks``
    to publish its target knowingly, and what the second one costs.
    """
    if report.root_dir in ('', '.'):
        ignore_file = '.amplifyignore'
    else:
        ignore_file = f'.amplifyignore in {report.root_dir}'
    blocks = []
    outside = report.skipped_outside
    if outside:
        one = len(outside) == 1
        blocks.append(
            _symlink_block(
                'Warning: skipped {n} that '
                + ('points' if one else 'point')
                + ' outside the upload directory:',
                outside,
            )
            + ('Its target' if one else 'Their targets')
            + ' would be published at your deployment URL. To upload '
            + ('it' if one else 'them')
            + ' anyway, rerun with --follow-symlinks. '
            + _silence_hint(report, outside, ignore_file)
        )
    directories = report.skipped_directories
    if directories:
        one = len(directories) == 1
        blocks.append(
            _symlink_block(
                'Warning: skipped {n} to '
                + ('a directory' if one else 'directories')
                + ' that cannot be uploaded:',
                directories,
            )
            + 'A link to a directory is uploaded only when the directory is '
            + 'inside the upload directory and does not contain the link. '
            + '--follow-symlinks applies only to links to files. '
            + _silence_hint(report, directories, ignore_file)
        )
    excluded = report.skipped_excluded
    if excluded:
        one = len(excluded) == 1
        blocks.append(
            _symlink_block(
                'Warning: skipped {n} that '
                + ('points' if one else 'point')
                + ' to a file or directory excluded from the upload:',
                excluded,
            )
            + 'A link cannot upload what .gitignore, .amplifyignore or a '
            + 'built-in rule (such as .git or node_modules) excludes. '
            + _silence_hint(report, excluded, ignore_file)
        )
    broken = report.skipped_broken
    if broken:
        one = len(broken) == 1
        blocks.append(
            _symlink_block(
                'Warning: skipped {n} whose '
                + ('target is' if one else 'targets are')
                + ' missing or not a regular file:',
                broken,
            )
            + _silence_hint(report, broken, ignore_file)
        )
    followed = report.followed_outside
    if followed:
        blocks.append(
            _symlink_block(
                'Uploaded {n} that '
                + ('points' if len(followed) == 1 else 'point')
                + ' outside the upload directory (--follow-symlinks):',
                followed,
            )
        )
    return ''.join(blocks)


def _silence_hint(report, entries, ignore_file):
    """The sentence telling the user how to silence a warning about *entries*.

    An ignore file silences a link the walk met. A link in a folder added
    outside the ignore rules (:attr:`SymlinkReport.outside_ignore_rules`)
    is replaced with the real file instead: removing a migration the
    backend has applied would fail every later deploy.
    """
    one = len(entries) == 1
    fixed = sum(
        1 for rel_path, _ in entries if rel_path in report.outside_ignore_rules
    )
    if not fixed:
        return f'To silence this warning, add {"it" if one else "them"} to {ignore_file}.\n'
    if fixed == len(entries):
        return (
            'To silence this warning, replace '
            + ('it with the real file' if one else 'them with the real files')
            + '.\n'
        )
    return (
        'To silence this warning, add the links from the build output to '
        f'{ignore_file}, and replace the others with the real files.\n'
    )


def _symlink_block(heading, entries):
    """*heading* plus up to :data:`SYMLINK_NOTICE_LIMIT` entry lines.

    ``{n}`` in *heading* is replaced with "1 symlink" or "N symlinks".
    """
    count = len(entries)
    noun = '1 symlink' if count == 1 else f'{count} symlinks'
    lines = [heading.format(n=noun)]
    for rel_path, target in entries[:SYMLINK_NOTICE_LIMIT]:
        lines.append(f'  {rel_path} -> {target}')
    if count > SYMLINK_NOTICE_LIMIT:
        lines.append(f'  ... and {count - SYMLINK_NOTICE_LIMIT} more')
    return '\n'.join(lines) + '\n'


#: ``st_reparse_tag`` of a Windows directory junction. The ``stat`` module
#: defines it only on Windows.
_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003


# LOCALFS-GAP: LocalFS has no public "is this a link or a junction" query.
# LocalFS.is_link misses junctions, and the private junction check used by
# link_decision relies on os.path.isjunction (Python 3.12+) without the
# st_reparse_tag fallback below. Proposed:
# LocalFS.is_link(path, junctions=True).
def _is_link_or_junction(path):
    """True if *path* is a symlink or a Windows directory junction.

    ``os.path.islink`` is False for a junction, and ``os.walk`` enters one
    as if it were a folder. Junctions need no special rights to create, and
    tools such as pnpm and Nitro create them on Windows, so they are checked
    like links: otherwise a junction could upload a folder outside the
    upload directory, or one the upload excludes.
    """
    if os.path.islink(path):
        return True
    isjunction = getattr(os.path, 'isjunction', None)
    if isjunction is not None:
        return isjunction(path)
    try:
        tag = getattr(os.lstat(path), 'st_reparse_tag', 0)
    except OSError:
        return False
    return tag == _IO_REPARSE_TAG_MOUNT_POINT


def _is_under_any(rel_path, dir_paths):
    """True if forward-slash *rel_path* is one of *dir_paths* or under one."""
    return any(
        rel_path == dir_path or rel_path.startswith(f'{dir_path}/')
        for dir_path in dir_paths
    )


#: What an ignore pattern git would never match compiles to.
_NEVER_MATCHES = re.compile('(?!)')


@functools.lru_cache(maxsize=4096)
def _ignore_pattern_regex(pattern, whole_path):
    """Compile one ignore-file *pattern* the way git matches it.

    *whole_path* is True when the pattern is matched against the path
    below the ignore file's directory (a pattern with a '/'), and False
    when it is matched against a single name. Following git:
      * ``*`` and ``?`` never match '/', and ``[...]`` never matches '/'
      * in a whole-path pattern, two or more stars between slashes (or at
        either end) match any number of directories: ``**/x``, ``a/**/b``,
        ``a/**``; any other run of stars is an ordinary ``*``
      * a backslash makes the next character literal (``\\!``, ``\\#``);
        a pattern ending in a lone backslash, or with an unclosed ``[``,
        never matches

    The case rule is the one :mod:`fnmatch` used here before:
    case-insensitive where ``os.path.normcase`` folds case (Windows).
    """
    out = []
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == '*':
            j = i
            while j < n and pattern[j] == '*':
                j += 1
            starts_segment = i == 0 or pattern[i - 1] == '/'
            ends_segment = j == n or pattern[j] == '/'
            if whole_path and j - i >= 2 and starts_segment and ends_segment:
                if j == n:
                    out.append('.*')
                else:
                    # '**/' also matches no directory at all.
                    out.append('(?:.*/)?')
                    j += 1
            else:
                out.append('[^/]*')
            i = j
        elif c == '?':
            out.append('[^/]')
            i += 1
        elif c == '[':
            char_class, end = _ignore_class_regex(pattern, i)
            if char_class is None:
                return _NEVER_MATCHES
            out.append(char_class)
            i = end
        elif c == '\\':
            if i + 1 == n:
                return _NEVER_MATCHES
            out.append(re.escape(pattern[i + 1]))
            i += 2
        else:
            out.append(re.escape(c))
            i += 1
    flags = re.DOTALL
    if os.path.normcase('A') == 'a':
        flags |= re.IGNORECASE
    return re.compile(''.join(out), flags)


def _ignore_class_regex(pattern, start):
    """Translate the ``[...]`` at *pattern[start]* for :func:`_ignore_pattern_regex`.

    Returns ``(regex, index after the closing ']')``, or ``(None, start)``
    when the bracket is never closed. A leading ``!`` or ``^`` negates the
    class, a ``]`` right after the opening (and after the negation) is a
    member, a backslash escapes a member, and ``a-z`` is a range. As in
    git, a reversed range such as ``z-a`` matches only its first character
    (it never reaches :func:`re.compile`, which would reject it).
    """
    n = len(pattern)
    i = start + 1
    negated = i < n and pattern[i] in '!^'
    if negated:
        i += 1
    members = []
    first = True
    while i < n and (pattern[i] != ']' or first):
        first = False
        if pattern[i] == '\\':
            i += 1
            if i == n:
                break
        low = high = pattern[i]
        i += 1
        if i + 1 < n and pattern[i] == '-' and pattern[i + 1] != ']':
            i += 1
            if pattern[i] == '\\':
                i += 1
                if i == n:
                    break
            high = pattern[i]
            i += 1
        if high > low:
            members.append(f'{re.escape(low)}-{re.escape(high)}')
        else:
            members.append(re.escape(low))
    if i >= n:
        return None, start
    body = ''.join(members)
    if negated:
        return f'[^/{body}]', i + 1
    return f'(?!/)[{body}]', i + 1


class SourceUploader:
    """Handles archiving and uploading deployment sources to AmplifyGen3.

    Supports three upload modes:
      - upload_source: archive the current working directory (respecting
        .gitignore/.amplifyignore, and dropping the build output directory)
      - upload_output_dir: zip a pre-built output directory, optionally including amplify.jsonc
        and the project's migrations folder
      - upload_zip: upload an existing archive file directly

    Exclusion is driven by gitignore-dialect patterns read from BOTH
    ``.gitignore`` and ``.amplifyignore``. ``.amplifyignore`` is
    AmplifyGen3's own payload-shaping file: the same syntax as
    ``.gitignore`` (familiar from
    ``.dockerignore`` / ``.vercelignore``), applied on top of it to decide
    what ships in the upload rather than what is under version control.

    Both files are read at EVERY directory level, not just the upload root,
    the same way git resolves nested ``.gitignore`` files: a root-level file
    applies everywhere, a package-level file applies only within its own
    subtree. The dialect is git's (see :meth:`_matches_gitignore`):
      * a '/' at the start or in the middle anchors the pattern to that
        file's own directory (e.g. '/dist' matches dist/ beside the ignore
        file only); a pattern without one matches a name at any depth
      * trailing '/' restricts the pattern to directory entries
      * a leading '!' re-includes what an earlier pattern excluded; the
        last matching pattern wins, with deeper files after shallower ones
      * .amplifyignore has the last word: the .gitignore files decide
        first, and an .amplifyignore pattern that matches (from any
        directory) overrides them, so a '!' written for git cannot undo a
        deploy exclusion, while a '!' in .amplifyignore can upload a
        gitignored path
      * a path inside an excluded directory stays excluded, whatever
        ``!`` says, because the walk never enters that directory

    Symlinks are checked after the ignore rules, so an ignored link is
    never inspected or reported. A file symlink is uploaded as the file it
    resolves to only when the upload includes that file itself, or when
    the file is outside the upload root and ``follow_symlinks`` is on.
    Otherwise it is left out and recorded in :attr:`symlinks` (see
    :class:`SymlinkReport`). Without this check, a committed link such as
    ``public/creds -> ~/.aws/credentials`` or ``public/cfg -> ../.git/config``
    would publish the target at the deployment URL.

    A link to a directory (a symlink, or a junction on Windows) inside the
    upload root is uploaded as a copy of that directory, under the link's
    name: build output relies on these (Nitro links ``node_modules/<pkg>``
    to ``node_modules/.nitro/<pkg>@<v>`` when it traces two versions of a
    package). The walk enters the link and applies the ignore rules there
    as usual, and keeps a file only if it also keeps that file at its real
    path, so a link cannot carry out what the exclusion rules drop. A link
    to a directory outside the upload root, or to one that contains the
    link, is left out whatever ``follow_symlinks`` says.
    """

    ALWAYS_EXCLUDED = {'.git'}

    #: Directories that are unconditionally dropped from a source-code
    #: upload, at any nesting depth. Dependencies are reinstalled by the
    #: server-side build from the lock file / manifest, so shipping them is
    #: always wasted bytes -- and a local ``node_modules`` can carry
    #: platform-specific native binaries that break a Linux build. This is
    #: deliberately not configurable: it is enforced regardless of any
    #: ``.gitignore``/``.amplifyignore`` rules, so a missing or negated entry
    #: cannot opt a source deploy back in.
    #:
    #: Only applies to source uploads. A pre-built artifact
    #: (``--prebuilt``) is the inverse case -- see
    #: :attr:`PREBUILT_ALWAYS_INCLUDED`.
    SOURCE_ALWAYS_EXCLUDED = {'node_modules'}

    #: Directories that are unconditionally *kept* in a pre-built artifact
    #: upload (``--prebuilt``), at any nesting depth. A pre-built artifact
    #: skips the server-side build entirely, so nothing reinstalls
    #: dependencies on the other side: whatever ``node_modules`` the
    #: artifact needs at runtime has to travel with it. Dropping the
    #: directory produces a deployment that fails at runtime with missing
    #: module errors.
    #:
    #: This overrides both ``.gitignore`` and ``.amplifyignore``, which is the
    #: point -- ``node_modules`` is in essentially every project's
    #: ``.gitignore``, and an ``.amplifyignore`` entry that is correct for a
    #: source deploy would otherwise silently break the prebuilt one.
    #: ``.git`` is still excluded; :attr:`ALWAYS_EXCLUDED` takes precedence.
    PREBUILT_ALWAYS_INCLUDED = {'node_modules'}

    #: Build output directory names that are NOT auto-excluded from a source
    #: upload, even when configured as ``deploy.output_directory``.
    #:
    #: ``public`` is reported by two frameworks in
    #: ``framework.OUTPUT_DIRECTORIES`` and means different things to each.
    #: Gatsby generates ``public/`` outright, so dropping it is correct. The
    #: classic Rollup Svelte template instead treats ``public/`` as the
    #: served root and *mixes* committed source into it -- ``index.html`` and
    #: ``global.css`` are hand-authored, only ``public/build/`` is generated
    #: -- so dropping it takes the entry point with it. Remix v1 is the same
    #: shape (generated ``public/build``, committed assets beside it).
    #:
    #: The framework is not always knowable here either: a hand-written
    #: ``deploy`` block carries an ``output_directory`` and no framework.
    #:
    #: The costs are asymmetric, so the ambiguous name is left in: keeping a
    #: Gatsby ``public/`` only wastes bytes, while dropping a Svelte one
    #: uploads a deployment with no ``index.html``.
    AMBIGUOUS_OUTPUT_DIRECTORIES = frozenset({'public'})

    def __init__(self, api_client, follow_symlinks=False, localfs=None):
        self._api = api_client
        self._follow_symlinks = follow_symlinks
        self._fs = localfs if localfs is not None else get_localfs(None)
        #: The :class:`SymlinkReport` of the most recent archive. Read it
        #: after an upload to tell the user which links were skipped or
        #: followed.
        self.symlinks = SymlinkReport()
        #: ``(archive name, path read)`` of every file the most recent
        #: archive holds, in the order written. Read it after an upload to
        #: look at exactly what was uploaded.
        self.archived = []

    @classmethod
    def resolve_excluded_output_dir(cls, output_directory):
        """Normalise *output_directory* into the set of upload-root-relative
        paths to drop from a source upload. Empty set means "keep it".

        *output_directory* is expected to already be relative to the upload
        root (the caller joins on the config file's folder; see
        :meth:`DeployCommand._source_upload_output_dir`). Unlike
        :attr:`SOURCE_ALWAYS_EXCLUDED` these are matched as whole anchored
        paths, not as a bare directory name at any depth, because a
        configured output directory can be nested (``web/dist``,
        ``docs/.vitepress/dist``) and because a *source* directory that
        merely shares the name deeper in the tree must not be caught.

        Returns an empty set for a falsy value, for a path that normalises
        to the upload root itself (which would exclude everything), for one
        that escapes the root, and for :attr:`AMBIGUOUS_OUTPUT_DIRECTORIES`.
        """
        if not output_directory:
            return frozenset()
        rel = posixpath.normpath(
            output_directory.replace(os.sep, '/').strip('/')
        )
        if rel in ('', '.') or rel == '..' or rel.startswith('../'):
            return frozenset()
        if posixpath.basename(rel) in cls.AMBIGUOUS_OUTPUT_DIRECTORIES:
            return frozenset()
        return frozenset({rel})

    def upload_source(
        self,
        output_directory=None,
        config_path=None,
        config_arcname=CONFIG_ARCNAME,
        email_templates_dir=None,
    ):
        """Archive cwd (respecting .gitignore and .amplifyignore) and upload. Returns upload_id.

        *output_directory* is the build output directory relative to the
        upload root, dropped from the archive when given: a source deploy is
        rebuilt server-side, so stale local build output is pure waste (and
        is what ``.gitignore`` usually hides -- but only ``create`` adds the
        adapters' ``.amplify/`` there, and not every project ran it).
        Resolved through :meth:`resolve_excluded_output_dir`, which declines
        the ambiguous cases.

        *config_path* is the config file the deploy read (``--config``, under
        ``--filter``'s directory when set). The service reads the config from
        the archive by name, so it is stored as *config_arcname* (the root
        ``amplify.jsonc``, or ``<filter dir>/amplify.jsonc``) whatever the file
        is called locally, replacing any other file at that name. See
        :meth:`_create_archive`.

        *email_templates_dir* is the project's email templates folder, when
        it has one: see :meth:`_email_templates_extra_dirs`.
        """
        archive = self._create_archive(
            '.',
            extra_dirs=self._email_templates_extra_dirs(
                email_templates_dir, self._fs
            ),
            replaced_dirs=self._email_templates_replaced(email_templates_dir),
            always_excluded_dirs=self.ALWAYS_EXCLUDED
            | self.SOURCE_ALWAYS_EXCLUDED,
            always_excluded_paths=self.resolve_excluded_output_dir(
                output_directory
            ),
            config_path=config_path,
            config_arcname=config_arcname,
        )
        upload_id, upload_url, digest = self._create_upload(archive)
        self._put(upload_url, archive, digest)
        return upload_id

    def upload_output_dir(
        self,
        output_dir,
        config_path,
        migrations_dir=None,
        email_templates_dir=None,
    ):
        """Zip output_dir (+ config file if present, as the root
        ``amplify.jsonc``) and upload. Returns upload_id.

        *migrations_dir* is the project's migrations folder, for an app with
        a backend. Build output never contains it, and the service reads
        migrations from ``migrations/`` at the archive root, so the folder is
        added there, beside the config file. An output that has a
        ``migrations`` folder of its own keeps it, and nothing is added.

        *email_templates_dir* is the project's email templates folder, when
        it has one: see :meth:`_email_templates_extra_dirs`.
        """
        extra_dirs = self._email_templates_extra_dirs(
            email_templates_dir, self._fs
        )
        if migrations_dir and not self._fs.is_dir(
            os.path.join(output_dir, MIGRATIONS_DIR)
        ):
            extra_dirs.append((migrations_dir, MIGRATIONS_DIR))
        archive = self._create_archive(
            output_dir,
            extra_dirs=extra_dirs,
            replaced_dirs=self._email_templates_replaced(email_templates_dir),
            always_included_dirs=self.PREBUILT_ALWAYS_INCLUDED,
            config_path=config_path,
        )
        upload_id, upload_url, digest = self._create_upload(archive)
        self._put(upload_url, archive, digest)
        return upload_id

    def upload_zip(self, zip_path):
        """Upload an existing zip/archive file directly. Returns upload_id."""
        data = _localfs.read_bytes(self._fs, zip_path)
        upload_id, upload_url, digest = self._create_upload(data)
        self._put(upload_url, data, digest)
        return upload_id

    @staticmethod
    def _email_templates_extra_dirs(email_templates_dir, localfs=None):
        """The ``extra_dirs`` entry that puts *email_templates_dir* at the
        archive root as ``email-templates/``, or none when it is not a folder.

        The service reads a backend's email templates from
        ``email-templates/`` at the archive root, beside the root
        ``amplify.jsonc``, whatever the project layout. So the folder is
        added there for both a source and a prebuilt upload, regardless of
        the ignore rules.
        """
        localfs = localfs if localfs is not None else get_localfs(None)
        if email_templates_dir and localfs.is_dir(email_templates_dir):
            return [(email_templates_dir, TEMPLATES_DIRNAME)]
        return []

    @staticmethod
    def _email_templates_replaced(email_templates_dir):
        """The archive-root folders the walk leaves out for a backend upload.

        *email_templates_dir* is given (existing or not) for an app with a
        backend. The archive root's ``email-templates/`` is then only the
        project's checked folder: whatever the walk finds there (another
        app's folder at a monorepo root) is left out, so it cannot become
        this branch's templates.
        """
        return (TEMPLATES_DIRNAME,) if email_templates_dir is not None else ()

    def _create_upload(self, data):
        digest = base64.b64encode(hashlib.sha256(data).digest()).decode(
            'ascii'
        )
        resp = self._api.create_source_upload(digest)
        upload_id = resp['SourceUploadId']
        upload_url = resp['ZipUpload']['UploadUrl']
        return upload_id, upload_url, digest

    def _create_archive(
        self,
        root_dir,
        extra_dirs=None,
        always_excluded_dirs=None,
        always_included_dirs=None,
        always_excluded_paths=None,
        config_path=None,
        config_arcname=CONFIG_ARCNAME,
        replaced_dirs=(),
    ):
        """Create an in-memory zip, respecting .gitignore/.amplifyignore, and always excluding .git/.

        *extra_dirs* holds ``(source_dir, arc_dir)`` pairs added after the
        walk (see :meth:`_add_extra_dir`). The walk leaves out whatever it
        finds under an *arc_dir*, and under each archive-root folder named in
        *replaced_dirs*, so an added folder is the only one there.

        *always_excluded_dirs* names directories dropped unconditionally at
        any depth; it defaults to :attr:`ALWAYS_EXCLUDED`. Source uploads
        pass a wider set (see :attr:`SOURCE_ALWAYS_EXCLUDED`).

        *always_excluded_paths* holds whole upload-root-relative directory
        paths to drop -- anchored, unlike *always_excluded_dirs*, so a
        configured ``dist`` output directory does not take a source
        ``packages/ui/dist`` with it. Source uploads pass the resolved build
        output directory (see :meth:`resolve_excluded_output_dir`).

        *always_included_dirs* names directories kept unconditionally at any
        depth, overriding the ignore patterns. Pre-built artifact uploads
        pass :attr:`PREBUILT_ALWAYS_INCLUDED`. *always_excluded_dirs* wins
        over *always_included_dirs* where the two overlap.

        *config_path*, when it is a file, is the config the deploy read. It
        is written as *config_arcname*, regardless of its own name, location
        or the ignore rules, because the service reads the config from the
        archive by that name: ``--config amplify.staging.jsonc`` must not
        upload a config the service ignores beside an ``amplify.jsonc`` it
        builds from. So the walk leaves out whatever file is at
        *config_arcname* and the config file under its own name, and the
        archive holds exactly one config. Nothing on disk is changed.

        .gitignore and .amplifyignore are read per directory during the walk
        (see :meth:`_collect_entries`), so nothing is pre-loaded here.

        The SourceUpload API only accepts zip archives for GA; tar.gz
        and directory uploads are not supported.

        Resets :attr:`symlinks` to a fresh :class:`SymlinkReport` for this
        archive. A file that cannot be read is raised as an
        :class:`AmplifyError` naming it, not as a bare ``OSError``.
        """
        if always_excluded_dirs is None:
            always_excluded_dirs = self.ALWAYS_EXCLUDED
        if not (config_path and self._fs.is_file(config_path)):
            config_path = None
        replaced = set()
        if config_path is not None:
            replaced = {
                os.path.normcase(
                    os.path.abspath(os.path.join(root_dir, config_arcname))
                ),
                os.path.normcase(os.path.abspath(config_path)),
            }
        extra_prefixes = tuple(
            f'{arc_dir}/' for _, arc_dir in extra_dirs or ()
        ) + tuple(f'{d}/' for d in replaced_dirs)
        self.symlinks = SymlinkReport(root_dir)
        self.archived = []
        buf = io.BytesIO()
        with zipfile.ZipFile(
            buf, mode='w', compression=zipfile.ZIP_DEFLATED
        ) as zf:
            for rel_path, source_path in self._collect_entries(
                root_dir,
                always_excluded_dirs,
                always_included_dirs,
                always_excluded_paths,
            ):
                if (
                    replaced
                    and os.path.normcase(
                        os.path.abspath(os.path.join(root_dir, rel_path))
                    )
                    in replaced
                ):
                    continue
                shown = rel_path.replace(os.sep, '/')
                if extra_prefixes and shown.startswith(extra_prefixes):
                    continue
                self._write_to_archive(
                    zf,
                    source_path,
                    rel_path,
                    shown,
                    hint=(
                        f'Fix the file, or add {shown} to .amplifyignore '
                        'to leave it out of the upload.'
                    ),
                )
            if config_path is not None:
                self._write_to_archive(
                    zf,
                    config_path,
                    config_arcname,
                    config_path.replace(os.sep, '/'),
                    hint='Check that the file exists and is readable.',
                )
            for source_dir, arc_dir in extra_dirs or ():
                self._add_extra_dir(zf, source_dir, arc_dir)
        return buf.getvalue()

    def _add_extra_dir(self, zf, source_dir, arc_dir):
        """Add every file under *source_dir* to *zf* as *arc_dir*/<relative path>.

        Like the config file, they are added regardless of the ignore rules.
        A file symlink is decided the way the walk decides one (see
        :meth:`_resolve_symlink`), with *source_dir* as the upload root: a
        link to a file in the folder is added with that file's contents, and
        a link that leads outside the folder is added only with
        ``--follow-symlinks``. Links left out, or followed outside, are
        recorded in :attr:`symlinks`, as outside the ignore rules, so their
        warning does not offer an ignore file. A missing *source_dir* adds
        nothing.
        """
        # As in _collect_entries: the root is resolved once, so a folder
        # that is itself a link does not make every file in it look like it
        # escapes, and links are decided once every regular file is known.
        real_root = os.path.realpath(source_dir)
        entries = []
        links = []
        included = set()
        for root, dirs, files in os.walk(source_dir):
            # os.walk does not enter a link to a directory, but it does
            # enter a Windows junction, so junctions are pruned to match.
            dirs[:] = sorted(
                d
                for d in dirs
                if not _is_link_or_junction(os.path.join(root, d))
            )
            for name in sorted(files):
                path = os.path.join(root, name)
                rel = os.path.relpath(path, source_dir)
                if os.path.islink(path):
                    links.append((rel, path))
                elif self._fs.is_file(path):
                    included.add(os.path.normcase(rel))
                    entries.append((rel, path, path))
        for rel, path in links:
            shown = f'{arc_dir}/{rel.replace(os.sep, "/")}'
            self.symlinks.outside_ignore_rules.add(shown)
            source_path = self._resolve_symlink(
                path, shown, real_root, included
            )
            if source_path is not None:
                entries.append((rel, source_path, path))
        for rel, source_path, path in entries:
            self._write_to_archive(
                zf,
                source_path,
                f'{arc_dir}/{rel.replace(os.sep, "/")}',
                path.replace(os.sep, '/'),
                hint='Check that the file exists and is readable.',
            )

    def _write_to_archive(self, zf, source_path, arcname, shown, hint):
        """Add *source_path* to *zf* as *arcname*, raising an
        :class:`AmplifyError` that names the file (*shown*) if it cannot be
        read, instead of letting a bare ``OSError`` reach the CLI's generic
        ``[Errno N]`` handler."""
        try:
            self._zip_write(zf, source_path, arcname)
        except OSError as e:
            raise AmplifyError(
                f'Could not read {shown} for the upload: {e.strerror or e}.',
                hint=hint,
            ) from e
        except PolicyViolation as e:
            # Only under a non-default file-system policy (for example one
            # that refuses special files).
            raise AmplifyError(
                f'Could not read {shown} for the upload: '
                f'{str(e).rstrip(".")}.',
                hint=hint,
            ) from e
        self.archived.append((arcname, source_path))

    # LOCALFS-GAP: LocalFS.build_zip owns the ZipFile, writes it to a file,
    # and gives no per-entry error hook, so it cannot build this in-memory
    # archive whose unreadable files are reported by name. Proposed:
    # LocalFS.zip_write(zf, path, arcname) -> ZipInfo, the policy-checked
    # equivalent of ZipFile.write into a caller-owned archive.
    def _zip_write(self, zf, source_path, arcname):
        """``zf.write(source_path, arcname)``, reading through the
        file-system layer. Same entry metadata and bytes as
        ``ZipFile.write`` for a regular file."""
        info = zipfile.ZipInfo.from_file(source_path, arcname)
        info.compress_type = zf.compression
        with self._fs.open_read(source_path) as src:
            with zf.open(info, 'w') as dest:
                shutil.copyfileobj(src, dest, 1024 * 8)

    def _collect_entries(
        self,
        root_dir,
        always_excluded_dirs=None,
        always_included_dirs=None,
        always_excluded_paths=None,
    ):
        """Yield ``(rel_path, source_path)`` for every file to upload.

        *rel_path* is the archive name; *source_path* is the file to read
        its contents from. The two differ only for a followed symlink, or a
        file reached through a link to a directory, whose contents are read
        from its resolved path so that the file checked here is the file
        written (see :meth:`_resolve_symlink`).
        """
        if always_excluded_dirs is None:
            always_excluded_dirs = self.ALWAYS_EXCLUDED
        always_excluded_paths = always_excluded_paths or frozenset()
        # Resolved once so a root that is itself a symlink (dist -> build)
        # does not make every file in it look like it escapes.
        real_root = os.path.realpath(root_dir)
        # Root-relative paths of the regular files kept by the walk in real
        # directories, and the file symlinks it met. Links are resolved only
        # after the walk so an in-root target can be checked against the
        # finished set (see _resolve_symlink). A kept file in a real
        # directory has real_root joined with its relative path as its
        # resolved path.
        included = set()
        links = []
        # Regular files met inside a followed directory link. Like file
        # links, each is decided after the walk: it is kept only if the walk
        # kept the same file at its real path.
        linked_files = []
        # For each directory, the real paths of the directory links followed
        # to reach it: empty for a real directory. Read to stop a link that
        # leads back into a directory the walk is already inside.
        link_targets_by_dir = {'': frozenset()}
        # The followed directory links, as (rel, target rel) pairs, and the
        # real directories the walk entered. A link whose target the walk
        # never entered points into an excluded directory.
        followed_dirs = []
        walked_dirs = set()
        # Ignore patterns accumulate as the walk descends: each directory
        # inherits every pattern from its ancestors and adds the patterns
        # from its own .gitignore/.amplifyignore, scoped (via base_dir) to its
        # own subtree. os.walk is top-down, so a directory's parent is always
        # visited -- and recorded in inherited_by_dir -- before the directory
        # itself. Pruned directories are never descended into, so their
        # ignore files are correctly never read. Keyed by forward-slash
        # relative dir ('' for the root); each value is the
        # (.gitignore entries, .amplifyignore entries) pair.
        inherited_by_dir = {}
        # followlinks: _directory_link_target decides which directory links
        # are entered, and prunes the rest from ``dirs``.
        for root, dirs, files in os.walk(root_dir, followlinks=True):
            rel_dir = os.path.relpath(root, root_dir)
            rel_dir = (
                '' if rel_dir == os.curdir else rel_dir.replace(os.sep, '/')
            )
            link_targets = link_targets_by_dir[rel_dir]
            if not link_targets:
                walked_dirs.add(os.path.normcase(rel_dir))
            if rel_dir == '':
                git_rules, amplify_rules = [], []
            else:
                parent = rel_dir.rsplit('/', 1)[0] if '/' in rel_dir else ''
                git_rules, amplify_rules = inherited_by_dir[parent]
            if not self._is_always_included(rel_dir, always_included_dirs):
                # Inside a force-included subtree (e.g. a prebuilt upload's
                # node_modules) this is skipped: _is_excluded short-circuits
                # on force-include, so no ignore file in there can affect the
                # output, and a real node_modules can carry thousands of
                # package dirs that would otherwise each cost two isfile
                # calls per deploy for no functional effect.
                own_git, own_amplify = self._load_dir_ignore_patterns(
                    root, rel_dir
                )
                git_rules = git_rules + own_git
                amplify_rules = amplify_rules + own_amplify
            inherited_by_dir[rel_dir] = (git_rules, amplify_rules)
            # Every .amplifyignore entry goes after every .gitignore entry,
            # so .amplifyignore has the last word: see _matches_gitignore.
            ignore_patterns = git_rules + amplify_rules

            # Filter directories in place so os.walk does not descend into
            # excluded subtrees. Directories are presented to the matcher
            # with is_dir=True so gitignore's trailing-slash semantics apply.
            kept_dirs = []
            for d in dirs:
                if d in always_excluded_dirs:
                    continue
                rel = os.path.relpath(os.path.join(root, d), root_dir)
                # Anchored whole-path exclusion (the build output directory).
                # Pruned here rather than in _is_excluded because it applies
                # to directories only: a FILE that happens to share the
                # configured name is not build output.
                if rel.replace(os.sep, '/') in always_excluded_paths:
                    continue
                if self._is_excluded(
                    rel, True, ignore_patterns, always_included_dirs
                ):
                    continue
                abs_dir = os.path.join(root, d)
                rel = rel.replace(os.sep, '/')
                if _is_link_or_junction(abs_dir):
                    target = self._directory_link_target(
                        abs_dir,
                        rel,
                        real_root,
                        link_targets,
                        always_excluded_dirs,
                        always_excluded_paths,
                    )
                    if target is None:
                        continue
                    link_targets_by_dir[rel] = link_targets | {target}
                    followed_dirs.append(
                        (
                            rel,
                            os.path.relpath(target, real_root).replace(
                                os.sep, '/'
                            ),
                        )
                    )
                else:
                    link_targets_by_dir[rel] = link_targets
                kept_dirs.append(d)
            dirs[:] = kept_dirs

            for name in files:
                abs_path = os.path.join(root, name)
                rel = os.path.relpath(abs_path, root_dir)
                if self._is_excluded(
                    rel, False, ignore_patterns, always_included_dirs
                ):
                    continue
                # Both decided after the walk, once every uploaded file is
                # known.
                if os.path.islink(abs_path):
                    links.append((rel, abs_path))
                elif link_targets:
                    linked_files.append((rel, abs_path))
                else:
                    included.add(os.path.normcase(rel))
                    yield rel, abs_path

        # A link into a directory the walk pruned uploads nothing, including
        # through the links inside it. Only the outermost one is reported.
        excluded_links = []
        for rel, target_rel in followed_dirs:
            if os.path.normcase(target_rel) in walked_dirs:
                continue
            if not _is_under_any(rel, excluded_links):
                self.symlinks.skipped_excluded.append((rel, target_rel))
            excluded_links.append(rel)

        for rel, abs_path in linked_files:
            if _is_under_any(rel.replace(os.sep, '/'), excluded_links):
                continue
            real_path = os.path.realpath(abs_path)
            real_rel = os.path.relpath(real_path, real_root)
            if os.path.normcase(real_rel) in included:
                yield rel, real_path

        for rel, abs_path in links:
            if _is_under_any(rel.replace(os.sep, '/'), excluded_links):
                continue
            source_path = self._resolve_symlink(
                abs_path, rel, real_root, included
            )
            if source_path is not None:
                yield rel, source_path

    def _directory_link_target(
        self,
        abs_dir,
        rel_path,
        real_root,
        link_targets,
        always_excluded_dirs,
        always_excluded_paths,
    ):
        """The resolved directory the walk enters for the link at *abs_dir*.

        Returns ``None``, and records the link in :attr:`symlinks`, when the
        walk must not enter it:

        * the directory is outside the upload root. Never followed, even
          with ``follow_symlinks``: a link to a directory can publish a
          whole tree, such as a home directory.
        * the directory contains the link, or is one the walk already
          entered through another link (*link_targets*), so entering it
          would never end.
        * a built-in rule excludes the directory (``.git``, a source
          upload's ``node_modules`` or build output directory). Decided here
          so the walk does not read a large excluded tree only to drop it.
          A directory excluded by an ignore pattern is found after the walk
          instead, because the patterns are not all known yet.
        """
        target = os.path.realpath(abs_dir)
        if not self._is_within(target, real_root):
            self.symlinks.skipped_directories.append((rel_path, target))
            return None
        target_rel = os.path.relpath(target, real_root).replace(os.sep, '/')
        if target in link_targets or self._is_within(
            os.path.realpath(os.path.dirname(abs_dir)), target
        ):
            self.symlinks.skipped_directories.append((rel_path, target_rel))
            return None
        parts = target_rel.split('/')
        if any(part in always_excluded_dirs for part in parts) or any(
            '/'.join(parts[:i]) in always_excluded_paths
            for i in range(1, len(parts) + 1)
        ):
            self.symlinks.skipped_excluded.append((rel_path, target_rel))
            return None
        return target

    def _resolve_symlink(self, abs_path, rel_path, real_root, included):
        """Decide whether the file symlink at *abs_path* is uploaded.

        Returns the resolved target to read the contents from, or ``None``
        to leave the link out. Links that are left out, and links followed
        out of the upload root, are recorded in :attr:`symlinks`.

        The target must be a regular file. A missing target would otherwise
        reach ``zipfile`` and abort the deploy with a bare ``[Errno 2]``, and
        a link to a device such as ``/dev/zero`` would never finish reading.

        A target inside the upload root is uploaded only if the walk
        uploads that file itself: *included* holds the root-relative path
        of every regular file the walk kept, compared with ``normcase``. A
        link therefore cannot carry out a file that any exclusion rule
        drops -- ``.git``, a source upload's ``node_modules`` or build
        output directory, or a ``.gitignore``/``.amplifyignore`` pattern,
        including one in a directory the walk pruned and never read.
        Checking the target's path against the patterns instead would miss
        those, because ignore patterns are only loaded for directories the
        walk visits. ``--follow-symlinks`` does not override this; it only
        concerns targets outside the root.
        """
        shown = rel_path.replace(os.sep, '/')
        target = os.path.realpath(abs_path)
        if not self._fs.is_file(target):
            try:
                link_text = os.readlink(abs_path)
            except OSError:
                link_text = '?'
            self.symlinks.skipped_broken.append((shown, link_text))
            return None
        if self._is_within(target, real_root):
            target_rel = os.path.relpath(target, real_root)
            if os.path.normcase(target_rel) in included:
                return target
            self.symlinks.skipped_excluded.append(
                (shown, target_rel.replace(os.sep, '/'))
            )
            return None
        if self._follow_symlinks:
            self.symlinks.followed_outside.append((shown, target))
            return target
        self.symlinks.skipped_outside.append((shown, target))
        return None

    @staticmethod
    def _is_within(path, real_root):
        """True if resolved *path* is *real_root* or lies under it.

        Compares whole path components, so ``/app-evil/x`` is not inside
        ``/app`` the way a string prefix check would claim. On Windows a
        path on another drive makes ``commonpath`` raise; that is outside.
        """
        try:
            return os.path.commonpath([path, real_root]) == real_root
        except ValueError:
            return False

    def _is_excluded(
        self, rel_path, is_dir, ignore_patterns, always_included_dirs=None
    ):
        # Normalise path separators once, up front, so the matcher can
        # assume forward slashes. os.path.relpath on Windows returns paths
        # with backslashes (e.g. 'config\\local.json'), which would
        # otherwise fail to match a forward-slash pattern like
        # 'config/local.json' from .gitignore / .amplifyignore. Users
        # write ignore patterns with forward slashes regardless of platform.
        rel_path = rel_path.replace(os.sep, '/')
        # Force-included directories short-circuit the matcher, for the
        # directory entry itself and for everything beneath it. Checked
        # before the patterns so a .gitignore or .amplifyignore entry cannot
        # strip a directory the deployment needs to run.
        if self._is_always_included(rel_path, always_included_dirs):
            return False
        return self._matches_gitignore(rel_path, is_dir, ignore_patterns)

    def _is_always_included(self, rel_path, always_included_dirs):
        """Return True if rel_path is, or lives under, a force-included dir.

        Matching is on whole path segments, so 'node_modules' keeps
        'node_modules', 'server/node_modules/react/index.js' and
        'packages/api/node_modules' while leaving lookalikes such as
        'node_modules_notes.md' or 'src/node_modules.js' subject to the
        normal exclusion patterns.

        rel_path is expected to already use forward slashes (the caller in
        _is_excluded normalises os.sep -> '/').
        """
        if not always_included_dirs:
            return False
        return any(
            segment in always_included_dirs for segment in rel_path.split('/')
        )

    def _load_dir_ignore_patterns(self, abs_dir, base_dir):
        """Read .gitignore then .amplifyignore from a single directory.

        Returns the ``(.gitignore entries, .amplifyignore entries)`` pair,
        kept apart so the walk can put .amplifyignore on top of the
        .gitignore entries of every directory, not just this one. Both files
        use the same dialect. *abs_dir* is the directory on disk;
        *base_dir* is that directory's path relative to the upload root (''
        for the root itself, 'apps/web' for a nested package). base_dir is
        stamped onto every returned entry so the matcher can scope the rule
        to that subtree -- this is what makes nested / package-level ignore
        files work. Missing files contribute nothing.
        """
        return (
            self._load_ignore_file(
                os.path.join(abs_dir, '.gitignore'), base_dir
            ),
            self._load_ignore_file(
                os.path.join(abs_dir, '.amplifyignore'), base_dir
            ),
        )

    def _load_ignore_file(self, path, base_dir):
        """Parse a gitignore-dialect ignore file into structured tuples.

        Returns a list of (pattern, anchored, dir_only, base_dir, negated),
        in file order (the matcher relies on it: the last match wins).
        Negation (leading '!'), root-anchoring (leading '/') and
        directory-only (trailing '/') are preserved as structured fields so
        they can be applied correctly at match time, rather than being
        baked into the string. *base_dir* is stamped onto every entry so
        the matcher can scope it to the directory the file lives in. A
        missing file yields [].

        On Windows a backslash is a path separator (``config\\local.json``),
        as it was when matching went through :mod:`fnmatch`, except in a
        leading ``\\!`` or ``\\#``. Everywhere else it escapes the next
        character, as in git.

        Shared by .gitignore and .amplifyignore so the two files can never
        diverge in how they are parsed.
        """
        if not self._fs.is_file(path):
            return []
        entries = []
        with _localfs.open_read(
            self._fs, path, binary=False, encoding='utf-8'
        ) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                # '\!' and '\#' start a literal pattern; the matcher drops
                # the backslash.
                negated = line.startswith('!')
                if negated:
                    line = line[1:]
                if os.sep == '\\':
                    keep = 2 if line[:2] in ('\\!', '\\#') else 0
                    line = line[:keep] + line[keep:].replace('\\', '/')
                anchored = line.startswith('/')
                if anchored:
                    line = line[1:]
                dir_only = line.endswith('/')
                if dir_only:
                    line = line.rstrip('/')
                if not line:
                    continue
                entries.append((line, anchored, dir_only, base_dir, negated))
        return entries

    def _matches_gitignore(self, rel_path, is_dir, entries):
        """Return True if the ignore entries exclude rel_path itself.

        Each entry is (pattern, anchored, dir_only, base_dir, negated). A
        pattern read from ``<base_dir>/.gitignore`` or
        ``<base_dir>/.amplifyignore`` applies only to paths under
        ``<base_dir>/`` and is matched against the path RELATIVE to
        base_dir, so anchoring and depth are resolved against the directory
        the ignore file lives in -- exactly how git treats nested
        .gitignore files. base_dir '' is the upload root and applies
        everywhere.

        Git's rules (``git help gitignore``):
          - the LAST entry that matches decides: excluded, or re-included
            when it is negated ('!'). *entries* is in precedence order:
            every .gitignore entry, then every .amplifyignore entry, each
            group with shallower files first and in file order.
          - dir_only patterns match only directory entries
          - a pattern that is anchored (leading '/') or has a '/' in the
            middle matches the whole path below base_dir; any other pattern
            matches the name at any depth. See _ignore_pattern_regex.

        Only rel_path itself is tested, not its parent directories. The
        walk in _collect_entries never enters an excluded directory, which
        is also git's rule that nothing inside one can be re-included.

        rel_path is expected to already use forward slashes (the caller in
        _is_excluded normalises os.sep -> '/'); no further normalisation is
        done here.
        """
        excluded = False
        for pattern, anchored, dir_only, base_dir, negated in entries:
            # A match only matters if it would flip the current answer.
            if excluded != negated:
                continue
            if dir_only and not is_dir:
                continue
            # Scope the entry to the subtree of the ignore file it came from,
            # then match against the path relative to that directory.
            if base_dir:
                prefix = base_dir + '/'
                if not rel_path.startswith(prefix):
                    continue
                sub = rel_path[len(prefix) :]
            else:
                sub = rel_path
            whole_path = anchored or '/' in pattern
            target = sub if whole_path else sub.rsplit('/', 1)[-1]
            if _ignore_pattern_regex(pattern, whole_path).fullmatch(target):
                excluded = not negated
        return excluded

    def _put(self, url, data, digest=None):
        self._api.put_presigned_url(url, data, checksum=digest)
