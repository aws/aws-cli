**Example 1: To show the deployment an environment is serving**

The following ``deployment get`` example shows the environment's active
deployment. ``Deployment URL`` reaches that deployment directly, bypassing any
traffic split. Secret environment variables are masked. When no deployment is
routed (before a first deployment succeeds), it shows
the environment's newest deployment and says so on stderr. ::

    aws amplifygen3 deployment get \
        --app my-app \
        --env production

Output::

    Deployment
      Deployment id:   d-abc123xyz
      Status:          SUCCEEDED
      CreatedAt:       2025-04-01 02:15 PDT
      Deployment URL:  d-abc123xyz.my-app.example.com
    Environment variables
      API_URL     = https://api.example.com
      DB_PASSWORD = ******** (SENSITIVE)

**Example 2: To show a specific deployment**

The following ``deployment get`` example picks a deployment by ID instead of
using the environment's active one. ::

    aws amplifygen3 deployment get \
        --app my-app \
        --id d-def456uvw

Output::

    Deployment
      Deployment id:   d-def456uvw
      Status:          SUCCEEDED
      Created:         2025-04-01 02:15 PDT
      Deployment URL:  d-def456uvw.my-app.example.com

    Environment variables
      API_URL     = https://api.example.com
      DB_PASSWORD = ******** (SENSITIVE)
