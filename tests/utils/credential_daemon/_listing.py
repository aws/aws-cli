# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from tests.utils.credential_daemon._protocol import (
    _ACCOUNT_ID_RE,
    _ROLE_NAME_RE,
    KIND_SSO,
    DomainError,
    InvalidParams,
    _check_account_id,
    _require_name,
    _require_str,
)

# How IAM Identity Center fails a listing (fail_listing): it refuses the
# listing, it can't be reached, or it refuses the access token itself.
LISTING_REFUSED = 'listing_refused'
LISTING_UNAVAILABLE = 'listing_unavailable'
TOKEN_REFUSED = 'token_refused'
LISTING_FAILURES = (LISTING_REFUSED, LISTING_UNAVAILABLE, TOKEN_REFUSED)
LISTINGS = ('accounts', 'roles')
MALFORMED_STEP_ANSWER = 'malformed_step_answer'
# What Identity Center says with each failure, as the step's detail.
_DETAILS = {
    LISTING_REFUSED: 'ForbiddenException: No access',
    LISTING_UNAVAILABLE: 'TooManyRequestsException: Rate exceeded',
}
_CODES = {
    LISTING_REFUSED: 'PROVIDER_REFUSED',
    LISTING_UNAVAILABLE: 'PROVIDER_UNAVAILABLE',
}


class ListingMixin:
    def fail_listing(self, listing, failure):
        """Make IAM Identity Center fail every ``listing`` (``accounts`` or
        ``roles``) with ``failure``, until reset or set to None: in a
        bootstrap's pickers and in ``credential/accounts`` or
        ``credential/roles`` alike."""
        if listing not in LISTINGS:
            raise ValueError(f'Unknown listing: {listing}')
        if failure is not None and failure not in LISTING_FAILURES:
            raise ValueError(f'Unknown listing failure: {failure}')
        with self._lock:
            self._listing_failures[listing] = failure

    def _assigned(self):
        with self._lock:
            return [dict(role) for role in self.roles]

    def _listing_failure(self, listing):
        with self._lock:
            return self._listing_failures.get(listing)

    def _sso_listing(self, params):
        """The SSO credential a listing names, signed in, or the error
        credsd gives: not found, not SSO, or signed out."""
        name = _require_name(params, 'credential')
        with self._lock:
            credential = self._lookup(name)
            if credential.kind != KIND_SSO:
                raise DomainError(
                    'ROLE_SELECTION_UNSUPPORTED',
                    f"credential '{name}' is not an aws-idc-sso sign-in",
                )
            self._ensure_signed_in(credential, self._now())
            return name, dict(credential.provider)

    def _raise_listing_failure(self, name, listing):
        failure = self._listing_failure(listing)
        if failure == TOKEN_REFUSED:
            raise DomainError(
                'REAUTH_REQUIRED',
                f"credential '{name}' requires re-authentication "
                '(complete SSO sign-in in a browser)',
                credential=name,
                remediation=f'creds login --credential {name}',
            )
        if failure is not None:
            raise DomainError(_CODES[failure], _DETAILS[failure])

    def _accounts(self, params):
        name, stored = self._sso_listing(params)
        self._raise_listing_failure(name, 'accounts')
        served = _served(stored)
        accounts = {}
        for role in self._assigned():
            account_id = role['account_id']
            accounts.setdefault(
                account_id,
                {
                    'id': account_id,
                    'name': role.get('account_name') or account_id,
                    'email': _email(role),
                    'servable': any(a == account_id for a, _ in served),
                },
            )
        return {'credential': name, 'accounts': list(accounts.values())}

    def _roles(self, params):
        name, stored = self._sso_listing(params)
        account_id = _require_str(params, 'account_id')
        _check_account_id(account_id)
        self._raise_listing_failure(name, 'roles')
        served = _served(stored)
        roles = [
            {
                'name': role['role_name'],
                'servable': (account_id, role['role_name']) in served,
            }
            for role in self._assigned()
            if role['account_id'] == account_id
        ]
        if not roles:
            raise DomainError(
                'PROVIDER_REFUSED',
                f'IAM Identity Center refused account {account_id}',
            )
        return {'credential': name, 'account_id': account_id, 'roles': roles}

    def _resolve_pair(self, name, interaction):
        """A new SSO sign-in's account and role when the request names
        none, as credsd resolves them: the only one there is, else a
        selection; when Identity Center can't list, an ``enter_*`` step
        for what's left. A refused access token ends the sign-in."""
        assigned = self._assigned()
        account_id = None
        failure = self._listing_failure('accounts')
        if failure is not None:
            self._refuse_token(name, failure)
            account_id = self._entered(
                interaction, 'enter_account_id', failure, _ACCOUNT_ID_RE
            )
            # No role listing was tried, so the role's step has no text
            # from Identity Center.
            role_name = self._entered(
                interaction, 'enter_role_name', failure, _ROLE_NAME_RE, None
            )
            return {'account_id': account_id, 'role_name': role_name}
        accounts = {}
        for role in assigned:
            accounts.setdefault(
                role['account_id'],
                {
                    'id': role['account_id'],
                    'name': role.get('account_name'),
                    'email': _email(role),
                },
            )
        if len(accounts) == 1:
            account_id = next(iter(accounts))
        else:
            interaction.notify(
                'select_account', accounts=list(accounts.values())
            )
            account_id = interaction.answer().get('selection')
            if account_id not in accounts:
                raise InvalidParams(f'Unknown account: {account_id}')
        failure = self._listing_failure('roles')
        if failure is not None:
            self._refuse_token(name, failure)
            role_name = self._entered(
                interaction, 'enter_role_name', failure, _ROLE_NAME_RE
            )
            return {'account_id': account_id, 'role_name': role_name}
        names = [
            r['role_name'] for r in assigned if r['account_id'] == account_id
        ]
        if len(names) == 1:
            return {'account_id': account_id, 'role_name': names[0]}
        interaction.notify('select_role', roles=names)
        role_name = interaction.answer().get('selection')
        if role_name not in names:
            raise InvalidParams(f'Unknown role: {role_name}')
        return {'account_id': account_id, 'role_name': role_name}

    def _refuse_token(self, name, failure):
        # A refused token stores nothing, and a login can't recover what
        # wasn't stored, so the remedy is a new bootstrap.
        if failure == TOKEN_REFUSED:
            raise DomainError(
                'REAUTH_REQUIRED',
                'IAM Identity Center refused the sign-in\'s access token; '
                'nothing was saved',
                credential=name,
                remediation=f'creds bootstrap --credential {name}',
            )

    def _entered(self, interaction, step, failure, form, detail=True):
        fields = {'reason': failure}
        if detail:
            fields['detail'] = _DETAILS[failure]
        interaction.notify(step, **fields)
        value = interaction.answer().get('selection')
        if not isinstance(value, str) or not form.fullmatch(value):
            # One ask: a malformed answer ends the sign-in.
            raise DomainError(
                'VALIDATION_ERROR',
                f'the {step} answer is not valid',
                reason=MALFORMED_STEP_ANSWER,
            )
        return value


def _served(stored):
    """The pairs a stored SSO credential serves: its pair and its
    ``allowed_roles``."""
    pairs = {(stored.get('account_id'), stored.get('role_name'))}
    for pair in stored.get('allowed_roles') or []:
        pairs.add((pair.get('account_id'), pair.get('role_name')))
    return pairs


def _email(role):
    # No account name, no email: never "None@example.com".
    name = role.get('account_name')
    return f'{name}@example.com' if name else None
