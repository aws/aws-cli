**Example 1: To change an app's build settings**

The following ``app edit`` example changes the install and build commands. Each
flag you pass is reported back. The new settings apply to the next
deployment. ::

    aws amplifygen3 app edit \
        --app my-app \
        --install-command "npm ci" \
        --build-command "npm run build"

Output::

    App updated:
      - install-command: npm ci
      - build-command: npm run build

**Example 2: To clear a setting**

The following ``app edit`` example clears the root directory by passing an
empty string, so builds run from the repository root again. ::

    aws amplifygen3 app edit \
        --app my-app \
        --root-dir ""

Output::

    App updated:
      - root-dir: (cleared -- falls back to framework default)

**Example 3: To add a backend**

The following ``app edit`` example adds a backend to the app. The command
changes only the cloud app; run ``aws amplifygen3 local init --type
fullstack`` to add the backend block to ``amplify.jsonc``. ::

    aws amplifygen3 app edit \
        --app my-app \
        --backend add

Output::

    App updated:
      - backend: added
        The backend is being created. Run 'aws amplifygen3 app get' to check its status.

**Example 4: To remove a backend**

The following ``app edit`` example removes the app's backend. This deletes the
database and sign-in users of every environment and cannot be undone, so the
command requires ``--allow-destroy``. Remove the backend block from
``amplify.jsonc`` too, or the next deploy adds a new backend. ::

    aws amplifygen3 app edit \
        --app my-app \
        --backend remove \
        --allow-destroy

Output::

    Backend removal requested for app 'my-app'. Run 'aws amplifygen3 app get' to check its status.
    This deletes the database and sign-in users of: preview, production.
