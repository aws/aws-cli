**To delete an environment**

The following ``env delete`` example deletes an environment and the IAM role
Amplify created for it. A role you supplied yourself is left in place. The
built-in ``preview`` and ``production`` environments cannot be deleted.

The command asks y/N first. ``--yes`` skips the prompt and is required in a
headless session such as CI (``CI=true``). ::

    aws amplifygen3 env delete \
        --app my-app \
        --env staging \
        --yes

Output::

    Deleted environment 'staging' from app 'my-app' and removed its Amplify-managed IAM role

When the environment used a role you supplied rather than an Amplify-managed
one, the command says so instead::

    Deleted environment 'staging' from app 'my-app'
      Note: No Amplify-managed IAM role was found for this environment; if you provided a custom role, remove it manually.
