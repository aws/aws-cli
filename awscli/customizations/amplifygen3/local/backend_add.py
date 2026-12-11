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
"""``aws amplifygen3 local backend add`` -- give an existing app a backend.

Does what ``local init --type fullstack`` does: activates the ``backend``
block in ``amplify.jsonc`` and scaffolds the local backend beside it. It is
the discoverable name for that, under the group that holds the rest of the
local backend commands, so adding a backend does not read as re-initializing
the app.

It is a thin wrapper rather than a copy: it hands straight to
:func:`~awscli.customizations.amplifygen3.local.init.cmd_init` with
``--type fullstack``, so the two can never describe the backend block
differently, and everything ``init`` does for a fullstack app -- preserving an
existing or commented-out block, scaffolding ``migrations/`` and ``.secrets/``,
installing the client SDK and, for a Next.js app, the Next.js adapter --
happens here unchanged.

The one thing it adds is a precondition: a backend is added TO an app, so the
app has to exist first. ``init`` is happy to create ``amplify.jsonc`` from
nothing, which for this command would silently turn "add a backend" into
"initialize an app", so an absent config is refused and the caller is sent to
``local init --type fullstack``.
"""

from os.path import exists

from awscli.customizations.amplifygen3.local._base import LocalBaseCommand
from awscli.customizations.amplifygen3.local.init import (
    DEFAULT_CONFIG_FILENAME,
    TYPE_FULLSTACK,
    cmd_init,
)


__all__ = ['LocalBackendAddCommand']


def cmd_backend_add(args, out):
    """Add a backend to the app in the current directory."""
    config_path = getattr(args, 'config', None) or DEFAULT_CONFIG_FILENAME
    if not exists(config_path):
        out.error(
            'not_initialized',
            f'No {config_path} found, so there is no app to add a backend to.',
            resolution=(
                "Run 'aws amplifygen3 local init --type fullstack' first, "
                'then deploy again'
            ),
        )
        # ``Output.error`` raises ``LocalCommandExit``, so this is unreachable
        # today. It is here because the abort is otherwise action-at-a-distance:
        # an ``out`` whose ``error`` did not raise would fall through to
        # ``cmd_init``, which creates the config this guard exists to require.
        return
    # --type is what selects the backend block, so set it and let init do the
    # rest. Writing it onto the parsed args rather than building a new
    # namespace keeps every other flag (--config, --skip-install) exactly as
    # the caller gave it, and init reads what it needs with getattr defaults.
    args.type = TYPE_FULLSTACK
    # Not init's "Initialized fullstack app": nothing was initialized, and the
    # wording is true whether the block was just added or was already there.
    cmd_init(args, out, headline='This app now has a backend.')


class LocalBackendAddCommand(LocalBaseCommand):
    NAME = 'add'
    DESCRIPTION = (
        "Add a backend to the app in the current directory: activate the "
        "backend block in amplify.jsonc and scaffold the local backend "
        "beside it (the migrations/ and .secrets/ directories, an "
        "amplify.local.json app file, and a gitignored local database "
        "password), then install the backend client SDK when the directory "
        "has a package.json. For a Next.js app it also adds "
        "@aws-amplifygen3/adapter-nextjs as a devDependency, as init "
        "does.\n"
        "\n"
        'This is the same thing '
        '``aws amplifygen3 local init --type fullstack`` does, under the '
        'name that says what it is for. An app that already has a backend '
        "keeps the block it has, so running this "
        "twice is safe.\n"
        "\n"
        "The app has to exist first: with no amplify.jsonc in the directory "
        'this fails and points at ``aws amplifygen3 local init``, rather '
        'than creating an app as a side effect of adding a backend. Like '
        '``aws amplifygen3 local init``, it rewrites amplify.jsonc, so '
        'comments you added outside the deploy and backend blocks are not '
        'kept. No cloud resources are '
        'created; use ``aws amplifygen3 deploy`` for that.'
    )
    ARG_TABLE = [
        {
            'name': 'config',
            'required': False,
            'default': DEFAULT_CONFIG_FILENAME,
            'help_text': (
                'Path to the configuration file. Defaults to amplify.jsonc '
                'in the current directory.'
            ),
        },
        {
            'name': 'skip-install',
            'action': 'store_true',
            'default': False,
            'required': False,
            'help_text': (
                'Leave package.json alone: do not install the backend '
                'client SDK packages or, for a Next.js app, the Next.js '
                'adapter, whose install command it prints instead.'
            ),
        },
    ]

    OUTPUT_OPTIONS = {'defer_warnings': True}

    def _run(self, parsed_args, parsed_globals, out):
        cmd_backend_add(parsed_args, out)
