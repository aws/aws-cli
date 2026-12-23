**Example 1: To connect an Aurora DSQL cluster to an environment**

The following ``integration connect dsql`` example registers an existing Aurora
DSQL cluster and connects it to an app environment. The cluster must be in this
account.

Your app gets ``PGHOST``, ``PGUSER``, ``PGDATABASE``, ``PGPORT``,
``PGSSLMODE``, ``DSQL_REGION``, and ``DSQL_ADMIN_USER``, and its IAM role is
allowed to connect to the cluster. The variable names are the ones the standard
Postgres client libraries read, so most drivers connect with no extra
configuration. ::

    aws amplifygen3 integration connect dsql \
        --name app-db \
        --arn arn:aws:dsql:us-west-2:123456789012:cluster/abc123 \
        --app my-app \
        --env preview

Output::

    Created DSQL integration 'app-db'
    Connected to preview

**Example 2: To connect as a specific Postgres role**

The following ``integration connect dsql`` example connects as a role other
than the default ``admin`` role. ::

    aws amplifygen3 integration connect dsql \
        --name app-db \
        --arn arn:aws:dsql:us-west-2:123456789012:cluster/abc123 \
        --app my-app \
        --env preview \
        --database-user app_reader

Output::

    Created DSQL integration 'app-db'
    Connected to preview
