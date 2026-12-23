**Example 1: To deploy to the default environment**

The following ``deploy`` example uploads the current directory and deploys it
to the ``preview`` environment. The service installs dependencies and runs the
build, so ``node_modules`` is never uploaded. Files matched by ``.gitignore``
or ``.amplifyignore`` are excluded.

The deployment ID and host name in the output are fictitious and do not
identify live resources. ::

    aws amplifygen3 deploy \
        --app my-app

Output::

    Uploading files
    Files uploaded in 3.4 seconds

    DeploymentID d-abc123xyz created in Environment preview!
      Visit:    https://preview.my-app.example.com
      Monitor:  https://us-west-2.console.aws.amazon.com/amplifygen3/apps/my-app/deployments/preview/d-abc123xyz

**Example 2: To deploy to a named environment**

The following ``deploy`` example deploys to ``production`` instead of the
default ``preview`` environment. ::

    aws amplifygen3 deploy \
        --app my-app \
        --env production

Output::

    Uploading files
    Files uploaded in 3.6 seconds

    DeploymentID d-def456uvw created in Environment production!
      Visit:    https://production.my-app.example.com
      Monitor:  https://us-west-2.console.aws.amazon.com/amplifygen3/apps/my-app/deployments/production/d-def456uvw

To read the logs of a deployment that has already run, use
``aws amplifygen3 logs get``.

**Example 3: To deploy a directory you built yourself**

The following ``deploy`` example uploads an already-built output directory and
skips the service-side build. Because nothing reinstalls dependencies on the
other side, a prebuilt upload keeps the ``node_modules`` the artifact needs at
run time, even when ``.gitignore`` excludes it. ::

    aws amplifygen3 deploy \
        --app my-app \
        --prebuilt ./.amplify

Output::

    Uploading files
    Files uploaded in 2.1 seconds
    DeploymentID d-ghi789rst created in Environment preview!
      Visit:    https://preview.my-app.example.com
      Monitor:  https://us-west-2.console.aws.amazon.com/amplifygen3/apps/my-app/deployments/preview/d-ghi789rst

**Example 4: To upload files that symbolic links point to outside the project**

The following ``deploy`` example uploads the targets of outside links under
the names of the links, and lists each one after the upload. By default,
``deploy`` leaves out a symbolic link whose target is outside the upload
directory, and prints a warning that lists it. This keeps a committed link
such as ``public/creds -> ~/.aws/credentials`` from publishing its target.
Links whose target is missing, and links to a file the upload excludes (for
example ``public/cfg -> ../.git/config``), are also left out with a warning,
with or without ``--follow-symlinks``. A link to a directory inside the
upload directory is uploaded as a copy of that directory. A link to a
directory outside it is left out with a warning, even with
``--follow-symlinks``. Use ``--follow-symlinks`` only for links you trust,
because the files become reachable at your deployment URL. ::

    aws amplifygen3 deploy \
        --app my-app \
        --follow-symlinks

Output::

    Uploading files
    Uploaded 1 symlink that points outside the upload directory (--follow-symlinks):
      public/shared.css -> /home/user/design-system/shared.css
    Files uploaded in 2.9 seconds

To leave a link out without the warning, add it to ``.amplifyignore``.
