**Example 1: To remove a variable**

The following ``var unset`` example removes one variable from an environment.
The change takes effect on the next deployment. ::

    aws amplifygen3 var unset LOG_LEVEL \
        --app my-app \
        --env preview

Output::

    Unset LOG_LEVEL in preview environment

If the variable does not exist the command fails and nothing is changed.

**Example 2: To remove a variable from several environments**

The following ``var unset`` example removes the same variable from two
environments in one call by repeating ``--env``. Every environment is
attempted even if one fails, each gets its own result line, and the command
exits with 0 only when all of them succeed. ::

    aws amplifygen3 var unset LOG_LEVEL \
        --app my-app \
        --env preview \
        --env production

Output::

    preview
    production
