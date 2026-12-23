**Example 1: To pass your own variables to an app**

The following ``integration connect custom`` example creates an integration
that holds the environment variables your app needs to reach something the
other integration types do not cover, such as a queue URL or a third-party
service.

A custom integration grants your app no AWS permissions. ::

    aws amplifygen3 integration connect custom \
        --name payments-api \
        --integ-env-var PAYMENTS_URL=https://payments.example.com \
        --app my-app \
        --env preview

Output::

    Created Custom integration 'payments-api'
    Connected to preview

**Example 2: To pass a secret variable**

The following ``integration connect custom`` example stores a value as a
secret, so later reads mask it. ::

    aws amplifygen3 integration connect custom \
        --name payments-api \
        --integ-env-var PAYMENTS_URL=https://payments.example.com \
        --integ-secret-env-var PAYMENTS_API_KEY \
        --app my-app \
        --env preview

Output::

    Created Custom integration 'payments-api'
    Connected to preview

**Example 3: To record the AWS resource the variables refer to**

The following ``integration connect custom`` example passes ``--arn`` to
record which AWS resource the variables describe. Omit it for an integration
with no AWS resource. ::

    aws amplifygen3 integration connect custom \
        --name order-queue \
        --arn arn:aws:sqs:us-west-2:123456789012:orders \
        --integ-env-var QUEUE_URL=https://sqs.us-west-2.amazonaws.com/123456789012/orders \
        --app my-app \
        --env preview

Output::

    Created Custom integration 'order-queue'
    Connected to preview
