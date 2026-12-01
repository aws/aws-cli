**Example 1: To set an environment variable**

The following ``var set`` example sets one environment variable in the
``preview`` environment, replacing it if it already exists. The name and the
value are separate arguments. Variables take effect on the next deployment. ::

    aws amplifygen3 var set API_URL https://api.example.com \
        --app my-app \
        --env preview

Output::

    Set API_URL in preview environment

``--env`` defaults to ``preview``, so you can leave it out when that is the
target.

**Example 2: To set a secret environment variable**

The following ``var set`` example stores a sensitive value. Leave the value off
the command line when you pass ``--secret``: it is read from a hidden prompt,
or from standard input when piped, so it never reaches your shell history.
Later reads such as ``var get`` and ``var list`` mask it. ::

    aws amplifygen3 var set DB_PASSWORD \
        --app my-app \
        --env production \
        --secret

Output::

    Set DB_PASSWORD in production environment

To pipe the value instead of typing it at the prompt, send it on standard
input::

    printf 'hunter2' | aws amplifygen3 var set DB_PASSWORD \
        --app my-app \
        --env production \
        --secret

**Example 3: To set a variable in several environments**

The following ``var set`` example sets the same variable in two environments in
one call by repeating ``--env``. ::

    aws amplifygen3 var set LOG_LEVEL debug \
        --app my-app \
        --env preview \
        --env staging

Output::

    preview
    staging
