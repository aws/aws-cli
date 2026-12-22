# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from lint.testing import check_snippet, lines_of

RULE = 'windows-system-executables-absolute'
PATH = 'awscli/customizations/codedeploy/systems.py'

BAD = '''\
import os
import shutil
import subprocess


class Windows:
    def install(self):
        subprocess.check_call(
            ['powershell.exe', '-Command', 'Restart-Service', 'agent']
        )
        subprocess.Popen(('cmd', '/c', 'x.bat'))
        os.system('ping -n 3 127.0.0.1')
        return shutil.which('PowerShell.exe')
'''


def test_bare_system_tools_are_flagged():
    vs = check_snippet(RULE, PATH, BAD)
    assert lines_of(vs) == [8, 11, 12, 13]
    assert "'powershell.exe'" in vs[0].message


def test_absolute_or_resolved_paths_are_fine():
    vs = check_snippet(
        RULE,
        PATH,
        '''\
        import os
        import subprocess

        def run(system_dir, ps_exe):
            cmd_exe = os.path.join(system_dir, 'cmd.exe')
            subprocess.run([cmd_exe, '/c', 'x'])
            subprocess.run([ps_exe, '-Command', 'x'])
            subprocess.run(['C:\\\\Windows\\\\System32\\\\ping.exe'])
            subprocess.run(['git', 'status'])
            subprocess.run(_system_exe('powershell.exe'))
        ''',
    )
    assert vs == []


def test_new_vs_base_only_new_launches():
    added = BAD.replace(
        "        return shutil.which('PowerShell.exe')\n",
        "        subprocess.run(['icacls', 'x'])\n"
        "        return shutil.which('PowerShell.exe')\n",
    )
    vs = check_snippet(
        RULE,
        PATH,
        added,
        mode='diff',
        status='M',
        added_lines={13},
        base_source=BAD,
    )
    assert lines_of(vs) == [13]
    assert "'icacls'" in vs[0].message
