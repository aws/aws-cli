**To deploy an app**

The following ``deployment create`` example uploads the current directory and
deploys it to the ``preview`` environment. ``aws amplifygen3 deploy`` is a
shorter alias for this command, and its examples cover the same options.

A source deploy is built in Amplify, so ``node_modules`` and the build output
directory are left out of the upload even when ``.gitignore`` does not exclude
them. If no app with the resolved name exists, the command creates it, along
with its IAM roles, before deploying.

The deployment ID and host name in the output are fictitious and do not
identify live resources. ::

    aws amplifygen3 deployment create \
        --app my-app

Output::

    Uploading files
    Files uploaded in 3.4 seconds

    DeploymentID d-abc123xyz created in Environment preview!
      Visit:    https://preview.my-app.example.com
      Monitor:  https://us-west-2.console.aws.amazon.com/amplifygen3/apps/my-app/deployments/preview/d-abc123xyz

See ``aws amplifygen3 deploy help`` for deploying to a named environment,
streaming build logs with ``--logs``, and uploading a directory you built
yourself with ``--prebuilt``.
