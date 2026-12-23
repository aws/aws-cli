**Example 1: To rename the variables an integration passes to your app**

The following ``integration edit`` example adds a prefix, so an S3
integration's ``BUCKET_NAME`` reaches the app as ``UPLOADS_BUCKET_NAME``. A
prefix is the only change available for ``s3``, ``dsql``, and ``bedrock``
integrations. ::

    aws amplifygen3 integration edit \
        --name uploads-bucket \
        --prefix UPLOADS

Output::

    Edited integration 'uploads-bucket'

**Example 2: To remove a prefix**

The following ``integration edit`` example drops the prefix, so the variables
reach the app under their original names. ::

    aws amplifygen3 integration edit \
        --name uploads-bucket \
        --no-prefix

Output::

    Edited integration 'uploads-bucket'

**Example 3: To change the variables of a custom integration**

The following ``integration edit`` example changes the variables of a
``custom`` integration. Variables you do not mention stay as they are. ::

    aws amplifygen3 integration edit \
        --name payments-api \
        --integ-env-var PAYMENTS_URL=https://payments.example.com \
        --integ-env-var-unset LEGACY_URL

Output::

    Edited integration 'payments-api'

The app receives the changes the next time each connected environment is
deployed.
