**To list your integrations**

The following ``integration list`` example lists the integrations in your AWS
account and Region, with each one's name, type, the time it was last updated,
and the apps it is connected to. ``-`` means it is connected to no app. Times
are shown in your local time zone. ::

    aws amplifygen3 integration list

Output::

    NAME            TYPE               UPDATED AT            APPS
    uploads-bucket  aws:s3:bucket      2025-03-28 10:42 PDT  my-app
    claude          aws:bedrock:model  2025-03-20 16:05 PDT  -

The type is shown as its full ID, for example ``aws:s3:bucket`` for an ``s3``
integration. To see which environments of each app use an integration, use
``aws amplifygen3 integration get --name NAME``.
