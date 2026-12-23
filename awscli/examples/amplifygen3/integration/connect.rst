**Example 1: To connect an existing integration to an environment**

The following ``integration connect`` example connects an integration that was
registered earlier to another environment. No type is passed, so nothing new is
registered and the integration's configuration is unchanged. Use this form to
connect an integration that already exists; to register a resource as a *new*
integration, pass its type first -- see
``aws amplifygen3 integration connect s3 help`` and the other types
(``bedrock``, ``dsql``, ``custom``). No form of this command creates the AWS
resource; it must already exist. ::

    aws amplifygen3 integration connect \
        --name uploads-bucket \
        --app my-app \
        --env production

Output::

    Connected integration 'uploads-bucket'
    Connected to production

``--env`` defaults to ``preview``, so you can leave it out when that is the
target.

**Example 2: To connect to several environments at once**

The following ``integration connect`` example repeats ``--env`` to connect the
same integration to two environments in one call. Each environment is reported
on its own line. ::

    aws amplifygen3 integration connect \
        --name uploads-bucket \
        --app my-app \
        --env preview \
        --env production

Output::

    Connected integration 'uploads-bucket'
    Connected to preview
    Connected to production

**Example 3: To connect by type when the integration already exists**

The following ``integration connect`` example passes a type with the name of
an existing integration, which connects that integration rather than creating
a second one. The command says so, and leaves the configuration alone::

    Connected existing S3 integration 'uploads-bucket'
    Connected to production

    Note: integration 'uploads-bucket' already existed, so it was connected as-is -- no new integration was created and its configuration is unchanged.

This fails, rather than reusing, if the type or the resource is different, or
if you pass ``--prefix``, ``--tags``, or an environment-variable flag. To
change an existing integration, use ``aws amplifygen3 integration edit``.

Connecting to an environment that is already connected does nothing. If the
integration is registered but connecting it fails, the integration is kept --
fix the problem and run the command again, or change the integration with
``aws amplifygen3 integration edit`` if the fix is to the integration itself.

The app gets the integration's environment variables and access the next time
the environment is deployed.
