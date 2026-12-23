**Example 1: To read an environment's runtime logs**

The following ``logs get`` example prints the runtime logs of an environment
from the last hour, which is the default window. Output is your application's
own log lines, so it is not reproduced here. ::

    aws amplifygen3 logs get \
        --app my-app \
        --env production

**Example 2: To follow logs as they arrive**

The following ``logs get`` example streams new log lines until you stop it.
``--timeout`` bounds the wait, and in CI (``CI=true``) a cap applies so the
command cannot hang a pipeline. ::

    aws amplifygen3 logs get \
        --app my-app \
        --env production \
        --follow

**Example 3: To read the deployment log of the newest deployment**

The following ``logs get`` example prints the deployment log instead of runtime
logs. The deployment log covers one deployment, the newest by default, even if
its build failed -- which is what makes this the command to reach for when a
deploy fails in Amplify but succeeds locally. ::

    aws amplifygen3 logs get \
        --app my-app \
        --env preview \
        --log-type deployment

**Example 4: To read the deployment log of a specific deployment**

The following ``logs get`` example picks a deployment by ID rather than taking
the newest. ``--active`` selects the deployment the environment is serving
instead. ::

    aws amplifygen3 logs get \
        --app my-app \
        --env preview \
        --log-type deployment \
        --deployment-id d-ghi789rst

**Example 5: To search a wider time range**

The following ``logs get`` example reads the last 24 hours of access logs and
keeps only the lines matching a pattern. ``--since`` takes a duration;
``--start-time`` and ``--end-time`` take absolute times. ::

    aws amplifygen3 logs get \
        --app my-app \
        --env production \
        --log-type access \
        --since 24h \
        --filter "/checkout"

Access and firewall logs are only recorded if sampling is configured for the
environment. Check it with ``aws amplifygen3 logs-config get``.
