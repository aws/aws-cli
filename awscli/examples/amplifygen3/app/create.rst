**To create an app**

The following ``app create`` example registers a new Amplify app from the
current directory. The command resolves the app name, validates your
credentials, provisions the IAM roles the service needs, registers the app, and
writes an ``amplify.jsonc`` configuration file beside your project. It also
creates the two built-in environments, ``preview`` and ``production``.

No website URL exists yet; one is created by the first deployment.

``aws amplifygen3 create`` is a shorter alias for this command. ::

    aws amplifygen3 app create \
        --name my-app

Output::

    App 'my-app' created successfully.

    Configuration file created:
        /home/user/my-app/amplify.jsonc

    Website URL will be created after the first deployment.

    Environments created:
      - preview  (default)
      - production

    Next:
      Deploy to preview:
        aws amplifygen3 deploy
      Deploy to production:
        aws amplifygen3 deploy -e production
      Change app settings (build commands, WAF):
        aws amplifygen3 app edit

    Using an AI coding agent? Install the Amplify Gen 3 skill so the agent knows the Gen 3 commands and config:
        aws agent-toolkit add-skill --skill-name aws-amplify

For a Next.js, Nuxt, Astro, SvelteKit or Remix project, ``amplify.jsonc`` sets
``output_directory`` to ``.amplify``, the folder the framework adapter builds
into. The command then also adds ``/.amplify/`` to the ``.gitignore`` beside
``amplify.jsonc``, creating the file if there is none, so a local build is not
committed. The output says so after the configuration file:
``Added /.amplify/ to .gitignore (build output).`` If a line in that
``.gitignore`` already ignores the folder, or un-ignores something in it, the
file is left as it is.

Remix, TanStack Start, SolidStart and Analog have no adapter of their own,
so their server is packaged by ``@aws-amplifygen3/adapter-nodejs``, which the
command offers to install. A Remix project also needs a ``server.mjs``, whose
contents the command prints, and TanStack Start and SolidStart need the Nitro
plugin in their Vite config. For TanStack Start and SolidStart,
``output_directory`` is ``.output/.amplify``, and for Analog it is
``dist/analog/.amplify``: the adapter writes its output inside the folder
their framework builds into, which their own ``.gitignore`` already lists.
A React Router project that renders on the server cannot be deployed yet:
the command warns, and says to set ``ssr: false`` to deploy it as a
single-page app.

A project whose own configuration makes it a static site needs no framework
adapter. Its framework builds the whole site into one folder, and
``amplify.jsonc`` sets ``output_directory`` to that folder:

* Next.js with ``output: 'export'`` in ``next.config``: ``out``, or its
  ``distDir``.
* Nuxt with ``ssr: false`` in ``nuxt.config``: ``.output/public``, built by
  the ``generate`` script.
* Astro with no adapter and no page rendered on demand: ``dist``, or its
  ``outDir``.
* SvelteKit with ``@sveltejs/adapter-static``: ``build``, or the adapter's
  ``pages``.
* Remix with ``ssr: false`` in the Remix Vite plugin: ``build/client``.
* Analog with ``static: true`` in the Analog Vite plugin:
  ``dist/analog/public``.
* React Router with ``ssr: false`` in ``react-router.config``: ``build/client``.
* TanStack Start without the Nitro plugin, with ``prerender`` turned on in
  ``tanstackStart()``'s options, or its single-page shell written to
  ``/index``: ``dist/client``.

For these, the command does not offer to install an adapter and does not
change ``.gitignore``. If the configuration sets one of these options in a
way the command cannot read, such as a value computed in code, the project
keeps the adapter build.

If you omit ``--name``, the command derives the app name from
``amplify.jsonc``, then from the ``name`` field in ``package.json``, then from
the current directory name. The first non-empty source wins.
