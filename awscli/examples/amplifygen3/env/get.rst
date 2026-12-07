**To show an environment**

The following ``env get`` example shows an environment's URL, the deployment it
is serving and that deployment's status, and its settings. The host name in the
output is fictitious and does not identify a live resource. ::

    aws amplifygen3 env get \
        --app my-app \
        --env production

Output::

    Environment: production
    App:         my-app
    URL:         https://production.my-app.example.com

    Active deployment:
      ID:        d-abc123xyz
      Status:    SUCCEEDED

    Settings:
      Rollout:         instant

An environment that has never been deployed reports ``-`` for the active
deployment. Permission mode and firewall log rates are shown when the service
reports them.

To change these settings, use ``aws amplifygen3 env edit``.
