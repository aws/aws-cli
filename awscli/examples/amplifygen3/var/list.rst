**Example 1: To list an environment's variables**

The following ``var list`` example lists the variables of an environment,
sorted by name, one ``KEY=value`` per line. Secrets are masked; their values
cannot be revealed, including with ``--output``. ::

    aws amplifygen3 var list \
        --app my-app \
        --env production

Output::

    API_URL=https://api.example.com
    DB_PASSWORD=********
    LOG_LEVEL=info

**Example 2: To include variables provided by integrations**

The following ``var list`` example also lists the variables that integrations
contribute, such as the bucket name from an S3 integration. These are left out
by default because you do not set them directly. ::

    aws amplifygen3 var list \
        --app my-app \
        --env production \
        --all

Output::

    API_URL=https://api.example.com
    BUCKET_NAME=amzn-s3-demo-bucket  # uploads-bucket
    BUCKET_REGION=us-west-2  # uploads-bucket
    DB_PASSWORD=********
    LOG_LEVEL=info
