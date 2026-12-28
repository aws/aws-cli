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
"""The cloud edge of ``aws amplifygen3 backend user``: which backend to sign for.

A SigV4 signature from the account that owns the app is ``service_role``: the
backend verifies it under the signing name ``amplifygen3`` and authorizes
``amplifygen3:Connect`` on the branch. The signed calls themselves are
:mod:`amplifygen3.auth_admin_core`'s, shared with ``local backend user``.

Unlike every other cloud command, this one calls the backend itself rather
than the service: the service has no user operations. It first
reads the branch's own endpoint, ``Backend.Url``, through ``GetBranch``. A
signature covers the host and the path, so a proxy that rewrites either breaks
it. The URL must be the backend's own, with no path.
"""

import re
from urllib.parse import urlsplit

from awscli.customizations.amplifygen3.arn_utils import parse_branch_arn
from awscli.customizations.amplifygen3.backend.utils import resolve_branch_arn
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyResourceNotFoundError,
    ValidationError,
)
from awscli.customizations.amplifygen3.var.utils import resolve_target_env

__all__ = [
    'BRANCH_REFUSAL',
    'checked_backend_url',
    'resolve_backend',
    'signature_refusal',
    'signing_region',
]

# What a deployed backend's refusal of the signature means: the wrong
# account, or an identity without the Connect grant.
BRANCH_REFUSAL = (
    'The backend refused the signed request. Sign with credentials of the '
    'AWS account that owns the app, allowed amplifygen3:Connect on the '
    'branch.',
    'Check which identity you are using: aws sts get-caller-identity',
)


def signature_refusal(url):
    """The ``(message, hint)`` of a 401 ``invalid_credential`` from ``url``."""
    return (
        f'The backend at {urlsplit(url).netloc} could not verify the '
        'request signature.',
        None,
    )


# An AWS region id as a DNS label (``us-east-1``, ``ap-southeast-4``). The
# direction word is required, so a backend named like ``my-service-2`` is not
# read as a region. The same rule as the auth-js SDK's ``regionFromHost``.
_REGION_LABEL = re.compile(
    r'^[a-z]{2,4}(?:-[a-z]+)?-(?:north|south|east|west|central|northeast|'
    r'northwest|southeast|southwest)-\d{1,2}$'
)


def signing_region(host, fallback):
    """The region to scope a signature for ``host`` to.

    A deployed backend names its region in its host, and the backend
    refuses a signature scoped to any other one, so the host decides. The
    labels left of the region are the customer's backend name, so the
    rightmost region label wins. ``fallback`` (the branch ARN's region) is
    for a host with no region label.
    """
    for label in reversed(host.lower().split('.')):
        if _REGION_LABEL.match(label):
            return label
    return fallback


def checked_backend_url(url):
    """``url`` without a trailing slash, or ``ValidationError``.

    The signature covers the path, so a URL with one (such as
    ``https://<host>/rest``) would be refused by the
    backend after the request was sent. Refuse it before.
    """
    parts = urlsplit(url or '')
    if parts.scheme != 'https' or not parts.hostname:
        raise ValidationError(
            f"The branch's backend URL '{url}' is not an https URL."
        )
    if parts.path not in ('', '/') or parts.query or parts.fragment:
        raise ValidationError(
            f"The branch's backend URL '{url}' has a path. A signed request "
            "must go to the backend's own endpoint, with no path."
        )
    return f'https://{parts.netloc}'


def resolve_backend(api, parsed_args):
    """``(backend_url, region, label)`` of the targeted branch.

    The branch comes from ``--branch-arn`` or ``--app``/``--env``, as for
    ``backend publishable-key``. ``GetBranch`` then gives its
    ``Backend.Url``, which a branch has once its backend is provisioned.
    """
    env_name = resolve_target_env(parsed_args)
    arn, resolved_app = resolve_branch_arn(api, parsed_args, env_name)
    parsed = parse_branch_arn(arn)
    if parsed is None:
        raise ValidationError(
            f"'{arn}' is not a branch ARN: expected arn:aws:amplifygen3:"
            '<region>:<account>:app/<app>/environment/<env>/branch/<name>.'
        )
    region, app_name, env_from_arn, branch_name = parsed
    branch = api.get_branch(app_name, env_from_arn, branch_name)
    url = (branch.get('Backend') or {}).get('Url')
    if resolved_app is None:
        label = arn
    else:
        label = f"environment '{env_name}' of app '{resolved_app}'"
        if getattr(parsed_args, 'branch_name', None) is not None:
            label = f"branch '{branch_name}' of {label}"
    if not url:
        raise AmplifyResourceNotFoundError(
            f'The branch of {label} has no backend URL yet: its backend is '
            'still being provisioned. Retry once the backend deployment '
            'finishes.'
        )
    url = checked_backend_url(url)
    return url, signing_region(urlsplit(url).hostname, region), label
