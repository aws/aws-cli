**Example 1: To change how new deployments roll out**

The following ``env edit`` example switches an environment to a gradual
rollout, so a new deployment takes traffic in stages instead of all at once.
Pass several setting flags to change them in one update. ::

    aws amplifygen3 env edit \
        --app my-app \
        --env production \
        --rollout linear-10pct-10m

Output::

    Updated environment 'production' in app 'my-app'
      - rollout: linear-10pct-10m

**Example 2: To deploy an environment from a Git branch**

The following ``env edit`` example tracks a branch and deploys on every push to
it. The Git flags require the app to be connected to a repository. ::

    aws amplifygen3 env edit \
        --app my-app \
        --env production \
        --git-branch main \
        --deploy-on-push enable

Output::

    Updated environment 'production' in app 'my-app'
      - git-branch:     main
      - deploy-on-push: enable

**Example 3: To change the IAM role of an environment**

The following ``env edit`` example points the environment at a role you
manage. ::

    aws amplifygen3 env edit \
        --app my-app \
        --env production \
        --role-arn arn:aws:iam::123456789012:role/my-amplify-role

Output::

    Updated environment 'production' in app 'my-app'
      - role-arn: arn:aws:iam::123456789012:role/my-amplify-role

**Example 4: To deliver access logs to Amazon S3**

The following ``env edit`` example delivers 10 percent of requests to Amazon S3
in the access logs. ``--managed-bucket`` uses the app's managed bucket for
them: the one another environment of the app already delivers its access logs
to, or a new one in your account regional namespace, named
``ag3-access-logs-<app>-<account>-<region>-an``.
To use your own bucket instead, pass ``--access-log-s3-bucket`` with its name
or ARN. ::

    aws amplifygen3 env edit \
        --app my-app \
        --env production \
        --access-log-s3-sampling-rate 10 \
        --managed-bucket

Output::

    Updated environment 'production' in app 'my-app'
      - access-log-s3-sampling-rate: 10
      - access-log-s3-bucket:        arn:aws:s3:::ag3-access-logs-my-app-123456789012-us-west-2-an (new managed bucket)

To see the current settings without changing them, use
``aws amplifygen3 env get``.
