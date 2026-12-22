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
import os
import sys
import tempfile
import time
import zipfile

import pytest

from awscli.customizations.lambdaweb import bundle
from awscli.customizations.lambdaweb.constants import (
    DEFAULT_EXCLUDE_PATTERNS,
    DEFAULT_INCLUDED_HIDDEN_DIRECTORIES,
    DEFAULT_INCLUDED_HIDDEN_FILES,
)
from awscli.customizations.lambdaweb.exceptions import (
    InvalidFunctionNameError,
    InvalidSourceError,
    WrapperConflictError,
)
from awscli.customizations.lambdaweb.runtimes import nodejs
from awscli.customizations.lambdaweb.runtimes.base import EntrySelection
from awscli.localfs import FileSystemPolicy, LocalFS, SymlinkMode
from awscli.testutils import mock


def _write(path, content=''):
    with open(path, 'w') as f:
        f.write(content)


def test_build_zip_arcnames_forward_slash_on_all_platforms(tmp_path):
    src = str(tmp_path)
    nested = os.path.join(src, 'lib', 'inner')
    os.makedirs(nested)
    _write(os.path.join(src, 'index.js'), '// idx')
    _write(os.path.join(nested, 'mod.js'), '// mod')
    path, _ = bundle.build_zip(
        src,
        nodejs.select('index.js'),
        exclude_patterns=(),
        include_hidden=False,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
        assert 'lib/inner/mod.js' in names
        for n in names:
            assert '\\' not in n, n
    finally:
        os.unlink(path)


@pytest.mark.skipif(
    sys.platform == 'win32',
    reason='symlinks need elevation on Windows',
)
def test_build_zip_skips_symlinks(tmp_path):
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// idx')
    target = os.path.join(src, 'real.js')
    _write(target, '// target')
    os.symlink(target, os.path.join(src, 'link.js'))
    path, _ = bundle.build_zip(
        src,
        nodejs.select('index.js'),
        exclude_patterns=(),
        include_hidden=False,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
        assert 'link.js' not in names
        assert 'real.js' in names
        assert 'index.js' in names
    finally:
        os.unlink(path)


@pytest.mark.skipif(
    sys.platform == 'win32',
    reason='symlinks need elevation on Windows',
)
def test_build_zip_skips_symlinked_directory(tmp_path):
    # A symlinked directory (the pnpm / workspace node_modules layout) must
    # not be descended into or bundled -- os.walk lists it under ``dirs`` even
    # with followlinks=False, so it has to be pruned explicitly.
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// idx')
    real_dep = os.path.join(src, 'store', 'dep')
    os.makedirs(real_dep)
    _write(os.path.join(real_dep, 'dep.js'), '// dep')
    nm = os.path.join(src, 'node_modules')
    os.makedirs(nm)
    os.symlink(real_dep, os.path.join(nm, 'dep'))
    path, _ = bundle.build_zip(
        src,
        nodejs.select('index.js'),
        exclude_patterns=(),
        include_hidden=False,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
        # The symlinked dep must not appear under node_modules...
        assert not any(n.startswith('node_modules/dep/') for n in names)
        # ...though the real file under its true location still ships.
        assert 'store/dep/dep.js' in names
        assert 'index.js' in names
    finally:
        os.unlink(path)


@pytest.mark.skipif(
    sys.platform == 'win32',
    reason='symlinks need elevation on Windows',
)
def test_build_zip_warns_once_on_skipped_symlinks(tmp_path, capsys):
    # Skipping a symlink is silent-failure-prone (missing deps only surface at
    # runtime), so build_zip emits exactly one consolidated warning that names
    # the skipped links and calls out node_modules.
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// idx')
    _write(os.path.join(src, 'real.js'), '// target')
    os.symlink(os.path.join(src, 'real.js'), os.path.join(src, 'link.js'))
    nm = os.path.join(src, 'node_modules')
    os.makedirs(os.path.join(src, 'store', 'dep'))
    os.makedirs(nm)
    os.symlink(os.path.join(src, 'store', 'dep'), os.path.join(nm, 'dep'))
    path, _ = bundle.build_zip(
        src,
        nodejs.select('index.js'),
        exclude_patterns=(),
        include_hidden=False,
    )
    os.unlink(path)
    err = capsys.readouterr().err
    assert err.count('Warning: skipped') == 1
    assert 'link.js' in err
    assert 'node_modules/dep' in err
    assert 'node_modules' in err


@pytest.mark.skipif(
    sys.platform == 'win32',
    reason='symlinks need elevation on Windows',
)
def test_build_zip_no_symlink_warning_when_none_skipped(tmp_path, capsys):
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// idx')
    path, _ = bundle.build_zip(
        src,
        nodejs.select('index.js'),
        exclude_patterns=(),
        include_hidden=False,
    )
    os.unlink(path)
    assert 'Warning: skipped' not in capsys.readouterr().err


@pytest.mark.skipif(
    sys.platform == 'win32',
    reason='symlinks need elevation on Windows',
)
def test_build_zip_excluded_symlink_does_not_warn(tmp_path, capsys):
    # A symlink the user already excludes (matches an exclude pattern) is
    # dropped silently -- no spurious "missing dependency" warning.
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// idx')
    _write(os.path.join(src, 'real.pem'), 'secret')
    os.symlink(os.path.join(src, 'real.pem'), os.path.join(src, 'link.pem'))
    path, _ = bundle.build_zip(
        src,
        nodejs.select('index.js'),
        exclude_patterns=('*.pem',),
        include_hidden=False,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
        assert 'link.pem' not in names
        assert 'real.pem' not in names
    finally:
        os.unlink(path)
    assert 'Warning: skipped' not in capsys.readouterr().err


def test_build_zip_excludes_dotenv_by_default(tmp_path):
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// idx')
    _write(os.path.join(src, '.env'), 'SECRET=1')
    _write(os.path.join(src, '.env.production'), 'SECRET=2')
    path, _ = bundle.build_zip(
        src,
        nodejs.select('index.js'),
        exclude_patterns=DEFAULT_EXCLUDE_PATTERNS,
        include_hidden=False,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
        assert '.env' not in names
        assert '.env.production' not in names
        assert 'index.js' in names
    finally:
        os.unlink(path)


def test_build_zip_force_includes_exact_excluded_files(tmp_path, capsys):
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// idx')
    _write(os.path.join(src, '.env'), 'PUBLIC_SETTING=on')
    cert_dir = os.path.join(src, 'certs')
    os.makedirs(cert_dir)
    _write(os.path.join(cert_dir, 'public.pem'), 'public certificate')
    _write(os.path.join(src, 'private.key'), 'private key')

    path, _ = bundle.build_zip(
        src,
        nodejs.select('index.js'),
        exclude_patterns=DEFAULT_EXCLUDE_PATTERNS,
        include_hidden=False,
        force_include=['./.env', 'certs/public.pem'],
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
        assert '.env' in names
        assert 'certs/public.pem' in names
        assert 'private.key' not in names
    finally:
        os.unlink(path)

    warning = capsys.readouterr().err
    assert '--force-include' in warning
    assert '.env' in warning
    assert 'certs/public.pem' in warning
    assert 'PUBLIC_SETTING' not in warning
    assert 'AWS Secrets Manager' in warning


def test_build_zip_force_include_rejects_source_escape(tmp_path):
    src = tmp_path / 'src'
    src.mkdir()
    _write(str(src / 'index.js'), '// idx')
    _write(str(tmp_path / 'outside.env'), 'PUBLIC_SETTING=on')

    with pytest.raises(InvalidSourceError, match='remain inside'):
        bundle.build_zip(
            str(src),
            nodejs.select('index.js'),
            exclude_patterns=DEFAULT_EXCLUDE_PATTERNS,
            include_hidden=False,
            force_include=['../outside.env'],
        )


@pytest.mark.parametrize('file_type', ['directory', 'symlink'])
def test_build_zip_force_include_rejects_non_regular_file(tmp_path, file_type):
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// idx')
    target = os.path.join(src, 'forced')
    if file_type == 'directory':
        os.makedirs(target)
    else:
        real_file = os.path.join(src, 'real.env')
        _write(real_file, 'PUBLIC_SETTING=on')
        os.symlink(real_file, target)

    with pytest.raises(InvalidSourceError, match='regular file'):
        bundle.build_zip(
            src,
            nodejs.select('index.js'),
            exclude_patterns=DEFAULT_EXCLUDE_PATTERNS,
            include_hidden=False,
            force_include=['forced'],
        )


def test_build_zip_force_include_does_not_override_excluded_directory(
    tmp_path,
):
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// idx')
    ssh_dir = os.path.join(src, '.ssh')
    os.makedirs(ssh_dir)
    _write(os.path.join(ssh_dir, 'known_hosts'), 'example.com ssh-ed25519 key')

    with pytest.raises(
        InvalidSourceError, match='excluded or symlinked directories'
    ):
        bundle.build_zip(
            src,
            nodejs.select('index.js'),
            exclude_patterns=DEFAULT_EXCLUDE_PATTERNS,
            include_hidden=True,
            force_include=['.ssh/known_hosts'],
        )


@pytest.mark.parametrize(
    'hidden_directory', DEFAULT_INCLUDED_HIDDEN_DIRECTORIES
)
def test_build_zip_includes_runtime_hidden_directories_by_default(
    tmp_path, capsys, hidden_directory
):
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// idx')
    generated_dir = os.path.join(
        src, 'apps', 'web', hidden_directory, 'server', '.runtime'
    )
    os.makedirs(generated_dir)
    _write(os.path.join(generated_dir, 'entry.js'), '// generated')
    _write(os.path.join(generated_dir, '.env'), 'SECRET=1')

    path, _ = bundle.build_zip(
        src,
        nodejs.select('index.js'),
        exclude_patterns=DEFAULT_EXCLUDE_PATTERNS,
        include_hidden=False,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
        expected = f'apps/web/{hidden_directory}/server/.runtime/entry.js'
        excluded = f'apps/web/{hidden_directory}/server/.runtime/.env'
        assert expected in names
        assert excluded not in names
    finally:
        os.unlink(path)
    assert '--include-hidden-files' not in capsys.readouterr().err


@pytest.mark.parametrize('hidden_file', DEFAULT_INCLUDED_HIDDEN_FILES)
def test_build_zip_includes_runtime_hidden_files_by_default(
    tmp_path, capsys, hidden_file
):
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// idx')
    _write(os.path.join(src, hidden_file), '// generated')

    path, _ = bundle.build_zip(
        src,
        nodejs.select('index.js'),
        exclude_patterns=DEFAULT_EXCLUDE_PATTERNS,
        include_hidden=False,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
        assert hidden_file in names
    finally:
        os.unlink(path)
    assert '--include-hidden-files' not in capsys.readouterr().err


def test_build_zip_accepts_entry_in_included_hidden_directory(tmp_path):
    src = str(tmp_path)
    entry = '.next/server/index.js'
    os.makedirs(os.path.dirname(os.path.join(src, entry)))
    _write(os.path.join(src, entry), '// server')

    path, _ = bundle.build_zip(
        src,
        nodejs.select(entry),
        exclude_patterns=DEFAULT_EXCLUDE_PATTERNS,
        include_hidden=False,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            wrapper = zf.read('index.js').decode('utf-8')
        assert entry in names
        assert 'const entryPoint = "./.next/server/index.js";' in wrapper
    finally:
        os.unlink(path)


def test_build_zip_warns_once_for_skipped_hidden_paths(tmp_path, capsys):
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// idx')
    _write(os.path.join(src, '.editorconfig'), 'root = true')
    config_dir = os.path.join(src, '.config')
    os.makedirs(config_dir)
    _write(os.path.join(config_dir, 'settings.json'), '{}')

    path, _ = bundle.build_zip(
        src,
        nodejs.select('index.js'),
        exclude_patterns=DEFAULT_EXCLUDE_PATTERNS,
        include_hidden=False,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
        assert '.editorconfig' not in names
        assert '.config/settings.json' not in names
    finally:
        os.unlink(path)

    err = capsys.readouterr().err
    assert err.count('Warning: skipped') == 1
    assert '.editorconfig' in err
    assert '.config' in err
    assert '--include-hidden-files' in err


def test_build_zip_excluded_hidden_paths_do_not_warn(tmp_path, capsys):
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// idx')
    _write(os.path.join(src, '.env'), 'SECRET=1')
    git_dir = os.path.join(src, '.git')
    os.makedirs(git_dir)
    _write(os.path.join(git_dir, 'config'), 'ignored')

    path, _ = bundle.build_zip(
        src,
        nodejs.select('index.js'),
        exclude_patterns=DEFAULT_EXCLUDE_PATTERNS,
        include_hidden=False,
    )
    os.unlink(path)

    assert 'Warning: skipped' not in capsys.readouterr().err


def test_build_zip_includes_nonsecret_hidden_when_opted_in(tmp_path):
    # --include-hidden-files ships ordinary dotfiles that are not excluded.
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// idx')
    _write(os.path.join(src, '.editorconfig'), 'root = true')
    path, _ = bundle.build_zip(
        src,
        nodejs.select('index.js'),
        exclude_patterns=DEFAULT_EXCLUDE_PATTERNS,
        include_hidden=True,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
        assert '.editorconfig' in names
    finally:
        os.unlink(path)


def test_build_zip_include_hidden_still_excludes_secrets(tmp_path):
    # Hidden-file opt-in must not disable secret exclusions. Environment
    # files, private keys, and SSH credentials stay out of the bundle.
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// idx')
    _write(os.path.join(src, '.env'), 'DB_PASSWORD=hunter2')
    _write(os.path.join(src, '.env.production'), 'DB_PASSWORD=prod')
    _write(os.path.join(src, 'key.pem'), '-----BEGIN KEY-----')
    _write(os.path.join(src, 'server.key'), 'secret')
    _write(os.path.join(src, 'id_rsa'), 'secret')
    _write(os.path.join(src, '.npmrc'), '//registry.example.com/:_authToken=x')
    _write(os.path.join(src, '.netrc'), 'password secret')
    path, _ = bundle.build_zip(
        src,
        nodejs.select('index.js'),
        exclude_patterns=DEFAULT_EXCLUDE_PATTERNS,
        include_hidden=True,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
        assert '.env' not in names
        assert '.env.production' not in names
        assert 'key.pem' not in names
        assert 'server.key' not in names
        assert 'id_rsa' not in names
        assert '.npmrc' not in names
        assert '.netrc' not in names
        assert 'index.js' in names
    finally:
        os.unlink(path)


def test_build_zip_excludes_nested_cache_dir(tmp_path):
    # Multi-segment patterns match the full path while ordinary dependencies
    # under node_modules remain in the bundle.
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// idx')
    cache_dir = os.path.join(src, 'node_modules', '.cache')
    os.makedirs(cache_dir)
    _write(os.path.join(cache_dir, 'blob'), 'x' * 1000)
    keep_dir = os.path.join(src, 'node_modules', 'left-pad')
    os.makedirs(keep_dir)
    _write(os.path.join(keep_dir, 'index.js'), '// dep')
    path, _ = bundle.build_zip(
        src,
        nodejs.select('index.js'),
        exclude_patterns=DEFAULT_EXCLUDE_PATTERNS,
        include_hidden=False,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
        assert 'node_modules/.cache/blob' not in names
        # A normal dependency under node_modules is still bundled.
        assert 'node_modules/left-pad/index.js' in names
    finally:
        os.unlink(path)


def test_build_zip_excludes_monorepo_cache_dir_with_hidden_opt_in(tmp_path):
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// idx')
    app_dir = os.path.join(src, 'packages', 'app', 'node_modules')
    cache_dir = os.path.join(app_dir, '.cache')
    os.makedirs(cache_dir)
    _write(os.path.join(cache_dir, 'blob'), 'cached')
    keep_dir = os.path.join(app_dir, 'left-pad')
    os.makedirs(keep_dir)
    _write(os.path.join(keep_dir, 'index.js'), '// dep')

    path, _ = bundle.build_zip(
        src,
        nodejs.select('index.js'),
        exclude_patterns=DEFAULT_EXCLUDE_PATTERNS,
        include_hidden=True,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
        assert 'packages/app/node_modules/.cache/blob' not in names
        assert 'packages/app/node_modules/left-pad/index.js' in names
    finally:
        os.unlink(path)


def test_no_wrapper_injected_when_entry_is_none(tmp_path):
    # entry=None means the caller selected the entry out of band (a
    # customer-set AWS_LAMBDA_NODEJS_ENTRYPOINT), so build_zip must ship the
    # tree
    # AS-IS with no generated index.js.
    src = str(tmp_path)
    _write(os.path.join(src, 'server.mjs'), "console.log('hi')")
    _write(os.path.join(src, 'package.json'), '{"type": "module"}')
    path, _ = bundle.build_zip(
        src, None, exclude_patterns=(), include_hidden=False
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
        assert names == {'server.mjs', 'package.json'}
        assert 'index.js' not in names
    finally:
        os.unlink(path)


def test_no_wrapper_when_entry_none_even_with_existing_index_js(tmp_path):
    # A tree that HAS its own index.js is shipped verbatim under entry=None --
    # no WrapperConflictError, and the customer's index.js is untouched.
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// customer index')
    _write(os.path.join(src, 'server.mjs'), '// real server')
    path, _ = bundle.build_zip(
        src, None, exclude_patterns=(), include_hidden=False
    )
    try:
        with zipfile.ZipFile(path) as zf:
            assert zf.read('index.js').decode() == '// customer index'
    finally:
        os.unlink(path)


def test_wrapper_injected_when_entry_is_server_js(tmp_path):
    src = str(tmp_path)
    _write(os.path.join(src, 'server.js'), "console.log('hi')")
    _write(os.path.join(src, 'package.json'), '{"type": "module"}')
    path, _ = bundle.build_zip(
        src,
        nodejs.select('server.js'),
        exclude_patterns=(),
        include_hidden=False,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            wrapper = zf.read('index.js').decode('utf-8')
        assert 'index.js' in names
        assert 'server.js' in names
        # A dynamic import works in both CommonJS and ESM and can load a target
        # from either module system, so the wrapper does not need to infer the
        # module system.
        assert 'const entryPoint = "./server.js";' in wrapper
        assert 'import(entryPoint)' in wrapper
    finally:
        os.unlink(path)


def test_build_zip_normalizes_dot_prefixed_entry(tmp_path):
    src = str(tmp_path)
    _write(os.path.join(src, 'server.js'), "console.log('hi')")

    path, _ = bundle.build_zip(
        src,
        nodejs.select('./server.js'),
        exclude_patterns=(),
        include_hidden=False,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            wrapper = zf.read('index.js').decode('utf-8')
        assert 'const entryPoint = "./server.js";' in wrapper
        assert '././server.js' not in wrapper
    finally:
        os.unlink(path)


def test_build_zip_dot_prefixed_index_does_not_inject_wrapper(tmp_path):
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// customer index')

    path, _ = bundle.build_zip(
        src,
        nodejs.select('./index.js'),
        exclude_patterns=(),
        include_hidden=False,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            assert zf.read('index.js').decode('utf-8') == '// customer index'
    finally:
        os.unlink(path)


@pytest.mark.parametrize(
    'entry,exclude_patterns',
    [
        ('.config/server.js', ()),
        ('private/server.pem', ('*.pem',)),
    ],
)
def test_build_zip_rejects_entry_excluded_from_bundle(
    tmp_path, entry, exclude_patterns
):
    src = str(tmp_path)
    os.makedirs(os.path.dirname(os.path.join(src, entry)), exist_ok=True)
    _write(os.path.join(src, entry), "console.log('hi')")

    with pytest.raises(InvalidSourceError, match='not included'):
        bundle.build_zip(
            src,
            nodejs.select(entry),
            exclude_patterns=exclude_patterns,
            include_hidden=False,
        )


def test_wrapper_escapes_entry_point_for_javascript(tmp_path):
    src = str(tmp_path)
    entry = "server's.js"
    _write(os.path.join(src, entry), "console.log('hi')")
    path, _ = bundle.build_zip(
        src, nodejs.select(entry), exclude_patterns=(), include_hidden=False
    )
    try:
        with zipfile.ZipFile(path) as zf:
            wrapper = zf.read('index.js').decode('utf-8')
        assert "const entryPoint = \"./server's.js\";" in wrapper
        assert 'import(entryPoint)' in wrapper
    finally:
        os.unlink(path)


@pytest.mark.parametrize(
    'pkg_json',
    [
        '{"type": "module"}',
        '{"type": "commonjs"}',
        '{}',
        None,
    ],
)
def test_wrapper_uses_dynamic_import_regardless_of_module_system(
    tmp_path, pkg_json
):
    # Dynamic import works whether Node interprets index.js as CommonJS or ESM
    # and can load a target using either module system.
    src = str(tmp_path)
    _write(os.path.join(src, 'server.cjs'), "console.log('hi')")
    if pkg_json is not None:
        _write(os.path.join(src, 'package.json'), pkg_json)
    path, _ = bundle.build_zip(
        src,
        nodejs.select('server.cjs'),
        exclude_patterns=(),
        include_hidden=False,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            wrapper = zf.read('index.js').decode('utf-8')
        assert 'const entryPoint = "./server.cjs";' in wrapper
        assert 'import(entryPoint)' in wrapper
        # Never emit a bare require()/static import that would break under
        # the opposite module system.
        assert 'require(' not in wrapper
    finally:
        os.unlink(path)


def test_wrapper_refuses_to_overwrite_existing_index_js(tmp_path):
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// existing')
    _write(os.path.join(src, 'server.js'), '// real')
    with pytest.raises(WrapperConflictError) as excinfo:
        bundle.build_zip(
            src,
            nodejs.select('server.js'),
            exclude_patterns=(),
            include_hidden=False,
        )
    assert 'index.js' in str(excinfo.value)


def test_wrapper_replaces_excluded_index_js(tmp_path):
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// excluded')
    _write(os.path.join(src, 'server.js'), '// real')

    path, _ = bundle.build_zip(
        src,
        nodejs.select('server.js'),
        exclude_patterns=('index.js',),
        include_hidden=False,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            wrapper = zf.read('index.js').decode('utf-8')
        assert 'const entryPoint = "./server.js";' in wrapper
    finally:
        os.unlink(path)


def test_wrapper_replaces_symlinked_index_js(tmp_path):
    src = str(tmp_path)
    _write(os.path.join(src, 'linked-index.js'), '// linked')
    _write(os.path.join(src, 'server.js'), '// real')
    os.symlink(
        os.path.join(src, 'linked-index.js'),
        os.path.join(src, 'index.js'),
    )

    path, _ = bundle.build_zip(
        src,
        nodejs.select('server.js'),
        exclude_patterns=(),
        include_hidden=False,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            wrapper = zf.read('index.js').decode('utf-8')
        assert 'linked-index.js' in names
        assert 'const entryPoint = "./server.js";' in wrapper
    finally:
        os.unlink(path)


@pytest.mark.parametrize('name', ['', 'foo bar', 'foo/bar', 'a' * 65])
def test_validate_function_name_rejects_special_chars(name):
    with pytest.raises(InvalidFunctionNameError):
        bundle.validate_function_name(name)


@pytest.mark.parametrize('name', ['a', '-ab', 'ab_', '_cd', 'ef-'])
def test_validate_function_name_rejects_short_or_leading_trailing(name):
    with pytest.raises(InvalidFunctionNameError):
        bundle.validate_function_name(name)


def test_validate_function_name_accepts_valid():
    # Should not raise
    bundle.validate_function_name('my-fn_1')


@pytest.mark.skipif(
    not hasattr(os, 'mkfifo'), reason='mkfifo not available on this platform'
)
def test_build_zip_skips_fifo(tmp_path, capsys):
    # A FIFO in the tree must be skipped: zipfile would block forever
    # trying to read it.
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// idx')
    os.mkfifo(os.path.join(src, 'pipe'))
    path, _ = bundle.build_zip(
        src,
        nodejs.select('index.js'),
        exclude_patterns=(),
        include_hidden=False,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
        assert 'pipe' not in names
        assert 'index.js' in names
        assert 'not a regular file' in capsys.readouterr().err
    finally:
        os.unlink(path)


def test_build_zip_wrapper_entry_is_world_readable(tmp_path):
    src = str(tmp_path)
    _write(os.path.join(src, 'server.js'), '// real')
    path, _ = bundle.build_zip(
        src,
        nodejs.select('server.js'),
        exclude_patterns=(),
        include_hidden=False,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            info = zf.getinfo('index.js')
        assert (info.external_attr >> 16) & 0o777 == 0o644
    finally:
        os.unlink(path)


def test_build_zip_excludes_secrets_case_insensitively(tmp_path):
    # .ENV / SERVER.PEM / ID_RSA must not bypass the exclusions on
    # case-sensitive filesystems.
    src = str(tmp_path)
    _write(os.path.join(src, 'index.js'), '// idx')
    _write(os.path.join(src, '.ENV'), 'SECRET=1')
    _write(os.path.join(src, 'SERVER.PEM'), '-----BEGIN KEY-----')
    _write(os.path.join(src, 'ID_RSA'), 'secret')
    path, _ = bundle.build_zip(
        src,
        nodejs.select('index.js'),
        exclude_patterns=DEFAULT_EXCLUDE_PATTERNS,
        include_hidden=True,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
        assert '.ENV' not in names
        assert 'SERVER.PEM' not in names
        assert 'ID_RSA' not in names
        assert 'index.js' in names
    finally:
        os.unlink(path)


def test_build_zip_removes_temp_file_on_failure(tmp_path, monkeypatch):
    src = str(tmp_path / 'src')
    os.makedirs(src)
    _write(os.path.join(src, 'index.js'), '// existing')
    _write(os.path.join(src, 'server.js'), '// real')
    tmpdir = tmp_path / 'tmpdir'
    tmpdir.mkdir()
    monkeypatch.setattr(tempfile, 'tempdir', str(tmpdir))
    with pytest.raises(WrapperConflictError):
        bundle.build_zip(
            src,
            nodejs.select('server.js'),
            exclude_patterns=(),
            include_hidden=False,
        )
    assert list(tmpdir.iterdir()) == []


def test_remove_bundle_missing_file_is_quiet(tmp_path):
    bundle.remove_bundle(str(tmp_path / 'nope.zip'))


def test_build_zip_selection_without_wrapper_ships_tree_as_is(tmp_path):
    # A runtime that applies its entry through the environment (Python)
    # verifies the module is bundled and injects nothing.
    src = str(tmp_path)
    _write(os.path.join(src, 'app.py'), 'app = 1\n')
    _write(os.path.join(src, 'index.js'), '// unrelated')
    selection = EntrySelection(display='app:app', bundle_path='app.py')
    path, _ = bundle.build_zip(
        src, selection, exclude_patterns=(), include_hidden=False
    )
    try:
        with zipfile.ZipFile(path) as zf:
            assert set(zf.namelist()) == {'app.py', 'index.js'}
            assert zf.read('index.js').decode() == '// unrelated'
    finally:
        os.unlink(path)


def test_build_zip_selection_without_bundle_path_skips_verification(tmp_path):
    src = str(tmp_path)
    os.makedirs(os.path.join(src, 'pkg'))
    _write(os.path.join(src, 'pkg', 'routes.py'), '')
    selection = EntrySelection(display='pkg:app')
    path, _ = bundle.build_zip(
        src, selection, exclude_patterns=(), include_hidden=False
    )
    try:
        with zipfile.ZipFile(path) as zf:
            assert zf.namelist() == ['pkg/routes.py']
    finally:
        os.unlink(path)


def test_build_zip_rejects_missing_selection_bundle_path(tmp_path):
    src = str(tmp_path)
    _write(os.path.join(src, 'other.py'), '')
    selection = EntrySelection(display='app:app', bundle_path='app.py')
    with pytest.raises(InvalidSourceError, match="entry point 'app.py'"):
        bundle.build_zip(
            src, selection, exclude_patterns=(), include_hidden=False
        )


def test_build_zip_wrapper_conflict_names_wrapper_file(tmp_path):
    src = str(tmp_path)
    _write(os.path.join(src, 'main.py'), '')
    _write(os.path.join(src, 'server.py'), '')
    selection = EntrySelection(
        display='server:app',
        bundle_path='server.py',
        wrapper=('main.py', 'from server import app\n'),
    )
    with pytest.raises(WrapperConflictError) as excinfo:
        bundle.build_zip(
            src, selection, exclude_patterns=(), include_hidden=False
        )
    assert 'rename your entry point to main.py' in str(excinfo.value)


@pytest.mark.skipif(
    sys.platform == 'win32',
    reason='symlinks need elevation on Windows',
)
def test_build_zip_appends_runtime_symlink_hint(tmp_path, capsys):
    src = str(tmp_path)
    _write(os.path.join(src, 'main.py'), 'app = 1')
    _write(os.path.join(src, 'real.py'), '')
    os.symlink(os.path.join(src, 'real.py'), os.path.join(src, 'link.py'))
    path, _ = bundle.build_zip(
        src,
        None,
        exclude_patterns=(),
        include_hidden=False,
        symlink_hint='Reinstall with pip.',
    )
    os.unlink(path)
    err = capsys.readouterr().err
    assert 'Reinstall with pip.' in err
    assert 'npm' not in err


def _legacy_write_zip(
    temp_path,
    source_dir,
    selection,
    exclude_patterns,
    include_hidden,
    forced_files,
    symlink_hint=None,
):
    """Copy of bundle._write_zip at 8d5c629108 (helpers shared)."""
    skipped_links = []
    skipped_hidden_paths = []
    bundled_paths = set()
    with zipfile.ZipFile(
        temp_path, mode='w', compression=zipfile.ZIP_DEFLATED
    ) as zf:
        for root, dirs, files in os.walk(source_dir, followlinks=False):
            rel_root = os.path.relpath(root, source_dir).replace(os.sep, '/')
            dirs[:] = [
                d
                for d in dirs
                if bundle._keep_dir(
                    root,
                    rel_root,
                    d,
                    exclude_patterns,
                    include_hidden,
                    skipped_links,
                    skipped_hidden_paths,
                )
            ]
            for fn in files:
                full = os.path.join(root, fn)
                relpath = fn if rel_root == '.' else f'{rel_root}/{fn}'
                is_forced = relpath in forced_files
                if not is_forced and bundle._excluded(
                    fn, relpath, exclude_patterns
                ):
                    continue
                if (
                    not is_forced
                    and not include_hidden
                    and bundle._is_hidden(fn)
                    and fn not in DEFAULT_INCLUDED_HIDDEN_FILES
                    and not bundle._inside_included_hidden_directory(rel_root)
                ):
                    skipped_hidden_paths.append(relpath)
                    continue
                if os.path.islink(full):
                    skipped_links.append(relpath)
                    continue
                if not os.path.isfile(full):
                    continue
                zf.write(full, relpath)
                bundled_paths.add(relpath)
        bundle._warn_skipped_hidden_paths(skipped_hidden_paths)
        bundle._warn_skipped_symlinks(skipped_links, symlink_hint)
        wrapper = selection.wrapper if selection is not None else None
        if wrapper is not None:
            arcname, content = wrapper
            zf.writestr(bundle._wrapper_zipinfo(arcname), content)
        bundle._warn_force_includes(forced_files)


def _golden_tree(tmp_path):
    src = str(tmp_path / 'src')
    for rel, data in [
        ('server.js', '// real\n' * 40),
        ('lib/util.js', 'module.exports = 1;\n'),
        ('lib/deep/more.js', 'x'),
        ('.env', 'SECRET=1'),
        ('.hidden/file', 'h'),
        ('node_modules/dep/index.js', 'dep'),
    ]:
        path = os.path.join(src, *rel.split('/'))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _write(path, data)
    return src


def _bundle_bytes(path):
    with open(path, 'rb') as f:
        return f.read()


@pytest.mark.parametrize('with_wrapper', [False, True])
def test_build_zip_matches_legacy_bytes(tmp_path, with_wrapper, capsys):
    src = _golden_tree(tmp_path)
    if not sys.platform.startswith('win'):
        os.symlink(
            os.path.join(src, 'server.js'), os.path.join(src, 'link.js')
        )
        os.symlink(os.path.join(src, 'lib'), os.path.join(src, 'linkdir'))
    selection = nodejs.select('server.js') if with_wrapper else None
    legacy = str(tmp_path / 'legacy.zip')
    fixed = time.localtime(1_700_000_000)
    with mock.patch.object(bundle.time, 'localtime', return_value=fixed):
        _legacy_write_zip(
            legacy, src, selection, DEFAULT_EXCLUDE_PATTERNS, False, set()
        )
        legacy_err = capsys.readouterr().err
        path, size = bundle.build_zip(
            src,
            selection,
            exclude_patterns=DEFAULT_EXCLUDE_PATTERNS,
            include_hidden=False,
        )
    try:
        assert _bundle_bytes(path) == _bundle_bytes(legacy)
        assert size == os.path.getsize(legacy)
        assert capsys.readouterr().err == legacy_err
    finally:
        os.unlink(path)


@pytest.mark.skipif(
    sys.platform.startswith('win'), reason='symlinks need privileges'
)
def test_build_zip_honors_symlink_skip_policy(tmp_path):
    src = _golden_tree(tmp_path)
    outside = str(tmp_path / 'outside.js')
    _write(outside, 'secret')
    os.symlink(outside, os.path.join(src, 'link.js'))
    fs = LocalFS(FileSystemPolicy(symlinks=SymlinkMode.SKIP))
    path, _ = bundle.build_zip(
        src,
        None,
        exclude_patterns=DEFAULT_EXCLUDE_PATTERNS,
        include_hidden=False,
        fs=fs,
    )
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
        assert 'link.js' not in names
        assert 'server.js' in names
    finally:
        os.unlink(path)
