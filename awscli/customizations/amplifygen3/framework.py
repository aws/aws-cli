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
import ipaddress
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys


def _parse_version(version_str):
    """Parse a semver-like version string into a tuple of ints.

    Strips leading ^ ~ >= <= characters and takes only the numeric parts.
    Returns (0,) on parse failure.
    """
    cleaned = version_str.lstrip('^~>=<').split('-')[0]
    try:
        result = tuple(int(p) for p in cleaned.split('.') if p.isdigit())
        return result if result else (0,)
    except (ValueError, AttributeError):
        return (0,)


def _get_deps(package_json):
    """Return a merged dict of dependencies and devDependencies."""
    deps = {}
    deps.update(package_json.get('dependencies', {}))
    deps.update(package_json.get('devDependencies', {}))
    return deps


# The Node.js HTTP server frameworks a NODE_SERVER app is detected by, and
# the name messages give each. Hono is detected by its Node.js server
# package: hono alone also runs on Workers, Deno and Bun, where no Node.js
# server is started.
NODE_SERVER = 'nodeserver'
NODE_SERVER_PACKAGES = {
    'express': 'Express',
    'fastify': 'Fastify',
    'koa': 'Koa',
    '@hono/node-server': 'Hono',
}

# FRAMEWORK_MAP: maps framework name to a dict with:
#   'detect_keys': list of package names that indicate this framework
#   'dependencies_only': (optional) True to read detect_keys from
#            ``dependencies`` alone, not ``devDependencies``.
#   'select_adapter': (optional) callable(version_tuple) -> adapter package
#            name to install via npm. No framework sets one: Next.js runs
#            its adapter via the package manager's exec command (see
#            EXEC_COMMANDS) at build time, and the Nuxt, Astro and
#            SvelteKit adapters are installed by the user, following the
#            steps ``create`` prints (see CONFIGURED_ADAPTERS). The build
#            config written to amplify.jsonc is produced separately by
#            get_build_config().
# Insertion order is the detection priority, so specific frameworks come
# before the generic ones they are built on: a SvelteKit app also depends on
# svelte and vite, and a Nuxt app on vue, so the narrower key has to match
# first. Mirrors the console's FRAMEWORK_RULES ordering rationale.
FRAMEWORK_MAP = {
    'nextjs': {
        'detect_keys': ['next'],
    },
    'nuxtjs': {
        'detect_keys': ['nuxt'],
    },
    'hydrogen': {
        'detect_keys': ['@shopify/hydrogen'],
    },
    'redwood': {
        'detect_keys': ['@redwoodjs/core'],
    },
    'reactrouter': {
        'detect_keys': ['@react-router/dev'],
    },
    'remix': {
        'detect_keys': ['@remix-run/react', '@remix-run/node'],
    },
    'sveltekit': {
        'detect_keys': ['@sveltejs/kit'],
    },
    'astro': {
        'detect_keys': ['astro'],
    },
    'gatsby': {
        'detect_keys': ['gatsby'],
    },
    'tanstackstart': {
        'detect_keys': ['@tanstack/react-start', '@tanstack/start'],
    },
    'solidstart': {
        'detect_keys': ['@solidjs/start', 'solid-start'],
    },
    'analog': {
        'detect_keys': ['@analogjs/platform'],
    },
    'vitepress': {
        'detect_keys': ['vitepress'],
    },
    'vuepress': {
        'detect_keys': ['vuepress'],
    },
    'docusaurus': {
        'detect_keys': ['@docusaurus/core'],
    },
    'eleventy': {
        'detect_keys': ['@11ty/eleventy'],
    },
    'meteor': {
        'detect_keys': ['meteor-node-stubs'],
    },
    'angular': {
        'detect_keys': ['@angular/core'],
    },
    # A Node.js HTTP server, packaged by NODEJS_ADAPTER_PACKAGE from the
    # file that starts it (node_server_files). After every framework that
    # runs a server of its own -- a Remix, Next.js custom-server or Angular
    # SSR app depends on Express too -- and before the build tools the
    # server's own frontend is built with. A server in devDependencies is a
    # development tool, such as a mock API, not what the app runs.
    NODE_SERVER: {
        'detect_keys': list(NODE_SERVER_PACKAGES),
        'dependencies_only': True,
    },
    'createreactapp': {
        'detect_keys': ['react-scripts'],
    },
    'vite': {
        'detect_keys': ['vite'],
    },
    'vue': {
        'detect_keys': ['vue'],
    },
    'svelte': {
        'detect_keys': ['svelte'],
    },
    'webpack': {
        'detect_keys': ['webpack'],
    },
}

# Adapter packages run via the package manager's exec command rather than
# built with its run command.
FRAMEWORK_ADAPTER_PACKAGES = {
    'nextjs': '@aws-amplifygen3/adapter-nextjs',
}

# The adapter that packages a Node.js server, and the binary it installs.
NODEJS_ADAPTER_PACKAGE = '@aws-amplifygen3/adapter-nodejs'
NODEJS_ADAPTER_BIN = 'adapter-nodejs'

# Frameworks whose server build NODEJS_ADAPTER_PACKAGE packages, because they
# have no Amplify Gen 3 adapter of their own. The adapter needs a server
# entry that starts listening on HOST and PORT when it is loaded:
#
#   'root':       the folder the adapter packages, relative to the app.
#                 '.' is the app itself: the adapter runs the app's
#                 ``build`` script, traces the entry's dependencies and
#                 writes '.amplify'. Any other root is the output of a
#                 Nitro build, which the build command writes first. It is
#                 packaged whole (``--no-trace``): Nitro already copied in
#                 what the server loads, and its server reads 'public/'
#                 from disk, which a trace would leave out. The adapter
#                 writes its output inside the root it packages.
#   'entrypoint': the server entry, relative to 'root'.
#   'since':      the first major version this applies to. Remix 1's
#                 classic compiler keeps its LEGACY_OUTPUT_DIRECTORIES
#                 build.
#
# Remix builds a request handler, not a server, so the entry is a
# server.mjs the user creates from the steps ``create`` prints
# (CONFIGURED_ADAPTERS). TanStack Start and SolidStart build a Nitro server
# once the Nitro plugin is in their Vite config, and Analog always does.
#
# React Router is absent: the adapter fails its trace of react-router 8,
# whose modules use import.meta before any import. @vercel/nft parses those
# as a script first, warns, then parses them as a module, and the adapter
# treats that first warning as fatal. Until it can, a React Router app that
# renders on the server is warned about (server_rendering_notice).
NODE_SERVER_BUILDS = {
    'remix': {'root': '.', 'entrypoint': 'server.mjs', 'since': 2},
    'tanstackstart': {
        'root': '.output',
        'entrypoint': 'server/index.mjs',
        'since': 0,
    },
    'solidstart': {
        'root': '.output',
        'entrypoint': 'server/index.mjs',
        'since': 0,
    },
    'analog': {
        'root': 'dist/analog',
        'entrypoint': 'server/index.mjs',
        'since': 0,
    },
}

# The server.mjs a Remix app runs on: Express serves the client build, its
# hashed assets with a year-long cache as remix-serve does, and hands every
# other request to Remix. The client folder is joined onto import.meta.url
# so the adapter's trace packages it.
_REMIX_SERVER_LINES = (
    "import path from 'node:path';",
    "import { fileURLToPath } from 'node:url';",
    '',
    "import { createRequestHandler } from '@remix-run/express';",
    "import express from 'express';",
    '',
    "import * as build from './build/server/index.js';",
    '',
    'const client = path.join('
    "path.dirname(fileURLToPath(import.meta.url)), 'build/client');",
    '',
    'const app = express();',
    "app.disable('x-powered-by');",
    "app.use('/assets', express.static(path.join(client, 'assets'), "
    "{ immutable: true, maxAge: '1y' }));",
    "app.use(express.static(client, { maxAge: '1h' }));",
    'app.use(createRequestHandler({ build }));',
    'app.listen(Number(process.env.PORT ?? 3000), '
    "process.env.HOST ?? '127.0.0.1');",
)

# Frameworks whose Amplify Gen 3 adapter is a package the app installs and
# names in its framework config file. The adapter is what makes the build
# write '.amplify' (OUTPUT_DIRECTORIES). ``create`` does not install or wire
# it, since that edits the user's package.json and config file; it prints
# the steps from adapter_setup_steps() instead. Next.js is absent because
# its adapter is the build command itself (FRAMEWORK_ADAPTER_PACKAGES).
#
#   'package':      the adapter package, as published.
#   'dev':          install it as a devDependency, as its README does.
#   'config_files': config file names; the first one present in the app
#                   is named in the steps, else the first (the default a
#                   new app is scaffolded with). Empty when nothing has to
#                   be set: the adapter works once it is installed.
#   'config_step':  what to change in that file.
#   'config_lines': the code to add.
#
# The NODE_SERVER_BUILDS frameworks use NODEJS_ADAPTER_PACKAGE, with these
# keys besides:
#
#   'packages':       what the server needs besides the adapter, installed
#                     as dependencies.
#   'packages_label': what those are, for the steps.
#   'needs':          what the build needs in place before it writes its
#                     output, for the steps. Without it, the adapter set in
#                     the framework config.
#   'creates_file':   the config file is a new file the user creates whole
#                     from 'config_lines', rather than one they edit.
#   'wired_by':       text that shows the config file is set up, in place
#                     of the adapter package's name.
#   'wired_files':    files whose presence alone shows the app is set up.
_VITE_CONFIG_NAMES = (
    'vite.config.ts',
    'vite.config.js',
    'vite.config.mts',
    'vite.config.mjs',
    'vite.config.cts',
    'vite.config.cjs',
)
CONFIGURED_ADAPTERS = {
    'nuxtjs': {
        'label': 'Nuxt',
        'package': '@aws-amplifygen3/adapter-nuxt',
        'dev': True,
        'config_files': (
            'nuxt.config.ts',
            'nuxt.config.js',
            'nuxt.config.mjs',
        ),
        'config_step': 'set the Nitro preset in defineNuxtConfig',
        'config_lines': (
            "nitro: { preset: '@aws-amplifygen3/adapter-nuxt/nitro.config' },",
        ),
    },
    'astro': {
        'label': 'Astro',
        'package': '@aws-amplifygen3/adapter-astro',
        'dev': False,
        'config_files': (
            'astro.config.mjs',
            'astro.config.ts',
            'astro.config.js',
            'astro.config.mts',
            'astro.config.cjs',
        ),
        'config_step': 'import the adapter and add it to defineConfig',
        'config_lines': (
            "import amplify from '@aws-amplifygen3/adapter-astro';",
            'adapter: amplify(),',
        ),
    },
    'sveltekit': {
        'label': 'SvelteKit',
        'package': '@aws-amplifygen3/adapter-sveltekit',
        'dev': True,
        # vite.config.ts first: that is what `sv create --types ts`
        # scaffolds, so it is the name to print for an app that has none of
        # these yet.
        'config_files': (
            'vite.config.ts',
            'vite.config.js',
            'vite.config.mts',
            'vite.config.mjs',
            'vite.config.cts',
            'vite.config.cjs',
        ),
        'config_step': (
            'import the adapter and pass it to the sveltekit() plugin in '
            'place of the current one'
        ),
        'config_lines': (
            "import adapter from '@aws-amplifygen3/adapter-sveltekit';",
            'plugins: [sveltekit({ adapter: adapter() })],',
        ),
    },
    'remix': {
        'label': 'Node.js',
        'package': NODEJS_ADAPTER_PACKAGE,
        'dev': True,
        'packages': ('express', '@remix-run/express'),
        'packages_label': 'Express and the Remix request handler',
        'needs': 'server.mjs exists',
        'config_files': ('server.mjs',),
        'creates_file': True,
        'config_step': 'create it',
        'config_lines': _REMIX_SERVER_LINES,
    },
    'tanstackstart': {
        'label': 'Node.js',
        'package': NODEJS_ADAPTER_PACKAGE,
        'dev': True,
        'packages': ('nitro',),
        'packages_label': 'Nitro',
        'needs': 'the Nitro plugin is in the Vite config',
        'config_files': _VITE_CONFIG_NAMES,
        'config_step': 'add the Nitro plugin after tanstackStart()',
        'config_lines': (
            "import { nitro } from 'nitro/vite';",
            'plugins: [tanstackStart(), nitro(), viteReact()],',
        ),
        'wired_by': ('nitro/vite', '@tanstack/nitro-v2-vite-plugin'),
    },
    'solidstart': {
        'label': 'Node.js',
        'package': NODEJS_ADAPTER_PACKAGE,
        'dev': True,
        'packages': ('nitro',),
        'packages_label': 'Nitro',
        'needs': 'the Nitro plugin is in the Vite config',
        'config_files': _VITE_CONFIG_NAMES,
        'config_step': 'add the Nitro plugin after solidStart()',
        'config_lines': (
            "import { nitro } from 'nitro/vite';",
            'plugins: [solidStart(), nitro()],',
        ),
        'wired_by': ('nitro/vite',),
        # SolidStart 1 builds with Vinxi, which runs Nitro itself.
        'wired_files': ('app.config.ts', 'app.config.js', 'app.config.mjs'),
    },
    # Analog's Vite plugin runs Nitro itself, so there is nothing to set.
    'analog': {
        'label': 'Node.js',
        'package': NODEJS_ADAPTER_PACKAGE,
        'dev': True,
        'config_files': (),
    },
    # The build command names the server's file, so there is nothing to set.
    NODE_SERVER: {
        'label': 'Node.js',
        'package': NODEJS_ADAPTER_PACKAGE,
        'dev': True,
        'config_files': (),
    },
}
# Adapter config an older major version of a framework needs, in the
# ((ceiling, overrides), ...) shape LEGACY_OUTPUT_DIRECTORIES uses: the
# CONFIGURED_ADAPTERS entry above describes the framework's current major,
# and a detected major <= ceiling has these keys overridden.
#
# SvelteKit moved the adapter in 3.0: it used to go in svelte.config.js
# under `kit`, and now goes to the sveltekit() plugin in the Vite config.
# The move is not a preference -- kit 3 refuses to start at all when a
# svelte.config.js or .ts exists (config_file_unsupported) -- so printing
# the wrong one of these does not merely fail to help, it breaks the app of
# whoever follows it.
# Only svelte.config.js and .ts: kit 2's load_svelte_config() globs exactly
# those two, so an adapter set in a svelte.config.mjs is never read.
_SVELTEKIT_2_ADAPTER_CONFIG = {
    'config_files': ('svelte.config.js', 'svelte.config.ts'),
    'config_step': 'import the adapter in place of the current one',
    'config_lines': (
        "import adapter from '@aws-amplifygen3/adapter-sveltekit';",
        'kit: { adapter: adapter() },',
    ),
}


def _sveltekit_sets_the_adapter_in_svelte_config(version, app_dir):
    """True when this app's adapter belongs in svelte.config, not Vite's.

    Kit 3 only reads the Vite config. Kit 2 reads it too, in preference to
    svelte.config.js, from 2.62 on -- it warns that the file "is ignored
    when options are passed via your Vite config" -- so an app already
    passing options to ``sveltekit()`` has to be sent to the Vite config
    whatever its major version, or the step would have the user edit a file
    SvelteKit does not read.
    """
    if _sveltekit_configured_in_vite(app_dir):
        return False
    major = version[0] if version else 0
    if major:
        return major <= 2
    # Version unreadable ('workspace:*', a git URL, a catalog reference):
    # the file present settles it, because kit 3 refuses to start at all
    # when a svelte.config.js or .ts exists.
    return any(
        os.path.exists(os.path.join(app_dir, name))
        for name in _SVELTEKIT_2_ADAPTER_CONFIG['config_files']
    )


# The older config shape a framework may still need, with the test for when
# it applies. Keyed by framework; a framework absent here has one shape on
# every version. Not a version ceiling like LEGACY_OUTPUT_DIRECTORIES
# because the version is not all that decides it: see the predicate above.
LEGACY_ADAPTER_CONFIGS = {
    'sveltekit': (
        _SVELTEKIT_2_ADAPTER_CONFIG,
        _sveltekit_sets_the_adapter_in_svelte_config,
    ),
}


# Defined here among the tables rather than with the other functions below
# because _SVELTEKIT_CONFIG_FILES calls adapter_config_file_names() at
# import time: moving either of these down the file breaks that.
def resolve_adapter(framework, version=None, app_dir='.'):
    """The :data:`CONFIGURED_ADAPTERS` entry for *framework*, or None.

    The entry as written describes the framework's current major version.
    For a framework in :data:`LEGACY_ADAPTER_CONFIGS`, an app that still
    needs the older shape -- as that entry's predicate reads it from
    *version* and the config files in *app_dir* -- has those keys
    overridden.
    """
    adapter = CONFIGURED_ADAPTERS.get(framework)
    if adapter is None:
        return None
    legacy = LEGACY_ADAPTER_CONFIGS.get(framework)
    if legacy is None:
        return adapter
    overrides, applies = legacy
    if applies(version, app_dir):
        return {**adapter, **overrides}
    return adapter


def adapter_config_file_names(framework):
    """Every config file that could hold *framework*'s adapter.

    The union across the framework's major versions, current major first,
    for the questions that are about the app as it stands rather than about
    a version: where the adapter might already be wired, and where a static
    build's output directory might be set.
    """
    adapter = CONFIGURED_ADAPTERS.get(framework)
    if adapter is None:
        return ()
    names = list(adapter['config_files'])
    legacy = LEGACY_ADAPTER_CONFIGS.get(framework)
    if legacy is not None:
        for name in legacy[0]['config_files']:
            if name not in names:
                names.append(name)
    return tuple(names)


# How long to wait for a package manager to install one adapter package.
# Generous: a cold cache on a slow link fetches the adapter plus its own
# dependency closure, and the fallback on timeout is the manual steps.
_ADAPTER_INSTALL_TIMEOUT_SECS = 180

# Add a package to the app. All four accept -D for a devDependency.
ADD_COMMANDS = {
    'npm': 'npm install',
    'yarn': 'yarn add',
    'pnpm': 'pnpm add',
    'bun': 'bun add',
    None: 'npm install',
}

# Where each framework leaves its build output, matching the console's
# framework presets.
# Frameworks absent here fall back to DEFAULT_OUTPUT_DIRECTORY, which is also
# what the console's Framework.Other maps to.
#
# '.amplify' is what the Amplify Gen 3 adapters write. Next.js gets there
# through its build command; Nuxt, Astro and SvelteKit once the user sets up
# the adapter (CONFIGURED_ADAPTERS). The NODE_SERVER_BUILDS frameworks get
# there through NODEJS_ADAPTER_PACKAGE, which writes '.amplify' inside the
# root it packages: their entries must match that table.
#
# Entries that DELIBERATELY diverge from the console; do not "resync" them:
#
#   sveltekit: the console says 'public', which nothing writes. SvelteKit's
#       static source directory is 'static/', and its Amplify Gen 3 adapter
#       writes '.amplify'.
#
#   remix: the console says 'public', which was the v1 answer -- the classic
#       compiler wrote client assets to 'public/build' and served 'public/'
#       as the root. The console can only ever match v1, because it detects
#       Remix by the presence of 'remix.config.*', which v2 does not have.
#       This CLI detects Remix from its package.json deps, which match v1
#       AND v2, so the version decides: see LEGACY_OUTPUT_DIRECTORIES.
#
#   tanstackstart, solidstart, analog: the console names the folder their
#       client build writes, which holds no page to serve.
#
#   reactrouter: the console says 'build', which holds the client and the
#       server builds side by side and no page. 'build/client' is what a
#       single-page app (``ssr: false``) serves. One that renders on the
#       server cannot be deployed yet (server_rendering_notice).
DEFAULT_OUTPUT_DIRECTORY = 'dist'
OUTPUT_DIRECTORIES = {
    'nextjs': '.amplify',
    'nuxtjs': '.amplify',
    'astro': '.amplify',
    'hydrogen': 'dist',
    'redwood': 'web/dist',
    'reactrouter': 'build/client',
    'remix': '.amplify',
    'sveltekit': '.amplify',
    'gatsby': 'public',
    'tanstackstart': '.output/.amplify',
    'solidstart': '.output/.amplify',
    'analog': 'dist/analog/.amplify',
    'vitepress': 'docs/.vitepress/dist',
    'vuepress': 'src/.vuepress/dist',
    'docusaurus': 'build',
    'eleventy': '_site',
    'meteor': 'bundle',
    'angular': 'dist',
    # Once its server's file is found (node_server_files). Without one the
    # app gets the build it would have without the server.
    NODE_SERVER: '.amplify',
    'createreactapp': 'build',
    'vite': 'dist',
    'vue': 'dist',
    'svelte': 'public',
    'webpack': 'dist',
}

# Overrides to OUTPUT_DIRECTORIES for frameworks that moved their build output
# between major versions. The OUTPUT_DIRECTORIES entry holds the CURRENT
# answer; this table names the older majors that differ, as
# (highest_major_it_applies_to, directory) pairs.
#
# An unparseable version (``_parse_version`` yields ``(0,)`` for specs like
# "latest" or a git URL) deliberately falls through to the current answer
# rather than the oldest. The failure modes are asymmetric: guessing the
# modern directory for an old project makes ``--prebuilt`` fail loudly with
# "Output directory not found", while guessing 'public' for a modern Remix
# project finds a directory that EXISTS (it holds committed static assets),
# passes the isdir check, and silently uploads a site with no built JS.
LEGACY_OUTPUT_DIRECTORIES = {
    # Remix v2 rebuilt on Vite: the client bundle moved to 'build/client'
    # (server to 'build/server'), and 'public/' became plain source that the
    # build copies INTO 'build/client'. v1's classic compiler instead wrote
    # client assets to 'public/build' and served 'public/' as the root.
    'remix': ((1, 'public'),),
}

# The frameworks whose Amplify Gen 3 adapter is needed only for what runs on
# a server. When the app's own config makes it a static site, the
# framework's own build writes the whole site to one folder, which is
# deployed as it is: there is no adapter to install (CONFIGURED_ADAPTERS)
# or to run (FRAMEWORK_ADAPTER_PACKAGES). static_output_directory() reads
# which apps those are. Each entry is the package.json script that builds
# the static site and the folder it writes unless the config names another:
#
#   nextjs:    ``output: 'export'`` makes ``next build`` write 'out' (or
#              its ``distDir``).
#   nuxtjs:    ``ssr: false`` in nuxt.config. ``nuxt build`` would still
#              write a server, so the site is built by ``nuxt generate``,
#              the ``generate`` script every Nuxt starter has.
#   astro:     static is Astro's default, written to 'dist' (or its
#              ``outDir``).
#   sveltekit: @sveltejs/adapter-static writes 'build' (or its ``pages``).
#   remix:     ``ssr: false`` in the Remix Vite plugin's options builds a
#              single-page app into 'build/client'.
#   analog:    ``static: true`` in the Analog Vite plugin's options writes
#              the prerendered site to 'dist/analog/public'.
#   reactrouter: ``ssr: false`` in react-router.config builds a
#              single-page app into 'build/client' (or 'client' in its
#              ``buildDirectory``).
#   tanstackstart: ``prerender`` turned on in ``tanstackStart()``'s options,
#              or a single-page shell written to '/index', without the
#              Nitro plugin, writes the site to 'dist/client'.
STATIC_BUILDS = {
    'nextjs': ('build', 'out'),
    'nuxtjs': ('generate', '.output/public'),
    'astro': ('build', 'dist'),
    'sveltekit': ('build', 'build'),
    'remix': ('build', 'build/client'),
    'analog': ('build', 'dist/analog/public'),
    'reactrouter': ('build', 'build/client'),
    'tanstackstart': ('build', 'dist/client'),
}

# LOCK_FILES: lock file -> package manager, in priority order
# (pnpm > yarn > npm > bun). First match wins, so a repo carrying several
# lock files resolves the same way the console does. A tuple, not a dict,
# because the order is the contract.
LOCK_FILES = (
    ('pnpm-lock.yaml', 'pnpm'),
    ('yarn.lock', 'yarn'),
    ('package-lock.json', 'npm'),
    ('bun.lock', 'bun'),
    ('bun.lockb', 'bun'),
)

# A detected manager always means its lock file is present, so these are
# the strict forms: the install fails rather than silently resolving a tree
# the lock file does not pin. The None key is the no-lock-file case, where
# nothing pins the tree and a strict install would fail outright.
INSTALL_COMMANDS = {
    'npm': 'npm ci',
    'yarn': 'yarn install --frozen-lockfile',
    'pnpm': 'pnpm install --frozen-lockfile',
    'bun': 'bun install --frozen-lockfile',
    None: 'npm install',
}

# Yarn 2+ ("berry") renamed --frozen-lockfile to --immutable, keeping the
# old name only as a deprecated alias that warns on v4 and is slated for
# removal. Yarn 1 in turn ignores unknown flags silently rather than
# erroring, so sending --immutable there would not fail -- it would install
# with no lockfile enforcement at all, which is worse for being invisible.
# Neither spelling is safe everywhere, so it is chosen from the lock file.
#
# Yarn is the one manager whose commands differ across major versions; both
# spellings it needs are resolved by _yarn_is_berry.
_YARN_BERRY_INSTALL = 'yarn install --immutable'

# Run the package.json ``build`` script. These put node_modules/.bin on
# PATH, so no exec prefix is needed.
BUILD_COMMANDS = {
    'npm': 'npm run build',
    'yarn': 'yarn build',
    'pnpm': 'pnpm build',
    'bun': 'bun run build',
    None: 'npm run build',
}

# Run a named package.json script, as BUILD_COMMANDS runs ``build``.
RUN_SCRIPT_COMMANDS = {
    'npm': 'npm run {}',
    'yarn': 'yarn {}',
    'pnpm': 'pnpm {}',
    'bun': 'bun run {}',
    None: 'npm run {}',
}

# Run the package.json ``dev`` script to start a local development server.
# Like BUILD_COMMANDS these put node_modules/.bin on PATH, so no exec prefix is
# needed. ``yarn dev`` / ``pnpm dev`` run a named script on every Yarn/pnpm major
# version, so -- unlike install/exec -- no berry-specific spelling is required.
DEV_COMMANDS = {
    'npm': 'npm run dev',
    'yarn': 'yarn dev',
    'pnpm': 'pnpm dev',
    'bun': 'bun run dev',
    None: 'npm run dev',
}

# Run a package without installing it globally.
#
# ``yarn dlx`` is a Yarn 2+ command -- Yarn 1 rejects it with
# ``error Command "dlx" not found`` and has no equivalent of its own, so it
# borrows npx, which ships with npm and therefore with Node. The berry
# spelling is applied by exec_command().
EXEC_COMMANDS = {
    'npm': 'npx',
    'yarn': 'npx',
    'pnpm': 'pnpm dlx',
    'bun': 'bunx',
    None: 'npx',
}
_YARN_BERRY_EXEC = 'yarn dlx'

# Run the binary of a package the app has installed, so the build uses the
# version its lock file pins. npx and bunx take the package name and use
# the installed copy first; pnpm exec and yarn take the binary's name and
# run only an installed one. Formatted with ``package`` and ``binary``.
INSTALLED_BIN_COMMANDS = {
    'npm': 'npx {package}',
    'yarn': 'yarn {binary}',
    'pnpm': 'pnpm exec {binary}',
    'bun': 'bunx {package}',
    None: 'npx {package}',
}


def detect_framework(project_root='.', skip=()):
    """Detect the frontend framework used in the project.

    Reads package.json dependencies and returns a (framework_name,
    version_tuple) tuple, or None if no supported framework is found.
    The frameworks named in *skip* are passed over.
    """
    package_json_path = os.path.join(project_root, 'package.json')
    if not os.path.exists(package_json_path):
        return None

    try:
        with open(package_json_path, encoding='utf-8') as f:
            pkg = json.load(f)
    except (json.JSONDecodeError, OSError):
        return None

    deps = _get_deps(pkg)
    runtime_deps = pkg.get('dependencies')
    if not isinstance(runtime_deps, dict):
        runtime_deps = {}

    for framework_name, config in FRAMEWORK_MAP.items():
        if framework_name in skip:
            continue
        found = runtime_deps if config.get('dependencies_only') else deps
        for key in config['detect_keys']:
            if key in found:
                version = _parse_version(found[key])
                return (framework_name, version)

    return None


def detect_package_manager(project_root='.'):
    """Return the package manager for *project_root*, or None.

    Resolved from lock-file presence in :data:`LOCK_FILES` priority order
    (pnpm > yarn > npm > bun). None means no lock file was found, which
    callers treat as npm -- see the None entries in the command tables.

    Does not run any subprocess.
    """
    for lock_file, package_manager in LOCK_FILES:
        if os.path.exists(os.path.join(project_root, lock_file)):
            return package_manager
    return None


def _yarn_is_berry(lock_path):
    """True when *lock_path* was written by Yarn 2+ ("berry").

    Berry writes a top-level ``__metadata:`` key; Yarn 1 writes a
    ``# yarn lockfile v1`` banner instead. Matched at the start of a line
    so a package name or URL containing the word elsewhere in the file
    cannot trigger it, and only over the head of the file since the key is
    near the top.

    Anything unrecognized -- an unreadable, empty, or unfamiliar file --
    is treated as Yarn 1, whose flag is the one every current version
    still accepts.
    """
    try:
        with open(lock_path, encoding='utf-8', errors='replace') as f:
            head = f.read(4096)
    except OSError:
        return False
    return any(line.startswith('__metadata:') for line in head.splitlines())


def _is_berry_app(package_manager, project_root):
    """True when *package_manager* is yarn and its lock file is Yarn 2+."""
    return package_manager == 'yarn' and _yarn_is_berry(
        os.path.join(project_root, 'yarn.lock')
    )


def install_command(package_manager, project_root='.'):
    """Return the install command for *package_manager*.

    ``None`` means no lock file was found, which installs with npm and
    without a strict flag. Yarn's strict flag is version-dependent, so it
    is read from the lock file in *project_root*.
    """
    if _is_berry_app(package_manager, project_root):
        return _YARN_BERRY_INSTALL
    return INSTALL_COMMANDS[package_manager]


def exec_command(package_manager, project_root='.'):
    """Return the command that runs a package without installing it.

    Yarn's spelling is version-dependent (``yarn dlx`` exists only on Yarn
    2+), so it is read from the lock file in *project_root*.
    """
    if _is_berry_app(package_manager, project_root):
        return _YARN_BERRY_EXEC
    return EXEC_COMMANDS[package_manager]


def resolve_install_command(project_root='.'):
    """Return the install command to use for *project_root*.

    Resolved from the detected package manager. Does not run any
    subprocess.
    """
    return install_command(detect_package_manager(project_root), project_root)


def node_server_build(framework, version=None):
    """The :data:`NODE_SERVER_BUILDS` entry for *framework* at *version*, or
    None when its build is not packaged by :data:`NODEJS_ADAPTER_PACKAGE`.

    An unreadable version (``(0,)`` or None) is taken to be the current one,
    as :func:`resolve_output_directory` takes it.
    """
    build = NODE_SERVER_BUILDS.get(framework)
    if build is None:
        return None
    major = version[0] if version else 0
    if major and major < build['since']:
        return None
    return build


def installed_bin_command(package, binary, package_manager):
    """The command that runs *binary* from the installed *package* under
    *package_manager* (:data:`INSTALLED_BIN_COMMANDS`)."""
    return INSTALLED_BIN_COMMANDS[package_manager].format(
        package=package, binary=binary
    )


def _node_server_build_command(entrypoint, package_manager, root='.'):
    """The build command that packages the server *entrypoint* starts,
    relative to *root*: the adapter on the app, which runs the app's
    ``build`` script itself, or for any other *root* the app's build and
    then the adapter on the Nitro output it wrote.

    *entrypoint* goes into the command as it is, so a caller passing a path
    read from the app quotes it with :func:`shlex.quote`, and a message can
    pass a placeholder such as ``<server file>``.
    """
    adapter = installed_bin_command(
        NODEJS_ADAPTER_PACKAGE, NODEJS_ADAPTER_BIN, package_manager
    )
    if root == '.':
        return f'{adapter} build --entrypoint {entrypoint}'
    return (
        f'{BUILD_COMMANDS[package_manager]} && {adapter} build '
        f'{root} --entrypoint {entrypoint} --no-trace'
    )


def resolve_build_command(
    framework, package_manager, project_root='.', version=None
):
    """Return the build command for *framework* under *package_manager*.

    Frameworks in :data:`FRAMEWORK_ADAPTER_PACKAGES` build through their
    adapter, run via the manager's exec command (resolved against the lock
    file in *project_root*). Frameworks in :data:`NODE_SERVER_BUILDS`, at
    *version*, build through :data:`NODEJS_ADAPTER_PACKAGE`, run from the
    app's own install. Everything else runs the package.json ``build``
    script.
    """
    adapter = FRAMEWORK_ADAPTER_PACKAGES.get(framework)
    if adapter:
        return f'{exec_command(package_manager, project_root)} {adapter}'
    build = node_server_build(framework, version)
    if build is not None:
        return _node_server_build_command(
            build['entrypoint'], package_manager, build['root']
        )
    return BUILD_COMMANDS[package_manager]


def node_server_build_config(lockfile_root='.', app_dir='.'):
    """Return the build config for the :data:`NODE_SERVER` app in *app_dir*.

    With the JavaScript file that starts its server found
    (:func:`node_server_files`), :data:`NODEJS_ADAPTER_PACKAGE` packages
    that file; the adapter runs the app's ``build`` script first. Without
    one, the adapter would fail the build, so the app gets the build it
    would have without the server: its frontend's, or the plain npm block.
    :func:`node_server_notice` says what is left out.

    The commands follow the package manager detected in *lockfile_root*,
    as in :func:`get_build_config`.
    """
    entrypoint, _ = node_server_files(app_dir)
    if entrypoint is None:
        frontend = detect_framework(app_dir, skip=(NODE_SERVER,))
        if frontend is not None:
            return get_build_config(
                frontend[0], frontend[1], lockfile_root, app_dir=app_dir
            )
        return get_fallback_build_config(
            app_dir, lockfile_root
        ) or get_default_build_config(lockfile_root)
    package_manager = detect_package_manager(lockfile_root)
    return {
        'install': install_command(package_manager, lockfile_root),
        'build': _node_server_build_command(
            shlex.quote(entrypoint), package_manager
        ),
        'output_directory': OUTPUT_DIRECTORIES[NODE_SERVER],
    }


def resolve_output_directory(framework, version=None):
    """Return the build output directory for *framework* at *version*.

    *version* is a version tuple as produced by :func:`_parse_version` (what
    :func:`detect_framework` returns alongside the name). It only matters for
    the frameworks in :data:`LEGACY_OUTPUT_DIRECTORIES`; for everything else
    the :data:`OUTPUT_DIRECTORIES` entry is returned regardless, falling back
    to :data:`DEFAULT_OUTPUT_DIRECTORY` for an unknown framework.
    """
    major = version[0] if version else 0
    if major:
        for ceiling, directory in LEGACY_OUTPUT_DIRECTORIES.get(framework, ()):
            if major <= ceiling:
                return directory
    return OUTPUT_DIRECTORIES.get(framework, DEFAULT_OUTPUT_DIRECTORY)


def get_build_config(framework, version, lockfile_root='.', app_dir=None):
    """Return the build config dict for a detected framework.

    Next.js builds through the OpenNext adapter, run via the detected
    package manager's exec command (there is a single adapter regardless of
    the Next.js version). The :data:`NODE_SERVER_BUILDS` frameworks build
    through :data:`NODEJS_ADAPTER_PACKAGE`. All other supported frameworks
    run the package.json ``build`` script.

    Both commands follow the package manager detected from lock-file
    presence in ``lockfile_root`` (defaults to the current directory -- the
    upload root, which for a ``--filter`` monorepo holds the lock file at
    the workspace root, separate from the app subdirectory).

    ``output_directory`` comes from :func:`resolve_output_directory`, so
    ``version`` DOES affect the result for the frameworks in
    :data:`LEGACY_OUTPUT_DIRECTORIES` (currently Remix, whose output moved in
    v2). It is ignored for every other framework.

    With *app_dir*, the app's own config there is read too: an app that it
    makes a static site (:func:`static_output_directory`) gets
    :func:`get_static_build_config`, which builds without the framework
    adapter. Without *app_dir* the framework's usual config is returned.

    A :data:`NODE_SERVER` app always has its files read, in *app_dir* or
    else in *lockfile_root*: its build command names the file that starts
    its server (:func:`node_server_build_config`).

    Does not run any subprocess. Returns None if the framework is unknown.
    """
    config = FRAMEWORK_MAP.get(framework)
    if not config:
        return None

    if framework == NODE_SERVER:
        return node_server_build_config(
            lockfile_root, lockfile_root if app_dir is None else app_dir
        )

    if app_dir is not None:
        static_directory = static_output_directory(framework, app_dir)
        if static_directory is not None:
            return get_static_build_config(
                framework, static_directory, lockfile_root
            )

    package_manager = detect_package_manager(lockfile_root)
    return {
        'install': install_command(package_manager, lockfile_root),
        'build': resolve_build_command(
            framework, package_manager, lockfile_root, version
        ),
        'output_directory': resolve_output_directory(framework, version),
    }


def get_static_build_config(
    framework, output_directory=None, lockfile_root='.'
):
    """Return the build config for a static *framework* app (see
    :data:`STATIC_BUILDS`): the framework's own build, with no adapter, and
    the folder it writes, *output_directory* or else the framework's
    default one.

    The commands follow the package manager detected in *lockfile_root*, as
    in :func:`get_build_config`. Raises KeyError for a framework that is
    not in :data:`STATIC_BUILDS`.
    """
    script, default_directory = STATIC_BUILDS[framework]
    package_manager = detect_package_manager(lockfile_root)
    return {
        'install': install_command(package_manager, lockfile_root),
        'build': RUN_SCRIPT_COMMANDS[package_manager].format(script),
        'output_directory': output_directory or default_directory,
    }


def get_fallback_build_config(project_root='.', lockfile_root='.'):
    """Return a minimal build config for npm projects without a supported framework.

    Called when :func:`detect_framework` returns ``None`` but a ``package.json``
    is present — i.e. the project is npm-based but doesn't use one of the
    frameworks that has a dedicated build adapter (Next.js, Nuxt, SvelteKit,
    Remix, Astro). The caller is expected to populate framework-specific fields
    (``build``, ``output_directory``) manually after app creation.

    The ``package.json`` presence check uses ``project_root`` (the targeted
    app), while the package manager is detected from lock files in
    ``lockfile_root`` (defaults to the current directory -- the upload root,
    which for a ``--filter`` monorepo holds the lock file, separate from the
    app subdirectory).

    Returns ``None`` when no ``package.json`` is found, signalling that the
    directory is not an npm project at all and no build config should be
    written.
    """
    package_json_path = os.path.join(project_root, 'package.json')
    if not os.path.exists(package_json_path):
        return None
    package_manager = detect_package_manager(lockfile_root)
    return {
        'install': install_command(package_manager, lockfile_root),
        'build': BUILD_COMMANDS[package_manager],
        'output_directory': DEFAULT_OUTPUT_DIRECTORY,
    }


def get_default_build_config(lockfile_root='.'):
    """Return the standard npm build config used when no framework and no
    ``package.json`` are present (e.g. ``amplifygen3 create`` in an empty
    directory).

    Unlike :func:`get_fallback_build_config`, this always returns a config so
    the ``BuildConfig`` block is never left unset. The commands follow the
    package manager detected in ``lockfile_root`` (defaults to the current
    directory / upload root), so a tree with no lock file at all gets
    ``npm install`` rather than an ``npm ci`` that would fail at build time.
    """
    package_manager = detect_package_manager(lockfile_root)
    return {
        'install': install_command(package_manager, lockfile_root),
        'build': BUILD_COMMANDS[package_manager],
        'output_directory': DEFAULT_OUTPUT_DIRECTORY,
    }


def dev_command(package_manager, project_root='.'):
    """Return the command that starts *package_manager*'s dev server.

    Runs the package.json ``dev`` script. Unlike install/exec there is no
    version-dependent spelling: ``yarn dev`` / ``pnpm dev`` run a named script on
    every major version, so the lock file in *project_root* is not consulted.
    """
    return DEV_COMMANDS[package_manager]


def dev_command_argv(package_manager, script_args):
    """argv that runs *package_manager*'s dev script with *script_args* after it.

    npm reads options after the script name as its own unless a ``--`` comes
    first; Yarn, pnpm and Bun pass on whatever follows the script name.
    """
    argv = dev_command(package_manager).split()
    if script_args and package_manager in (None, 'npm'):
        argv.append('--')
    return argv + list(script_args)


def spawnable_argv(argv):
    """*argv* with its program resolved on PATH, for running without a shell.

    Without a shell, Windows does not apply PATHEXT, so a bare ``npm`` /
    ``yarn`` / ``pnpm`` never finds the ``npm.cmd`` shim Node installs. A
    program not on PATH is left as is, so running it raises FileNotFoundError.
    """
    resolved = shutil.which(argv[0])
    return [resolved, *argv[1:]] if resolved else list(argv)


def _run_resolved(argv, **kwargs):
    """:func:`subprocess.run` with the program in *argv* resolved on PATH."""
    return subprocess.run(spawnable_argv(argv), **kwargs)


def _package_json(project_root):
    """The package.json in *project_root*, or {} when it is missing or not an object."""
    try:
        with open(
            os.path.join(project_root, 'package.json'), encoding='utf-8'
        ) as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def dev_script(project_root='.'):
    """The package.json ``dev`` script in *project_root*, or None."""
    scripts = _package_json(project_root).get('scripts')
    script = scripts.get('dev') if isinstance(scripts, dict) else None
    return script if isinstance(script, str) else None


# How a dev server is told its port. Vite, and the CLIs that hand their options to
# it, ignore PORT and move to the next free port when theirs is busy, unless
# --strictPort makes that an error. Astro and Angular ignore PORT too. Next.js,
# Create React App and Nuxt read PORT.
_VITE_CLIS = frozenset({'vite', 'vitepress', 'react-router'})
_PORT_FLAG_CLIS = frozenset({'astro', 'ng'})
_PORT_ENV_CLIS = frozenset({'next', 'react-scripts', 'nuxt', 'nuxi'})
# Commands that run the command after them (with its VAR=value settings), after
# their own options: each with the subcommand it takes first (dotenvx run), and
# whether ``--`` ends its own options (dotenv -e .env.local -- vite). For the others
# a ``--`` after the command is the command's own. Of those options, the ones that
# take the next argument as their value, and the ones whose value is the command to
# run, as one string.
_WRAPPER_CLIS = {
    'bunx': (None, False),
    'cross-env': (None, False),
    'cross-env-shell': (None, False),
    'dotenv': (None, True),
    'dotenvx': ('run', True),
    'env': (None, False),
    'env-cmd': (None, True),
    'npx': (None, False),
    'pnpx': (None, False),
}
_WRAPPER_VALUE_OPTIONS = frozenset(
    {'-p', '--package', '-u', '--unset', '-C', '--chdir'}
)
_WRAPPER_COMMAND_OPTIONS = frozenset(
    {'-c', '--call', '--shell-mode', '-S', '--split-string'}
)
# Wrappers that load variables from files: the command's environment is then not read.
# `env` with an option (-u NAME, -i) is the same.
_ENV_FILE_WRAPPERS = frozenset({'dotenv', 'dotenvx', 'env-cmd'})
# What separates the commands of a script.
_COMMAND_SEPARATOR = re.compile(r'&&|\|\||[;&|\n]')
# Shell syntax not read through: a subshell, a redirect, a command substitution.
_UNREAD_SHELL = re.compile(r'[()<>`]')
_ENV_ASSIGNMENT = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')
# The port a server that ignores PORT listens on by default, by its kind or its CLI:
# where `local run` starts its scan for a free one, so the origin stays the one the
# server's docs and the default trustedOrigins name.
_DEFAULT_PORTS = {'vite': 5173, 'astro': 4321}
# A port flag whose value is the PORT the dev server is given.
_PORT_REFERENCES = frozenset({'$PORT', '${PORT}'})
# The dev servers that listen on every network interface unless given a host, and how
# each is given one. `next dev` (its default command) and `next start` read only
# -H/--hostname, which its other commands reject: HOSTNAME is read by Next's
# standalone server.js, not by them, and many shells export it. Create React App's
# `react-scripts start` reads only HOST, also from the .env files it loads. The other
# servers DevServer knows (Vite and the CLIs built on it, Astro, Angular, Nuxt) listen
# on localhost by default.
_HOST_FLAGS = {'next': (('-H', '--hostname'), ('dev', 'start'))}
_HOST_ENV = {'react-scripts': 'HOST'}
# How those other servers are given a host: each reads --host (a bare --host is every
# interface), and Nuxt also reads the first of these variables that is not empty.
_LISTEN_HOST_FLAG = '--host'
_NUXT_CLIS = frozenset({'nuxt', 'nuxi'})
_NUXT_HOST_ENV = ('NUXT_HOST', 'NITRO_HOST', 'HOST')
# Nuxt reads `--port || NUXT_PORT || NITRO_PORT || PORT`: either of these variables
# beats the PORT run passes and one the dev script sets.
_NUXT_PORT_ENV = ('NUXT_PORT', 'NITRO_PORT')
# The flags that turn on https: Next.js's --experimental-https, Angular's --ssl and
# Nuxt's --https. Create React App reads HTTPS=true, also from its .env files. A
# config file that turns on https (Vite's server.https, Nuxt's devServer.https) is
# not read.
_HTTPS_FLAGS = frozenset({'--experimental-https', '--ssl', '--https'})
_HTTPS_ENV = {'react-scripts': 'HTTPS'}
# The .env files `react-scripts start` loads, in order. It never overwrites a variable
# the environment or an earlier file has, so the first one that has it wins.
_CRA_ENV_FILES = (
    '.env.development.local',
    '.env.local',
    '.env.development',
    '.env',
)
# A line as Create React App's dotenv (10.x) reads it: no `export`, and a comment after
# a value is part of the value.
_DOTENV_LINE = re.compile(r'\s*([\w.-]+)\s*=\s*(.*)')


def _script_tokens(script):
    """*script* split as a shell would, or None when it cannot be."""
    try:
        return shlex.split(script or '')
    except ValueError:
        return None


def _server_command(tokens):
    """The command in *tokens* past its wrappers (with their options) and VAR=value
    settings, those settings by name, and whether a wrapper changes the command's
    environment in a way not read (_ENV_FILE_WRAPPERS). The command is empty when a
    wrapper runs a command string, which is not read."""
    settings = {}
    env_unread = False
    wrapper = None
    subcommand = None
    while tokens:
        token = tokens[0]
        if token in _WRAPPER_CLIS:
            wrapper = token
            env_unread = env_unread or token in _ENV_FILE_WRAPPERS
            subcommand, dash_dash_ends_options = _WRAPPER_CLIS[token]
            if dash_dash_ends_options and '--' in tokens[1:]:
                tokens = tokens[tokens.index('--', 1) :]
        elif _ENV_ASSIGNMENT.match(token):
            name, _, value = token.partition('=')
            settings[name] = value
        elif wrapper and token == subcommand:
            pass
        elif wrapper and token.startswith('-'):
            env_unread = env_unread or wrapper == 'env'
            name, sep, _ = token.partition('=')
            if name in _WRAPPER_COMMAND_OPTIONS:
                return [], settings, env_unread
            if name in _WRAPPER_VALUE_OPTIONS and not sep:
                tokens = tokens[1:]
        else:
            break
        tokens = tokens[1:]
    return tokens, settings, env_unread


def _flag_value(args, names):
    """The value of the first of the flags *names* in *args*, written ``NAME VALUE``
    or ``NAME=VALUE`` ('' when it has none), or None when there is no such flag."""
    for i, arg in enumerate(args):
        if arg in names:
            return args[i + 1] if i + 1 < len(args) else ''
        name, sep, value = arg.partition('=')
        if sep and name in names:
            return value
    return None


def _flag_on(args, names):
    """Whether one of the switches *names* is in *args*, bare or as ``NAME=VALUE``
    with a VALUE other than false."""
    # A switch and its value as two arguments (--ssl false, --https false) read as
    # on: telling that value from the next argument would take each server's own
    # parser. Read as https, a server that serves http gets no link, rather than an
    # https server getting an http link.
    for arg in args:
        name, sep, value = arg.partition('=')
        if name in names and (not sep or value.lower() != 'false'):
            return True
    return False


def host_is_loopback(host):
    """Whether a dev server given *host* is reachable from this machine only: True for
    localhost and a loopback address, False for any other address (0.0.0.0 and :: are
    every interface), None for another name or a value run cannot read (a shell
    variable), which may resolve to anything."""
    if host.lower() == 'localhost':
        return True
    try:
        address = ipaddress.ip_address(host.strip('[]'))
    except ValueError:
        return None
    return (getattr(address, 'ipv4_mapped', None) or address).is_loopback


def _dotenv_value(path, name):
    """The value Create React App's dotenv reads for *name* from the file at *path* (the
    file's last line for it wins), or None when the file sets none."""
    try:
        with open(path, encoding='utf-8') as f:
            lines = f.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    value = None
    for line in lines:
        match = _DOTENV_LINE.fullmatch(line)
        if match and match.group(1) == name:
            value = match.group(2)
            if len(value) > 1 and value[0] == value[-1] and value[0] in '"\'':
                value = value[1:-1]
            else:
                value = value.strip()
    return value


def _cra_variable(name, settings, environ, project_root):
    """The value Create React App reads for *name* and what sets it: the dev script,
    else the environment, else the first of its .env files that has it (its dotenv
    reads no .env file for a variable the environment has, even an empty one).
    (None, None) when none sets it."""
    if name in settings:
        return settings[name], 'your dev script'
    if name in environ:
        return environ[name], f'{name} in your environment'
    if project_root is not None:
        for env_file in _CRA_ENV_FILES:
            value = _dotenv_value(os.path.join(project_root, env_file), name)
            if value is not None:
                return value, env_file
    return None, None


def _port_flag(args):
    """The value of the first ``--port N``, ``--port=N`` or ``-p N`` in *args*
    ('' when it has none), or None when there is no such flag."""
    return _flag_value(args, ('--port', '-p'))


# A port a framework's config file sets that `local run` cannot read: it then leaves
# the server's port alone.
CONFIG_PORT_UNREAD = 'unread'
_CONFIG_EXTENSIONS = ('.js', '.mjs', '.cjs', '.ts', '.mts', '.cts')
# A comment or a string literal (a template literal too) in JavaScript or TypeScript.
_JS_COMMENT_OR_STRING = re.compile(
    r"""//[^\n]*|/\*.*?\*/|'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*"|`(?:\\.|[^`\\])*`""",
    re.S,
)
# The `server` options, or a variable of that name passed as the `server` shorthand.
_JS_SERVER_KEY = re.compile(r'(?:(?<![\w$.])server|"server")\s*[:=]\s*')
_JS_PORT_KEY = re.compile(r'(?:(?<![\w$.])port|"port")\s*:')
_JS_PORT_PROPERTY = re.compile(r'(?:port|"port")\s*(?::\s*(.*))?', re.S)


def _mask_js(text):
    """*text* with each comment blanked and each string literal reduced to its word
    characters, so neither can open or close a bracket. Every character keeps its
    offset, so a string the masked text locates can be read from *text*."""

    def mask(match):
        token = match.group(0)
        if token.startswith('/'):
            return re.sub(r'[^\n]', ' ', token)
        return '"' + re.sub(r'\W', '_', token[1:-1]) + '"'

    return _JS_COMMENT_OR_STRING.sub(mask, text)


def _object_properties(text, start):
    """The top-level properties of the object literal opening at ``text[start]``,
    each stripped and with any nested bracket written ``{}``, or None when it does
    not close."""
    depth, prop, props = 0, [], []
    for char in text[start:]:
        if char in '{[(':
            depth += 1
            if depth == 2:
                prop.append('{}')
        elif char in '}])':
            depth -= 1
            if depth == 0:
                props.append(''.join(prop).strip())
                return [p for p in props if p]
        elif depth == 1:
            if char == ',':
                props.append(''.join(prop).strip())
                prop = []
            else:
                prop.append(char)
    return None


def _one_port(values):
    """The port *values* agree on: an int, CONFIG_PORT_UNREAD when one is not a
    whole number or they differ, or None when there are none."""
    if any(
        not (isinstance(v, int) and not isinstance(v, bool)) for v in values
    ):
        return CONFIG_PORT_UNREAD
    ports = set(values)
    if len(ports) > 1:
        return CONFIG_PORT_UNREAD
    return ports.pop() if ports else None


def js_server_port(text):
    """The dev-server port a Vite or Astro config's ``server`` options set: an int,
    CONFIG_PORT_UNREAD when it is set by anything but a number literal, or None when
    it is not set. ``server.hmr.port`` and ``preview.port`` are other servers'."""
    masked = _mask_js(text)
    values = []
    server_elsewhere = False
    for match in _JS_SERVER_KEY.finditer(masked):
        if masked[match.end() : match.end() + 1] != '{':
            server_elsewhere = True
            continue
        props = _object_properties(masked, match.end())
        if props is None:
            server_elsewhere = True
            continue
        for prop in props:
            port = _JS_PORT_PROPERTY.fullmatch(prop)
            if port:
                value = (port.group(1) or '').strip()
                values.append(int(value) if value.isdigit() else value)
    if not values and server_elsewhere and _JS_PORT_KEY.search(masked):
        return CONFIG_PORT_UNREAD
    return _one_port(values)


def angular_serve_port(text, names=()):
    """The port an angular.json's serve target sets (its options and
    configurations), for the project the first of *names* (the script's
    arguments) names, else for its only project: an int, CONFIG_PORT_UNREAD when
    it cannot be told, or None when none is set."""
    try:
        doc = json.loads(text)
    except ValueError:
        return CONFIG_PORT_UNREAD if '"port"' in text else None
    projects = doc.get('projects') if isinstance(doc, dict) else None
    if not isinstance(projects, dict):
        return None
    project = next((name for name in names if name in projects), None)
    if project is not None:
        projects = {project: projects[project]}
    serves = []
    for config in projects.values():
        targets = (
            (config.get('architect') or config.get('targets'))
            if isinstance(config, dict)
            else None
        )
        serve = targets.get('serve') if isinstance(targets, dict) else None
        if isinstance(serve, dict):
            configurations = serve.get('configurations')
            serves.append(
                [
                    serve.get('options'),
                    *(
                        configurations.values()
                        if isinstance(configurations, dict)
                        else ()
                    ),
                ]
            )
    values = [
        opts['port']
        for options in serves
        for opts in options
        if isinstance(opts, dict) and 'port' in opts
    ]
    if len(serves) > 1 and values:
        # `ng serve` picks one of these projects, and which one is not read here.
        return CONFIG_PORT_UNREAD
    return _one_port(values)


def _config_dirs(project_root, args, root_flag=None):
    """The directories a dev server may read its config file from: the one
    *root_flag* names, else each argument naming a directory, then *project_root*."""
    named = _flag_value(args, (root_flag,)) if root_flag else None
    if named:
        return [os.path.join(project_root, named)]
    dirs = [
        os.path.join(project_root, arg)
        for arg in args
        if not arg.startswith('-')
        and os.path.isdir(os.path.join(project_root, arg))
    ]
    return dirs + [project_root]


def _first_file(paths):
    return next((p for p in paths if os.path.isfile(p)), None)


def _framework_config(project_root, cli, args):
    """The config file the server *cli* reads its port from, and the reader for it,
    or (None, None)."""
    if cli == 'ng':
        return (
            _first_file([os.path.join(project_root, 'angular.json')]),
            lambda text: angular_serve_port(text, args),
        )
    config_flag = ('--config', '-c') if cli != 'astro' else ('--config',)
    named = _flag_value(args, config_flag)
    if named:
        return _first_file([os.path.join(project_root, named)]), js_server_port
    if cli == 'astro':
        stems = [
            os.path.join(d, 'astro.config')
            for d in _config_dirs(project_root, args, '--root')
        ]
    elif cli == 'vitepress':
        stems = [
            os.path.join(d, '.vitepress', 'config')
            for d in _config_dirs(project_root, args)
        ]
    else:
        stems = [
            os.path.join(d, 'vite.config')
            for d in _config_dirs(project_root, args)
        ]
    return _first_file(
        s + ext for s in stems for ext in _CONFIG_EXTENSIONS
    ), js_server_port


def _config_port(project_root, cli, args):
    """The config file *cli* reads its port from (relative to *project_root*) and
    the port it sets (an int, CONFIG_PORT_UNREAD or None), or (None, None)."""
    path, reader = _framework_config(project_root, cli, args)
    if not path:
        return None, None
    try:
        with open(path, encoding='utf-8') as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        return None, None
    return os.path.relpath(path, project_root), reader(text)


class DevServer:
    """What ``local run`` can tell about the server a package.json dev script
    starts, read from the script's last command: the package manager appends
    arguments to it, and it is the long-running one in ``build && serve`` or
    ``watch & serve``. With *project_root*, a Vite, Astro or Angular server's own
    config file is read too, for a port the script does not set.

    ``pinned_port`` is the port the script or that config file sets for the server
    itself, or None; ``pinned_by`` names which. ``port_unread_in`` names the config
    file when it sets a port that cannot be read: the server's port is then left
    alone. ``knows_port`` is whether the server is known to listen on the port it
    is given (``port_args`` plus PORT), or on its pinned port. ``default_port`` is
    the port a server that ignores PORT listens on by default (Vite's 5173,
    Astro's 4321), or None. ``recognized`` is whether the server is one of those
    named above (Vite and the CLIs built on it, Astro, Angular, Next.js, Create React
    App, Nuxt), whose port, host and https flags are read as that server reads them.

    ``host`` is the host the dev script, the environment *environ* (``os.environ`` by
    default) or a Create React App ``.env`` file sets for a server that listens on every
    interface unless given one (``next dev``, Create React App), or None; ``host_set_by``
    names which. ``host_args`` and ``host_env`` give such a server a host when nothing
    sets one. ``proxy_blocks_host`` is whether a Create React App server is given none
    because its package.json sets a proxy: react-scripts 5 then fails to start with any
    HOST but 0.0.0.0 or :: (its allowedHosts is built from the LAN address only).
    ``listen_host`` is the host the dev script or the environment gives one of the
    other servers, which listen on localhost unless given one (``_LISTEN_HOST_FLAG``,
    ``_NUXT_HOST_ENV``): '' for a bare --host, which is every interface, or None when
    none is given. A host the server's config file sets is not read.

    ``serves_https`` is whether the dev script or the environment turns on https
    (``_HTTPS_FLAGS``, ``_HTTPS_ENV``). A config file that turns on https is not
    read, so False does not mean the server serves http.

    ``env_unread`` is whether a wrapper changes the environment of a server that
    reads its host or https from variables (Create React App, Nuxt) in a way not
    read: it loads variables from a file (``_ENV_FILE_WRAPPERS``), or it is env
    with an option. The host and https read from the environment may then not be
    the server's. ``port_overridden_by`` names the variable that gives a Nuxt
    server its port over PORT (``_NUXT_PORT_ENV``, from the dev script or the
    environment) when the script passes no port flag, or None: the server then
    does not listen on the port it is given.
    """

    def __init__(self, script, project_root=None, environ=None):
        self.pinned_port = None
        self.pinned_by = None
        self.port_unread_in = None
        self.knows_port = False
        self.default_port = None
        self.recognized = False
        self.host = None
        self.host_set_by = None
        self.proxy_blocks_host = False
        self.listen_host = None
        self.serves_https = False
        self.env_unread = False
        self.port_overridden_by = None
        self._host_flag = None
        self._host_env = None
        self._kind = None
        self._port_flag = None
        self._strict = False
        tokens = None
        if script and not _UNREAD_SHELL.search(script):
            tokens = _script_tokens(_COMMAND_SEPARATOR.split(script)[-1])
        tokens, settings, env_unread = _server_command(tokens)
        if not tokens:
            return
        cli, args = os.path.basename(tokens[0]), tokens[1:]
        env_port = settings.get('PORT')
        environ = os.environ if environ is None else environ
        self._read_host(
            cli,
            args,
            settings,
            env_unread,
            environ,
            project_root,
        )
        if cli in _VITE_CLIS or (cli == 'remix' and 'vite:dev' in args):
            self._kind = 'vite'
        elif cli in _PORT_FLAG_CLIS:
            self._kind = 'port-flag'
        elif cli in _PORT_ENV_CLIS:
            self._kind = 'port-env'
        self.recognized = self._kind is not None
        if self._kind in ('vite', 'port-flag') or cli in _NUXT_CLIS:
            self._read_listen_host(cli, args, settings, environ)
        self._read_https(cli, args, settings, environ, project_root)
        self.env_unread = env_unread and (
            cli in _HOST_ENV or cli in _HTTPS_ENV or cli in _NUXT_CLIS
        )
        self.default_port = _DEFAULT_PORTS.get(
            'vite' if self._kind == 'vite' else cli
        )
        self._port_flag = _port_flag(args)
        if cli in _NUXT_CLIS and self._port_flag is None:
            self.port_overridden_by = next(
                (
                    name
                    for name in _NUXT_PORT_ENV
                    if settings.get(name, environ.get(name))
                ),
                None,
            )
        self._strict = '--strictPort' in args
        if self._port_flag is not None and self._port_flag.isdigit():
            self.pinned_port = int(self._port_flag)
        elif (
            self._port_flag is None
            and env_port is not None
            and env_port.isdigit()
            and self._kind in (None, 'port-env')
        ):
            # PORT=N in the script beats the PORT run passes, for a server that reads it.
            self.pinned_port = int(env_port)
        if self.pinned_port is not None:
            self.pinned_by = 'your dev script'
        elif (
            project_root is not None
            and self._port_flag is None
            and self._kind in ('vite', 'port-flag')
        ):
            # A --port flag would override the port the server's config sets.
            config_file, config_port = _config_port(project_root, cli, args)
            if config_port == CONFIG_PORT_UNREAD:
                self.port_unread_in = config_file
            elif config_port is not None:
                self.pinned_port, self.pinned_by = config_port, config_file
        self.knows_port = self.pinned_port is not None or (
            self._kind is not None
            and self.port_unread_in is None
            and (
                self._port_flag is None or self._port_flag in _PORT_REFERENCES
            )
        )

    def _read_host(
        self, cli, args, settings, env_unread, environ, project_root
    ):
        if cli in _HOST_FLAGS:
            names, server_commands = _HOST_FLAGS[cli]
            if (
                args
                and not args[0].startswith('-')
                and args[0] not in server_commands
            ):
                return  # Another command of the CLI (next build), or a directory.
            self._host_flag = names[-1]
            host = _flag_value(args, names)
            if host is None:
                # A short flag with its value in the same argument: -H0.0.0.0.
                host = next(
                    (a[2:] for a in args if a[:2] in names and len(a) > 2),
                    None,
                )
            if host is not None:
                self.host, self.host_set_by = host, 'your dev script'
        elif cli in _HOST_ENV and not env_unread:
            # Create React App reads `HOST || '0.0.0.0'`: an empty HOST is every
            # interface in the dev script, which beats the environment run passes, and
            # none in the environment or a .env file, which run's HOST beats.
            name = _HOST_ENV[cli]
            host, set_by = _cra_variable(name, settings, environ, project_root)
            if name in settings:
                host = host or '0.0.0.0'
            if host:
                self.host, self.host_set_by = host, set_by
            if self.host is None and project_root is not None:
                self.proxy_blocks_host = bool(
                    _package_json(project_root).get('proxy')
                )
            if not self.proxy_blocks_host:
                self._host_env = name

    def _read_listen_host(self, cli, args, settings, environ):
        host = _flag_value(args, (_LISTEN_HOST_FLAG,))
        if host is not None and host.startswith('-'):
            host = ''  # A bare --host before another flag.
        if not host and cli in _NUXT_CLIS:
            # Nuxt reads `--host || NUXT_HOST || NITRO_HOST || HOST`. The environment is
            # read even past a wrapper that changes it, so a host it sets is not missed.
            host = next(
                (
                    value
                    for value in (
                        settings.get(name, environ.get(name))
                        for name in _NUXT_HOST_ENV
                    )
                    if value
                ),
                host,
            )
        self.listen_host = host

    def _read_https(self, cli, args, settings, environ, project_root):
        if _flag_on(args, _HTTPS_FLAGS):
            self.serves_https = True
        elif cli in _HTTPS_ENV:
            # Create React App serves https when HTTPS is exactly 'true'.
            self.serves_https = (
                _cra_variable(
                    _HTTPS_ENV[cli], settings, environ, project_root
                )[0]
                == 'true'
            )

    def host_args(self, host):
        """Arguments that make a server that listens on every interface unless given a
        host listen on *host*, when nothing sets its host."""
        return (
            [self._host_flag, host]
            if self._host_flag and self.host is None
            else []
        )

    def host_env(self, host):
        """The variable that does the same for a server that reads its host from one."""
        return (
            {self._host_env: host}
            if self._host_env and self.host is None
            else {}
        )

    def port_args(self, port):
        """Arguments that make the server listen on *port*. A port the script or
        the server's config sets is not overridden, and a port flag is never
        repeated: a second --port makes Vite's an array. Vite gets --strictPort
        even on its own port, so a busy port fails rather than moving."""
        if self.port_unread_in is not None:
            return []
        args = []
        if (
            self._kind in ('vite', 'port-flag')
            and self._port_flag is None
            and self.pinned_port is None
        ):
            args += ['--port', str(port)]
        if self._kind == 'vite' and not self._strict:
            args.append('--strictPort')
        return args


#: The folder a static site's files go in, so only they are published.
STATIC_SITE_DIR = 'public'

#: A static site's build when it has a backend: nothing to install or build,
#: and only ``public`` is published. A source deploy carries the backend's
#: migrations, which a ``--prebuilt`` one does not (and a backend refuses a
#: deployment without the migrations it has applied).
STATIC_SITE_BUILD = {
    'install': 'true',
    'build': 'true',
    'output_directory': STATIC_SITE_DIR,
}


def is_static_site(project_root='.'):
    """Whether *project_root* is a plain static site: an ``index.html``, in it
    or in its ``public`` folder, and no ``package.json`` in it or in the current
    directory (the upload root, for a ``--filter`` app). The npm block an npm
    project falls back to fails its install there ("Could not read
    package.json"), and hosting the directory as it is would publish every
    other file in the project with the site."""
    project_root = project_root or '.'
    # A --filter app's package.json can sit at the workspace root (the cwd).
    return (
        not os.path.exists(os.path.join(project_root, 'package.json'))
        and not os.path.exists('package.json')
        and any(
            os.path.isfile(os.path.join(project_root, *parts, 'index.html'))
            for parts in ((), (STATIC_SITE_DIR,))
        )
    )


def has_no_app(project_root='.'):
    """Whether *project_root* holds nothing to build or serve: no ``package.json``
    (in it or in the current directory, as for :func:`is_static_site`) and not a
    static site either, so an empty folder, or one with only config and data
    files."""
    project_root = project_root or '.'
    return (
        not os.path.exists(os.path.join(project_root, 'package.json'))
        and not os.path.exists('package.json')
        and not is_static_site(project_root)
    )


def prebuilt_deploy_command(project_root='.', environment=None):
    """The command that deploys a static site's ``public`` folder. A
    ``--filter`` app is deployed from its own directory, where its
    amplify.jsonc is: ``--filter`` and ``--prebuilt`` cannot be combined."""
    env = f' -e {environment}' if environment else ''
    command = f'aws amplifygen3 deploy{env} --prebuilt {STATIC_SITE_DIR}'
    if project_root in ('.', ''):
        return command
    return f'cd {shlex.quote(project_root)} && {command}'


def static_site_notice(project_root='.'):
    """What to do with a static site (:func:`is_static_site`) instead of a build."""
    where = 'This directory' if project_root in ('.', '') else project_root
    return (
        f'{where} has an index.html and no package.json, so there is nothing '
        'to build. Put the files the site serves in a folder of their own '
        '(public/, say) and deploy that folder as it is:\n'
        f'  {prebuilt_deploy_command(project_root)}\n'
        'Only that folder is published, not the rest of the project.\n'
    )


# Static builds of the adapter frameworks (STATIC_BUILDS).
#
# Each reader below returns the folder a static app's build writes, or None
# for an app it does not find static. None is also the answer whenever the
# config sets something the reader cannot read (a value computed in code, a
# spread, a variable): the adapter builds a static app as well, while a
# server app built as a static site would lose its server routes without an
# error. The readers do not run the config; they read its literals.

# A config value that is not a string or boolean literal.
_UNREAD_VALUE = object()
# What may follow a property's value: the next property, or the object's end.
_JS_VALUE_END = re.compile(r'\s*(?:[,}]|$)')
_JS_BOOLEAN = re.compile(r'(true|false)\b')
# Where an import or require names its module.
_JS_IMPORT = re.compile(r'(?:\bfrom|\bimport|\brequire)\s*\(?\s*(?=")')
# The name a default import or a require binds, just before _JS_IMPORT.
_JS_IMPORTED_NAME = re.compile(
    r'(?:\bimport\s+([A-Za-z_$][\w$]*)\s+'
    r'|\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*)$'
)
# A property's name and colon, at the start of a property.
_JS_PROPERTY_NAME = re.compile(r'\s*(?:([A-Za-z_$][\w$]*)|"([\w$]+)")\s*:\s*')
# What a config file exports, and a variable it exports by name, with any
# TypeScript type after it (``nextConfig satisfies NextConfig``,
# ``nextConfig as NextConfig``).
_JS_EXPORT = re.compile(r'(?:\bexport\s+default|\bmodule\.exports\s*=)\s*')
_JS_EXPORTED_NAME = re.compile(
    r'([A-Za-z_$][\w$]*)\s*'
    r'(?:\b(?:satisfies|as)[ \t]+[\w$.<>,\[\] \t]+?)?\s*(?:;|\n|$)'
)

# The config files Next.js reads, in the order it looks for them.
_NEXT_CONFIG_FILES = (
    'next.config.js',
    'next.config.mjs',
    'next.config.ts',
    'next.config.mts',
)

# nuxt.config settings that leave a static build to something not read
# here. A Nitro ``preset`` (the Amplify adapter's among them) decides where
# a build goes, and ``output`` and ``publicDir`` move it. Server handlers
# (with ``serverDir``, where they are looked for) and ``routeRules``
# (headers, redirects, proxies, caching) are served by Nitro's server, which
# a static site does not have.
_NUXT_UNREAD_KEYS = (
    'preset',
    'output',
    'publicDir',
    'serverDir',
    'serverHandlers',
    'handlers',
    'routeRules',
)
# The folders under server/ whose files Nitro serves as routes.
_NUXT_SERVER_ROUTE_DIRS = ('api', 'routes', 'middleware')

# An ``adapter`` shorthand property (``{ adapter }``) in an Astro config.
_ASTRO_ADAPTER_SHORTHAND = re.compile(r'(?<![\w$.])adapter\s*[,}]')
# The Astro source files a route or a server island can be declared in.
_ASTRO_SOURCE_EXTENSIONS = frozenset(
    ('.astro', '.md', '.mdx', '.markdoc', '.html', '.jsx', '.tsx')
    + _CONFIG_EXTENSIONS
)
# What may set a page's prerender: an export of it (a declaration, or the
# name in export braces), or a ``prerender:`` key starting a line (in
# frontmatter, say). The word alone, in prose or a comment, sets nothing.
_ASTRO_PRERENDER_SETTING = re.compile(
    r'\bexport\s*(?:\{[^}]*\bprerender\b'
    r'|(?:const|let|var|function)\s+prerender\b)'
    r'|^[ \t]*prerender[ \t]*:',
    re.M,
)
# A setting that keeps the page prerendered, read where a setting starts.
_ASTRO_PRERENDERED = re.compile(
    r'export\s+const\s+prerender\s*(?::\s*boolean\s*)?=\s*true\b'
    r'|[ \t]*prerender[ \t]*:[ \t]*true[ \t]*,?[ \t]*$',
    re.M,
)

_SVELTEKIT_STATIC_ADAPTER = '@sveltejs/adapter-static'
_VITE_CONFIG_FILES = tuple('vite.config' + ext for ext in _CONFIG_EXTENSIONS)
# Where a SvelteKit app sets its adapter: the Vite config on kit 3,
# svelte.config on kit 2. Both majors are searched whatever the detected
# version, and every extension either file is written with -- this asks what
# the app in front of us does, so breadth costs nothing but a stat() and a
# miss would read the static output directory as unset.
_SVELTEKIT_CONFIG_FILES = tuple(
    dict.fromkeys(adapter_config_file_names('sveltekit') + _VITE_CONFIG_FILES)
)
# A call of the `sveltekit` Vite plugin, up to its opening parenthesis.
_JS_SVELTEKIT_CALL = re.compile(r'(?<![\w$.])sveltekit\s*\(\s*')


def _sveltekit_configured_in_vite(app_dir):
    """True when the app's Vite config passes options to ``sveltekit()``.

    Only whether it is given anything at all, not what: that is the whole
    question, because SvelteKit then takes its config from there and
    ignores svelte.config.js. A call it cannot read counts as configured,
    which is the safe way round -- the Vite config is where kit 3 reads
    from regardless, so the worst case names the file the user is already
    editing.
    """
    for name in _VITE_CONFIG_FILES:
        text = _read_text(os.path.join(app_dir, name))
        if text is None:
            continue
        masked = _mask_js(text)
        for call in _JS_SVELTEKIT_CALL.finditer(masked):
            if not masked.startswith(')', call.end()):
                return True
    return False


# The config files and the option that move each static build's folder
# (STATIC_BUILDS). Nuxt's does not move.
_STATIC_DIRECTORY_OPTIONS = {
    'nextjs': (_NEXT_CONFIG_FILES, 'distDir'),
    'astro': (CONFIGURED_ADAPTERS['astro']['config_files'], 'outDir'),
    'sveltekit': (_SVELTEKIT_CONFIG_FILES, 'pages'),
}


def _read_text(path):
    """The text of the file at *path*, or None when it cannot be read."""
    try:
        with open(path, encoding='utf-8') as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None


def _js_string_at(text, masked, index):
    """The string literal that opens at *index*, an offset in both *text* and
    its ``_mask_js`` form *masked*, and the offset just past it, or None for
    anything else. A template literal with a placeholder is code, and an
    escape is not read: both are None."""
    if not masked.startswith('"', index):
        return None
    end = masked.find('"', index + 1)
    if end < 0:
        return None
    value = text[index + 1 : end]
    if '\\' in value or (text[index] == '`' and '${' in value):
        return None
    return value, end + 1


def _js_literal_at(text, masked, index):
    """The value that starts at *index* when it is all of a property's value:
    a str for a string literal, True or False for a boolean literal, else
    _UNREAD_VALUE (an expression, a variable, an object)."""
    string = _js_string_at(text, masked, index)
    if string is not None:
        value, end = string
    else:
        boolean = _JS_BOOLEAN.match(masked, index)
        if boolean is None:
            return _UNREAD_VALUE
        value, end = boolean.group(1) == 'true', boolean.end()
    if not _JS_VALUE_END.match(masked, end):
        return _UNREAD_VALUE
    return value


def _js_property_values(text, masked, name):
    """The value of each ``name: value`` property in the JavaScript or
    TypeScript *text*, wherever it is set, as :func:`_js_literal_at` reads
    it. *masked* is ``_mask_js(text)``."""
    key = re.compile(
        r'(?:(?<![\w$.]){0}|"{0}")\s*:\s*'.format(re.escape(name))
    )
    return [
        _js_literal_at(text, masked, match.end())
        for match in key.finditer(masked)
    ]


def _object_property_spans(masked, start):
    """The (start, end) offsets of each top-level property of the object
    literal opening at ``masked[start]``, or None when it does not close."""
    depth, prop_start, spans = 0, start + 1, []
    for index in range(start, len(masked)):
        char = masked[index]
        if char in '{[(':
            depth += 1
        elif char in '}])':
            depth -= 1
            if depth == 0:
                spans.append((prop_start, index))
                return [(s, e) for s, e in spans if masked[s:e].strip()]
        elif char == ',' and depth == 1:
            spans.append((prop_start, index))
            prop_start = index + 1
    return None


def _read_object(text, masked, start):
    """The top-level properties of the object literal opening at
    ``masked[start]``, as (name, value) pairs with each value as
    :func:`_js_literal_at` reads it.

    None when the object does not close, or when a property is not
    ``name: value``: a spread (``...base``), a shorthand (``{ adapter }``),
    a method or a computed name sets what it sets in code, which is not read
    here, so nothing the object leaves out can be taken as unset.
    """
    spans = _object_property_spans(masked, start)
    if spans is None:
        return None
    props = []
    for prop_start, prop_end in spans:
        key = _JS_PROPERTY_NAME.match(masked, prop_start)
        if key is None or key.end() > prop_end:
            return None
        props.append(
            (
                key.group(1) or key.group(2),
                _js_literal_at(text, masked, key.end()),
            )
        )
    return props


def _config_object(text, masked, define=None):
    """The top-level properties of a config file's config object, as
    :func:`_read_object` reads them: the object literal *define* (such as
    ``defineConfig``) is called with, or the one the file exports, as it is
    or through the variable it exports (``export default nextConfig``).

    None when the file has not exactly one such object literal (it exports
    what a function returns, say) or when :func:`_read_object` cannot read
    it. A property of any other object in the file is not the config's."""
    starts = set()
    if define:
        starts.update(
            match.end()
            for match in re.finditer(
                rf'\b{re.escape(define)}\s*\(\s*(?=\{{)',
                masked,
            )
        )
    for export in _JS_EXPORT.finditer(masked):
        if masked.startswith('{', export.end()):
            starts.add(export.end())
            continue
        name = _JS_EXPORTED_NAME.match(masked, export.end())
        if name:
            starts.update(
                match.end()
                for match in re.finditer(
                    rf'\b(?:const|let|var)\s+{re.escape(name.group(1))}\s*'
                    r'(?::[^=;]*)?=\s*(?=\{)',
                    masked,
                )
            )
    if len(starts) != 1:
        return None
    return _read_object(text, masked, starts.pop())


def _one_directory(values, default):
    """The folder *values*, a config's settings of one folder option, agree
    on, relative to the app: *default* when there are none, and None when
    one is not a string literal, they differ, or the folder is not inside
    the app."""
    if not values:
        return default
    if any(not isinstance(v, str) for v in values) or len(set(values)) > 1:
        return None
    directory = posixpath.normpath(values[0])
    if (
        directory in ('.', '')
        or directory.startswith(('/', '..'))
        or ':' in directory
    ):
        return None
    return directory


def _has_files(directories):
    """Whether any of *directories* holds a file, at any depth."""
    for directory in directories:
        for _, _, files in os.walk(directory):
            if files:
                return True
    return False


def _config_text(app_dir, names, missing=None):
    """The text of the first of the config files *names* in *app_dir*,
    *missing* when there is none, or None when it cannot be read."""
    path = _first_file(os.path.join(app_dir, name) for name in names)
    if path is None:
        return missing
    return _read_text(path)


def _next_static_output(app_dir):
    """``output: 'export'``: every ``output`` next.config sets is 'export'.
    The site is written to ``distDir``, else 'out'."""
    text = _config_text(app_dir, _NEXT_CONFIG_FILES)
    if text is None:
        return None
    masked = _mask_js(text)
    # Read from the config object alone: an output or distDir in another
    # object (a webpack config, say) is not the app's, and a spread beside
    # them ({ output: 'export', ...base }) may set them again.
    top = _config_object(text, masked)
    if top is None:
        return None
    outputs = [value for key, value in top if key == 'output']
    if not outputs or any(value != 'export' for value in outputs):
        return None
    return _one_directory(
        [value for key, value in top if key == 'distDir'],
        STATIC_BUILDS['nextjs'][1],
    )


def _nuxt_static_output(app_dir):
    """``ssr: false`` at the top of nuxt.config, with no ``ssr`` elsewhere in
    it set to anything else, nothing from :data:`_NUXT_UNREAD_KEYS`, no
    server routes of the app's own, and a ``generate`` script to build it.
    The site is written to '.output/public'."""
    scripts = _package_json(app_dir).get('scripts')
    if not (
        isinstance(scripts, dict) and isinstance(scripts.get('generate'), str)
    ):
        return None
    text = _config_text(app_dir, CONFIGURED_ADAPTERS['nuxtjs']['config_files'])
    if text is None:
        return None
    masked = _mask_js(text)
    # No config object to read, or one with a spread or shorthand property.
    top = _config_object(text, masked, 'defineNuxtConfig')
    if top is None or ('ssr', False) not in top:
        return None
    if any(v is not False for v in _js_property_values(text, masked, 'ssr')):
        return None
    if any(
        _js_property_values(text, masked, key) for key in _NUXT_UNREAD_KEYS
    ):
        return None
    if _has_files(
        os.path.join(app_dir, 'server', name)
        for name in _NUXT_SERVER_ROUTE_DIRS
    ):
        return None
    return STATIC_BUILDS['nuxtjs'][1]


def _astro_prerender_unread(text):
    """Whether a page's *text* sets ``prerender`` to anything but true
    (:data:`_ASTRO_PRERENDER_SETTING`).

    Read in the raw text, comments and all: a setting is never missed, and
    one in a comment only keeps the adapter build. Blanking comments and
    strings first could hide a real one, after a stray backtick in MDX
    prose, say."""
    return any(
        not _ASTRO_PRERENDERED.match(text, setting.start())
        for setting in _ASTRO_PRERENDER_SETTING.finditer(text)
    )


def _astro_renders_on_demand(src_dir):
    """Whether the Astro source in *src_dir* has something served on demand:
    a page or endpoint that sets ``prerender`` to anything but true, a
    server island (``server:defer``), or actions."""
    actions = [os.path.join(src_dir, 'actions')]
    if _has_files(actions) or _first_file(
        os.path.join(src_dir, 'actions' + ext) for ext in _CONFIG_EXTENSIONS
    ):
        return True
    for root, dirs, files in os.walk(src_dir):
        dirs[:] = [name for name in dirs if name != 'node_modules']
        relative = os.path.relpath(root, src_dir).split(os.sep)
        in_pages = relative[0] == 'pages'
        for name in files:
            if os.path.splitext(name)[1] not in _ASTRO_SOURCE_EXTENSIONS:
                continue
            text = _read_text(os.path.join(root, name))
            if text is None or 'server:defer' in text:
                return True
            if in_pages and _astro_prerender_unread(text):
                return True
    return False


def _astro_static_output(app_dir):
    """No adapter and no ``output`` but 'static' in astro.config (static is
    Astro's default, so an app with no config is static too), no
    ``prerender`` set to anything but true there, and nothing in the source
    served on demand. The site is written to ``outDir``, else 'dist'.

    Because static is the default, a setting left out reads as static, so
    the config object is read whole: one with a spread or shorthand
    property, or a config exported from a variable, may set an adapter or a
    server output this does not see."""
    text = _config_text(
        app_dir,
        CONFIGURED_ADAPTERS['astro']['config_files'],
        missing='',
    )
    if text is None:
        return None
    masked = _mask_js(text)
    if masked.strip() and _config_object(text, masked, 'defineConfig') is None:
        return None
    if _js_property_values(
        text, masked, 'adapter'
    ) or _ASTRO_ADAPTER_SHORTHAND.search(masked):
        return None
    if any(v != 'static' for v in _js_property_values(text, masked, 'output')):
        return None
    if any(
        v is not True for v in _js_property_values(text, masked, 'prerender')
    ):
        return None
    src_dir = _one_directory(
        _js_property_values(text, masked, 'srcDir'), 'src'
    )
    out_dir = _one_directory(
        _js_property_values(text, masked, 'outDir'), STATIC_BUILDS['astro'][1]
    )
    if src_dir is None or out_dir is None:
        return None
    if _astro_renders_on_demand(os.path.join(app_dir, src_dir)):
        return None
    return out_dir


def _read_nested_object(text, masked, start):
    """:func:`_read_object`, with each value that is itself an object
    literal read the same way, as its own list of (name, value) pairs, or
    _UNREAD_VALUE when it cannot be read."""
    spans = _object_property_spans(masked, start)
    if spans is None:
        return None
    props = []
    for prop_start, prop_end in spans:
        key = _JS_PROPERTY_NAME.match(masked, prop_start)
        if key is None or key.end() > prop_end:
            return None
        if masked.startswith('{', key.end()):
            value = _read_nested_object(text, masked, key.end())
            if value is None:
                value = _UNREAD_VALUE
        else:
            value = _js_literal_at(text, masked, key.end())
        props.append((key.group(1) or key.group(2), value))
    return props


def _call_options(text, masked, name, read=_read_object):
    """The options each call of the function *name* in *masked* is given,
    as *read* reads them (:func:`_read_object`, unless told otherwise): []
    for a call with no arguments. None when there is no call, or one is
    given anything but an object literal (a variable, say) or an object
    that cannot be read."""
    calls = []
    for call in re.finditer(rf'(?<![\w$.]){re.escape(name)}\s*\(\s*', masked):
        if masked.startswith(')', call.end()):
            calls.append([])
            continue
        options = None
        if masked.startswith('{', call.end()):
            options = read(text, masked, call.end())
        if options is None:
            return None
        calls.append(options)
    return calls or None


def _sveltekit_static_output(app_dir):
    """@sveltejs/adapter-static as the app's only adapter: the one module
    whose name has 'adapter' in it that svelte.config imports (or
    vite.config, where newer SvelteKit sets the adapter). The site is
    written to the adapter's ``pages``, else 'build', and its ``assets``,
    when set, must be the same folder.

    ``pages`` and ``assets`` are read from the options adapter-static is
    called with, not anywhere in the file: ``kit.files.assets`` is another
    setting of that name (the folder static files are copied from)."""
    adapters, calls = set(), []
    for name in _SVELTEKIT_CONFIG_FILES:
        path = os.path.join(app_dir, name)
        if not os.path.isfile(path):
            continue
        text = _read_text(path)
        if text is None:
            return None
        masked = _mask_js(text)
        for match in _JS_IMPORT.finditer(masked):
            module = _js_string_at(text, masked, match.end())
            if module is None or 'adapter' not in module[0]:
                continue
            adapters.add(module[0])
            if module[0] != _SVELTEKIT_STATIC_ADAPTER:
                continue
            imported = _JS_IMPORTED_NAME.search(masked, 0, match.start())
            options = (
                _call_options(
                    text,
                    masked,
                    imported.group(1) or imported.group(2),
                )
                if imported
                else None
            )
            if options is None:
                return None
            calls += options
    if adapters != {_SVELTEKIT_STATIC_ADAPTER}:
        return None
    directories = set()
    for options in calls:
        pages = [value for key, value in options if key == 'pages']
        assets = [value for key, value in options if key == 'assets']
        directory = _one_directory(pages, STATIC_BUILDS['sveltekit'][1])
        if directory is None or _one_directory(assets, directory) != directory:
            return None
        directories.add(directory)
    return directories.pop() if len(directories) == 1 else None


def _vite_plugin_static_output(app_dir, plugin, option, value, framework):
    """*framework*'s static folder when every call of the Vite plugin
    *plugin* in the app's Vite config sets *option* to *value*, else None.

    Read from the plugin's own options, not anywhere in the file: Vite has
    an ``ssr`` setting of its own. A plugin imported under another name, or
    called with options this cannot read, reads as not static, so the app
    keeps its server build."""
    text = _config_text(app_dir, _VITE_CONFIG_NAMES)
    if text is None:
        return None
    calls = _call_options(text, _mask_js(text), plugin)
    if not calls or any((option, value) not in call for call in calls):
        return None
    return STATIC_BUILDS[framework][1]


def _remix_static_output(app_dir):
    """``ssr: false`` in the Remix Vite plugin's options: a single-page app
    written to 'build/client'."""
    return _vite_plugin_static_output(app_dir, 'remix', 'ssr', False, 'remix')


def _analog_static_output(app_dir):
    """``static: true`` in the Analog Vite plugin's options: a prerendered
    site written to 'dist/analog/public'."""
    return _vite_plugin_static_output(
        app_dir, 'analog', 'static', True, 'analog'
    )


def _option(options, name):
    """The value *options* (pairs, as :func:`_read_nested_object` reads
    them) gives *name*: None when it is not set, _UNREAD_VALUE when it is
    set more than once."""
    values = [value for key, value in options if key == name]
    if not values:
        return None
    return values[0] if len(values) == 1 else _UNREAD_VALUE


# The shell path that makes TanStack Start's single-page shell index.html:
# it writes the shell to its outputPath plus '.html', '/_shell.html' by
# default, which no request for '/' finds.
_TANSTACK_SPA_INDEX_SHELL = '/index'


def _tanstack_start_static_output(app_dir):
    """A static TanStack Start site: no Nitro plugin in the Vite config, and
    ``tanstackStart()`` given ``prerender: { enabled: true }``, or
    ``spa: { prerender: { outputPath: '/index' } }`` with the single-page
    shell not turned off. The site is written to 'dist/client'.

    With the Nitro plugin, Nitro serves the same pages from its server, so
    the app keeps that build. A single-page app whose shell is the default
    '/_shell.html' is not static either: nothing serves it for '/' without
    a server. A plugin called with options this cannot read keeps the
    server build too."""
    text = _config_text(app_dir, _VITE_CONFIG_NAMES)
    if text is None:
        return None
    markers = CONFIGURED_ADAPTERS['tanstackstart']['wired_by']
    if any(marker in text for marker in markers):
        return None
    masked = _mask_js(text)
    calls = _call_options(
        text, masked, 'tanstackStart', read=_read_nested_object
    )
    if not calls or len(calls) != 1:
        return None
    (options,) = calls
    prerender = _option(options, 'prerender')
    spa = _option(options, 'spa')
    if prerender is not None and not isinstance(prerender, list):
        return None
    if spa is not None and not isinstance(spa, list):
        return None
    if prerender and ('enabled', True) in prerender:
        return STATIC_BUILDS['tanstackstart'][1]
    if spa is not None and ('enabled', False) not in spa:
        shell = _option(spa, 'prerender')
        if isinstance(shell, list) and (
            _option(shell, 'outputPath') == _TANSTACK_SPA_INDEX_SHELL
        ):
            return STATIC_BUILDS['tanstackstart'][1]
    return None


_REACT_ROUTER_CONFIG_FILES = tuple(
    'react-router.config' + ext for ext in _CONFIG_EXTENSIONS
)


def _react_router_static_output(app_dir):
    """``ssr: false`` in react-router.config's exported config, with no
    ``ssr`` elsewhere in it set to anything else: a single-page app written
    to 'client' in the ``buildDirectory``, else 'build/client'.

    No config file means React Router's default, which renders on the
    server. So does a config this cannot read: a spread or shorthand
    property, or a config returned from a function."""
    text = _config_text(app_dir, _REACT_ROUTER_CONFIG_FILES)
    if text is None:
        return None
    masked = _mask_js(text)
    top = _config_object(text, masked)
    if top is None or ('ssr', False) not in top:
        return None
    if any(v is not False for v in _js_property_values(text, masked, 'ssr')):
        return None
    build_directory = _one_directory(
        [value for key, value in top if key == 'buildDirectory'], 'build'
    )
    if build_directory is None:
        return None
    return posixpath.join(build_directory, 'client')


_STATIC_OUTPUT_READERS = {
    'nextjs': _next_static_output,
    'nuxtjs': _nuxt_static_output,
    'astro': _astro_static_output,
    'sveltekit': _sveltekit_static_output,
    'remix': _remix_static_output,
    'analog': _analog_static_output,
    'reactrouter': _react_router_static_output,
    'tanstackstart': _tanstack_start_static_output,
}


# The files Node.js runs a server from. The Node.js adapter refuses a
# TypeScript one as the entrypoint: its dependency trace reads JavaScript
# only, so the modules a TypeScript file imports would be left out.
_JAVASCRIPT_EXTENSIONS = frozenset({'.js', '.mjs', '.cjs'})
_TYPESCRIPT_EXTENSIONS = frozenset({'.ts', '.tsx', '.mts', '.cts'})
# The files the adapter itself would take as a server, one of them alone.
_CONVENTIONAL_SERVER_FILES = ('server.js', 'server.mjs', 'server.cjs')
# What runs a server file in a script. tsx and ts-node run TypeScript; tsx
# takes a ``watch`` subcommand before the file.
_NODE_RUNNERS = frozenset({'node', 'tsx', 'ts-node', 'ts-node-esm'})
# Runner options that take the next argument as their value, and the ones
# that run something other than a file.
_NODE_VALUE_OPTIONS = frozenset(
    {
        '-r',
        '--require',
        '--import',
        '--loader',
        '--experimental-loader',
        '-C',
        '--conditions',
        '--env-file',
        '--env-file-if-exists',
        '--input-type',
        '--title',
        '--tsconfig',
        '-P',
        '--project',
        '-O',
        '--compiler-options',
    }
)
_NODE_NO_FILE_OPTIONS = frozenset(
    {
        '-e',
        '--eval',
        '-p',
        '--print',
        '-c',
        '--check',
        '-i',
        '--interactive',
        '--test',
        '--run',
        '-v',
        '--version',
        '-h',
        '--help',
    }
)
# How a package manager runs another package.json script by name. Yarn and
# pnpm also run one named with no ``run`` before it.
_RUN_SCRIPT_WORDS = {
    'npm': ('run', 'run-script'),
    'yarn': ('run',),
    'pnpm': ('run',),
    'bun': ('run',),
}
_BARE_SCRIPT_MANAGERS = frozenset({'yarn', 'pnpm'})
# How many scripts deep a start script is followed.
_MAX_SCRIPT_DEPTH = 4


def _runner_file(program, args):
    """The file a Node.js runner (:data:`_NODE_RUNNERS`) is given in
    *args*, or None when it runs no file (``node -e``, a REPL)."""
    if program == 'tsx' and args[:1] == ['watch']:
        args = args[1:]
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == '--':
            return args[i + 1] if i + 1 < len(args) else None
        if arg == '-':
            return None
        if not arg.startswith('-'):
            return arg
        name, sep, _ = arg.partition('=')
        if name in _NODE_NO_FILE_OPTIONS:
            return None
        if name in _NODE_VALUE_OPTIONS and not sep:
            i += 1
        i += 1
    return None


def _named_script(program, args, scripts):
    """The package.json script a package manager command runs, or None."""
    if not args:
        return None
    if args[0] in _RUN_SCRIPT_WORDS.get(program, ()):
        return args[1] if len(args) > 1 else None
    if program == 'npm' and args[0] == 'start':
        return 'start'
    if program in _BARE_SCRIPT_MANAGERS and args[0] in scripts:
        return args[0]
    return None


def _script_runner_files(scripts, name, seen):
    """The files the package.json script *name* runs with a Node.js
    runner, in order, following the scripts it runs by name. A command
    with shell syntax that is not read through (:data:`_UNREAD_SHELL`) is
    passed over."""
    script = scripts.get(name)
    if not isinstance(script, str) or name in seen:
        return
    if len(seen) >= _MAX_SCRIPT_DEPTH:
        return
    seen.add(name)
    for command in _COMMAND_SEPARATOR.split(script):
        if _UNREAD_SHELL.search(command):
            continue
        tokens, _, _ = _server_command(_script_tokens(command) or [])
        if not tokens:
            continue
        program, args = posixpath.basename(tokens[0]), tokens[1:]
        if program in _NODE_RUNNERS:
            path = _runner_file(program, args)
            if path is not None:
                yield path
            continue
        target = _named_script(program, args, scripts)
        if target is not None:
            yield from _script_runner_files(scripts, target, seen)


def _is_absolute(path):
    """Whether *path* is absolute on any OS. Windows Python 3.13+ does not
    count a path from the root, such as /srv/server.js, as absolute,
    because it names no drive."""
    return path.startswith('/') or os.path.isabs(path)


def _node_file(app_dir, path, package_json):
    """The app-relative file Node.js runs for *path*, as it resolves a
    script it is given, or None for one outside the app.

    ``.`` is the package.json ``main`` (else index.js), a folder its
    index.js, and a path with no extension that names no file gets
    ``.js``. A file that does not exist yet is kept: it may be what the
    build writes, such as dist/server.js.
    """
    if not path or _is_absolute(path):
        return None
    path = posixpath.normpath(path)
    if path == '.':
        main = package_json.get('main')
        path = posixpath.normpath(main) if isinstance(main, str) else '.'
    if path == '..' or path.startswith('../') or _is_absolute(path):
        return None
    full = os.path.join(app_dir, path)
    if os.path.isdir(full):
        return posixpath.join(path, 'index.js') if path != '.' else 'index.js'
    if not os.path.isfile(full) and not posixpath.splitext(path)[1]:
        return f'{path}.js'
    return path


def _node_server_candidates(app_dir):
    """The files that may start the app's server, in the order they are
    tried: those its ``start`` script runs, its package.json ``main`` when
    that is a file, and the one server.js, .mjs or .cjs at its root."""
    package_json = _package_json(app_dir)
    scripts = package_json.get('scripts')
    if not isinstance(scripts, dict):
        scripts = {}
    for path in _script_runner_files(scripts, 'start', set()):
        yield _node_file(app_dir, path, package_json)
    main = package_json.get('main')
    if isinstance(main, str) and os.path.isfile(os.path.join(app_dir, main)):
        yield _node_file(app_dir, main, package_json)
    servers = [
        name
        for name in _CONVENTIONAL_SERVER_FILES
        if os.path.isfile(os.path.join(app_dir, name))
    ]
    if len(servers) == 1:
        yield servers[0]


def node_server_files(app_dir='.'):
    """``(javascript, typescript)``: the first file that may start the app's
    server that Node.js runs as JavaScript, and the first TypeScript one,
    each relative to *app_dir* or None.

    JavaScript is a .js, .mjs or .cjs file, or an existing file with no
    extension (Node.js runs express-generator's bin/www as one). Reads
    files only; does not run any subprocess.
    """
    app_dir = app_dir or '.'
    javascript = typescript = None
    for path in _node_server_candidates(app_dir):
        if path is None:
            continue
        extension = posixpath.splitext(path)[1].lower()
        if javascript is None and (
            extension in _JAVASCRIPT_EXTENSIONS
            or (not extension and os.path.isfile(os.path.join(app_dir, path)))
        ):
            javascript = path
        elif typescript is None and extension in _TYPESCRIPT_EXTENSIONS:
            typescript = path
    return javascript, typescript


def _node_server_label(app_dir):
    """The name of the Node.js server framework the app depends on
    (:data:`NODE_SERVER_PACKAGES`), or None."""
    dependencies = _package_json(app_dir).get('dependencies')
    if not isinstance(dependencies, dict):
        return None
    for package, label in NODE_SERVER_PACKAGES.items():
        if package in dependencies:
            return label
    return None


def node_server_notice(app_dir='.', lockfile_root='.'):
    """The warning for a :data:`NODE_SERVER` app whose deploy would leave
    its server out, or None for an app that depends on no server.

    The caller leaves out a build that writes an adapter's output. What is
    left is a build that does not package the server: one the user wrote,
    or the one :func:`node_server_build_config` falls back to when it finds
    no JavaScript file that starts the server. Each case says what to set
    in the deploy block instead.
    """
    app_dir = app_dir or '.'
    label = _node_server_label(app_dir)
    if label is None:
        return None
    javascript, typescript = node_server_files(app_dir)
    package_manager = detect_package_manager(lockfile_root)
    a_server = f"{'an' if label[0] in 'AEIOU' else 'a'} {label} server"

    def shown(path):
        if os.path.normpath(app_dir) == '.':
            return path
        return os.path.join(app_dir, path)

    if javascript is not None:
        lines = [
            f'Warning: This app runs {a_server} ({shown(javascript)}), '
            "but the deploy block in amplify.jsonc doesn't package it, so the "
            'server would not be deployed and its routes would return 404. '
            "To deploy it, set the deploy block's build to",
            '  '
            + _node_server_build_command(
                shlex.quote(javascript), package_manager
            ),
            'and its output_directory to .amplify.',
        ]
    elif typescript is not None:
        lines = [
            f'Warning: This app runs {a_server} from '
            f'{shown(typescript)}, which is TypeScript, and the Node.js '
            'adapter packages JavaScript only. The server would not be '
            'deployed, so its routes would return 404. To deploy it, compile '
            'the server to JavaScript in the package.json build script, then '
            "set the deploy block's build in amplify.jsonc to",
            '  '
            + _node_server_build_command(
                '<compiled server file>', package_manager
            ),
            'and its output_directory to .amplify.',
        ]
    else:
        lines = [
            f'Warning: This app depends on {label}, but no file that starts '
            'its server was found in the start script, the package.json '
            'main or a server.js. If the app runs a server, it would not be '
            "deployed. To deploy it, set the deploy block's build in "
            'amplify.jsonc to',
            '  '
            + _node_server_build_command('<server file>', package_manager),
            'and its output_directory to .amplify. The server file has to be '
            'JavaScript that starts listening on HOST and PORT when it is '
            'loaded.',
        ]
    if not adapter_is_declared(NODE_SERVER, app_dir=app_dir):
        lines.append(
            'Install the adapter first: '
            f'{adapter_install_command(NODE_SERVER, lockfile_root)}'
        )
    return '\n'.join(lines) + '\n'


def server_rendering_notice(framework, app_dir='.'):
    """The warning for an app whose server cannot be deployed with the
    build it has, or None.

    A :data:`NODE_SERVER` app's server is deployed only by a build that
    packages it (:func:`node_server_notice`).

    A React Router app renders on the server unless react-router.config
    sets ``ssr: false`` (:func:`static_output_directory`). The Node.js
    adapter cannot package it yet (see :data:`NODE_SERVER_BUILDS`), so its
    deploy publishes 'build/client' alone, which has no page to serve.
    The caller leaves out a build that writes an adapter's output, which
    the user has set up some other way.
    """
    if framework == NODE_SERVER:
        return node_server_notice(app_dir)
    if framework != 'reactrouter':
        return None
    if static_output_directory(framework, app_dir) is not None:
        return None
    config_file = next(
        (
            name
            for name in _REACT_ROUTER_CONFIG_FILES
            if os.path.isfile(os.path.join(app_dir or '.', name))
        ),
        'react-router.config.ts',
    )
    if os.path.normpath(app_dir or '.') != '.':
        config_file = os.path.join(app_dir, config_file)
    return (
        "Warning: Server rendering isn't supported yet for React Router, and "
        f'this app renders on the server (ssr is not false in {config_file}). '
        'Only build/client would be published, so its pages would return '
        f'404. To deploy it now, set ssr: false in {config_file} to build a '
        'single-page app.\n'
    )


def static_output_directory(framework, app_dir='.'):
    """The folder *framework*'s build writes for the app in *app_dir* when
    the app's own config makes it a static site (see :data:`STATIC_BUILDS`),
    or None. None too for every framework outside :data:`STATIC_BUILDS`,
    which has one kind of build whatever its config says.

    Reads files only; does not run any subprocess.
    """
    reader = _STATIC_OUTPUT_READERS.get(framework)
    if reader is None:
        return None
    return reader(app_dir or '.')


def static_build_directories(framework, app_dir='.'):
    """Every folder a static build of *framework* may write for the app in
    *app_dir*: the framework's default folder, then each folder the app's
    config names with the option that moves it (``distDir``, ``outDir``,
    adapter-static's ``pages``), wherever the config files set it and
    whether or not the app is static now.

    For telling a ``deploy`` block ``local init`` wrote from a hand edit:
    the folder :func:`static_output_directory` returns is always one of
    these, and one stays listed after the app stops being static, for as
    long as its config still names it. Empty for a framework outside
    :data:`STATIC_BUILDS`. Reads files only.
    """
    if framework not in STATIC_BUILDS:
        return []
    directories = [STATIC_BUILDS[framework][1]]
    names, option = _STATIC_DIRECTORY_OPTIONS.get(framework, ((), None))
    for name in names:
        text = _read_text(os.path.join(app_dir or '.', name))
        if text is None:
            continue
        for value in _js_property_values(text, _mask_js(text), option):
            directory = _one_directory([value], None)
            if directory is not None and directory not in directories:
                directories.append(directory)
    return directories


def resolve_build_config(detect_dir='.', static_site=True, notice=True):
    """Detect the framework in *detect_dir* and return
    ``(build_config, framework_result)``. Shared by ``deploy`` and
    ``app create`` so the detection/fallback behaviour is defined once.

    *detect_dir* defaults to the current directory; ``--filter`` passes the
    targeted app subdirectory so framework/``package.json`` detection reads
    the app rather than the workspace root. The package manager's lock-file
    check always resolves against the upload root (cwd) via the producers.

    When no supported framework is found we fall back to the standard npm
    build block (with a stderr notice) instead of leaving the block unset,
    except for a static site (:func:`is_static_site`) when *static_site* is
    true: that has nothing to build, so ``build_config`` is ``None`` and
    nothing is printed. The caller says what to do instead
    (:func:`static_site_notice`). A ``create --git`` app builds from its
    repository, not this directory, so it passes ``static_site=False``.

    ``framework_result`` is ``(name, version)`` or ``None``; ``deploy`` ignores
    it, ``create`` uses it to install the framework adapter. Pass
    ``notice=False`` to skip the "No supported framework detected" message.
    :func:`complete_build_config` does, because it only fills gaps in a block
    the user wrote.
    """
    framework_result = detect_framework(detect_dir)
    if framework_result is None and static_site and is_static_site(detect_dir):
        return None, None
    if framework_result is None:
        # get_fallback_build_config checks for a package.json in detect_dir
        # (the targeted app) and returns None when there is none -- e.g. an
        # empty directory -- so we fall back to get_default_build_config.
        # get_default_build_config takes no detect_dir: it does no
        # per-directory detection, it just emits the standard npm block so the
        # BuildConfig is never unset. (Both resolve the npm ci / npm install
        # choice against the upload root via the default lockfile_root.)
        build_config = (
            get_fallback_build_config(detect_dir) or get_default_build_config()
        )
        # Names the manager the emitted commands actually use, detected
        # against the upload root like the producers above.
        if notice:
            sys.stderr.write(
                'No supported framework detected. Using standard '
                f'{detect_package_manager() or "npm"} build commands.\n'
            )
    else:
        # The app's own config is read in detect_dir, where its framework
        # was found: a static app builds without the adapter.
        framework_name, version = framework_result
        build_config = get_build_config(
            framework_name,
            version,
            app_dir=detect_dir,
        )
    return build_config, framework_result


#: The ``deploy`` block keys that make up an app's BuildConfig (see
#: ``api.create_app``).
BUILD_CONFIG_KEYS = ('install', 'build', 'output_directory')


def complete_build_config(deploy_block, filter_dir=None, static_site=True):
    """Fill in the build settings a hand-written ``deploy`` block leaves out.

    'amplifygen3 app create' and the first 'amplifygen3 deploy' send the
    amplify.jsonc ``deploy`` block to CreateApp. CreateApp needs an install
    command, a build command and an output folder (:data:`BUILD_CONFIG_KEYS`).
    For each one the block does not set, this uses the value that
    :func:`resolve_build_config` detects for the app. The app is in the
    ``--filter`` folder (*filter_dir*) if there is one, else in the block's
    ``root_directory``, else in the current directory.

    Values the block sets are always kept. If the block sets its own build
    command but no output folder, it gets the framework's usual folder. So a
    build that writes somewhere else must set ``output_directory`` itself.

    The block itself is returned when it already sets all three, or when the
    app has nothing to build (a static site). Otherwise a new dict is
    returned.
    """
    if all(key in deploy_block for key in BUILD_CONFIG_KEYS):
        return deploy_block
    detect_dir = filter_dir or deploy_block.get('root_directory') or '.'
    detected, _ = resolve_build_config(
        detect_dir,
        static_site=static_site,
        notice=False,
    )
    if detected is None:
        return deploy_block
    return {**detected, **deploy_block}


def _fenced_config_lines(adapter, indent):
    """The adapter's config lines as a fenced block, indented by *indent*.

    The lines are code the user pastes into their own framework config, and
    a bare indented JS fragment reads as prose next to the sentence above
    it. The fence is literal text: this is terminal output, so nothing
    renders it, and the point is only to mark where the code starts and
    stops.

    An elision separates the lines of a multi-line block, because they do
    not go in next to each other: every such block is an import for the top
    of the file plus an entry to add inside the exported config object, and
    pasting them adjacent would not work. A one-line block gets no
    separator. A file the user creates whole (``creates_file``) is its
    lines as they are, with nothing between them.
    """
    pad = ' ' * indent
    code = []
    whole_file = adapter.get('creates_file', False)
    for line in adapter['config_lines']:
        if code and not whole_file:
            code.append(f'{pad}...')
        code.append(f'{pad}{line}' if line else '')
    return [f'{pad}```'] + code + [f'{pad}```']


def _adapter_config_file(adapter, app_dir):
    """The adapter's config file in *app_dir*.

    The first of the framework's config file names that exists, else the
    first name (the default a new app is scaffolded with). Prefixed with
    *app_dir* when that is not the current directory.
    """
    config_file = next(
        (
            name
            for name in adapter['config_files']
            if os.path.exists(os.path.join(app_dir, name))
        ),
        adapter['config_files'][0],
    )
    if os.path.normpath(app_dir) != '.':
        return os.path.join(app_dir, config_file)
    return config_file


def adapter_is_declared(framework, app_dir='.'):
    """True when *framework*'s adapter is already a dependency of the app.

    Reads package.json rather than looking for the installed folder, so a
    checkout whose node_modules has not been installed yet still counts as
    declared. An unreadable or absent package.json counts as not declared:
    the offer is then made and the package manager gets to say what is
    wrong.
    """
    adapter = CONFIGURED_ADAPTERS.get(framework)
    if adapter is None:
        return False
    try:
        with open(
            os.path.join(app_dir, 'package.json'), encoding='utf-8'
        ) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    for field in ('dependencies', 'devDependencies'):
        section = data.get(field)
        if isinstance(section, dict) and adapter['package'] in section:
            return True
    return False


def adapter_is_wired(framework, app_dir='.'):
    """True when the framework config already names *framework*'s adapter.

    A substring check for the package name in the config file, not a parse:
    the adapter cannot be in effect without being named there, and the
    alternative is parsing arbitrary TypeScript. False negatives are
    harmless (the config step is printed again), so the cheap check is the
    right one.

    Every config file the framework uses on any major version is searched
    (:func:`adapter_config_file_names`) rather than the detected version's
    alone, so a wired app is recognised as wired whatever the version says.

    An adapter with no config file is wired once installed. One whose
    config file the user creates (``creates_file``) is wired once the file
    exists. ``wired_by`` replaces the package name as the text to look for,
    and a ``wired_files`` file present counts as wired by itself.
    """
    adapter = CONFIGURED_ADAPTERS.get(framework)
    if adapter is None:
        return False
    if not adapter['config_files']:
        return True
    present = adapter['config_files'] if adapter.get('creates_file') else ()
    present += adapter.get('wired_files', ())
    if any(os.path.isfile(os.path.join(app_dir, name)) for name in present):
        return True
    if adapter.get('creates_file'):
        return False
    markers = adapter.get('wired_by', (adapter['package'],))
    for name in adapter_config_file_names(framework):
        try:
            with open(os.path.join(app_dir, name), encoding='utf-8') as f:
                text = f.read()
        except (OSError, UnicodeDecodeError):
            continue
        if any(marker in text for marker in markers):
            return True
    return False


# Dependencies whose install scripts a build needs, per framework. pnpm 11+
# refuses to run any dependency's install script that the project has not
# allowed, and fails the install with ERR_PNPM_IGNORED_BUILDS rather than
# warning, so a pnpm app cannot deploy until the project allows them.
#
# These are the ones a stock app of each framework pulls in: esbuild
# everywhere (Vite builds on it), plus sharp wherever images are optimized.
# The list does not have to be exhaustive -- pnpm names every package it
# blocked in the failure, and :func:`pnpm_ignored_builds_hint` turns that
# into the same snippet from the exact names.
PNPM_BUILD_SCRIPT_DEPS = {
    'astro': ('esbuild', 'sharp'),
    'nextjs': ('esbuild', 'sharp'),
    'nuxtjs': ('esbuild',),
    'sveltekit': ('esbuild',),
}

#: What a framework with no entry above is assumed to need.
DEFAULT_PNPM_BUILD_SCRIPT_DEPS = ('esbuild',)

#: Where pnpm 11+ reads the allowlist, and the key it reads.
PNPM_CONFIG_FILE = 'pnpm-workspace.yaml'
PNPM_ALLOW_BUILDS_KEY = 'allowBuilds'


def _allow_builds_block(packages, indent):
    """The ``allowBuilds`` mapping as a fenced block, indented by *indent*.

    One ``name: true`` entry per package, in the order given.
    """
    pad = ' ' * indent
    lines = [f'{pad}```', f'{pad}{PNPM_ALLOW_BUILDS_KEY}:']
    for name in packages:
        # '@' opens a YAML reserved indicator, so a plain scalar cannot
        # start with one: a scoped package has to be quoted to parse.
        key = f'"{name}"' if name.startswith('@') else name
        lines.append(f'{pad}  {key}: true')
    lines.append(f'{pad}```')
    return lines


def pnpm_allow_builds_step(framework, lockfile_root='.'):
    """The step that lets the build run its dependencies' install scripts.

    None for every package manager but pnpm: npm and yarn run install
    scripts by default, and bun does too. pnpm 11+ does not, and treats a
    blocked script as a failed install, so a pnpm app needs this before its
    first deploy whatever framework it uses.

    Named separately from :func:`adapter_setup_steps` because it is not an
    adapter concern: it applies to Next.js and to a framework with no
    adapter at all, both of which get no adapter steps.

    The file named is the one beside the lock file, never one under the
    ``--filter`` app subdirectory. pnpm-workspace.yaml *defines* the
    workspace root, so a second one inside a package would declare that
    package a separate workspace rather than add a setting to the install
    that actually runs -- which is why this takes no app directory.
    """
    if detect_package_manager(lockfile_root) != 'pnpm':
        return None
    packages = PNPM_BUILD_SCRIPT_DEPS.get(
        framework, DEFAULT_PNPM_BUILD_SCRIPT_DEPS
    )
    where = PNPM_CONFIG_FILE
    if os.path.normpath(lockfile_root) != '.':
        where = os.path.join(lockfile_root, PNPM_CONFIG_FILE)
    if len(packages) == 1:
        names = packages[0]
    else:
        names = ' and '.join((', '.join(packages[:-1]), packages[-1]))
    lines = [
        'pnpm does not run a dependency\'s install script unless the '
        'project allows it, and',
        f'fails the install if one is blocked. The build needs {names} '
        'to run theirs:',
        f'  In {where} at the workspace root, add:',
    ]
    lines.extend(_allow_builds_block(packages, indent=4))
    return '\n'.join(lines) + '\n'


def pnpm_ignored_builds_hint(message):
    """A targeted hint for an ERR_PNPM_IGNORED_BUILDS build failure, or None.

    The service reports a failed build with the package manager's own
    output, which for this failure names every package pnpm blocked::

        Ignored build scripts: esbuild@0.25.12, esbuild@0.25.4, sharp@0.34.5

    Those names make a better allowlist than any table here, so the hint is
    built from them: versions dropped, duplicates collapsed, order kept.
    Falls back to naming the key alone when the list cannot be read, which
    is still more than the generic "see the build logs".
    """
    if not message or 'ERR_PNPM_IGNORED_BUILDS' not in message:
        return None
    packages = []
    # pnpm wraps the list, so it can run past the first newline. Take
    # everything up to its own "help:" line, a blank line, or the end,
    # whichever comes first.
    match = re.search(
        r'Ignored build scripts:(.*?)(?:\n[^\S\n]*help:|\n[^\S\n]*\n|\Z)',
        message,
        re.S,
    )
    if match:
        for entry in match.group(1).split(','):
            # 'esbuild@0.25.4' -> 'esbuild'; '@scope/pkg@1.2.3' keeps its
            # scope, so split on the last '@' rather than the first.
            name = entry.strip().rsplit('@', 1)[0].strip()
            if name and name not in packages:
                packages.append(name)
    lines = [
        'pnpm blocked these dependencies from running their install '
        'scripts, so the install failed.',
        f'  In {PNPM_CONFIG_FILE} at the workspace root, add:',
    ]
    if packages:
        lines.extend(_allow_builds_block(packages, indent=4))
    else:
        lines.extend(_allow_builds_block(('<package>',), indent=4))
        lines.append(
            '  naming each package listed after "Ignored build scripts:" '
            'in the build log.'
        )
    return '\n'.join(lines)


def adapter_install_command(framework, lockfile_root='.'):
    """The command that installs *framework*'s adapter, or None.

    Follows the package manager detected in *lockfile_root*, like the
    install and build commands, and the adapter's own ``dev`` flag. None
    for every framework outside :data:`CONFIGURED_ADAPTERS`, including
    Next.js, whose adapter is the build command.
    """
    adapter = CONFIGURED_ADAPTERS.get(framework)
    if adapter is None:
        return None
    add = ADD_COMMANDS[detect_package_manager(lockfile_root)]
    dev_flag = ' -D' if adapter['dev'] else ''
    return f"{add}{dev_flag} {adapter['package']}"


def _declared_packages(app_dir):
    """The names in the app's package.json dependencies and devDependencies."""
    package_json = _package_json(app_dir)
    names = set()
    for field in ('dependencies', 'devDependencies'):
        section = package_json.get(field)
        if isinstance(section, dict):
            names.update(section)
    return names


def adapter_packages_command(framework, lockfile_root='.', app_dir='.'):
    """The command that installs what *framework*'s server needs besides the
    adapter (``packages``), or None when it needs nothing more. A package
    the app in *app_dir* already depends on is left out, so its version is
    left as it is."""
    adapter = CONFIGURED_ADAPTERS.get(framework)
    if adapter is None or not adapter.get('packages'):
        return None
    declared = _declared_packages(app_dir)
    packages = [name for name in adapter['packages'] if name not in declared]
    if not packages:
        return None
    add = ADD_COMMANDS[detect_package_manager(lockfile_root)]
    return f"{add} {' '.join(packages)}"


def adapter_install_commands(framework, lockfile_root='.', app_dir='.'):
    """Every command that installs *framework*'s adapter and what its server
    needs with it, in order. Empty for a framework with no adapter
    package."""
    return [
        command
        for command in (
            adapter_install_command(framework, lockfile_root),
            adapter_packages_command(framework, lockfile_root, app_dir),
        )
        if command
    ]


def install_commands_text(commands):
    """*commands* quoted for the install offer: ``"a"``, or ``"a" and "b"``."""
    return ' and '.join(f'"{command}"' for command in commands)


def _adapter_needs(adapter):
    """What the build needs in place before it writes its output."""
    return adapter.get('needs', 'the adapter is set in the framework config')


def _adapter_config_lines(adapter, app_dir, indent):
    """The config step as lines: the file to create or edit, then its code."""
    config_file = _adapter_config_file(adapter, app_dir)
    if adapter.get('creates_file'):
        heading = f'Create {config_file}:'
    else:
        heading = f"In {config_file}, {adapter['config_step']}:"
    return [heading] + _fenced_config_lines(adapter, indent=indent)


def adapter_config_step(framework, app_dir='.', version=None):
    """The framework-config step alone, or None.

    What is left to do by hand once the adapter package is installed:
    installing it does not activate it, so the build writes
    ``.amplify`` only after the adapter is named in the framework config.
    None too for an adapter with nothing to set (``config_files`` empty).

    *version* is the framework's detected version tuple, which decides
    which config file and lines are named (:func:`resolve_adapter`).
    """
    adapter = resolve_adapter(framework, version, app_dir)
    if adapter is None or not adapter['config_files']:
        return None
    heading, *code = _adapter_config_lines(adapter, app_dir, indent=4)
    lines = [
        f"One step left to finish the {adapter['label']} adapter setup. "
        f'The build writes {OUTPUT_DIRECTORIES[framework]} only once '
        f'{_adapter_needs(adapter)}:',
        f'  {heading}',
        *code,
    ]
    return '\n'.join(lines) + '\n'


def install_adapter_package(
    framework, app_dir='.', lockfile_root='.', _run=None
):
    """Install *framework*'s adapter package in *app_dir*.

    Runs the detected package manager's add command (see
    :func:`adapter_install_command`) and returns True on success. Every
    failure returns False rather than raising: the caller falls back to
    printing the manual steps, so a failed install costs the user the
    convenience, not the ``create``.

    *_run* replaces :func:`subprocess.run` for tests, so the add command
    can be asserted on without a package manager or a network.

    An adapter whose server needs other packages (``packages``) has those
    installed after it, by a second command (:func:`adapter_install_commands`).
    """
    commands = adapter_install_commands(framework, lockfile_root, app_dir)
    if not commands:
        return False
    run = _run if _run is not None else _run_resolved
    return all(_run_install(command, app_dir, run) for command in commands)


def _run_install(command, app_dir, run):
    """Run one install *command* in *app_dir*; True when it succeeded."""
    try:
        result = run(
            shlex.split(command),
            cwd=app_dir,
            capture_output=True,
            text=True,
            timeout=_ADAPTER_INSTALL_TIMEOUT_SECS,
        )
    except OSError as e:
        sys.stderr.write(f'Could not run {command}: {e}\n')
        return False
    except subprocess.TimeoutExpired:
        sys.stderr.write(
            f'{command} did not finish within '
            f'{_ADAPTER_INSTALL_TIMEOUT_SECS}s.\n'
        )
        return False
    if result.returncode != 0:
        # The package manager has already explained itself; surface its last
        # line so the failure is not silent, and let the caller print the
        # manual steps.
        detail = (result.stderr or result.stdout or '').strip().splitlines()
        if detail:
            sys.stderr.write(f'{detail[-1]}\n')
        return False
    return True


def adapter_setup_steps(
    framework, app_dir='.', lockfile_root='.', version=None
):
    """Return the steps that set up *framework*'s adapter, or None.

    For the frameworks in :data:`CONFIGURED_ADAPTERS`, the build writes
    ``.amplify`` (their output directory) only once the adapter is installed
    and set in the framework config, and ``create`` leaves both to the user.
    Returns None for every other framework, including Next.js, whose adapter
    is the build command.

    *app_dir* is the app directory (the ``--filter`` subdirectory, or '.'):
    the package is installed there and the config file lives there, so it is
    named in the steps when it is not the current directory. The add command
    follows the package manager detected in *lockfile_root*, like the
    install and build commands. *version* is the framework's detected
    version tuple, which decides which config file and lines are named
    (:func:`resolve_adapter`).
    """
    adapter = resolve_adapter(framework, version, app_dir)
    if adapter is None:
        return None

    install_where = ''
    if os.path.normpath(app_dir) != '.':
        install_where = f' in {app_dir}'

    steps = [
        (
            f'Install it{install_where}:',
            [f'       {adapter_install_command(framework, lockfile_root)}'],
        )
    ]
    packages = adapter_packages_command(framework, lockfile_root, app_dir)
    if packages:
        steps.append(
            (
                f"Install {adapter['packages_label']}{install_where}:",
                [f'       {packages}'],
            )
        )
    if adapter['config_files']:
        heading, *code = _adapter_config_lines(adapter, app_dir, indent=6)
        steps.append((heading, code))

    lines = [
        f"Before you deploy, set up the {adapter['label']} adapter. The "
        f'build needs it to write {OUTPUT_DIRECTORIES[framework]}:',
    ]
    for number, (heading, body) in enumerate(steps, start=1):
        lines.append(f'  {number}. {heading}')
        lines.extend(body)
    return '\n'.join(lines) + '\n'


def install_framework_adapter(project_root, framework, version):
    """Install the framework adapter via npm install.

    Runs `npm install <adapter>` in project_root. The result (success or
    failure) does NOT affect whether the build config is written — that
    is the caller's responsibility via get_build_config().

    No framework sets a ``select_adapter``, so this is a no-op that returns
    True: Next.js runs its adapter via the package manager's exec command
    at build time, and the Nuxt, Astro and SvelteKit adapters are installed
    by the user from the steps ``create`` prints (adapter_setup_steps).

    Returns True on success, False on any failure (non-fatal; warnings are
    printed to sys.stderr).
    """
    config = FRAMEWORK_MAP.get(framework)
    if not config:
        sys.stderr.write(
            f'Warning: Unknown framework {framework!r}. Skipping adapter install.\n'
        )
        return False

    select_adapter = config.get('select_adapter')
    if select_adapter is None:
        # Framework has no dedicated adapter package to install.
        return True

    adapter = select_adapter(version)

    try:
        result = _run_resolved(
            ['npm', 'install', adapter],
            cwd=project_root,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except OSError as e:
        sys.stderr.write(
            f'Warning: Failed to install {adapter}. '
            f'You can install it manually: npm install {adapter}\n'
            f'Error: {e}\n'
        )
        return False
    except subprocess.TimeoutExpired:
        sys.stderr.write(
            f'Warning: npm install {adapter} timed out. '
            f'You can install it manually: npm install {adapter}\n'
        )
        return False

    if result.returncode != 0:
        sys.stderr.write(
            f'Warning: Failed to install {adapter}. '
            f'You can install it manually: npm install {adapter}\n'
        )
        return False

    return True


def remove_vercel_deploy_button(project_root='.'):
    """Remove the "Deploy Now" link to vercel.com that create-next-app puts
    in the home page, from ``app/page.tsx`` (or ``src/app/page.tsx``) in
    *project_root*. The link is one ``<a>`` element, so cutting it whole
    leaves the page valid JSX.

    Only an exact match is removed: one ``<a>`` (no nested ``<a>``) whose
    ``href`` is the create-next-app ``vercel.com/new`` link. A page the user
    changed, a missing file, more than one match or any read or write error
    leaves the file as it was. Never raises, so it cannot stop its caller.
    Returns whether the file was changed."""
    link = re.compile(
        r'[ \t]*<a\b(?:(?!</a>|<a\b).)*?'
        r'href="https://vercel\.com/new\?[^"]*utm_source=create-next-app'
        r'[^"]*"(?:(?!</a>|<a\b).)*?</a>[ \t]*\r?\n',
        re.DOTALL,
    )
    for parts in (('app', 'page.tsx'), ('src', 'app', 'page.tsx')):
        path = os.path.join(project_root or '.', *parts)
        try:
            with open(path, encoding='utf-8', newline='') as f:
                text = f.read()
            if len(link.findall(text)) != 1:
                continue
            new_text = link.sub('', text, count=1)
            with open(path, 'w', encoding='utf-8', newline='') as f:
                f.write(new_text)
            return True
        except (OSError, ValueError):
            continue
    return False
