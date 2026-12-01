**To list the environments of an app**

The following ``env list`` example lists every environment attached to an app
with its type, URL, and firewall log sampling rates. Every app has a built-in
``preview`` and ``production`` environment; any others you create are reported
as ``CUSTOM``. ``FIREWALL LOGS`` shows ``-`` when firewall log sampling is not
configured. The host names in the output are fictitious and do not identify
live resources. ::

    aws amplifygen3 env list \
        --app my-app

Output::

    NAME        TYPE        URL                                    FIREWALL LOGS
    production  PRODUCTION  https://production.my-app.example.com  -
    preview     PREVIEW     https://preview.my-app.example.com     -
    staging     CUSTOM      https://staging.my-app.example.com     -

To configure firewall log sampling for an environment, use
``aws amplifygen3 logs-config edit``.
