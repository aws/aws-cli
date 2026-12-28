# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import datetime
import re
import threading
import urllib.parse

from tests.utils.credential_daemon._protocol import (
    _NAME_PREFIX_RE,
    _PROVIDER_PARAMS,
    ACTIVE,
    AUTH_CODE_REFUSED,
    CALLER_UNCONFIRMED,
    CROSS_DEVICE,
    DEFAULT_MFA_DURATION,
    KIND_IAM_USER,
    KIND_LOGIN,
    KIND_SSO,
    LOGIN_HOME_REGION,
    LOGIN_METHOD,
    LOGIN_PROMPT,
    LOGIN_PROMPTS,
    NO_SESSION,
    PROVIDER_KINDS,
    RERUN_AFTER_APPROVAL,
    SIGN_IN_REQUIRED,
    WRONG_MFA_CODE_MESSAGE,
    Credential,
    DomainError,
    InvalidParams,
    _account_from_arn,
    _allowed_roles,
    _aws_login_callback_port,
    _check_bootstrap_pair,
    _check_params,
    _checked_tags,
    _describe_identity_change,
    _describe_overwrite,
    _describe_sso_change,
    _fake_secrets,
    _iam_user_settings,
    _identity_change_remediation,
    _identity_digest,
    _identity_mismatch,
    _is_base64,
    _is_sso_reauth,
    _kept_allowed_roles,
    _nonce,
    _not_found,
    _params_digest,
    _provider_kind,
    _redirect_listener,
    _requested_sso_settings,
    _require_name,
    _require_region,
    _require_str,
    _same_iam_user_settings,
    _same_login_source,
    _same_principal,
    _sso_flow,
    after_account_creation,
    approval_data,
    identity_credential_name,
    identity_record,
    principal_of,
    prompt_over_existing_error,
)

# The fake's sign-in pages live under a reserved domain that never resolves:
# a test that opens a real browser on a CI runner must not reach AWS Sign-In
# or IAM Identity Center (requests with client_id=mock set off their alarms).
MOCK_DOMAIN = 'credential-daemon.invalid'


# credsd's aws-login partitions, by region prefix, first match wins. After
# the prefix a region is exactly <name>-<number> (aws_login.rs PARTITIONS,
# valid_region and signin_base_url, 210249d).
_LOGIN_PARTITION_PREFIXES = (
    'us-gov-',
    'us-isob-',
    'us-isof-',
    'us-iso-',
    'eu-isoe-',
    'eusc-de-',
    'cn-',
    'us-',
    'eu-',
    'ap-',
    'sa-',
    'ca-',
    'me-',
    'af-',
    'il-',
    'mx-',
)
_LOGIN_REGION_RE = re.compile(r'[a-z0-9-]{1,32}\Z')
_LOGIN_REGION_REST_RE = re.compile(r'[a-z0-9]+-[0-9]+\Z')


def _refuse_login_region(region):
    """Refuse an aws-login region as credsd does before any sign-in step:
    PROVIDER_REFUSED, naming a well-formed region and not a malformed one.
    For example, xx-east-1 is in no partition."""
    if not isinstance(region, str):
        return
    if not _LOGIN_REGION_RE.match(region):
        raise DomainError('PROVIDER_REFUSED', 'invalid aws-login region')
    for prefix in _LOGIN_PARTITION_PREFIXES:
        if region.startswith(prefix):
            if _LOGIN_REGION_REST_RE.match(region[len(prefix) :]):
                return
            break
    raise DomainError(
        'PROVIDER_REFUSED',
        f"aws-login region '{region}' is not in a known AWS partition",
    )


# credsd's remediation when the credential changed during the sign-in.
CHANGED_DURING = (
    'the credential changed while you were signing in, so that sign-in was '
    f'discarded. {RERUN_AFTER_APPROVAL}'
)


class SignInMixin:
    # Sign-in flows. They run on their own thread, so they take the lock
    # only around state changes, never while waiting on the customer.

    def sign_in_origin(self, region):
        """Where the sign-in pages for ``region`` start."""
        return f'https://{region}.signin.{MOCK_DOMAIN}/'

    def waiting_signins(self):
        """Names of sign-ins waiting on the browser."""
        with self._lock:
            return sorted(self._signins)

    def complete_signin(self, name=None):
        """Finish waiting browser sign-ins: one name, or all of them."""
        with self._lock:
            keys = list(self._signins) if name is None else [name]
            events = [e for key in keys for e in self._signins.get(key, [])]
        for event in events:
            event.set()
        return len(events)

    def approve(self, request_id=None):
        """Approve a waiting approval request, as a person does with the
        credential daemon's own tool: one id, or the latest one. An
        approved remove removes the credential then. Returns the id."""
        with self._lock:
            if request_id is None:
                if not self._approvals:
                    raise InvalidParams('No approval requests')
                request_id = list(self._approvals)[-1]
            if request_id not in self._approvals:
                raise InvalidParams(f'No approval request {request_id}')
            self._approvals[request_id][1] = True
            name = self._removals.pop(request_id, None)
            if name is not None:
                # credsd removes on approval; the remove isn't sent again.
                del self._approvals[request_id]
                self._credentials.pop(name, None)
        return request_id

    def approval_requests(self):
        """Ids of approval requests not yet approved."""
        with self._lock:
            return [
                request_id
                for request_id, (_, approved) in self._approvals.items()
                if not approved
            ]

    def bootstrap(self, params, interaction):
        self.record('credential/bootstrap', params)
        self._raise_injected('credential/bootstrap')
        _check_params('credential/bootstrap', params)
        if params.get('tags') is not None:
            # Checked and folded before anything else, as credsd does.
            params = dict(
                params,
                tags=_checked_tags(params['tags'], params.get('credential')),
            )
        else:
            # null is the same as leaving tags out.
            params = {k: v for k, v in params.items() if k != 'tags'}
        provider = params.get('provider')
        if not isinstance(provider, dict):
            raise InvalidParams('provider must be an object')
        kind = PROVIDER_KINDS.get(provider.get('type'))
        if kind is None:
            raise InvalidParams(
                f'Unknown provider type: {provider.get("type")}'
            )
        unknown = set(provider) - set(_PROVIDER_PARAMS[kind])
        if unknown:
            raise InvalidParams(f'Unknown provider fields: {sorted(unknown)}')
        return self._bootstrap_kinds()[kind](params, provider, interaction)

    def _bootstrap_kinds(self):
        """The sign-in for each provider kind."""
        return {
            KIND_IAM_USER: self._bootstrap_iam_user_kind,
            KIND_SSO: self._bootstrap_sso_kind,
            KIND_LOGIN: self._bootstrap_login_kind,
        }

    def _bootstrap_iam_user_kind(self, params, provider, interaction):
        if 'name_prefix' in params:
            raise InvalidParams(
                'name_prefix is only accepted for an aws_login provider'
            )
        return self._bootstrap_iam_user(params, provider)

    def _bootstrap_sso_kind(self, params, provider, interaction):
        if 'name_prefix' in params:
            raise InvalidParams('Only an aws-login sign-in takes name_prefix')
        return self._bootstrap_sso(params, provider, interaction)

    def _bootstrap_login_kind(self, params, provider, interaction):
        _require_region(provider)
        _refuse_login_region(provider['region'])
        prompt = provider.get(LOGIN_PROMPT)
        if prompt is not None and prompt not in LOGIN_PROMPTS:
            raise InvalidParams(f'Unknown prompt {prompt!r}')
        if 'name_prefix' in params:
            return self._bootstrap_login_by_identity(
                params, provider, interaction
            )
        return self._bootstrap_login(params, provider, interaction)

    def _bootstrap_iam_user(self, params, provider):
        """Store static keys, or replace a credential's: with approval,
        unless the new keys are the same IAM user's with the same
        settings."""
        name = _require_name(params, 'credential')
        keys = {
            'access_key_id': _require_str(provider, 'access_key_id'),
            'secret_access_key': _require_str(provider, 'secret_access_key'),
        }
        _require_region(provider)
        mfa_serial = None
        if provider.get('mfa_serial') is not None:
            mfa_serial = _require_str(provider, 'mfa_serial')
        duration = provider.get('duration_seconds', DEFAULT_MFA_DURATION)
        if not isinstance(duration, int) or not 900 <= duration <= 129600:
            raise InvalidParams('duration_seconds must be 900 to 129600')
        settings = _iam_user_settings(provider)
        with self._lock:
            # The principal STS names for the new keys.
            principal = self.iam_user_principal
            existing = self._credentials.get(name)
            if existing is not None:
                self._check_iam_user_replace(
                    existing, principal, settings, params
                )
            self._credentials[name] = Credential(
                name=name,
                kind=KIND_IAM_USER,
                principal=principal,
                account_id=_account_from_arn(principal),
                provider=settings,
                secrets=keys,
                mfa_serial=mfa_serial,
                mfa_duration=duration,
                tags=self._tags_after_bootstrap(name, params),
            )
        return {}

    def _check_iam_user_replace(self, existing, principal, settings, params):
        """As credsd: other settings need approval, and so do the same
        settings unless STS names the user on record."""
        kind = _provider_kind(KIND_IAM_USER, params['provider'])
        if not _same_iam_user_settings(existing, settings):
            self._spend_approval(
                _params_digest(params),
                _describe_overwrite(existing.name, kind),
            )
        elif not _same_principal(existing, principal):
            self._spend_identity_change(existing, kind, principal, params)

    def _use_approval(self, digest):
        """Use an approved request for exactly ``digest``, once. Returns
        whether there was one."""
        for request_id, (approved_digest, approved) in list(
            self._approvals.items()
        ):
            if approved and approved_digest == digest:
                del self._approvals[request_id]
                return True
        return False

    def _spend_approval(
        self, digest, description, remediation=RERUN_AFTER_APPROVAL
    ):
        """Use an approval of exactly ``digest``, or ask for one with
        credsd's text (``{id}`` in ``remediation`` is the request)."""
        if self._use_approval(digest):
            return
        data = approval_data(description)
        data['challenge']['digest'] = digest
        request_id = data['challenge']['id']
        data['remediation'] = remediation.format(id=request_id)
        self._approvals[request_id] = [digest, False]
        raise DomainError(
            'APPROVAL_REQUIRED', f'approval required: {description}', **data
        )

    def _spend_identity_change(self, existing, kind, principal, params):
        """Use or ask for an approval to replace ``existing`` with
        material for another principal, under the same provider source."""
        recorded = principal_of(existing.principal)
        current = principal_of(principal)
        self._spend_approval(
            _identity_digest(_params_digest(params), recorded, current),
            _describe_identity_change(
                existing.name, kind, existing.principal, principal
            ),
            _identity_change_remediation(existing.principal),
        )

    def login(self, params, interaction):
        """Start an MFA session for static keys stored with a device, or
        another credential's own sign-in."""
        self.record(LOGIN_METHOD, params)
        self._raise_injected(LOGIN_METHOD)
        _check_params(LOGIN_METHOD, params)
        name = _require_name(params, 'credential')
        with self._lock:
            credential = self._lookup(name)
            kind = credential.kind
            if kind == KIND_IAM_USER and credential.status == NO_SESSION:
                # As for keys credential/remove deleted.
                raise _not_found()
            serial = credential.mfa_serial
        if kind != KIND_IAM_USER:
            return self._login_session(credential, interaction)
        if serial is None:
            return {}
        code = interaction.ask('mfa_required', serial=serial).get('selection')
        if (
            not isinstance(code, str)
            or not re.fullmatch(r'\d{6}', code)
            or code == '000000'
        ):
            # credsd: STS's refusal is PROVIDER_REFUSED (iam_user.rs
            # get_session_token, providers/mod.rs sdk_failure).
            raise DomainError('PROVIDER_REFUSED', WRONG_MFA_CODE_MESSAGE)
        with self._lock:
            credential.mfa_expires_at = self._now() + datetime.timedelta(
                seconds=credential.mfa_duration
            )
        return {}

    def _login_session(self, credential, interaction):
        """Sign an aws login or SSO credential in again, as the credential
        daemon's login does for them."""
        name = credential.name
        if credential.kind == KIND_SSO:
            self._check_stored_sso_flow(credential)
        if credential.kind == KIND_SSO and self._renews_unattended(credential):
            # The stored refresh token renews the session, no browser.
            with self._lock:
                failure, self._sso_renewal_failure = (
                    self._sso_renewal_failure,
                    None,
                )
            if failure is not None:
                # A failed renewal fails the login without a browser sign-in.
                raise DomainError('PROVIDER_UNAVAILABLE', failure)
            with self._lock:
                credential.secrets = _fake_secrets(credential.kind)
                credential.status = ACTIVE
                credential.session_expires_at = self._session_expiry(
                    credential.kind
                )
            return {}
        if credential.kind == KIND_SSO:
            # Device code flow for remote, else authorization code flow.
            region = credential.provider.get('sso_region') or 'us-east-1'
            if credential.provider.get('remote'):
                self._device_code_step(name, region, interaction)
            else:
                port = credential.provider.get('callback_port') or 0
                self._auth_code_step(name, region, port, interaction)
        else:
            region = credential.provider.get('region') or 'us-east-1'
            self._sign_in(name, region, {}, interaction)
            principal, _ = self._identity()
            with self._lock:
                if not _same_principal(credential, principal):
                    raise _identity_mismatch(
                        name, credential.principal, principal
                    )
                # The same principal, with the new session.
                credential.principal = principal
        with self._lock:
            credential.secrets = _fake_secrets(credential.kind)
            credential.status = ACTIVE
            credential.session_expires_at = self._session_expiry(
                credential.kind
            )
        return {}

    def _check_stored_sso_flow(self, credential):
        """Refuse a stored entry with both ``remote`` and ``callback_port``."""
        provider = credential.provider
        if provider.get('remote') and provider.get('callback_port'):
            raise DomainError(
                'CONFIG_INVALID',
                f"credential '{credential.name}' sets both remote and "
                'callback_port; the device-code flow binds no listener, so '
                'remove one',
            )

    def _renews_unattended(self, credential):
        """Whether an SSO credential still holds a refresh token that
        works: it has a session, maybe expired, that isn't signed out or
        marked for a new sign-in."""
        with self._lock:
            return bool(credential.secrets) and credential.status not in (
                NO_SESSION,
                SIGN_IN_REQUIRED,
            )

    def _bootstrap_login(self, params, provider, interaction):
        name = _require_name(params, 'credential')
        region = provider['region']
        with self._lock:
            if (
                provider.get(LOGIN_PROMPT) is not None
                and name in self._credentials
            ):
                raise prompt_over_existing_error(name)
            # Before the sign-in, as credsd's admit: anything of that name
            # but an aws login session in this region needs approval.
            approved = self._check_replace(name, KIND_LOGIN, params, region)
        self._sign_in(name, region, provider, interaction)
        principal, account_id = self._identity()
        with self._lock, after_account_creation(provider, account_id):
            self._fail_after_sign_in()
            # The state can change while the customer is in the browser.
            self._commit_login(name, region, principal, params, approved)
            self._store_session(
                name,
                KIND_LOGIN,
                principal,
                account_id,
                {'region': region},
                params,
            )
        return {
            'credential': name,
            'identity': self._login_identity(principal),
        }

    def _bootstrap_login_by_identity(self, params, provider, interaction):
        if 'credential' in params:
            raise InvalidParams('Give credential or name_prefix, not both')
        prefix = params.get('name_prefix')
        if not isinstance(prefix, str) or not _NAME_PREFIX_RE.match(prefix):
            raise InvalidParams(
                f'Invalid name_prefix {prefix!r}: use up to 32 of '
                f'A-Z a-z 0-9 . _ - and don\'t start with "."'
            )
        region = provider['region']
        # The name isn't known until the sign-in, so mock/complete_signin
        # takes the prefix.
        self._sign_in(prefix, region, provider, interaction)
        principal, account_id = self._identity()
        name = identity_credential_name(prefix, principal)
        with self._lock, after_account_creation(provider, account_id):
            self._fail_after_sign_in()
            approved = self._check_replace(name, KIND_LOGIN, params, region)
            self._commit_login(name, region, principal, params, approved)
            self._store_session(
                name,
                KIND_LOGIN,
                principal,
                account_id,
                {'region': region},
                params,
            )
        return {
            'credential': name,
            'identity': self._login_identity(principal),
        }

    def _commit_login(self, name, region, principal, params, approved):
        """Decide, after the sign-in, whether it may replace what ``name``
        holds now, as credsd's commit_bootstrap does. Call it under the
        lock. Raises ``APPROVAL_REQUIRED`` and saves nothing when it can't.
        """
        existing = self._credentials.get(name)
        if existing is None:
            return
        if not _same_login_source(existing, region):
            # Something else took the name during the sign-in.
            self._check_replace(
                name, KIND_LOGIN, params, region, approved, CHANGED_DURING
            )
            return
        if _same_principal(existing, principal):
            return
        kind = _provider_kind(KIND_LOGIN, params['provider'])
        self._spend_identity_change(existing, kind, principal, params)

    def _bootstrap_sso(self, params, provider, interaction):
        name = _require_name(params, 'credential')
        _require_str(provider, 'start_url')
        sso_region = _require_str(provider, 'sso_region')
        _allowed_roles(provider)
        _check_bootstrap_pair(provider)
        remote, port = _sso_flow(provider)
        with self._lock:
            before = self._credentials.get(name)
            settings, approved = self._check_sso_replace(
                name, params, provider
            )
        if remote:
            self._device_code_step(name, sso_region, interaction)
        else:
            self._auth_code_step(name, sso_region, port, interaction)
        picked = (settings['account_id'], settings['role_name'])
        if settings['account_id'] is None:
            settings.update(self._resolve_pair(name, interaction))
        with self._lock:
            if self._credentials.get(name) is not before:
                # Changed while the customer was in the browser.
                raise DomainError(
                    'PROVIDER_UNAVAILABLE',
                    f"credential '{name}' changed while you were signing in, "
                    'so that sign-in was discarded and nothing was saved; '
                    're-run the bootstrap',
                )
            if (
                before is not None
                and not approved
                and picked[0] is not None
                and (settings['account_id'], settings['role_name']) != picked
            ):
                # A pair chosen at sign-in that differs is a change.
                self._spend_approval(
                    _params_digest(params),
                    self._describe_sso_overwrite(before, settings),
                    CHANGED_DURING,
                )
            stored = dict(settings)
            # A pair the sign-in resolved itself leaves the list too.
            stored['allowed_roles'] = _kept_allowed_roles(
                settings['allowed_roles'],
                settings['account_id'],
                settings['role_name'],
            )
            # Record how the sign-in ran, so credential/login repeats it.
            if remote:
                stored['remote'] = True
            if port:
                stored['callback_port'] = port
            credential = self._store_session(
                name, KIND_SSO, None, None, stored, params
            )
        return {
            'credential': name,
            'account_id': credential.provider['account_id'],
            'role_name': credential.provider['role_name'],
        }

    def _device_code_step(self, name, sso_region, interaction):
        """The device code flow: send the user code and verification URL."""
        uri = f'https://device.sso.{sso_region}.{MOCK_DOMAIN}/'
        self._browser_step(
            name,
            interaction,
            'device_code',
            user_code='MOCK-CODE',
            verification_uri=uri,
        )

    def _auth_code_step(self, name, sso_region, port, interaction):
        """The authorization code flow, with a loopback listener."""
        with self._lock:
            failure, self._auth_code_failure = self._auth_code_failure, None
        # Bind first, so a port in use fails before a registration refusal.
        with _redirect_listener(port) as port:
            if failure == AUTH_CODE_REFUSED:
                raise DomainError(
                    'PROVIDER_UNAVAILABLE',
                    'IAM Identity Center refused the authorization-code '
                    'sign-in: InvalidClientMetadataException; the '
                    'device-code flow is available by bootstrapping with '
                    'remote',
                    reason=AUTH_CODE_REFUSED,
                )
            redirect_uri = urllib.parse.quote(
                f'http://127.0.0.1:{port}/oauth/callback', safe=''
            )
            url = (
                f'https://oidc.{sso_region}.{MOCK_DOMAIN}/authorize?'
                f'response_type=code&client_id=mock'
                f'&redirect_uri={redirect_uri}&state={_nonce()}'
                f'&code_challenge_method=S256&code_challenge={_nonce()}'
                f'&scopes=sso%3Aaccount%3Aaccess'
            )
            if failure is not None:
                interaction.notify('authorize_url', url=url)
                raise DomainError(
                    'AUTH_TIMEOUT',
                    'OAuth login timed out waiting for the browser redirect '
                    '(5 minutes)',
                    reason=failure,
                )
            self._browser_step(name, interaction, 'authorize_url', url=url)

    def _check_sso_replace(self, name, params, provider):
        """Gate an SSO sign-in over ``name`` on approval, under the lock.

        Returns the settings the sign-in runs on and whether an approval was
        spent.
        """
        existing = self._credentials.get(name)
        stored = None
        if existing is not None and existing.kind == KIND_SSO:
            stored = existing.provider
        settings = _requested_sso_settings(provider, stored)
        if existing is None or (
            stored is not None
            and _is_sso_reauth(settings, _requested_sso_settings({}, stored))
        ):
            return settings, False
        self._spend_approval(
            _params_digest(params),
            self._describe_sso_overwrite(existing, settings),
        )
        return settings, True

    @staticmethod
    def _describe_sso_overwrite(existing, settings):
        # As credsd's challenge_kind: an SSO sign-in over an SSO
        # credential names only what changes.
        if existing.kind != KIND_SSO:
            kind = _provider_kind(KIND_SSO, None, settings)
            return _describe_overwrite(existing.name, kind)
        old = _requested_sso_settings({}, existing.provider)
        return _describe_overwrite(
            existing.name, 'aws-idc-sso', _describe_sso_change(old, settings)
        )

    def _sign_in(self, name, region, provider, interaction):
        query = f'response_type=code&client_id=mock&state={_nonce()}'
        if provider.get(LOGIN_PROMPT) is not None:
            # Passed on to Sign-In as the OIDC prompt.
            query += f'&prompt={provider[LOGIN_PROMPT]}'
        url = f'https://{region}.signin.{MOCK_DOMAIN}/v1/authorize?{query}'
        if provider.get('remote'):
            if provider.get('callback_port') is not None:
                raise DomainError(
                    'PROVIDER_REFUSED',
                    'aws-login cannot set both callback_port and remote: a '
                    'remote login binds no loopback listener',
                )
            redirect_uri = urllib.parse.quote(
                f'https://{region}.signin.{MOCK_DOMAIN}/v1/sessions/'
                f'confirmation',
                safe='',
            )
            url = url.replace('client_id=mock', f'client_id={CROSS_DEVICE}')
            with after_account_creation(provider):
                self._read_authorization_code(
                    interaction, f'{url}&redirect_uri={redirect_uri}'
                )
            return
        with _redirect_listener(_aws_login_callback_port(provider)) as port:
            redirect_uri = urllib.parse.quote(
                f'http://127.0.0.1:{port}/oauth/callback', safe=''
            )
            with after_account_creation(provider):
                self._browser_step(
                    name,
                    interaction,
                    'authorize_url',
                    url=f'{url}&redirect_uri={redirect_uri}',
                )

    def _fail_after_sign_in(self):
        """Raise the refusal fail_after_sign_in set, if any. Call it under
        the lock."""
        failure, self._after_sign_in_failure = (
            self._after_sign_in_failure,
            None,
        )
        if failure is not None:
            raise DomainError(*failure)

    def _read_authorization_code(self, interaction, url):
        # One code, as the credential daemon takes. Like the credential
        # daemon, the fake strips all whitespace and decodes it first. Codes
        # that start with "invalid" and decode fail the state check, to test
        # that error.
        code = interaction.ask('authorize_code', url=url).get('selection')
        code = re.sub(r'\s', '', code) if isinstance(code, str) else None
        if code is None or not _is_base64(code):
            raise DomainError(
                'PROVIDER_UNAVAILABLE',
                'that is not the value Sign-In displayed; copy the whole '
                'code from the browser',
            )
        if not code or code.startswith('invalid'):
            raise DomainError(
                'PROVIDER_UNAVAILABLE',
                'the pasted Sign-In code belongs to a different login; '
                'start over',
            )

    def _browser_step(self, name, interaction, notification_type, **fields):
        """Send the browser step, then wait until the customer finishes it."""
        if self._signin == 'auto':
            interaction.notify(notification_type, **fields)
            interaction.sleep(self._signin_delay)
            return
        event = threading.Event()
        with self._lock:
            self._signins.setdefault(name, []).append(event)
        try:
            # Registered before the step goes out, so complete_signin
            # works as soon as the client sees it.
            interaction.notify(notification_type, **fields)
            interaction.wait_for(event)
        finally:
            with self._lock:
                waiting = self._signins.get(name, [])
                if event in waiting:
                    waiting.remove(event)
                if not waiting:
                    self._signins.pop(name, None)

    def _login_identity(self, principal):
        """The ``identity`` an aws login sign-in returns, with the home
        region when there is one."""
        # credsd adds the idToken's sub (aws_login.rs exchange_code); the fake
        # puts the principal there, as the real-target harness's Sign-In does.
        identity = dict(identity_record(principal), sub=principal)
        with self._lock:
            home_region = self.next_home_region
        if home_region is not None:
            identity[LOGIN_HOME_REGION] = home_region
        return identity

    def _identity(self):
        with self._lock:
            refusal, self._caller_refusal = self._caller_refusal, None
        if refusal is not None:
            raise DomainError('PROVIDER_REFUSED', CALLER_UNCONFIRMED + refusal)
        if self._backing is not None:
            return self._backing.identity()
        with self._lock:
            principal = self.next_principal
        return principal, _account_from_arn(principal)

    def _check_replace(
        self,
        name,
        kind,
        params,
        region=None,
        approved=False,
        remediation=RERUN_AFTER_APPROVAL,
    ):
        """Ask for approval before a sign-in replaces a credential, as
        credsd's gate does: anything that exists, except an aws login
        session in ``region`` replaced by an aws login sign-in, which
        ``_commit_login`` decides by who signed in. Call it under the lock.

        Returns whether an approval was spent. Pass that back as
        ``approved`` for the second check after the browser step, so one
        approval covers the sign-in.
        """
        existing = self._credentials.get(name)
        if existing is None or approved:
            return approved
        if kind == KIND_LOGIN and _same_login_source(existing, region):
            return False
        self._spend_approval(
            _params_digest(params),
            _describe_overwrite(
                name, _provider_kind(kind, params['provider'])
            ),
            remediation,
        )
        return True
