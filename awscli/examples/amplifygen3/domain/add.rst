**To add a custom domain to an environment**

The following ``domain add`` example attaches a custom domain to an app
environment and prints the DNS records to create with your DNS provider. The
domain stays in ``Verifying`` until those records resolve. The record names and
values in the output are fictitious and do not identify live resources. ::

    aws amplifygen3 domain add www.example.com \
        --app my-app \
        --env production

Output::

    Added www.example.com to app 'my-app'
      Domain:       www.example.com
      Environment:  production
      Status:       Verifying

    TYPE   NAME                     VALUE
    TXT    _verify.www.example.com  verify=abc123
    CNAME  www.example.com          d1a2b3c4.cloudfront.net

    Next:
      Check status:
        aws amplifygen3 domain get www.example.com
      Wait until done:
        aws amplifygen3 domain verify www.example.com --watch

After you create the records, ``aws amplifygen3 domain verify
www.example.com --watch`` polls until the domain is active.
