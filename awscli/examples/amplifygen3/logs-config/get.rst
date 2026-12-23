**To show an environment's log sampling settings**

The following ``logs-config get`` example shows, for access logs and firewall
(AWS WAF) logs, whether delivery to CloudWatch Logs and to Amazon S3 is on and
what percentage of requests is recorded. For firewall logs it also shows which
requests are recorded. ::

    aws amplifygen3 logs-config get \
        --app my-app \
        --env production

Output::

    App:         my-app
    Environment: production

    Access logs
      Destination  Status          Sampling rate
      CloudWatch   Not configured  -
      S3           Not configured  -

    Firewall (WAF) logs
      Destination  Status          Sampling rate  Scope
      CloudWatch   Not configured  -              -
      S3           Not configured  -              -

A destination that has never been configured reports ``Not configured`` and
``-`` rather than a rate. To change these settings, use
``aws amplifygen3 logs-config edit``.
