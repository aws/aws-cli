**To take an old deployment offline**

The following ``deployment disable`` example removes the URLs that still point
at an old deployment, such as a branch or pull-request preview URL, so they
start returning an error. The deployment stays in history. ::

    aws amplifygen3 deployment disable \
        --app my-app \
        --env preview \
        --id d-ghi789rst

Output::

    Disabled deployment 'd-ghi789rst' in environment 'preview'. It now returns 404/503 and remains in history.
      Removed alias: pr-42

You cannot disable the deployment that is serving the environment, because that
would take the environment offline. Switch the environment to another
deployment first with ``aws amplifygen3 deployment promote`` or
``aws amplifygen3 rollback``.

If no URL points at the deployment, the command does nothing.
