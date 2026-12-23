**Example 1: To list every deployment of an app**

The following ``deployment list`` example lists the deployments across all
environments, with each one's ID, environment, status, and creation time. Times
are shown in your local time zone. ::

    aws amplifygen3 deployment list \
        --app my-app

Output::

    DEPLOYMENT ID  ENVIRONMENT  STATUS     CREATED AT
    d-abc123xyz    production   SUCCEEDED  2025-04-01 02:15 PDT
    d-def456uvw    preview      SUCCEEDED  2025-03-31 09:02 PDT
    d-ghi789rst    preview      FAILED     2025-03-30 04:48 PDT

**Example 2: To list the deployments of one environment**

The following ``deployment list`` example limits the list to one
environment. ::

    aws amplifygen3 deployment list \
        --app my-app \
        --env preview

Output::

    DEPLOYMENT ID  ENVIRONMENT  STATUS     CREATED AT
    d-def456uvw    preview      SUCCEEDED  2025-03-31 09:02 PDT
    d-ghi789rst    preview      FAILED     2025-03-30 04:48 PDT

To see the details of one deployment, use
``aws amplifygen3 deployment get --id d-abc123xyz``.
