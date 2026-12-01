**Example 1: To upload variables from a dotenv file**

The following ``var upload`` example reads a local dotenv file and uploads
every variable in it. Keys present in the file are added or replaced; any
other variables already set on the environment are left untouched.

The command prints each key it is about to send before writing, so you can
stop it before the change lands. Values are never printed. ::

    aws amplifygen3 var upload .env.production \
        --app my-app \
        --env preview

Output::

    Found 3 variables in .env.production:
      API_URL
      FEATURE_FLAGS
      SENTRY_DSN
    Uploaded 3 variables (0 marked as secret)

The file argument is optional and defaults to ``.env`` in the current
directory, so ``aws amplifygen3 var upload --app my-app`` uploads that file.

**Example 2: To mark uploaded variables as secret**

The following ``var upload`` example marks two of the uploaded keys as
sensitive, so later reads mask their values. ``--secrets`` takes a
comma-separated list of names. ::

    aws amplifygen3 var upload .env.production \
        --app my-app \
        --env production \
        --secrets DB_PASSWORD,SENTRY_DSN

Output::

    Found 3 variables in .env.production:
      API_URL
      DB_PASSWORD
      SENTRY_DSN
    Uploaded 3 variables (2 marked as secret)

**Example 3: To upload variables to several environments**

The following ``var upload`` example uploads the same file to two environments
in one call by repeating ``--env``. Every environment is read before any is
written, so one that cannot be read stops the command before anything
changes. One ``--secrets`` list, or one prompt, applies to all of them. Each
environment then gets its own result line, and the command exits with 0 only
when every upload succeeds. ::

    aws amplifygen3 var upload .env.production \
        --app my-app \
        --env preview \
        --env production \
        --secrets DB_PASSWORD

Output::

    Found 3 variables in .env.production:
      API_URL
      DB_PASSWORD
      SENTRY_DSN
    preview
    production

To write an environment's variables back out to a local dotenv file, use
``aws amplifygen3 var download``.
