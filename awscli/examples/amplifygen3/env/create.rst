**Example 1: To add an environment to an app**

The following ``env create`` example adds a ``staging`` environment. Every app
already has ``preview`` and ``production`` environments, created by
``aws amplifygen3 app create``. The command also creates an IAM role for the
new environment. ::

    aws amplifygen3 env create \
        --app my-app \
        --name staging

Output::

    Created environment 'staging' in app 'my-app'

    Next:
      Deploy to it:
        aws amplifygen3 deploy -e staging

**Example 2: To add an environment that deploys from branches**

The following ``env create`` example adds a ``staging`` environment that tracks
``main`` and every ``release/`` branch, so a push to one of them deploys to it.
The app must be connected to a git repository. Repeat ``--git-branch`` for each
branch or pattern. ::

    aws amplifygen3 env create \
        --app my-app \
        --name staging \
        --git-branch main \
        --git-branch 'release/*'

Output::

    Created environment 'staging' in app 'my-app'
      Tracks branches: main, release/*. A push to a matching branch deploys here.

    Next:
      Deploy to it:
        aws amplifygen3 deploy -e staging
