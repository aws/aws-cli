**To list the apps in your account**

The following ``app list`` example lists every Amplify app in the account,
with the time each one was last updated. Times are shown in your local time
zone. ::

    aws amplifygen3 app list

Output::

    NAME            UPDATED AT
    my-app          2025-04-01 02:15 PDT
    marketing-site  2025-03-28 10:42 PDT

To see the details of one app, including its build settings and environments,
use ``aws amplifygen3 app get --app my-app``.
