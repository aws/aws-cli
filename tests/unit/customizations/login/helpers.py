# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import base64
import json

from botocore.utils import generate_login_cache_key

SESSION_ARN = 'arn:aws:sts::012345678901:assumed-role/Login/one'
OTHER_SESSION_ARN = 'arn:aws:sts::012345678901:assumed-role/Login/two'
LOGIN_MODULE = 'awscli.customizations.login.login'
# The command builds its prompts internally, so there is no injection point
PROMPT_INPUT = 'awscli.customizations.prompts.compat_input'
# PTKPrompt is created inside the command, so the method has to be patched
REGION_PROMPT = 'awscli.customizations.configure.sso.PTKPrompt.get_value'


def make_id_token(**claims):
    def encode(data):
        raw = json.dumps(data).encode('utf-8')
        return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')

    return f'{encode({"alg": "none"})}.{encode(claims)}.signature'


def make_access_token(home_region=None):
    claims = {'sub': SESSION_ARN}
    if home_region:
        claims['aws_home_region'] = home_region
    return {
        'accessToken': {
            'accessKeyId': 'ASIATESTACCESSKEY',
            'secretAccessKey': 'secret',
            'sessionToken': 'token',
        },
        'idToken': make_id_token(**claims),
        'refreshToken': 'refresh',
    }


def login_token_path(cache_dir, session_arn=SESSION_ARN):
    return cache_dir / f'{generate_login_cache_key(session_arn)}.json'


def saved_token(cache_dir, session_arn=SESSION_ARN):
    return json.loads(login_token_path(cache_dir, session_arn).read_text())
