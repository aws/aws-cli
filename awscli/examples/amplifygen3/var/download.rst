**To save an environment's variables to a file**

The following ``var download`` example writes the variables of an environment
to a local dotenv file, replacing the file if it already exists. Variables
provided by integrations are included, with the values they have at deploy
time. ::

    aws amplifygen3 var download .env.production \
        --app my-app \
        --env production

Output::

    Downloaded 4 environment variables to .env.production

Secrets are written with an empty value, so no secret is saved on disk. Fill in
their values before uploading the file again with
``aws amplifygen3 var upload``, which rejects empty values.
