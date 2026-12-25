# Copyright 2015 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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

import ctypes
import ntpath
import os
import stat
import subprocess

DEFAULT_CONFIG_FILE = 'codedeploy.onpremises.yml'

# Security descriptor for the Windows configuration file: a protected DACL
# (nothing inherited from the directory) granting full control only to
# LocalSystem and Administrators.
_WINDOWS_CONFIG_FILE_SDDL = 'D:P(A;;FA;;;SY)(A;;FA;;;BA)'

# Security descriptor for the Windows configuration directory: owned by
# Administrators, with a protected DACL (nothing inherited from
# C:\ProgramData, where every local user may create folders) granting full
# control only to LocalSystem and Administrators. Both entries are inherited
# by the contents of the directory. This matches the ACL the CodeDeploy agent
# MSI sets on the same directory.
_WINDOWS_CONFIG_DIR_SDDL = 'O:BAD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)'

# LocalSystem and Administrators, the owners install accepts for an existing
# configuration directory and its parent, besides the user running install.
_WINDOWS_TRUSTED_OWNER_SIDS = ('S-1-5-18', 'S-1-5-32-544')


def _windows_sid_to_string(sid):
    """Return the SID at address ``sid`` as a string, such as 'S-1-5-18'."""
    advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)

    to_string = advapi32.ConvertSidToStringSidW
    to_string.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    to_string.restype = ctypes.c_int

    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p

    string_sid = ctypes.c_void_p()
    if not to_string(sid, ctypes.byref(string_sid)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.wstring_at(string_sid.value)
    finally:
        local_free(string_sid)


def _get_windows_owner_sid(path):
    """Return the owner of ``path`` as a string SID."""
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)

    get_info = advapi32.GetNamedSecurityInfoW
    get_info.argtypes = [
        wintypes.LPCWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    get_info.restype = wintypes.DWORD

    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p

    se_file_object = 1
    owner_security_information = 0x00000001

    owner = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    result = get_info(
        path,
        se_file_object,
        owner_security_information,
        ctypes.byref(owner),
        None,
        None,
        None,
        ctypes.byref(descriptor),
    )
    if result != 0:
        raise ctypes.WinError(result)
    try:
        return _windows_sid_to_string(owner)
    finally:
        local_free(descriptor)


def _get_windows_user_sid():
    """Return the SID of the user running this process, as a string."""
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)

    get_current_process = kernel32.GetCurrentProcess
    get_current_process.argtypes = []
    get_current_process.restype = wintypes.HANDLE

    open_token = advapi32.OpenProcessToken
    open_token.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    open_token.restype = wintypes.BOOL

    get_token_info = advapi32.GetTokenInformation
    get_token_info.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    get_token_info.restype = wintypes.BOOL

    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    token_query = 0x0008
    token_user = 1

    token = wintypes.HANDLE()
    if not open_token(get_current_process(), token_query, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD()
        # The first call fails and returns the size the TOKEN_USER needs.
        get_token_info(token, token_user, None, 0, ctypes.byref(size))
        if not size.value:
            raise ctypes.WinError(ctypes.get_last_error())
        buffer = ctypes.create_string_buffer(size.value)
        if not get_token_info(
            token, token_user, buffer, size, ctypes.byref(size)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        # TOKEN_USER starts with a SID_AND_ATTRIBUTES, which starts with a
        # pointer to the SID.
        return _windows_sid_to_string(ctypes.c_void_p.from_buffer(buffer))
    finally:
        close_handle(token)


def _get_windows_reparse_tag(path):
    """Return the reparse tag of ``path``, or 0 if it is not a link."""
    return os.lstat(path).st_reparse_tag


def _makedirs(path):
    """Create ``path`` and its missing parents, if it does not exist."""
    os.makedirs(path, exist_ok=True)


def _create_windows_directory(path, sddl):
    """Create the directory ``path`` with the descriptor in ``sddl``.

    The owner and DACL are set when the directory is created, so it never
    has any other. Return False, and change nothing, if ``path`` exists.
    """
    from ctypes import wintypes

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ('nLength', wintypes.DWORD),
            ('lpSecurityDescriptor', ctypes.c_void_p),
            ('bInheritHandle', wintypes.BOOL),
        ]

    advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)

    convert = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    convert.restype = wintypes.BOOL

    create_directory = kernel32.CreateDirectoryW
    create_directory.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p]
    create_directory.restype = wintypes.BOOL

    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p

    sddl_revision_1 = 1
    error_already_exists = 183

    descriptor = ctypes.c_void_p()
    if not convert(sddl, sddl_revision_1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attributes = SecurityAttributes(
            ctypes.sizeof(SecurityAttributes), descriptor.value, False
        )
        if create_directory(path, ctypes.byref(attributes)):
            return True
        error = ctypes.get_last_error()
        if error == error_already_exists:
            return False
        raise ctypes.WinError(error)
    finally:
        local_free(descriptor)


def _set_windows_security_descriptor(path, sddl):
    """Replace the owner and DACL of ``path`` with those in ``sddl``.

    Both are applied in a single SetNamedSecurityInfoW call, so ``path`` is
    never left with a partially updated ACL. Inheritable entries propagate to
    the existing children that inherit from ``path``.
    """
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)

    convert = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    convert.restype = wintypes.BOOL

    get_owner = advapi32.GetSecurityDescriptorOwner
    get_owner.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    ]
    get_owner.restype = wintypes.BOOL

    get_dacl = advapi32.GetSecurityDescriptorDacl
    get_dacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    ]
    get_dacl.restype = wintypes.BOOL

    set_info = advapi32.SetNamedSecurityInfoW
    set_info.argtypes = [
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    set_info.restype = wintypes.DWORD

    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p

    sddl_revision_1 = 1
    se_file_object = 1
    owner_security_information = 0x00000001
    dacl_security_information = 0x00000004
    protected_dacl_security_information = 0x80000000

    descriptor = ctypes.c_void_p()
    if not convert(sddl, sddl_revision_1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        owner = ctypes.c_void_p()
        owner_defaulted = wintypes.BOOL()
        if not get_owner(
            descriptor, ctypes.byref(owner), ctypes.byref(owner_defaulted)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        dacl_present = wintypes.BOOL()
        dacl = ctypes.c_void_p()
        dacl_defaulted = wintypes.BOOL()
        if not get_dacl(
            descriptor,
            ctypes.byref(dacl_present),
            ctypes.byref(dacl),
            ctypes.byref(dacl_defaulted),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        result = set_info(
            path,
            se_file_object,
            owner_security_information
            | dacl_security_information
            | protected_dacl_security_information,
            owner,
            None,
            dacl,
            None,
        )
        if result != 0:
            raise ctypes.WinError(result)
    finally:
        local_free(descriptor)


def _create_windows_file(path, sddl):
    """Create ``path`` with the DACL in ``sddl`` and return a writable fd.

    Windows ignores the mode passed to os.open, so the file would take its
    ACL from its directory. Here CreateFileW sets the DACL when it creates
    the file, so the file is never accessible with any other ACL.
    CREATE_NEW makes this fail if ``path`` already exists.
    """
    import msvcrt
    from ctypes import wintypes

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ('nLength', wintypes.DWORD),
            ('lpSecurityDescriptor', ctypes.c_void_p),
            ('bInheritHandle', wintypes.BOOL),
        ]

    advapi32 = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)

    convert = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    convert.restype = wintypes.BOOL

    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE

    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p

    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    sddl_revision_1 = 1
    generic_write = 0x40000000
    # No other handle may read, write or delete the file while it is open.
    no_sharing = 0
    create_new = 1
    file_attribute_normal = 0x80
    invalid_handle_value = ctypes.c_void_p(-1).value

    descriptor = ctypes.c_void_p()
    if not convert(sddl, sddl_revision_1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attributes = SecurityAttributes(
            ctypes.sizeof(SecurityAttributes), descriptor.value, False
        )
        handle = create_file(
            path,
            generic_write,
            no_sharing,
            ctypes.byref(attributes),
            create_new,
            file_attribute_normal,
            None,
        )
        if handle is None or handle == invalid_handle_value:
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        local_free(descriptor)
    try:
        return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
    except Exception:
        close_handle(handle)
        raise


class System:
    UNSUPPORTED_SYSTEM_MSG = (
        'Only Ubuntu Server, Red Hat Enterprise Linux Server and '
        'Windows Server operating systems are supported.'
    )

    # Whether install leaves creating the configuration directory and file to
    # create_config_file, which replaces an existing file rather than
    # truncating it in place.
    RECREATE_CONFIG_FILE = False

    def __init__(self, params):
        self.session = params.session
        self.s3 = self.session.create_client('s3', region_name=params.region)

    def validate_administrator(self):
        raise NotImplementedError('validate_administrator')

    def install(self, params):
        raise NotImplementedError('install')

    def uninstall(self, params):
        raise NotImplementedError('uninstall')


class Windows(System):
    CONFIG_DIR = r'C:\ProgramData\Amazon\CodeDeploy'
    CONFIG_FILE = 'conf.onpremises.yml'
    CONFIG_PATH = rf'{CONFIG_DIR}\{CONFIG_FILE}'
    INSTALLER = 'codedeploy-agent.msi'
    # An existing file is replaced rather than truncated, which would keep
    # its ACL and any handles opened to it before.
    RECREATE_CONFIG_FILE = True

    def validate_administrator(self):
        if not ctypes.windll.shell32.IsUserAnAdmin():
            raise RuntimeError(
                'You must run this command as an Administrator.'
            )

    def _secure_config_dir(self):
        r"""Create CONFIG_DIR, or restrict it if it already exists.

        Every local user may create folders under C:\ProgramData. A user who
        owns CONFIG_DIR, or the folder that holds it, could delete the
        configuration file and put their own in its place, whatever the ACL
        of the file itself. Changing the owner and ACL afterwards does not
        stop them, since a handle they opened before keeps the access it was
        opened with. So install stops if either folder already exists and is
        owned by anyone but LocalSystem, Administrators or the user running
        install.
        """
        parent = ntpath.dirname(self.CONFIG_DIR)
        try:
            _makedirs(parent)
            self._validate_config_dir(parent)
            if _create_windows_directory(
                self.CONFIG_DIR, _WINDOWS_CONFIG_DIR_SDDL
            ):
                return
            self._validate_config_dir(self.CONFIG_DIR)
            _set_windows_security_descriptor(
                self.CONFIG_DIR, _WINDOWS_CONFIG_DIR_SDDL
            )
        except OSError as e:
            raise RuntimeError(
                f'Failed to restrict permissions on {self.CONFIG_DIR}: {e}'
            )

    def _validate_config_dir(self, path):
        """Raise RuntimeError unless a trusted account controls ``path``."""
        # A directory the user controls could point somewhere else, and
        # the new ACL would be applied there instead.
        if _get_windows_reparse_tag(path) != 0:
            raise RuntimeError(
                f'{path} is a link to another location. Remove it, '
                'then run install again.'
            )
        owner = _get_windows_owner_sid(path)
        trusted = _WINDOWS_TRUSTED_OWNER_SIDS + (_get_windows_user_sid(),)
        if owner not in trusted:
            raise RuntimeError(
                f'{path} is owned by {owner}, not by LocalSystem, '
                'Administrators or the current user. Its owner could '
                'replace the on-premises instance configuration file. If '
                'you trust the owner, make Administrators the owner of '
                f'{path}. Otherwise, remove it. Then run install again.'
            )

    def create_config_file(self):
        """Replace CONFIG_PATH with a new, empty file and return its fd.

        The new file grants access only to LocalSystem and Administrators,
        whatever the ACL of CONFIG_DIR.
        """
        self._secure_config_dir()
        try:
            # os.remove fails on read-only files, so clear the attribute.
            os.chmod(self.CONFIG_PATH, stat.S_IWRITE)
            os.remove(self.CONFIG_PATH)
        except FileNotFoundError:
            pass
        except PermissionError as e:
            raise RuntimeError(
                'Failed to replace the existing on-premises instance '
                f'configuration file {self.CONFIG_PATH}: {e}. Make sure no '
                'other process has the file open, then run install again.'
            )
        try:
            return _create_windows_file(
                self.CONFIG_PATH, _WINDOWS_CONFIG_FILE_SDDL
            )
        except OSError as e:
            raise RuntimeError(f'Failed to create {self.CONFIG_PATH}: {e}')

    def install(self, params):
        if 'installer' in params:
            self.INSTALLER = params.installer

        process = subprocess.Popen(
            [
                'powershell.exe',
                '-Command',
                'Stop-Service',
                '-Name',
                'codedeployagent',
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        (output, error) = process.communicate()
        not_found = (
            "Cannot find any service with service name 'codedeployagent'"
        )
        if process.returncode != 0 and not_found not in error:
            raise RuntimeError(
                f'Failed to stop the AWS CodeDeploy Agent:\n{error}'
            )

        response = self.s3.get_object(Bucket=params.bucket, Key=params.key)
        with open(self.INSTALLER, 'wb') as f:
            f.write(response['Body'].read())

        subprocess.check_call(
            [
                rf'.\{self.INSTALLER}',
                '/quiet',
                '/l',
                r'.\codedeploy-agent-install-log.txt',
            ],
            shell=True,
        )
        subprocess.check_call(
            [
                'powershell.exe',
                '-Command',
                'Restart-Service',
                '-Name',
                'codedeployagent',
            ]
        )

        process = subprocess.Popen(
            [
                'powershell.exe',
                '-Command',
                'Get-Service',
                '-Name',
                'codedeployagent',
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        (output, error) = process.communicate()
        if "Running" not in output:
            raise RuntimeError(
                'The AWS CodeDeploy Agent did not start after installation.'
            )

    def uninstall(self, params):
        process = subprocess.Popen(
            [
                'powershell.exe',
                '-Command',
                'Stop-Service',
                '-Name',
                'codedeployagent',
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        (output, error) = process.communicate()
        not_found = (
            "Cannot find any service with service name 'codedeployagent'"
        )
        if process.returncode == 0:
            self._remove_agent()
        elif not_found not in error:
            raise RuntimeError(
                f'Failed to stop the AWS CodeDeploy Agent:\n{error}'
            )

    def _remove_agent(self):
        process = subprocess.Popen(
            [
                'wmic',
                'product',
                'where',
                'name="CodeDeploy Host Agent"',
                'call',
                'uninstall',
                '/nointeractive',
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        (output, error) = process.communicate()
        if process.returncode != 0:
            raise RuntimeError(
                f'Failed to uninstall the AWS CodeDeploy Agent:\n{error}'
            )


class Linux(System):
    CONFIG_DIR = '/etc/codedeploy-agent/conf'
    CONFIG_FILE = DEFAULT_CONFIG_FILE
    CONFIG_PATH = f'{CONFIG_DIR}/{CONFIG_FILE}'
    INSTALLER = 'install'

    def validate_administrator(self):
        if os.geteuid() != 0:
            raise RuntimeError('You must run this command as sudo.')

    def install(self, params):
        if 'installer' in params:
            self.INSTALLER = params.installer

        self._update_system(params)
        self._stop_agent(params)

        response = self.s3.get_object(Bucket=params.bucket, Key=params.key)
        with open(self.INSTALLER, 'wb') as f:
            f.write(response['Body'].read())

        subprocess.check_call(['chmod', '+x', f'./{self.INSTALLER}'])

        credentials = self.session.get_credentials()
        environment = os.environ.copy()
        environment['AWS_REGION'] = params.region
        environment['AWS_ACCESS_KEY_ID'] = credentials.access_key
        environment['AWS_SECRET_ACCESS_KEY'] = credentials.secret_key
        if credentials.token is not None:
            environment['AWS_SESSION_TOKEN'] = credentials.token
        subprocess.check_call([f'./{self.INSTALLER}', 'auto'], env=environment)

    def uninstall(self, params):
        process = self._stop_agent(params)
        if process.returncode == 0:
            self._remove_agent(params)

    def _update_system(self, params):
        raise NotImplementedError('preinstall')

    def _remove_agent(self, params):
        raise NotImplementedError('remove_agent')

    def _stop_agent(self, params):
        process = subprocess.Popen(
            ['service', 'codedeploy-agent', 'stop'],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        (output, error) = process.communicate()
        if process.returncode != 0 and params.not_found_msg not in error:
            raise RuntimeError(
                f'Failed to stop the AWS CodeDeploy Agent:\n{error}'
            )
        return process


class Ubuntu(Linux):
    def _update_system(self, params):
        subprocess.check_call(['apt-get', '-y', 'update'])
        subprocess.check_call(['apt-get', '-y', 'install', 'ruby2.0'])

    def _remove_agent(self, params):
        subprocess.check_call(['dpkg', '-r', 'codedeploy-agent'])

    def _stop_agent(self, params):
        params.not_found_msg = 'codedeploy-agent: unrecognized service'
        return Linux._stop_agent(self, params)


class RHEL(Linux):
    def _update_system(self, params):
        subprocess.check_call(['yum', '-y', 'install', 'ruby'])

    def _remove_agent(self, params):
        subprocess.check_call(['yum', '-y', 'erase', 'codedeploy-agent'])

    def _stop_agent(self, params):
        params.not_found_msg = (
            'Redirecting to /bin/systemctl stop  codedeploy-agent.service'
        )
        return Linux._stop_agent(self, params)
