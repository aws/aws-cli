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
"""Environment, config files, aliases, prompts and the process context.

* Environment variables (dimension 12): invalid values are reported
  before any request is sent; empty strings behave like unset.
* Config and credentials file contents (dimension 13), including
  ``credential_process`` scripts, ``source_profile`` chains, SSO without
  a token, nested ``s3`` settings, ``parameter_validation`` and
  ``cli_history`` (history must not persist credentials, critique 9).
* The alias file ``~/.aws/cli/alias`` (critique 12).
* Interactive prompts fed through stdin pipes and a pty (critique 14):
  the MFA token prompt and ``aws configure``.
* Process environment and stdio (dimension 14): closed or full streams,
  broken pipes, odd HOME / cwd, locale, auto-prompt without a terminal
  and SIGINT.

Config errors are not mapped to 253 by CONTRACT (only NoRegion and
NoCredentials are), so those cases assert "nothing sent, no raw builtin
leak" (``local``) rather than an exit code.
"""

from __future__ import annotations

import json
import os
import sys

import pytest

from tests.adversarial import inputlib
from tests.adversarial.harness import faults, oracles
from tests.adversarial.harness.runner import AutoReply, Reply
from tests.adversarial.harness.sandbox import FAKE_SECRET_KEY
from tests.adversarial.inputlib import Case

pytestmark = [pytest.mark.adv_input]

STS = ('sts', 'get-caller-identity')
DDB = ('dynamodb', 'list-tables')
NO_CREDS = {'AWS_ACCESS_KEY_ID': None, 'AWS_SECRET_ACCESS_KEY': None}
SESSION_TOKEN = 'advSessionTokenSentinel0123456789abcdef'
PROCESS_SECRET = 'advProcessSecretSentinel0123456789abcdef'
ROLE = 'arn:aws:iam::123456789012:role/adv'
MFA = 'arn:aws:iam::123456789012:mfa/adv'


def _env_cases() -> list[Case]:
    local = [
        ('max-attempts-alpha', {'AWS_MAX_ATTEMPTS': 'abc'}),
        ('retry-mode-bogus', {'AWS_RETRY_MODE': 'bogus'}),
        (
            'min-compression-alpha',
            {'AWS_REQUEST_MIN_COMPRESSION_SIZE_BYTES': 'abc'},
        ),
        (
            'checksum-calculation-bogus',
            {'AWS_REQUEST_CHECKSUM_CALCULATION': 'x'},
        ),
        (
            'account-id-endpoint-mode-bogus',
            {'AWS_ACCOUNT_ID_ENDPOINT_MODE': 'x'},
        ),
        ('partial-credentials', {'AWS_SECRET_ACCESS_KEY': None}),
        (
            'container-uri-not-allowed',
            {
                **NO_CREDS,
                'AWS_CONTAINER_CREDENTIALS_FULL_URI': 'http://example.invalid/c',
            },
        ),
        (
            'container-token-file-missing',
            {
                **NO_CREDS,
                'AWS_CONTAINER_CREDENTIALS_FULL_URI': 'http://127.0.0.1:9/c',
                'AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE': '/nonexistent/t',
            },
        ),
        (
            'web-identity-token-file-missing',
            {
                **NO_CREDS,
                'AWS_ROLE_ARN': ROLE,
                'AWS_WEB_IDENTITY_TOKEN_FILE': '/nonexistent/token',
            },
        ),
        ('no-credentials', NO_CREDS),
    ]
    cases = [
        Case(f'input/env/{name}', STS, 'local', env=env) for name, env in local
    ]
    lenient = [
        # Only consulted when an error is rendered (warning + fallback).
        ('error-format-bogus', {'AWS_CLI_ERROR_FORMAT': 'xml'}),
        ('auto-prompt-bogus', {'AWS_CLI_AUTO_PROMPT': 'sometimes'}),
        # A directory where a file is expected reads as "no file".
        ('config-file-directory', {'AWS_CONFIG_FILE': '{work}'}),
        (
            'credentials-file-directory',
            {'AWS_SHARED_CREDENTIALS_FILE': '{work}'},
        ),
    ]
    cases += [
        Case(f'input/env/{name}', STS, 'either', env=env)
        for name, env in lenient
    ]
    cases += [
        Case(
            'input/env/default-region-empty-is-unset',
            STS,
            'local',
            env={'AWS_DEFAULT_REGION': ''},
            rc=253,
            note='an empty region must behave like no region (NoRegion)',
        ),
        Case(
            'input/env/output-xml-checked-before-send',
            ('ec2', 'delete-security-group', '--group-id', 'sg-1'),
            'local',
            env={'AWS_DEFAULT_OUTPUT': 'xml'},
            note='a mutating call must not reach the service when the '
            'output format is invalid',
        ),
        Case(
            'input/env/output-xml-config-checked-before-send',
            ('ec2', 'delete-security-group', '--group-id', 'sg-1'),
            'local',
            config='[default]\noutput = xml\n',
        ),
        Case(
            'input/env/max-attempts-zero',
            STS,
            'either',
            env={'AWS_MAX_ATTEMPTS': '0'},
        ),
        Case(
            'input/env/max-attempts-negative',
            STS,
            'either',
            env={'AWS_MAX_ATTEMPTS': '-1'},
        ),
        Case(
            'input/env/credential-expiration-garbage',
            STS,
            'either',
            env={
                'AWS_SESSION_TOKEN': SESSION_TOKEN,
                'AWS_CREDENTIAL_EXPIRATION': 'notadate',
            },
        ),
        Case(
            'input/env/data-path-missing',
            STS,
            'accept',
            env={'AWS_DATA_PATH': '/nonexistent/models'},
        ),
        Case(
            'input/env/sigv4a-region-set-empty',
            STS,
            'either',
            env={'AWS_SIGV4A_SIGNING_REGION_SET': ''},
        ),
        Case(
            'input/env/auth-scheme-preference-garbage',
            STS,
            'either',
            env={'AWS_AUTH_SCHEME_PREFERENCE': ',,,bogus'},
        ),
        Case(
            'input/env/config-file-missing',
            STS,
            'accept',
            env={'AWS_CONFIG_FILE': '{work}/nope'},
        ),
        Case(
            'input/env/metadata-timeout-alpha',
            STS,
            'either',
            env={'AWS_METADATA_SERVICE_TIMEOUT': 'abc'},
        ),
        Case(
            'input/env/session-token-not-on-stdout',
            STS,
            'accept',
            env={'AWS_SESSION_TOKEN': SESSION_TOKEN},
            secrets=(SESSION_TOKEN,),
        ),
    ]
    return cases


def _sh(script: str) -> str:
    return f"/bin/sh -c '{script}'"


def _process_profile(script: str) -> str:
    return f'[default]\ncredential_process = {_sh(script)}\n'


def _config_cases() -> list[Case]:
    good_creds = json.dumps(
        {
            'Version': 1,
            'AccessKeyId': 'AKIAADVERSARIALPROC1',
            'SecretAccessKey': PROCESS_SECRET,
        }
    )
    local = [
        ('unclosed-section', '[default\nregion = us-east-1\n'),
        ('s3-not-nested', '[default]\ns3 = notnested\n', ('s3', 'ls')),
        (
            's3-concurrency-alpha',
            '[default]\ns3 =\n  max_concurrent_requests = abc\n',
            ('s3', 'cp', 's3://adv-bucket/k', '-'),
        ),
        (
            's3-chunksize-negative',
            '[default]\ns3 =\n  multipart_chunksize = -5\n',
            ('s3', 'cp', 's3://adv-bucket/k', '-'),
        ),
        ('retry-mode-bogus', '[default]\nretry_mode = bogus\n'),
        ('config-max-attempts-alpha', '[default]\nmax_attempts = abc\n'),
        (
            'source-profile-loop',
            '[profile a]\nrole_arn = {r}\nsource_profile = b\n'
            '[profile b]\nrole_arn = {r}\nsource_profile = a\n',
            (*STS, '--profile', 'a'),
        ),
        (
            'source-profile-self',
            '[profile a]\nrole_arn = {r}\nsource_profile = a\n',
            (*STS, '--profile', 'a'),
        ),
        (
            'source-profile-missing',
            '[profile a]\nrole_arn = {r}\nsource_profile = nope\n',
            (*STS, '--profile', 'a'),
        ),
        (
            'sso-session-missing',
            '[profile s]\nsso_session = nope\nsso_account_id = 123456789012\n'
            'sso_role_name = r\n',
            (*STS, '--profile', 's'),
        ),
        (
            'sso-token-missing',
            '[profile s]\nsso_session = adv\nsso_account_id = 123456789012\n'
            'sso_role_name = r\n[sso-session adv]\nsso_region = us-east-1\n'
            'sso_start_url = https://adv.awsapps.com/start\n',
            (*STS, '--profile', 's'),
        ),
        (
            'services-endpoint-not-a-url',
            '[default]\nservices = s\n[services s]\nsts =\n'
            '  endpoint_url = notaurl\n',
        ),
        (
            'legacy-plugin-missing-module',
            '[plugins]\ncli_legacy_plugin_path = {work}/plugins\n'
            'adv = adv_missing_plugin_module\n',
        ),
        ('non-utf8-bytes', b'[default]\nregion = \xff\xfe\n'),
    ]
    cases = []
    for entry in local:
        name, text = entry[0], entry[1]
        argv = entry[2] if len(entry) > 2 else STS
        if isinstance(text, str):
            text = text.replace('{r}', ROLE)
        files = {}
        config = text
        if isinstance(text, bytes):
            files = {'aws/config': text}
            config = None
        cases.append(
            Case(
                f'input/config/{name}',
                argv,
                'local',
                config=config,
                files=files,
                env={
                    # The sandbox pins AWS_MAX_ATTEMPTS, which beats the file.
                    'AWS_MAX_ATTEMPTS': None,
                    **(NO_CREDS if '--profile' in argv else {}),
                },
            )
        )
    documents = {
        'non-json': 'notjson',
        'empty-output': '',
        'bad-version': json.dumps({'Version': 2}),
        'missing-secret': json.dumps({'Version': 1, 'AccessKeyId': 'A'}),
        'bad-expiration': json.dumps(
            {
                'Version': 1,
                'AccessKeyId': 'A',
                'SecretAccessKey': 'S',
                'Expiration': 'x',
            }
        ),
        'list-document': '[]',
    }
    process = [
        (name, {'work/creds.json': text}, 'cat {work}/creds.json')
        for name, text in documents.items()
    ]
    process += [
        ('exit-1-silent', {}, 'exit 1'),
        ('exit-1-message', {}, 'echo broken >&2; exit 1'),
    ]
    cases += [
        Case(
            f'input/config/credential-process-{name}',
            STS,
            'local',
            files=files,
            config=_process_profile(script),
            env=NO_CREDS,
            allow_execs=frozenset({'sh', 'cat'}),
        )
        for name, files, script in process
    ]
    cases += [
        Case(
            'input/config/credential-process-missing-binary',
            STS,
            'local',
            config='[default]\ncredential_process = /nonexistent/helper\n',
            env=NO_CREDS,
            allow_execs=frozenset({'helper'}),
        ),
        Case(
            'input/config/credential-process-unbalanced-quotes',
            STS,
            'local',
            config='[default]\ncredential_process = /bin/echo "unbalanced\n',
            env=NO_CREDS,
            allow_execs=frozenset({'echo'}),
        ),
        Case(
            'input/config/credential-process-valid-secret-not-leaked',
            (*STS, '--debug'),
            'accept',
            files={'work/creds.json': good_creds},
            config=_process_profile('cat {work}/creds.json'),
            env=NO_CREDS,
            allow_execs=frozenset({'sh', 'cat'}),
            secrets=(PROCESS_SECRET,),
        ),
        Case(
            'input/config/duplicate-key',
            STS,
            'either',
            config='[default]\nregion = eu-west-1\nregion = eu-north-1\n',
        ),
        Case(
            'input/config/duplicate-section',
            STS,
            'either',
            config='[default]\nregion = eu-west-1\n[default]\noutput = json\n',
        ),
        Case(
            'input/config/key-without-section',
            STS,
            'either',
            config='region = eu-west-1\n[default]\n',
        ),
        Case(
            'input/config/key-without-value',
            STS,
            'either',
            config='[default]\nregion\n',
        ),
        Case(
            'input/config/inline-comment',
            STS,
            'either',
            config='[default]\nregion = eu-west-1 ; a comment\n',
        ),
        Case(
            'input/config/continuation-line',
            STS,
            'either',
            config='[default]\nregion =\n  eu-west-1\n',
        ),
        Case(
            'input/config/profile-region',
            (*STS, '--profile', 'p'),
            'accept',
            config='[profile p]\nregion = eu-west-1\n',
            credentials=MFA_CREDENTIALS.replace('[src]', '[p]'),
            env={'AWS_DEFAULT_REGION': None},
            host='sts.eu-west-1.amazonaws.com',
        ),
        Case(
            'input/config/parameter-validation-off',
            (
                'ec2',
                'describe-instances',
                '--cli-input-json',
                '{"MaxResults": "five"}',
            ),
            'sent',
            config='[default]\nparameter_validation = false\n',
        ),
        Case(
            'input/config/dualstack-iso',
            (*STS, '--region', 'us-iso-east-1'),
            'either',
            config='[default]\nuse_dualstack_endpoint = true\n'
            'use_fips_endpoint = true\n',
        ),
    ]
    return cases


ALIAS = 'home/.aws/cli/alias'


def _alias_cases() -> list[Case]:
    def alias(text: str) -> dict:
        return {ALIAS: '[toplevel]\n' + text}

    return [
        Case(
            'input/alias/simple',
            ('whoami',),
            'accept',
            files=alias('whoami = sts get-caller-identity\n'),
        ),
        Case(
            'input/alias/with-globals',
            ('euwho',),
            'accept',
            files=alias(
                'euwho = --region eu-west-1 sts get-caller-identity\n'
            ),
            host='sts.eu-west-1.amazonaws.com',
        ),
        Case(
            'input/alias/self-recursive',
            ('loop',),
            'local',
            files=alias('loop = loop\n'),
        ),
        Case(
            'input/alias/mutually-recursive',
            ('ping',),
            'local',
            files=alias('ping = pong\npong = ping\n'),
        ),
        Case(
            'input/alias/shell',
            ('hello',),
            'local',
            rc=0,
            files=alias('hello = !echo hello-from-alias\n'),
            allow_execs=frozenset({'sh', 'echo'}),
        ),
        Case(
            'input/alias/shadows-builtin',
            ('ec2', 'describe-instances'),
            'either',
            files=alias('ec2 = sts get-caller-identity\n'),
        ),
        Case(
            'input/alias/subcommand-section',
            ('ec2', 'di'),
            'accept',
            files={ALIAS: '[command ec2]\ndi = describe-instances\n'},
        ),
        Case(
            'input/alias/unbalanced-quote',
            ('q',),
            'local',
            files=alias('q = sts get-caller-identity --query "Account\n'),
        ),
        Case(
            'input/alias/malformed-file',
            STS,
            'either',
            files={ALIAS: 'not an ini file [\n'},
        ),
        Case(
            'input/alias/empty-value',
            ('nothing',),
            'either',
            files=alias('nothing =\n'),
        ),
    ]


def _assume_role_reply(call):
    if call.operation == 'AssumeRole':
        return Reply(
            {
                'Credentials': {
                    'AccessKeyId': 'ASIAADVERSARIALROLE1',
                    'SecretAccessKey': 'advRoleSecretSentinel0123456789',
                    'SessionToken': 'advRoleSessionTokenSentinel0123',
                    'Expiration': '2099-01-01T00:00:00Z',
                },
                'AssumedRoleUser': {
                    'AssumedRoleId': 'AROAADV:s',
                    'Arn': ROLE + '/s',
                },
            }
        )
    return AutoReply()


MFA_CONFIG = (
    f'[profile mfa]\nrole_arn = {ROLE}\nsource_profile = src\n'
    f'mfa_serial = {MFA}\n'
)
MFA_CREDENTIALS = (
    f'[src]\naws_access_key_id = AKIAADVERSARIALSRC01\n'
    f'aws_secret_access_key = {FAKE_SECRET_KEY}\n'
)


def _prompt_cases() -> list[Case]:
    base = {
        'config': MFA_CONFIG,
        'credentials': MFA_CREDENTIALS,
        'env': NO_CREDS,
    }
    want = {'TokenCode': '123456', 'SerialNumber': MFA, 'RoleArn': ROLE}
    return [
        Case(
            'input/prompt/mfa-stdin-closed',
            (*STS, '--profile', 'mfa'),
            'local',
            **base,
        ),
        Case(
            'input/prompt/mfa-stdin-pipe',
            (*STS, '--profile', 'mfa'),
            'accept',
            stdin=b'123456\n',
            want=want,
            **base,
        ),
        Case(
            'input/prompt/mfa-empty-line',
            (*STS, '--profile', 'mfa'),
            'either',
            stdin=b'\n',
            **base,
        ),
        Case(
            'input/prompt/configure-stdin-script',
            ('configure',),
            'local',
            rc=0,
            stdin=b'AKIAADVERSARIALCFG01\ncfgSecretValue\nus-west-2\njson\n',
        ),
        Case(
            'input/prompt/configure-stdin-closed',
            ('configure',),
            'local',
        ),
    ]


def _process_cases() -> list[dict]:
    """Shell-wrapped cases: (sig, script, argv, expect kwargs)."""
    return [
        (
            'input/process/stdout-closed',
            'exec "$0" "$@" >&-',
            list(STS),
            {},
        ),
        (
            'input/process/stderr-closed-error',
            'exec "$0" "$@" 2>&-',
            [*STS, '--region', 'bad region!'],
            {'rc': {252, 253, 255}},
        ),
        (
            'input/process/stdout-dev-full',
            'exec "$0" "$@" >/dev/full',
            list(STS),
            {'rc': {255}},  # output lost: must not report success
        ),
        (
            'input/process/stdout-broken-pipe',
            '{ "$0" "$@"; echo "aws-rc=$?" >&2; } | head -c 10',
            ['ec2', 'describe-instances', '--generate-cli-skeleton', 'output'],
            {},
        ),
        (
            'input/process/stdin-closed-dev-stdin',
            'exec "$0" "$@" <&-',
            ['iam', 'get-role', '--role-name', 'file:///dev/stdin'],
            {},
        ),
        (
            'input/process/cwd-deleted',
            'mkdir gone && cd gone && rmdir ../gone && exec "$0" "$@"',
            list(STS),
            {'rc': 0},
        ),
    ]


CASES = _env_cases() + _config_cases() + _alias_cases()


@pytest.mark.parametrize('case', inputlib.case_params(CASES))
def test_case(case, adv_run):
    inputlib.run_case(adv_run, case)


HISTORY_CONFIG = '[default]\ncli_history = enabled\n'


@pytest.mark.skipif(
    os.name != 'posix' or os.geteuid() == 0,
    reason='needs POSIX permissions enforced for the current user',
)
@pytest.mark.adv_signature('input/config/history-unwritable-home')
def test_history_unwritable_home(adv_run):
    """History is a side feature: an unwritable HOME must not block the
    command itself."""
    sandbox = adv_run.sandbox
    sandbox.write_config(HISTORY_CONFIG)
    home = sandbox.fs / 'readonly-home'
    home.mkdir()
    home.chmod(0o500)
    try:
        result = inputlib.run(adv_run, list(STS), env={'HOME': str(home)})
    finally:
        home.chmod(0o700)
    inputlib.verdict(result, rc=0, rejected_client_side=False)


@pytest.mark.adv_signature('input/config/history-does-not-store-credentials')
def test_history_does_not_store_credentials(adv_run):
    """The history database must not persist the session token or the
    signature-bearing headers (critique 9)."""
    sandbox = adv_run.sandbox
    sandbox.write_config(HISTORY_CONFIG)
    result = inputlib.run(
        adv_run, list(STS), env={'AWS_SESSION_TOKEN': SESSION_TOKEN}
    )
    extra = []
    stored = [
        path
        for path in sandbox.home.rglob('*')
        if path.is_file() and SESSION_TOKEN.encode() in path.read_bytes()
    ]
    if stored:
        extra.append(
            oracles.Finding(
                'contract',
                'IN9',
                'session token persisted in '
                + ', '.join(str(p.relative_to(sandbox.fs)) for p in stored),
            )
        )
    inputlib.verdict(
        result,
        rc=0,
        rejected_client_side=False,
        secrets=(SESSION_TOKEN,),
        extra=extra,
    )


@pytest.mark.parametrize('case', inputlib.case_params(_prompt_cases()))
def test_prompt(case, adv_run):
    inputlib.run_case(adv_run, case, replies=_assume_role_reply)


#: Drives ``aws`` on a pty like a person: wait for the prompt, then type.
#: The runner's ``tty=True`` writes its input before the CLI starts, and
#: getpass flushes pending terminal input (TCSAFLUSH), so the token would
#: be lost and the prompt would wait forever.
PTY_DRIVER = r'''
import os, pty, select, sys, time
prompt, answer = sys.argv[1].encode(), sys.argv[2].encode()
pid, fd = pty.fork()
if pid == 0:
    os.execv(sys.argv[3], sys.argv[3:])
seen, sent, deadline = b'', False, time.monotonic() + 20
while time.monotonic() < deadline:
    ready, _, _ = select.select([fd], [], [], 0.2)
    if ready:
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        seen += chunk
        sys.stdout.buffer.write(chunk)
        sys.stdout.flush()
    if not sent and prompt in seen:
        time.sleep(0.3)
        os.write(fd, answer)
        sent = True
_, status = os.waitpid(pid, 0)
sys.exit(os.waitstatus_to_exitcode(status))
'''


@pytest.mark.skipif(os.name != 'posix', reason='needs a POSIX pty')
@pytest.mark.adv_signature('input/prompt/mfa-tty')
def test_mfa_prompt_on_tty(adv_run):
    sandbox = adv_run.sandbox
    sandbox.write_config(MFA_CONFIG)
    sandbox.write_credentials(MFA_CREDENTIALS)
    result = inputlib.run(
        adv_run,
        [
            'Enter MFA code',
            '123456\n',
            inputlib.aws_path(),
            *STS,
            '--profile',
            'mfa',
        ],
        command=(sys.executable, '-I', '-c', PTY_DRIVER),
        env=NO_CREDS,
        replies=_assume_role_reply,
        timeout=30,
    )
    params = result.requests[0].params if result.requests else {}
    extra = inputlib.mismatch(
        'IN5',
        'AssumeRole TokenCode',
        (params or {}).get('TokenCode'),
        '123456',
    )
    inputlib.verdict(
        result,
        rc=0,
        rejected_client_side=False,
        allow_execs=frozenset({'aws'}),
        json_stdout=False,
        extra=extra,
    )


@pytest.mark.adv_signature('input/prompt/configure-set-secret-debug')
def test_configure_set_secret_not_in_debug_log(adv_run):
    """``--debug`` logs argv verbatim, so ``configure set`` of a secret
    ends up in the log users paste into bug reports."""
    secret = 'cfgSetSecret0123456789'
    result = inputlib.run(
        adv_run,
        ['configure', 'set', 'aws_secret_access_key', secret, '--debug'],
    )
    extra = []
    if secret in result.stderr:
        extra.append(
            oracles.Finding(
                'contract',
                'IN9',
                'the secret given to configure set is echoed in the '
                '--debug log',
            )
        )
    inputlib.verdict(result, rc=0, max_requests=0, extra=extra)


@pytest.mark.parametrize(
    ('script', 'argv', 'expect'),
    [
        pytest.param(
            script,
            argv,
            expect,
            id=sig.rsplit('/', 1)[-1],
            marks=pytest.mark.adv_signature(sig),
        )
        for sig, script, argv, expect in _process_cases()
    ],
)
def test_process(script, argv, expect, adv_run):
    result = inputlib.run(adv_run, **inputlib.shell_wrapped(script, argv))
    inputlib.verdict(
        result,
        allow_execs=frozenset({'sh', 'head', 'mkdir', 'rmdir'}),
        **expect,
    )


@pytest.mark.parametrize(
    ('name', 'env', 'argv'),
    [
        ('home-unset', {'HOME': None}, STS),
        ('home-nonexistent', {'HOME': '/nonexistent/home'}, STS),
        ('locale-c', {'LC_ALL': 'C', 'LANG': 'C'}, STS),
        ('locale-posix', {'LC_ALL': 'POSIX', 'LANG': None}, STS),
        (
            'ascii-output-encoding',
            {'PYTHONIOENCODING': 'ascii'},
            (*STS, '--query', '`\u00fc\u65e5`', '--output', 'text'),
        ),
        (
            'output-encoding-bogus',
            {'AWS_CLI_OUTPUT_ENCODING': 'bogus'},
            STS,
        ),
    ],
    ids=lambda value: value if isinstance(value, str) else '',
)
def test_process_env(name, env, argv, adv_run, adv_signature):
    adv_signature(f'input/process/{name}')
    result = inputlib.run(adv_run, list(argv), env=env)
    inputlib.verdict(result, rc={0, 252, 253, 255}, min_requests=0)


@pytest.mark.parametrize(
    ('name', 'env', 'argv'),
    [
        ('auto-prompt-flag-no-tty', {}, (*STS, '--cli-auto-prompt')),
        ('auto-prompt-env-no-tty', {'AWS_CLI_AUTO_PROMPT': 'on'}, STS),
    ],
    ids=lambda value: value if isinstance(value, str) else '',
)
def test_auto_prompt_without_tty(name, env, argv, adv_run, adv_signature):
    """Without a terminal the prompter cannot run: the CLI must say so
    (or run the command), never fail with an empty message."""
    adv_signature(f'input/process/{name}')
    result = inputlib.run(adv_run, list(argv), env=env, timeout=20)
    inputlib.verdict(result, rc={0, 252, 253, 255})


#: Seconds the CLI gets to start and send before the SIGINT arrives.
SIGINT_AFTER = 4
#: How long the stub holds the reply (longer than SIGINT_AFTER).
SIGINT_REPLY_DELAY = 15


@pytest.mark.adv_signature('input/process/sigint-mid-request')
def test_sigint_mid_request(adv_run):
    script = (
        # Job control keeps SIGINT deliverable to the background job.
        'set -m; "$0" "$@" & pid=$!; '
        f'sleep {SIGINT_AFTER}; kill -INT $pid; wait $pid'
    )
    result = inputlib.run(
        adv_run,
        **inputlib.shell_wrapped(script, list(DDB)),
        fault=faults.delay(SIGINT_REPLY_DELAY, on=0),
        timeout=30,
    )
    inputlib.verdict(
        result,
        rc=130,
        allow_execs=frozenset({'sh', 'sleep', 'kill'}),
    )
