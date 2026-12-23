**Example 1: To roll an environment back to its previous deployment**

The following ``rollback`` example moves the environment URL from the
deployment it serves now to the newest successful deployment created before
it. Newer deployments, such as a cancelled canary, are skipped. Nothing is
rebuilt, and the change reaches all visitors in about 5 to 10 seconds. Each
deployment's own URL is unaffected. ::

    aws amplifygen3 rollback \
        --app my-app \
        --env production

Output::

    Rolled back environment 'production' from deployment 'd-abc123xyz' to deployment 'd-def456uvw' (created 2026-11-10 14:05 PST), the newest succeeded deployment older than 'd-abc123xyz'. It now serves the environment domain.
      Visit:  https://production.my-app.example.com

If no successful deployment is older than the one being served, the command
fails and changes nothing.

**Example 2: To roll back only if a specific deployment is still serving**

The following ``rollback`` example rolls back only when ``d-abc123xyz`` is
still the deployment being served, which makes the command safe to run from a
script that might race with another change. ::

    aws amplifygen3 rollback \
        --app my-app \
        --env production \
        --id d-abc123xyz

Output::

    Rolled back environment 'production' from deployment 'd-abc123xyz' to the most recent succeeded deployment 'd-def456uvw'. It now serves the environment domain.
      Visit:  https://production.my-app.example.com

To move to a particular earlier deployment instead of the previous one, use
``aws amplifygen3 deployment promote``.
