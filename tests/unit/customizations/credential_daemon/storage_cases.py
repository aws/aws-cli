# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Where a profile's credentials go, as data: one case per row of five
decision tables.

- T1 (``T1_CASES``): where credentials go without asking.
- T2 (``T2_CASES``): undecided, so ask or use files.
- T3 (``T3_CASES``): refusals before any prompt.
- T4 (``T4_CASES``): what's printed after the decision.
- T5 (``T5_CASES``): the install hint.

Each case gives the inputs a customer controls (the environment, both
config files, a terminal or not, the credential daemon's state, the
command) and what they see (storage and source, a refusal and its exit
code, the lines printed, what's written). Nothing here imports the storage
code: ``storage_adapter`` runs a case against today's API, and a
refactor of the storage code replaces only the adapter, so these cases
prove it changes no behavior.

Case IDs are the tables' row numbers (``T1-4``, ``T2-13``, ``T3-X1``);
a letter adds a variant of the same row (``T1-7b``). Letters from ``n``
on (``T1-3n``) run a T1 row through a command, for what it prints there.
T1's ``U`` is "undecided". T5's rows have no numbers of their own, so its
numbers name its conditions: 1 prints, 2 a source other than DEFAULT, 3
no terminal, 4 no release to install, 5 already installed, 6 a refused
decision, 7 aws signup. IDs are stable: don't renumber, add. SSO rows get
IDs of their own (``T1-D1``, ``T1-MO``, ``T1-MI``, ``T1-PD``, ``T1-FS``,
``T1-RC``), so none of these collide with them.

Placeholders in expected text: ``{home}`` is the test's HOME, and
``{socket}`` is the socket ``AWS_CREDENTIAL_DAEMON_SOCKET`` names.
"""

from dataclasses import dataclass, field

# The credential daemon's state (input D).
RUNNING = 'running'
# Nothing at any socket, and no AWS_CREDENTIAL_DAEMON_SOCKET.
ABSENT = 'absent'
# Something at ~/.aws/credential-daemon.sock that refuses connections:
# installed but not answering.
STOPPED = 'stopped'
# AWS_CREDENTIAL_DAEMON_SOCKET names a socket with nothing there.
SOCKET_VAR_FAILING = 'socket-var-failing'
# AWS_CREDENTIAL_DAEMON_SOCKET is relative, so it's ignored; nothing at
# ~/.aws/credential-daemon.sock.
SOCKET_VAR_RELATIVE = 'socket-var-relative'
# Running, found through ~/.aws/credential-daemon.sock, with a relative
# AWS_CREDENTIAL_DAEMON_SOCKET that's ignored: discovery has a note.
RUNNING_WITH_NOTE = 'running-with-discovery-note'
# A platform the credential daemon doesn't run on, such as Windows.
UNSUPPORTED = 'unsupported'
# ~/.aws/credential-daemon.sock links to nothing, as an uninstall leaves
# it for other users.
DANGLING_LINK = 'dangling-link'
# Running, but served by a process the CLI doesn't trust: another user's.
UNTRUSTED = 'untrusted'
# Something accepts connections at ~/.aws/credential-daemon.sock but never
# answers, as a hung credential daemon does.
NOT_ANSWERING = 'not-answering'

# The command (input C), and its context.
LOGIN = 'aws login'
# aws login --redirect-port 80: a port the credential daemon refuses.
LOGIN_PORT_REFUSED = 'aws login --redirect-port 80'
SIGNUP = 'aws signup'
CONFIGURE_NEW = 'aws configure (new profile)'
CONFIGURE_EXISTING = 'aws configure (existing profile)'

DAEMON = 'daemon'
FILE = 'file'

# No stream is a terminal, as in a script.
NO_TERMINAL = {'stdin': False, 'stdout': False, 'stderr': False}

# Where a decision came from.
ENV = 'ENV'
SAVED = 'SAVED'
NEW_ANSWER = 'NEW_ANSWER'
PROFILE = 'PROFILE'
DEFAULT = 'DEFAULT'
SSO_WITHOUT_ROLE = 'SSO_WITHOUT_ROLE'

# Which storage question is asked (T2 row 14).
SESSION_QUESTION = 'session'
KEYS_QUESTION = 'keys'
# The keys question with AWS_SHARED_CREDENTIALS_FILE=~/work/aws-keys.
KEYS_QUESTION_CUSTOM_FILE = 'keys, custom credentials file'
# The keys question for a profile with an MFA device (mfa_serial).
KEYS_QUESTION_MFA = 'keys, MFA device'
CUSTOM_CREDENTIALS_FILE = {'AWS_SHARED_CREDENTIALS_FILE': '~/work/aws-keys'}

# What aws login's sign-in returned, for the lines after it (T4).
SESSION_ID = 'arn:aws:sts::111111111111:assumed-role/Admin/dev'
PRINCIPAL = SESSION_ID

# An answer of Ctrl-D to the storage question.
EOF = 'eof'

# Exit codes: ConfigurationError, ParamValidationError, Ctrl-C/Ctrl-D.
CONFIG_ERROR = 253
PARAM_ERROR = 252
INTERRUPTED = 130


@dataclass(frozen=True)
class Inputs:
    # The profile the command is for.
    profile: str = 'dev'
    # ~/.aws/config and ~/.aws/credentials, as written.
    config: str = ''
    credentials: str = ''
    # The environment, such as AWS_CREDENTIAL_STORAGE.
    env: dict = field(default_factory=dict)
    # Which streams are terminals. The question and the storage lines need
    # stdin only; the install hint needs stdin and stderr.
    stdin: bool = True
    stdout: bool = True
    stderr: bool = True
    daemon: str = ABSENT
    command: str = LOGIN
    # The answer to the storage question: True, False or EOF.
    answer: object = None
    # Credentials the running credential daemon already has: (name, kind),
    # kind 'login' or 'iam-user'.
    seeded: tuple = ()
    # T4 and T5: the decision the lines are printed for.
    storage: str = None
    source: str = None
    # T5: whether aws configure credential-daemon install has a release for
    # this machine.
    install_supported: bool = True


@dataclass(frozen=True)
class Expected:
    storage: str = None
    source: str = None
    # The refusal's text, or None.
    refusal: str = None
    exit_code: int = None
    # Which question was asked, or None for none.
    question: str = None
    # Everything on stderr and stdout, in order.
    stderr: str = ''
    stdout: str = ''
    # Whether anything was sent to a running credential daemon. None:
    # not checked (no daemon to send to).
    daemon_called: bool = None


@dataclass(frozen=True)
class Case:
    id: str
    inputs: Inputs
    expected: Expected
    # Why the row is what it is, or what in it is surprising.
    note: str = ''


def section(name, **keys):
    """A ``[profile name]`` section for ~/.aws/config."""
    header = 'default' if name == 'default' else f'profile {name}'
    return _section(header, keys)


def credentials_section(name, **keys):
    """A ``[name]`` section for ~/.aws/credentials."""
    return _section(name, keys)


def _section(header, keys):
    lines = [f'[{header}]'] + [
        f'{key} = {value}' for key, value in keys.items()
    ]
    return '\n'.join(lines) + '\n'


# Messages, as today's code words them.
def invalid_env(value):
    return (
        f'Invalid value "{value}" for AWS_CREDENTIAL_STORAGE. '
        'Use "daemon" or "file".'
    )


def invalid_setting(value, where='profile "dev"'):
    return (
        f'Invalid value "{value}" for credential_storage in {where}. '
        'Use "daemon" or "file".'
    )


NOT_ONE_VALUE = (
    'Invalid value for credential_storage in profile "dev": it isn\'t a '
    'single value. Use "daemon" or "file", on the same line as the key.'
)


def sso_without_role_refusal(key='sso_session', profile='dev', saved=False):
    reason = (
        f"Profile '{profile}' has {key} without an account or role, so the "
        "credential daemon can't serve its credentials. "
    )
    if saved:
        return (
            f"{reason}The profile's credential_storage = daemon can't be "
            'used, so nothing was changed. To store them in files, run aws '
            f'configure set credential_storage file --profile {profile} to '
            'change the setting, or run the command again with '
            'AWS_CREDENTIAL_STORAGE=file.'
        )
    return (
        f"{reason}AWS_CREDENTIAL_STORAGE=daemon can't be used for it, so "
        'nothing was changed. To store them in files, run the command again '
        'with AWS_CREDENTIAL_STORAGE=file.'
    )


SSO_WITHOUT_ROLE_NOTE = (
    "Note: Profile 'dev' has sso_session without an account or role, so "
    "the credential daemon can't serve its credentials. They're stored in "
    '~/.aws.\n'
)
PREVIEW_LINE = (
    'Note: The credential daemon support in this build is a developer '
    "preview under active development. Don't use it in production "
    'environments. For more information, see '
    'https://docs.aws.amazon.com/cli/latest/userguide/'
    'cli-authentication-credsd.html\n'
)
SESSION_QUESTION_TEXT = (
    'The credential daemon is installed on this machine. Store this '
    "profile's session there instead of in ~/.aws?\n"
    "Tools built on older AWS SDKs won't be able to use this profile "
    '(see docs for a workaround). [Y/n] '
)
KEYS_QUESTION_TEXT = (
    'Store these keys in the credential daemon instead of '
    '~/.aws/credentials?\n'
    'Programs will get temporary credentials, so some things stop working '
    '(IAM calls without MFA, long presigned URLs).\n'
    "Older AWS SDKs can't use this profile (see docs for a workaround). "
    '[Y/n] '
)
KEYS_QUESTION_CUSTOM_FILE_TEXT = KEYS_QUESTION_TEXT.replace(
    '~/.aws/credentials', '~/work/aws-keys'
)
KEYS_QUESTION_MFA_TEXT = KEYS_QUESTION_TEXT.replace(
    "Older AWS SDKs",
    'This profile has an MFA device (mfa_serial), so programs using it get '
    "no credentials until you run 'aws configure mfa-login', and again "
    'after each MFA session ends.\n'
    "Older AWS SDKs",
)
# The first line of aws login's summary, from the files and the credential
# daemon sign-ins.
UPDATED_LINE = f'\nUpdated profile dev to use {SESSION_ID} credentials.\n'
SIGNED_IN_LINE = f'\nSigned in as {PRINCIPAL}\n'
CANT_BE_USED = (
    "Note: The credential daemon can't be used, so this command keeps "
    'credentials in files, in plaintext: '
)
UNTRUSTED_NOTE = (
    f'{CANT_BE_USED}The credential daemon socket {{home}}/d.sock isn\'t '
    'trusted, so nothing was sent to it: the process serving it runs as '
    "uid {uid}, not as you, root or the socket's owner.\n"
)
NOT_ANSWERING_NOTE = (
    f'{CANT_BE_USED}The credential daemon on '
    "{home}/.aws/credential-daemon.sock didn't respond within the 5-second "
    'call timeout.\n'
)
CANT_BE_USED_NOTE = (
    "Note: The credential daemon can't be used, so this command keeps "
    "credentials in files, in plaintext: The credential daemon isn't "
    "running: can't connect to {home}/.aws/credential-daemon.sock: "
    'Connection refused.\n'
)
SOCKET_VAR_NOTE = (
    'Note: AWS_CREDENTIAL_DAEMON_SOCKET is {socket}, and the credential '
    "daemon can't be used there, so this command keeps credentials in "
    "files, in plaintext: The credential daemon isn't running: can't "
    'connect to {socket}: No such file or directory.\n'
)
RELATIVE_SOCKET_VAR_NOTE = (
    "Note: AWS_CREDENTIAL_DAEMON_SOCKET isn't an absolute path, so it was "
    'ignored: relative/x.sock\n'
)
PORT_REFUSED = (
    '--redirect-port must be between 1024 and 65535 when the credential '
    'daemon signs you in.'
)
DAEMON_LINE = 'Credentials are stored in the credential daemon.\n'
CONFIGURE_DAEMON_LINE = 'Stored in the credential daemon.\n'
PLAINTEXT_LINE = 'Credentials are stored in ~/.aws, in plaintext.\n'
SWITCH = 'aws configure set credential_storage daemon --profile dev'
SAVED_FILE_LINE = (
    "Saved credential_storage = file for 'dev'. To use the credential "
    f'daemon from the next sign-in: {SWITCH}\n'
)
SAVED_KEYS_FILE_LINE = (
    "Saved credential_storage = file for 'dev'. The keys stay in "
    '~/.aws/credentials.\n'
)
SAVED_STORAGE_LINES = (
    'Credentials are stored in ~/.aws, in plaintext '
    '(credential_storage = file).\n'
    f'To use the credential daemon from the next sign-in: {SWITCH}\n'
)
# The note before aws login --redirect-port 80 with files, when the port
# is the only reason the storage question isn't asked.
PORT_NOTE_LINE = (
    "Note: The credential daemon can't listen on port 80, so this sign-in "
    'uses files. To store it in the credential daemon, use a port from 1024 '
    'to 65535.\n'
)
# What aws configure prints first for a profile with nothing set.
CONFIGURE_TIP = (
    '\nTip: You can deliver temporary credentials to the AWS CLI using your '
    "AWS Console session by running the command 'aws login'.\n\n"
)
INSTALL = '(not for production use): aws configure credential-daemon install\n'
SESSION_HINT = (
    'Note: this session is stored unencrypted in ~/.aws/login/cache. A '
    f'developer preview of the AWS credential daemon is available {INSTALL}'
)
KEYS_HINT = (
    "Note: the IAM access keys for 'dev' are stored unencrypted in "
    '~/.aws/credentials. A developer preview of the AWS credential daemon '
    f'is available {INSTALL}'
)


NOT_RUNNING_REMEDY = (
    "install it with 'aws configure credential-daemon install', link its "
    "socket with 'aws configure credential-daemon link', or set "
    'AWS_CREDENTIAL_DAEMON_SOCKET.'
)
START_HINT = f'Start the credential daemon, or {NOT_RUNNING_REMEDY}'
SOCKET_VAR_DOWN = (
    "The credential daemon isn't running: can't connect to {socket}: No "
    f'such file or directory. {START_HINT} Then try again.'
)
NOT_STORED = (
    "The keys for profile 'dev' may not have been stored in the credential "
    'daemon, and nothing was saved to ~/.aws.'
)

SSO_NO_ROLE = section('dev', sso_session='acme')
# A profile that gets its credentials from a role: aws configure writes its
# keys to the files without reading its storage.
ROLE = dict(
    role_arn='arn:aws:iam::111122223333:role/Admin', source_profile='base'
)
SSO_SESSION = '[sso-session acme]\nsso_start_url = https://acme.awsapps.com/start\nsso_region = us-east-1\n'


# T1: where credentials go, without asking. First match wins, in this
# order: 4, 1-3, 5, 6, 7, 8, then undecided. No row reads the
# command, the terminal or the daemon.
T1_CASES = [
    Case(
        'T1-4',
        Inputs(env={'AWS_CREDENTIAL_STORAGE': 'keychain'}),
        Expected(refusal=invalid_env('keychain'), exit_code=CONFIG_ERROR),
    ),
    Case(
        'T1-4a',
        Inputs(
            config=SSO_NO_ROLE + SSO_SESSION,
            env={'AWS_CREDENTIAL_STORAGE': 'keychain'},
        ),
        Expected(refusal=invalid_env('keychain'), exit_code=CONFIG_ERROR),
        note='An invalid variable is refused before rows 1-3 look at it.',
    ),
    Case(
        'T1-4b',
        Inputs(
            config=section('dev', credential_storage='bogus'),
            env={'AWS_CREDENTIAL_STORAGE': 'keychain'},
        ),
        Expected(refusal=invalid_env('keychain'), exit_code=CONFIG_ERROR),
        note="The variable's error comes before the setting's.",
    ),
    Case(
        'T1-1',
        Inputs(
            config=SSO_NO_ROLE + SSO_SESSION,
            env={'AWS_CREDENTIAL_STORAGE': 'daemon'},
        ),
        Expected(refusal=sso_without_role_refusal(), exit_code=CONFIG_ERROR),
    ),
    Case(
        'T1-1a',
        Inputs(
            config=section(
                'dev',
                sso_start_url='https://acme.awsapps.com/start',
                sso_region='us-east-1',
            ),
            env={'AWS_CREDENTIAL_STORAGE': 'daemon'},
        ),
        Expected(
            refusal=sso_without_role_refusal('sso_start_url'),
            exit_code=CONFIG_ERROR,
        ),
    ),
    Case(
        'T1-2',
        Inputs(
            config=SSO_NO_ROLE + SSO_SESSION,
            env={'AWS_CREDENTIAL_STORAGE': 'file'},
        ),
        Expected(storage=FILE, source=ENV),
    ),
    Case(
        'T1-3',
        Inputs(config=SSO_NO_ROLE + SSO_SESSION),
        Expected(storage=FILE, source=SSO_WITHOUT_ROLE),
    ),
    Case(
        'T1-3a',
        Inputs(
            config=section(
                'dev', sso_session='acme', credential_storage='daemon'
            )
            + SSO_SESSION
        ),
        Expected(
            refusal=sso_without_role_refusal(saved=True),
            exit_code=CONFIG_ERROR,
        ),
        note='Refused, naming the setting and how to change it.',
    ),
    Case(
        'T1-3h',
        Inputs(
            config=section(
                'dev', sso_session='acme', credential_storage='daemon'
            )
            + SSO_SESSION,
            env={'AWS_CREDENTIAL_STORAGE': 'daemon'},
        ),
        Expected(refusal=sso_without_role_refusal(), exit_code=CONFIG_ERROR),
        note=(
            'The variable wins over the setting, so the refusal names the '
            'variable: setting credential_storage = file alone would not help.'
        ),
    ),
    Case(
        'T1-3b',
        Inputs(
            config=section(
                'dev', sso_session='acme', credential_daemon='login.x'
            )
            + SSO_SESSION
        ),
        Expected(storage=FILE, source=SSO_WITHOUT_ROLE),
        note='K is ignored for this profile.',
    ),
    Case(
        'T1-3c',
        Inputs(
            config=section(
                'dev', sso_session='acme', credential_storage='bogus'
            )
            + SSO_SESSION
        ),
        Expected(refusal=invalid_setting('bogus'), exit_code=CONFIG_ERROR),
        note='An invalid setting is refused, as on any profile.',
    ),
    Case(
        'T1-3e',
        Inputs(
            config=section(
                'dev', sso_session='acme', credential_storage='file'
            )
            + SSO_SESSION
        ),
        Expected(storage=FILE, source=SSO_WITHOUT_ROLE),
        note='Saying file changes nothing for this profile.',
    ),
    Case(
        'T1-3f',
        Inputs(
            config=section(
                'dev', sso_session='acme', credential_storage='daemon'
            )
            + SSO_SESSION,
            env={'AWS_CREDENTIAL_STORAGE': 'file'},
        ),
        Expected(storage=FILE, source=ENV),
        note="The variable wins, so the refusal's way out works (row 2).",
    ),
    Case(
        'T1-3g',
        Inputs(
            config=section(
                'dev', sso_session='acme', credential_storage='bogus'
            )
            + SSO_SESSION,
            env={'AWS_CREDENTIAL_STORAGE': 'file'},
        ),
        Expected(storage=FILE, source=ENV),
        note='A set variable wins without the setting being read, as T1-5c.',
    ),
    Case(
        'T1-3d',
        Inputs(
            config=SSO_NO_ROLE + SSO_SESSION,
            env={'AWS_CREDENTIAL_STORAGE': ' '},
        ),
        Expected(storage=FILE, source=SSO_WITHOUT_ROLE),
        note='A blank variable is unset.',
    ),
    Case(
        'T1-5',
        Inputs(env={'AWS_CREDENTIAL_STORAGE': 'daemon'}),
        Expected(storage=DAEMON, source=ENV),
    ),
    Case(
        'T1-5a',
        Inputs(
            config=section('dev', credential_storage='daemon'),
            env={'AWS_CREDENTIAL_STORAGE': 'file'},
        ),
        Expected(storage=FILE, source=ENV),
    ),
    Case(
        'T1-5b',
        Inputs(env={'AWS_CREDENTIAL_STORAGE': ' Daemon '}),
        Expected(storage=DAEMON, source=ENV),
        note='Values ignore case and surrounding spaces.',
    ),
    Case(
        'T1-5c',
        Inputs(
            config=section('dev', credential_storage='bogus'),
            env={'AWS_CREDENTIAL_STORAGE': 'file'},
        ),
        Expected(storage=FILE, source=ENV),
        note='A set variable wins without the profile being read.',
    ),
    Case(
        'T1-5d',
        Inputs(
            config=section(
                'dev',
                sso_session='acme',
                sso_account_id='111111111111',
                sso_role_name='Admin',
            )
            + SSO_SESSION,
            env={'AWS_CREDENTIAL_STORAGE': 'daemon'},
        ),
        Expected(storage=DAEMON, source=ENV),
        note='An SSO profile with a role is not rows 1-3.',
    ),
    Case(
        'T1-6',
        Inputs(config=section('dev', credential_storage='yes')),
        Expected(refusal=invalid_setting('yes'), exit_code=CONFIG_ERROR),
    ),
    Case(
        'T1-6a',
        Inputs(config='[profile dev]\ncredential_storage =\n    x = y\n'),
        Expected(refusal=NOT_ONE_VALUE, exit_code=CONFIG_ERROR),
    ),
    Case(
        'T1-6b',
        Inputs(
            credentials=credentials_section('dev', credential_storage='yes')
        ),
        Expected(refusal=invalid_setting('yes'), exit_code=CONFIG_ERROR),
        note='An invalid value in the credentials file counts too.',
    ),
    Case(
        'T1-6c',
        Inputs(
            config=section(
                'dev', credential_storage='yes', credential_daemon='login.x'
            )
        ),
        Expected(refusal=invalid_setting('yes'), exit_code=CONFIG_ERROR),
        note='Row 6 comes before row 8.',
    ),
    Case(
        'T1-7',
        Inputs(config=section('dev', credential_storage='daemon')),
        Expected(storage=DAEMON, source=SAVED),
    ),
    Case(
        'T1-7a',
        Inputs(
            config=section('dev', credential_storage='file'),
            env={'AWS_CREDENTIAL_STORAGE': ''},
        ),
        Expected(storage=FILE, source=SAVED),
        note='An empty variable is unset.',
    ),
    Case(
        'T1-7b',
        Inputs(
            config=section('dev', credential_storage='daemon'),
            credentials=credentials_section('dev', credential_storage='file'),
        ),
        Expected(storage=FILE, source=SAVED),
        note='The credentials file wins, as for every profile key.',
    ),
    Case(
        'T1-7c',
        Inputs(
            credentials=credentials_section('dev', credential_storage='daemon')
        ),
        Expected(storage=DAEMON, source=SAVED),
        note='A value only in the credentials file counts.',
    ),
    Case(
        'T1-7d',
        Inputs(config=section('dev', credential_storage=' File ')),
        Expected(storage=FILE, source=SAVED),
    ),
    Case(
        'T1-7e',
        Inputs(
            config=section(
                'dev', credential_storage='file', credential_daemon='login.x'
            )
        ),
        Expected(storage=FILE, source=SAVED),
        note='A saved no beats credential_daemon.',
    ),
    Case(
        'T1-7f',
        Inputs(
            config=section(
                'dev',
                sso_session='acme',
                sso_account_id='111111111111',
                credential_storage='daemon',
            )
            + SSO_SESSION
        ),
        Expected(storage=DAEMON, source=SAVED),
        note='An account alone makes it a profile with a role.',
    ),
    Case(
        'T1-7g',
        Inputs(
            config=section('default', credential_storage='daemon'),
            profile='default',
        ),
        Expected(storage=DAEMON, source=SAVED),
    ),
    Case(
        'T1-8',
        Inputs(config=section('dev', credential_daemon='login.x')),
        Expected(storage=DAEMON, source=PROFILE),
    ),
    Case(
        'T1-8a',
        Inputs(
            credentials=credentials_section('dev', credential_daemon='login.x')
        ),
        Expected(storage=DAEMON, source=PROFILE),
        note='credential_daemon only in the credentials file counts.',
    ),
    Case(
        'T1-U', Inputs(config=section('dev', region='us-west-2')), Expected()
    ),
    Case(
        'T1-Ua',
        Inputs(),
        Expected(),
        note='A profile in neither file has no answer.',
    ),
    Case(
        'T1-Ub',
        Inputs(
            config=section('default', credential_storage='daemon')
            + section('dev')
        ),
        Expected(),
        note="The default profile's answer isn't inherited.",
    ),
    Case(
        'T1-Uc',
        Inputs(
            config=section(
                'dev',
                sso_session='acme',
                sso_account_id='111111111111',
                sso_role_name='Admin',
            )
            + SSO_SESSION
        ),
        Expected(),
    ),
    Case(
        'T1-Ud',
        Inputs(
            config=section('dev'),
            env={'AWS_CREDENTIAL_STORAGE': '\t'},
        ),
        Expected(),
    ),
]


# T2: undecided, so ask or use files. Run through the command up to the
# browser (aws login) or the store (aws configure); nothing is written
# before the sign-in or store succeeds.
T2_CASES = [
    Case(
        'T2-9',
        Inputs(command=LOGIN_PORT_REFUSED, daemon=RUNNING),
        Expected(
            storage=FILE,
            source=DEFAULT,
            stderr=PORT_NOTE_LINE,
            daemon_called=True,
        ),
        note='The port is why nothing is asked, so a note says so.',
    ),
    Case(
        'T2-9b',
        Inputs(command=LOGIN_PORT_REFUSED, daemon=RUNNING, **NO_TERMINAL),
        Expected(storage=FILE, source=DEFAULT, daemon_called=False),
        note='Nothing would be asked, so no note.',
    ),
    Case(
        'T2-9c',
        Inputs(command=LOGIN_PORT_REFUSED, daemon=STOPPED),
        Expected(storage=FILE, source=DEFAULT),
        note='Nothing would be asked, so no note.',
    ),
    Case(
        'T2-9a',
        Inputs(command=SIGNUP, daemon=RUNNING),
        Expected(storage=FILE, source=DEFAULT, daemon_called=False),
    ),
    Case(
        'T2-10',
        Inputs(**NO_TERMINAL, daemon=RUNNING),
        Expected(storage=FILE, source=DEFAULT, daemon_called=False),
    ),
    Case(
        'T2-10a',
        Inputs(**NO_TERMINAL, daemon=RUNNING, command=CONFIGURE_NEW),
        Expected(storage=FILE, source=DEFAULT, daemon_called=False),
    ),
    Case(
        'T2-10b',
        Inputs(stdout=False, daemon=RUNNING, answer=True),
        Expected(
            storage=DAEMON,
            source=NEW_ANSWER,
            question=SESSION_QUESTION,
            stderr=PREVIEW_LINE,
            daemon_called=True,
        ),
        note='Output piped, such as aws login | tee login.log: asked.',
    ),
    Case(
        'T2-10d',
        Inputs(
            stdout=False, daemon=RUNNING, answer=True, command=CONFIGURE_NEW
        ),
        Expected(
            storage=DAEMON,
            source=NEW_ANSWER,
            question=KEYS_QUESTION,
            stderr=PREVIEW_LINE,
            daemon_called=True,
        ),
        note='aws configure with output piped asks too.',
    ),
    Case(
        'T2-10c',
        Inputs(stdin=False, daemon=RUNNING),
        Expected(storage=FILE, source=DEFAULT, daemon_called=False),
    ),
    Case(
        'T2-11',
        Inputs(daemon=UNSUPPORTED),
        Expected(storage=FILE, source=DEFAULT),
    ),
    Case(
        'T2-11a',
        Inputs(daemon=UNSUPPORTED, command=CONFIGURE_NEW),
        Expected(storage=FILE, source=DEFAULT),
    ),
    Case(
        'T2-12', Inputs(daemon=ABSENT), Expected(storage=FILE, source=DEFAULT)
    ),
    Case(
        'T2-12a',
        Inputs(daemon=SOCKET_VAR_RELATIVE),
        Expected(
            storage=FILE, source=DEFAULT, stderr=RELATIVE_SOCKET_VAR_NOTE
        ),
        note='A relative socket variable gets the discovery note only.',
    ),
    Case(
        'T2-13',
        Inputs(daemon=STOPPED),
        Expected(storage=FILE, source=DEFAULT, stderr=CANT_BE_USED_NOTE),
    ),
    Case(
        'T2-13e',
        Inputs(stdout=False, daemon=STOPPED),
        Expected(storage=FILE, source=DEFAULT, stderr=CANT_BE_USED_NOTE),
        note='Output piped: the note still says why it uses files.',
    ),
    Case(
        'T2-13a',
        Inputs(daemon=SOCKET_VAR_FAILING),
        Expected(storage=FILE, source=DEFAULT, stderr=SOCKET_VAR_NOTE),
    ),
    Case(
        'T2-13b',
        Inputs(daemon=STOPPED, command=CONFIGURE_NEW),
        Expected(storage=FILE, source=DEFAULT, stderr=CANT_BE_USED_NOTE),
    ),
    Case(
        'T2-14',
        Inputs(daemon=RUNNING, answer=True),
        Expected(
            storage=DAEMON,
            source=NEW_ANSWER,
            question=SESSION_QUESTION,
            stderr=PREVIEW_LINE,
            daemon_called=True,
        ),
        note='The preview notice prints right before the question.',
    ),
    Case(
        'T2-14a',
        Inputs(daemon=RUNNING, answer=False),
        Expected(
            storage=FILE,
            source=NEW_ANSWER,
            question=SESSION_QUESTION,
            stderr=PREVIEW_LINE,
            daemon_called=True,
        ),
    ),
    Case(
        'T2-14b',
        Inputs(daemon=RUNNING, answer=True, command=CONFIGURE_NEW),
        Expected(
            storage=DAEMON,
            source=NEW_ANSWER,
            question=KEYS_QUESTION,
            stderr=PREVIEW_LINE,
            daemon_called=True,
        ),
    ),
    Case(
        'T2-14c',
        Inputs(daemon=RUNNING, answer=False, command=CONFIGURE_NEW),
        Expected(
            storage=FILE,
            source=NEW_ANSWER,
            question=KEYS_QUESTION,
            stderr=PREVIEW_LINE,
            daemon_called=True,
        ),
    ),
    Case(
        'T2-14d',
        Inputs(daemon=RUNNING, answer=EOF),
        Expected(
            exit_code=INTERRUPTED,
            question=SESSION_QUESTION,
            stderr=PREVIEW_LINE,
            daemon_called=True,
        ),
        note='Ctrl-D stops the command as Ctrl-C does.',
    ),
    Case(
        'T2-14f',
        Inputs(stderr=False, daemon=RUNNING, answer=True),
        Expected(
            storage=DAEMON,
            source=NEW_ANSWER,
            question=SESSION_QUESTION,
            stderr=PREVIEW_LINE,
            daemon_called=True,
        ),
        note='The question needs stdin only.',
    ),
    Case(
        'T2-14g',
        Inputs(daemon=RUNNING_WITH_NOTE, answer=True),
        Expected(
            storage=DAEMON,
            source=NEW_ANSWER,
            question=SESSION_QUESTION,
            stderr=RELATIVE_SOCKET_VAR_NOTE + PREVIEW_LINE,
            daemon_called=True,
        ),
        note='Discovery notes, then the preview notice, then the question.',
    ),
    Case(
        'T2-14e',
        Inputs(daemon=RUNNING, answer=True, profile='default'),
        Expected(
            storage=DAEMON,
            source=NEW_ANSWER,
            question=SESSION_QUESTION,
            stderr=PREVIEW_LINE,
            daemon_called=True,
        ),
    ),
    Case(
        'T2-12b',
        Inputs(daemon=DANGLING_LINK),
        Expected(storage=FILE, source=DEFAULT),
        note='A link to nothing, as an uninstall leaves it: absent, no note.',
    ),
    Case(
        'T2-13c',
        Inputs(daemon=UNTRUSTED),
        Expected(
            storage=FILE,
            source=DEFAULT,
            stderr=UNTRUSTED_NOTE,
            daemon_called=False,
        ),
        note="An untrusted socket is sent nothing, and isn't asked about.",
    ),
    Case(
        'T2-13d',
        Inputs(daemon=NOT_ANSWERING),
        Expected(storage=FILE, source=DEFAULT, stderr=NOT_ANSWERING_NOTE),
        note='A credential daemon that times out counts as stopped.',
    ),
    Case(
        'T2-14h',
        Inputs(
            daemon=RUNNING,
            answer=True,
            command=CONFIGURE_NEW,
            env=CUSTOM_CREDENTIALS_FILE,
        ),
        Expected(
            storage=DAEMON,
            source=NEW_ANSWER,
            question=KEYS_QUESTION_CUSTOM_FILE,
            stderr=PREVIEW_LINE,
            daemon_called=True,
        ),
        note='The keys question names the credentials file the CLI uses.',
    ),
]


# T1 rows run through the commands, for what they print and refuse there.
T1_COMMAND_CASES = [
    Case(
        'T1-3n',
        Inputs(config=SSO_NO_ROLE + SSO_SESSION, daemon=STOPPED),
        Expected(
            storage=FILE, source=SSO_WITHOUT_ROLE, stderr=SSO_WITHOUT_ROLE_NOTE
        ),
        note='The row 3 note: in a terminal, with a socket here.',
    ),
    Case(
        'T1-3m',
        Inputs(
            config=SSO_NO_ROLE + SSO_SESSION, daemon=STOPPED, **NO_TERMINAL
        ),
        Expected(storage=FILE, source=SSO_WITHOUT_ROLE),
    ),
    Case(
        'T1-3o',
        Inputs(config=SSO_NO_ROLE + SSO_SESSION, daemon=ABSENT),
        Expected(storage=FILE, source=SSO_WITHOUT_ROLE),
        note='No note without a socket.',
    ),
    Case(
        'T1-7n',
        Inputs(
            config=section('dev', credential_storage='file'), daemon=RUNNING
        ),
        Expected(storage=FILE, source=SAVED, daemon_called=False),
        note='A decided profile is not asked, and the daemon is not called.',
    ),
    Case(
        'T1-7o',
        Inputs(
            config=section('dev', credential_storage='daemon'), daemon=RUNNING
        ),
        Expected(storage=DAEMON, source=SAVED, daemon_called=False),
        note='The ready check only probes the socket: nothing is sent.',
    ),
    Case(
        'T1-5n',
        Inputs(
            env={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            daemon=RUNNING,
            command=CONFIGURE_NEW,
        ),
        Expected(storage=DAEMON, source=ENV, daemon_called=True),
        note='The keys are stored: this is the store, not a question.',
    ),
    Case(
        'T1-1n',
        Inputs(
            config=SSO_NO_ROLE + SSO_SESSION,
            env={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            daemon=RUNNING,
        ),
        Expected(
            refusal=sso_without_role_refusal(),
            exit_code=CONFIG_ERROR,
            daemon_called=False,
        ),
    ),
    Case(
        'T1-7p',
        Inputs(
            config=section('dev', credential_storage='daemon'),
            daemon=RUNNING,
            command=CONFIGURE_EXISTING,
        ),
        Expected(storage=DAEMON, source=SAVED, daemon_called=True),
        note=(
            'An existing profile whose storage is '
            'daemon gets the typed keys in the credential daemon, with no '
            'question.'
        ),
    ),
    Case(
        'T1-Un',
        Inputs(
            config=section('dev', mfa_serial='arn:aws:iam::1:mfa/dev'),
            daemon=RUNNING,
            answer=False,
            command=CONFIGURE_NEW,
        ),
        Expected(
            storage=FILE,
            source=NEW_ANSWER,
            question=KEYS_QUESTION_MFA,
            stderr=PREVIEW_LINE,
            daemon_called=True,
        ),
        note=(
            'A profile with only mfa_serial is still new to aws configure, '
            'so the keys question is asked, with its MFA line.'
        ),
    ),
    Case(
        'T1-3p',
        Inputs(
            config=section(
                'dev', sso_session='acme', credential_storage='daemon'
            )
            + SSO_SESSION,
            daemon=RUNNING,
        ),
        Expected(
            refusal=sso_without_role_refusal(saved=True),
            exit_code=CONFIG_ERROR,
            daemon_called=False,
        ),
        note='aws login is refused before any prompt, in a terminal.',
    ),
    Case(
        'T1-3q',
        Inputs(
            config=section(
                'dev', sso_session='acme', credential_storage='daemon'
            )
            + SSO_SESSION,
            daemon=RUNNING,
            **NO_TERMINAL,
        ),
        Expected(
            refusal=sso_without_role_refusal(saved=True),
            exit_code=CONFIG_ERROR,
            daemon_called=False,
        ),
        note='And without one.',
    ),
    Case(
        'T1-3r',
        Inputs(
            config=section(
                'dev', sso_session='acme', credential_storage='bogus'
            )
            + SSO_SESSION,
            daemon=RUNNING,
            **NO_TERMINAL,
        ),
        Expected(
            refusal=invalid_setting('bogus'),
            exit_code=CONFIG_ERROR,
            daemon_called=False,
        ),
    ),
]


UNAVAILABLE_HERE = (
    "The credential daemon isn't available on this platform, so profile "
    "'dev' can't be used here. "
)
USE_FILES_HERE = (
    UNAVAILABLE_HERE + 'To use it on this machine, use files for it: remove '
    'credential_daemon from the profile and any credential_storage = '
    'daemon (or set it to file), then sign in again or enter its keys '
    "with 'aws configure'."
)
USE_FILES_HERE_ENV = (
    UNAVAILABLE_HERE + 'To use it on this machine, use files for it: remove '
    'credential_daemon from the profile and run the command again with '
    'AWS_CREDENTIAL_STORAGE=file.'
)

# T3: refusals before any prompt.
T3_CASES = [
    Case(
        'T3-X1',
        Inputs(
            config=section('dev', credential_storage='daemon'),
            command=LOGIN_PORT_REFUSED,
            daemon=RUNNING,
        ),
        Expected(
            refusal=PORT_REFUSED, exit_code=PARAM_ERROR, daemon_called=False
        ),
    ),
    Case(
        'T3-X1a',
        Inputs(
            config=section('dev', credential_daemon='login.x'),
            command=LOGIN_PORT_REFUSED,
            daemon=RUNNING,
        ),
        Expected(
            refusal=PORT_REFUSED, exit_code=PARAM_ERROR, daemon_called=False
        ),
    ),
    Case(
        'T3-X1b',
        Inputs(
            env={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            command=LOGIN_PORT_REFUSED,
            daemon=RUNNING,
        ),
        Expected(
            refusal=PORT_REFUSED, exit_code=PARAM_ERROR, daemon_called=False
        ),
    ),
    Case(
        'T3-X1c',
        Inputs(
            config=section('dev', credential_storage='file'),
            command=LOGIN_PORT_REFUSED,
            daemon=RUNNING,
        ),
        Expected(storage=FILE, source=SAVED, daemon_called=False),
        note='T1 says files, so the port is fine.',
    ),
    Case(
        'T3-X2',
        Inputs(
            config=section('dev', credential_storage='daemon'), daemon=ABSENT
        ),
        Expected(
            refusal=(
                "The credential daemon isn't running: there's no socket at "
                '{home}/.aws/credential-daemon.sock. '
                f'To use the credential daemon, {NOT_RUNNING_REMEDY} Then '
                'try again, or to use files: aws configure set '
                'credential_storage file --profile dev'
            ),
            exit_code=CONFIG_ERROR,
        ),
        note=(
            'A saved daemon answer: the error ends with the command that '
            'moves the profile to files. With credential_daemon or '
            'AWS_CREDENTIAL_STORAGE it ends as before (the next two cases).'
        ),
    ),
    Case(
        'T3-X2a',
        Inputs(
            config=section('dev', credential_daemon='login.x'),
            daemon=STOPPED,
        ),
        Expected(
            refusal=(
                "The credential daemon isn't running: can't connect to "
                '{home}/.aws/credential-daemon.sock: Connection refused. '
                f'{START_HINT} Then try again.'
            ),
            exit_code=CONFIG_ERROR,
        ),
    ),
    Case(
        'T3-X2b',
        Inputs(
            env={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            daemon=SOCKET_VAR_FAILING,
        ),
        Expected(
            refusal=SOCKET_VAR_DOWN,
            exit_code=CONFIG_ERROR,
        ),
    ),
    Case(
        'T3-X3',
        Inputs(
            config=section('dev', credential_daemon='login.x'),
            env={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            daemon=UNSUPPORTED,
        ),
        Expected(refusal=USE_FILES_HERE_ENV, exit_code=CONFIG_ERROR),
        note='K and E = daemon: the hint names the variable too.',
    ),
    Case(
        'T3-X3a',
        Inputs(
            config=section('dev', credential_daemon='login.x'),
            daemon=UNSUPPORTED,
        ),
        Expected(refusal=USE_FILES_HERE, exit_code=CONFIG_ERROR),
    ),
    Case(
        'T3-X3b',
        Inputs(
            config=section('dev', credential_storage='daemon'),
            daemon=UNSUPPORTED,
        ),
        Expected(
            refusal=UNAVAILABLE_HERE
            + 'To use files for it: aws configure set credential_storage '
            'file --profile dev',
            exit_code=CONFIG_ERROR,
        ),
    ),
    Case(
        'T3-X3c',
        Inputs(env={'AWS_CREDENTIAL_STORAGE': 'daemon'}, daemon=UNSUPPORTED),
        Expected(
            refusal=UNAVAILABLE_HERE
            + 'To use files for it, run the command again with '
            'AWS_CREDENTIAL_STORAGE=file.',
            exit_code=CONFIG_ERROR,
        ),
        note='Four live hint texts today (X3-X3c).',
    ),
    Case(
        'T3-X3d',
        Inputs(
            config=SSO_NO_ROLE + SSO_SESSION,
            env={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            daemon=UNSUPPORTED,
        ),
        Expected(refusal=sso_without_role_refusal(), exit_code=CONFIG_ERROR),
        note=(
            'The hint for where the credential daemon does not run reads '
            'only the variable and credential_storage, not rows 1-3, but '
            'row 1 refuses first, so the difference is unreachable: pinned '
            'here.'
        ),
    ),
    Case(
        'T3-X4',
        Inputs(
            config=section('dev', credential_daemon='keys.dev'),
            daemon=RUNNING,
            seeded=(('keys.dev', 'iam-user'),),
        ),
        Expected(
            refusal=(
                "Profile 'dev' is already configured with Access Key "
                "credentials.\n\nYou may run 'aws login --profile "
                "new-profile-name' to create a new profile with the "
                'specified name. Otherwise you must first manually remove '
                "the existing credentials from 'dev'.\n"
            ),
            exit_code=CONFIG_ERROR,
            daemon_called=True,
        ),
    ),
    Case(
        'T3-X4a',
        Inputs(
            config=section(
                'dev', credential_daemon='keys.dev', credential_storage='file'
            ),
            daemon=RUNNING,
            seeded=(('keys.dev', 'iam-user'),),
        ),
        Expected(
            refusal=(
                "Profile 'dev' is already configured with Access Key "
                'credentials.\n\nTo use files for it, remove '
                "credential_daemon from the profile and run aws configure "
                "--profile dev to enter its keys. Or run aws login --profile "
                "new-profile-name to create a new profile.\n"
            ),
            exit_code=CONFIG_ERROR,
            daemon_called=True,
        ),
        note='Refused when the sign-in would go to files too.',
    ),
    Case(
        'T3-X5',
        Inputs(
            config=section('dev', credential_daemon='login.x'),
            command=SIGNUP,
            daemon=RUNNING,
        ),
        Expected(storage=FILE, source=DEFAULT, daemon_called=False),
        note=(
            'Not refused: today signup uses files with no message on any '
            'profile, and never reads the settings.'
        ),
    ),
    Case(
        'T3-X6',
        Inputs(
            config=section('dev', credential_storage='daemon'),
            command=SIGNUP,
            daemon=RUNNING,
        ),
        Expected(storage=FILE, source=DEFAULT, daemon_called=False),
        note='As X5.',
    ),
    Case(
        'T3-X6a',
        Inputs(
            env={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            command=SIGNUP,
            daemon=RUNNING,
        ),
        Expected(storage=FILE, source=DEFAULT, daemon_called=False),
        note='As X5.',
    ),
    Case(
        'T3-X5a',
        Inputs(
            env={'AWS_CREDENTIAL_STORAGE': 'keychain'},
            command=SIGNUP,
            daemon=RUNNING,
        ),
        Expected(storage=FILE, source=DEFAULT, daemon_called=False),
        note='Signup never reads the variable, so an invalid one is fine.',
    ),
    Case(
        'T3-X5b',
        Inputs(
            config=section('dev', credential_storage='bogus'),
            command=SIGNUP,
            daemon=RUNNING,
        ),
        Expected(storage=FILE, source=DEFAULT, daemon_called=False),
        note='Signup never reads the setting, so an invalid one is fine.',
    ),
    Case(
        'T3-X5c',
        Inputs(
            config=SSO_NO_ROLE + SSO_SESSION,
            env={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            command=SIGNUP,
            daemon=RUNNING,
        ),
        Expected(storage=FILE, source=DEFAULT, daemon_called=False),
        note='Not refused as T1 row 1 would: signup reads nothing.',
    ),
    Case(
        'T3-X7',
        Inputs(
            credentials=credentials_section(
                'dev', credential_daemon='login.x'
            ),
            env={'AWS_CREDENTIAL_STORAGE': 'file'},
            daemon=RUNNING,
            seeded=(('login.x', 'login'),),
        ),
        Expected(
            refusal=(
                "Profile 'dev' sets credential_daemon in ~/.aws/credentials, "
                'which overrides ~/.aws/config. Move it to ~/.aws/config, '
                'then run the command again.'
            ),
            exit_code=CONFIG_ERROR,
            daemon_called=True,
        ),
        note='Moving back to files would clear a key the credentials file sets.',
    ),
    Case(
        'T3-X8',
        Inputs(
            env={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            daemon=SOCKET_VAR_FAILING,
            command=CONFIGURE_NEW,
        ),
        Expected(
            refusal=f'{SOCKET_VAR_DOWN} {NOT_STORED}',
            exit_code=CONFIG_ERROR,
        ),
    ),
    Case(
        'T3-X8a',
        Inputs(
            env={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            daemon=RUNNING,
            command=CONFIGURE_NEW,
            seeded=(('keys.dev', 'iam-user'),),
        ),
        Expected(
            refusal=(
                "The credential daemon already has a credential named "
                "'keys.dev'. Use another profile name."
            ),
            exit_code=CONFIG_ERROR,
            daemon_called=True,
        ),
    ),
]


# T4: what's printed after the decision, once the sign-in or store worked.
T4_CASES = [
    Case(
        'T4-1',
        Inputs(storage=DAEMON, source=NEW_ANSWER, daemon=RUNNING),
        Expected(stdout=SIGNED_IN_LINE + DAEMON_LINE),
    ),
    Case(
        'T4-1a',
        Inputs(storage=DAEMON, source=SAVED, daemon=RUNNING, **NO_TERMINAL),
        Expected(stdout=SIGNED_IN_LINE + DAEMON_LINE),
        note='The daemon line prints even without a terminal.',
    ),
    Case(
        'T4-1b',
        Inputs(storage=DAEMON, source=PROFILE, daemon=RUNNING),
        Expected(stdout=SIGNED_IN_LINE + DAEMON_LINE),
    ),
    Case(
        'T4-1c',
        Inputs(
            storage=DAEMON,
            source=NEW_ANSWER,
            daemon=RUNNING,
            command=CONFIGURE_NEW,
        ),
        Expected(stdout=CONFIGURE_DAEMON_LINE),
        note='No saved line after a yes.',
    ),
    Case(
        'T4-1d',
        Inputs(
            storage=DAEMON,
            source=ENV,
            daemon=RUNNING,
            command=CONFIGURE_NEW,
            **NO_TERMINAL,
        ),
        Expected(stdout=CONFIGURE_DAEMON_LINE),
    ),
    Case(
        'T4-2',
        Inputs(storage=FILE, source=NEW_ANSWER, daemon=RUNNING),
        Expected(stdout=UPDATED_LINE + PLAINTEXT_LINE + SAVED_FILE_LINE),
    ),
    Case(
        'T4-2a',
        Inputs(
            storage=FILE,
            source=NEW_ANSWER,
            daemon=RUNNING,
            command=CONFIGURE_NEW,
        ),
        Expected(stdout=SAVED_KEYS_FILE_LINE),
        note='No plaintext line for configure.',
    ),
    Case(
        'T4-3',
        Inputs(storage=FILE, source=SAVED, daemon=STOPPED),
        Expected(stdout=UPDATED_LINE + SAVED_STORAGE_LINES),
        note='A stopped daemon has a socket, so it counts.',
    ),
    Case(
        'T4-3a',
        Inputs(storage=FILE, source=SAVED, daemon=ABSENT),
        Expected(stdout=UPDATED_LINE),
    ),
    Case(
        'T4-3b',
        Inputs(storage=FILE, source=SAVED, daemon=STOPPED, **NO_TERMINAL),
        Expected(stdout=UPDATED_LINE),
    ),
    Case(
        'T4-3c',
        Inputs(storage=FILE, source=SAVED, daemon=STOPPED, stdout=False),
        Expected(stdout=UPDATED_LINE + SAVED_STORAGE_LINES),
        note='Storage lines need stdin only.',
    ),
    Case(
        'T4-3d',
        Inputs(storage=FILE, source=SAVED, daemon=STOPPED, stdin=False),
        Expected(stdout=UPDATED_LINE),
    ),
    Case(
        'T4-4',
        Inputs(storage=FILE, source=ENV, daemon=STOPPED),
        Expected(stdout=UPDATED_LINE + PLAINTEXT_LINE),
    ),
    Case(
        'T4-4a',
        Inputs(storage=FILE, source=ENV, daemon=ABSENT),
        Expected(stdout=UPDATED_LINE),
    ),
    Case(
        'T4-4b',
        Inputs(storage=FILE, source=ENV, daemon=STOPPED, **NO_TERMINAL),
        Expected(stdout=UPDATED_LINE),
    ),
    Case(
        'T4-4c',
        Inputs(
            storage=FILE, source=ENV, daemon=STOPPED, command=CONFIGURE_NEW
        ),
        Expected(),
        note='aws configure prints no plaintext line, unlike aws login.',
    ),
    Case(
        'T4-5',
        Inputs(storage=FILE, source=DEFAULT, daemon=STOPPED),
        Expected(stdout=UPDATED_LINE),
    ),
    Case(
        'T4-5a',
        Inputs(storage=FILE, source=SSO_WITHOUT_ROLE, daemon=STOPPED),
        Expected(stdout=UPDATED_LINE),
        note="The row 3 note already said where (T1-3n).",
    ),
    Case(
        'T4-5b',
        Inputs(
            storage=FILE,
            source=DEFAULT,
            daemon=STOPPED,
            command=CONFIGURE_NEW,
        ),
        Expected(),
    ),
    Case(
        'T4-2b',
        Inputs(
            storage=FILE, source=NEW_ANSWER, daemon=RUNNING, profile='my dev'
        ),
        Expected(
            stdout=(
                f'\nUpdated profile my dev to use {SESSION_ID} credentials.\n'
                + PLAINTEXT_LINE
                + "Saved credential_storage = file for 'my dev'. To use the "
                'credential daemon from the next sign-in: aws configure set '
                "credential_storage daemon --profile 'my dev'\n"
            )
        ),
        note='The switch command quotes a name with a space for the shell.',
    ),
    Case(
        'T4-2c',
        Inputs(
            storage=FILE,
            source=NEW_ANSWER,
            daemon=RUNNING,
            command=CONFIGURE_NEW,
            env=CUSTOM_CREDENTIALS_FILE,
        ),
        Expected(
            stdout=(
                "Saved credential_storage = file for 'dev'. The keys stay in "
                '~/work/aws-keys.\n'
            )
        ),
        note='The saved line names the credentials file the CLI uses.',
    ),
]


# T5: the install hint, on stderr, after the file write.
T5_CASES = [
    Case(
        'T5-1',
        Inputs(storage=FILE, source=DEFAULT),
        Expected(stderr=SESSION_HINT),
    ),
    Case(
        'T5-1a',
        Inputs(command=CONFIGURE_NEW),
        Expected(stdout=CONFIGURE_TIP, stderr=KEYS_HINT),
        note='aws configure decides itself: a new profile, no daemon.',
    ),
    Case(
        'T5-1c',
        Inputs(storage=FILE, source=DEFAULT, daemon=DANGLING_LINK),
        Expected(stderr=SESSION_HINT),
        note="A link to nothing isn't an installed credential daemon.",
    ),
    Case(
        'T5-1b',
        Inputs(
            config=section('dev', region='us-west-2'),
            command=CONFIGURE_EXISTING,
        ),
        Expected(stderr=KEYS_HINT),
        note='An existing profile with no answer counts as DEFAULT.',
    ),
    Case('T5-2', Inputs(storage=FILE, source=SAVED), Expected()),
    Case('T5-2a', Inputs(storage=FILE, source=ENV), Expected()),
    Case('T5-2b', Inputs(storage=FILE, source=NEW_ANSWER), Expected()),
    Case('T5-2c', Inputs(storage=FILE, source=SSO_WITHOUT_ROLE), Expected()),
    Case(
        'T5-2d',
        Inputs(
            config=section('dev', credential_storage='file'),
            command=CONFIGURE_EXISTING,
        ),
        Expected(),
    ),
    Case(
        'T5-2e',
        Inputs(
            config=section('dev', region='us-west-2'),
            env={'AWS_CREDENTIAL_STORAGE': 'file'},
            command=CONFIGURE_EXISTING,
        ),
        Expected(),
    ),
    Case(
        'T5-3',
        Inputs(storage=FILE, source=DEFAULT, **NO_TERMINAL),
        Expected(),
    ),
    Case(
        'T5-3a',
        Inputs(storage=FILE, source=DEFAULT, stdout=False),
        Expected(stderr=SESSION_HINT),
        note='The hint needs stdin and stderr only.',
    ),
    Case(
        'T5-3b',
        Inputs(storage=FILE, source=DEFAULT, stderr=False),
        Expected(),
    ),
    Case(
        'T5-3c',
        Inputs(storage=FILE, source=DEFAULT, stdin=False),
        Expected(),
    ),
    Case(
        'T5-4',
        Inputs(storage=FILE, source=DEFAULT, install_supported=False),
        Expected(),
    ),
    Case(
        'T5-5',
        Inputs(storage=FILE, source=DEFAULT, daemon=STOPPED),
        Expected(),
        note='Something is at the socket: installed.',
    ),
    Case(
        'T5-6',
        Inputs(
            config=section('dev', credential_storage='bogus', **ROLE),
            command=CONFIGURE_EXISTING,
        ),
        Expected(),
        note=(
            "A role profile's keys go to the files without reading its "
            'storage, so the invalid credential_storage is never refused.'
        ),
    ),
    Case(
        'T5-6a',
        Inputs(
            config=section('dev', region='us-west-2', **ROLE),
            env={'AWS_CREDENTIAL_STORAGE': 'keychain'},
            command=CONFIGURE_EXISTING,
        ),
        Expected(),
    ),
    Case(
        'T5-6b',
        Inputs(
            config=section('dev', sso_session='acme', **ROLE) + SSO_SESSION,
            env={'AWS_CREDENTIAL_STORAGE': 'daemon'},
            command=CONFIGURE_EXISTING,
        ),
        Expected(),
        note=(
            "role_arn gives the profile its credentials, so its keys go to "
            'the files without reading its storage: the variable is never '
            'refused, and no hint.'
        ),
    ),
    Case(
        'T5-7',
        Inputs(storage=FILE, source=DEFAULT, command=SIGNUP),
        Expected(),
        note="Signup keeps its session in a file by design: no hint.",
    ),
]


# The command each case runs through: T2 and T3 rows, and T1 rows whose
# output a command shows.
PREPARE_CASES = T1_COMMAND_CASES + T2_CASES + T3_CASES
ALL_CASES = T1_CASES + PREPARE_CASES + T4_CASES + T5_CASES
