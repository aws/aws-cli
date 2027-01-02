**To authorize a fork pull-request build**

The following ``deployment authorize`` example releases the held preview build
for one commit on a pull request from a forked repository.

Amplify does not build fork pull requests on its own, because they contain code
from outside your repository: the build is held and no deployment is created
until you authorize the commit. ::

    aws amplifygen3 deployment authorize a1b2c3d4e5f6 \
        --app my-app \
        --env preview

Output::

    Authorized commit a1b2c3d for deployment to environment 'preview'. If its pull-request event was already waiting, the build starts now; otherwise it starts when the event arrives.
      Note: This covers this commit only. A new push to the pull request needs authorizing again.

Authorizing a commit that was already authorized sends its event if one is waiting::

    Commit a1b2c3d was already authorized for environment 'preview'. If its pull-request event was waiting, it was sent now and the build starts.

Once the build starts, the deployment appears in
``aws amplifygen3 deployment list``.
