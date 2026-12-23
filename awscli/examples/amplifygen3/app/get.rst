**To show the details of an app**

The following ``app get`` example shows an app's metadata, build settings,
firewall state, and environments. The account ID and host names in the output
are fictitious and do not identify live resources. ::

    aws amplifygen3 app get \
        --app my-app

Output::

    App overview
      App name:         my-app
      ARN:              arn:aws:amplifygen3:us-west-2:123456789012:app/my-app
      Install command:  npm ci
      Build command:    npm run build
      Output dir:       dist
      CreatedAt:        2025-03-20 07:02 PDT
      UpdatedAt:        2025-04-01 02:15 PDT

    Security
      Firewall:  Secured by default

    Environments
      NAME        TYPE        URL
      production  PRODUCTION  https://production.my-app.example.com
      preview     PREVIEW     https://preview.my-app.example.com

For machine-readable output, add ``--output json``. The JSON form nests the
service response under ``App``, the firewall state under ``Security``, and the
environment list under ``Environments``.
