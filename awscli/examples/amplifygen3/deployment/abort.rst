**To stop a gradual rollout**

The following ``deployment abort`` example stops a rollout that is in progress
and sends all traffic back to the previous deployment. The new deployment is
kept in history, not deleted.

The rollout is picked by ``--env``, not by a deployment ID, because an
environment has at most one rollout in progress. ::

    aws amplifygen3 deployment abort \
        --app my-app \
        --env production

Output::

    Stopped rollout for environment 'production'; traffic reverted to the previous stable deployment.

Only a rollout that is in progress can be stopped. If the environment's
rollout has already finished, was already stopped, or already sends all
traffic to the new deployment, the command changes nothing and fails with
exit 251. To go back to the previous deployment after a rollout has
completed, run ``aws amplifygen3 rollback``.
