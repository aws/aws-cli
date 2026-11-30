**To delete a deployment**

The following ``deployment delete`` example deletes an old deployment from an
environment. The deployment is removed from history, and the deletion cannot be
undone. The command asks y/N first. ``--yes`` skips the prompt and is required
in a headless session such as CI (``CI=true``). ::

    aws amplifygen3 deployment delete \
        --app my-app \
        --env preview \
        --id d-ghi789rst \
        --yes

Output::

    Deleted deployment 'd-ghi789rst' from environment 'preview' of app 'my-app'

You cannot delete a deployment that a URL still routes to. For the
environment's active deployment, switch the environment to another deployment
first with ``aws amplifygen3 deployment promote`` or
``aws amplifygen3 rollback``. For a deployment that a branch or pull-request
preview URL points at, remove those URLs first with
``aws amplifygen3 deployment disable``.
