**Example 1: To delete an app**

The following ``app delete`` example deletes an app and every environment and
deployment belonging to it. The command asks for confirmation first. ::

    aws amplifygen3 app delete \
        --app my-app

Output::

    App 'my-app' deleted.

**Example 2: To delete an app without confirmation**

The following ``app delete`` example skips the y/N prompt. ``--yes`` is
required in a headless session such as CI (``CI=true``), where there is no
prompt to answer. ::

    aws amplifygen3 app delete \
        --app my-app \
        --yes

Output::

    App 'my-app' deleted.

If you omit ``--app``, the app name is resolved from ``amplify.jsonc``, then
``package.json``, then the current directory name.
