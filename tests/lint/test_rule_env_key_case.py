# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from lint.testing import check_snippet, lines_of

RULE = 'powershell-env-drop-psmodulepath-case-insensitive'
PATH = 'awscli/customizations/update.py'


def test_pr_10845_mixed_case_pop_on_environ_copy():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import os

        def verify(script_path):
            env = os.environ.copy()
            env.pop('PSModulePath', None)
            other = dict(os.environ)
            path = other['Path']
            merged = {**os.environ}
            if 'SystemRoot' in merged:
                del merged['ComSpec']
            return env, path
        ''',
    )
    assert lines_of(vs) == [5, 7, 9, 10]
    assert "'PSModulePath'" in vs[0].message


def test_pr_10672_powershell_launched_with_inherited_env():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import os
        import subprocess

        def _verify_script(self, script_path, ps_exe):
            env = os.environ.copy()
            env['AWS_CLI_VERIFY_PATH'] = script_path
            return subprocess.run(
                [ps_exe, '-NoProfile', '-Command', 'x'], env=env
            )

        def _run(self):
            env = dict(os.environ)
            subprocess.check_call(['powershell.exe', '-c', 'x'], env=env)
        ''',
    )
    assert lines_of(vs) == [7, 13]


def test_good_case_insensitive_filter_and_store():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import os
        import subprocess

        def _verify_script(self, script_path, ps_exe):
            env = {
                key: value
                for key, value in os.environ.items()
                if key.upper() != 'PSMODULEPATH'
            }
            env['AWS_CLI_VERIFY_PATH'] = script_path
            return subprocess.run([ps_exe, '-Command', 'x'], env=env)

        def _run_install(self, cmd, cwd):
            env = os.environ.copy()
            env['NoDefaultCurrentDirectoryInExePath'] = '1'
            env.pop('PATHEXT', None)
            subprocess.Popen(cmd, cwd=cwd, env=env)

        def _launcher(self, f, ps_exe):
            f.write('set PSModulePath=\\n')
            subprocess.run(['cmd.exe', '/c', f.name], env=os.environ.copy())
            subprocess.run([ps_exe], env=None)

        def direct():
            return os.environ.get('ProgramW6432')
        ''',
    )
    assert vs == []


def test_enforced_on_whole_changed_file_and_suppressible():
    src = '''\
    import os
    def f():
        env = os.environ.copy()
        return env.get('Path')  # lint: allow powershell-env-drop-psmodulepath-case-insensitive -- POSIX only
    '''
    assert check_snippet(RULE, PATH, src) == []
    unsuppressed = src.split('  # lint')[0] + '\n'
    vs = check_snippet(
        RULE, PATH, unsuppressed, mode='diff', status='M', added_lines={1}
    )
    assert lines_of(vs) == [4]
