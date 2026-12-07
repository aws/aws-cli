**To disconnect an integration from an environment**

The following ``integration disconnect`` example removes the connection between
an integration and one environment. The integration itself is kept and stays
connected to any other environments. ::

    aws amplifygen3 integration disconnect \
        --name uploads-bucket \
        --app my-app \
        --env preview

Output::

    Disconnected integration 'uploads-bucket' from environment 'preview' in app 'my-app'

The running app keeps the integration's environment variables until the
environment is deployed again. If the integration is not connected to the
environment, the command does nothing.
