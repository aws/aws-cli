**To show an integration**

The following ``integration get`` example shows one integration: its type, when
it was created and last updated, the resource it points to, the environment
variables it passes to your app, and the environments of each app it is
connected to. ::

    aws amplifygen3 integration get \
        --name uploads-bucket

Output::

    Integration 'uploads-bucket'
      Type:       aws:s3:bucket
      Bucket:     arn:aws:s3:::amzn-s3-demo-bucket
      CreatedAt:  2025-03-20 07:02 PDT
      UpdatedAt:  2025-03-28 10:42 PDT

    Environment variables (resolved at deploy time):
      BUCKET_NAME
      BUCKET_REGION

    Referenced by:
      my-app
        preview

Where a prefix renames a variable, the output shows the deployed name alongside
the original, so you can see what your app actually receives.

Run this before ``aws amplifygen3 integration delete``: an integration that is
still connected to an environment cannot be deleted, and this is the command
that tells you where it is connected.
