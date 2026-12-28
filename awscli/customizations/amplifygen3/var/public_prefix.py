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
"""Secrets whose name a framework exposes to browser code.

A frontend build puts the variables whose names start with a framework's
public prefix into the JavaScript it sends to every visitor: Vite's
``VITE_``, Next.js's ``NEXT_PUBLIC_``, Nuxt's ``NUXT_PUBLIC_`` and the
``PUBLIC_`` of Astro and SvelteKit. A secret stored under such a name, and
delivered to the build (scope ``ALL``), can end up there. ``var set`` says so
right after it writes one.

The CLI cannot tell which framework the app uses, so a name with any of these
prefixes counts. This list is the one for that warning and is not
``local.run.PUBLIC_ENV_PREFIXES``, which says which prefixed copies of the
backend URL the local dev server gets.
"""

PUBLIC_PREFIXES = ('VITE_', 'NEXT_PUBLIC_', 'NUXT_PUBLIC_', 'PUBLIC_')


def public_prefix(key):
    """The public prefix ``key`` starts with (names are case-sensitive), or None."""
    return next((p for p in PUBLIC_PREFIXES if key.startswith(p)), None)


def public_secret_warning(key):
    """The warning for the secret ``key``, whose name carries a public prefix."""
    prefix = public_prefix(key)
    return (
        f'Warning: {key} is stored as a secret, but frameworks expose names '
        f'starting with {prefix} to browser code, so the build can put its '
        f'value in the JavaScript every visitor downloads. If it must stay '
        f'secret, store it under a name without that prefix and read it only '
        f'on the server. If it is meant to be public, set it without '
        f'--secret.\n'
    )
