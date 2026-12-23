**Example 1: To record a percentage of requests in access logs**

The following ``logs-config edit`` example records 25 percent of requests in
CloudWatch Logs access logs. Settings you do not pass are kept. ::

    aws amplifygen3 logs-config edit \
        --app my-app \
        --env production \
        --access-log-cwl-sampling-rate 25

Output::

    Updated environment 'production' in app 'my-app'
      - access-log-cwl-sampling-rate: 25

**Example 2: To log only requests the firewall blocked**

The following ``logs-config edit`` example records every firewall (AWS WAF)
decision in CloudWatch Logs but narrows the records to blocked requests, which
is the usual setting for investigating traffic without paying to log all of
it. ::

    aws amplifygen3 logs-config edit \
        --app my-app \
        --env production \
        --firewall-log-cwl-sampling-rate 100 \
        --firewall-log-scope blocked-only

Output::

    Updated environment 'production' in app 'my-app'
      - firewall-log-cwl-sampling-rate: 100
      - firewall-log-scope:             blocked-only

**Example 3: To deliver firewall logs to a bucket created for you**

The following ``logs-config edit`` example delivers every firewall (AWS WAF)
decision to Amazon S3. ``--managed-bucket`` uses the app's managed bucket for
the firewall logs: the one another environment of the app already delivers its
firewall logs to, or a new one named
``ag3-firewall-logs-<app>-<account>-<region>-an``. The bucket is in your
account regional namespace, where only your account can create buckets. An app
name too long for the 63 characters of a bucket name is shortened and followed
by an 8-character hash of the full name. A new bucket blocks public access and
lets only CloudWatch Logs deliveries from your account write to it. ::

    aws amplifygen3 logs-config edit \
        --app my-app \
        --env production \
        --firewall-log-s3-sampling-rate 100 \
        --managed-bucket

Output::

    Updated environment 'production' in app 'my-app'
      - firewall-log-s3-sampling-rate: 100
      - firewall-log-s3-bucket:        arn:aws:s3:::ag3-firewall-logs-my-app-123456789012-us-west-2-an (new managed bucket)

**Example 4: To deliver database logs to your own bucket**

The following ``logs-config edit`` example delivers every line of the
backend's database logs to a bucket you own. Pass either the bucket's name or
its ARN. The bucket policy must let CloudWatch Logs
(``delivery.logs.amazonaws.com``) write to it. Later edits keep the bucket
until you name another. To turn this delivery off, pass
``--database-log-s3-sampling-rate 0``. ::

    aws amplifygen3 logs-config edit \
        --app my-app \
        --env production \
        --database-log-s3-sampling-rate 100 \
        --database-log-s3-bucket amzn-s3-demo-bucket

Output::

    Updated environment 'production' in app 'my-app'
      - database-log-s3-sampling-rate: 100
      - database-log-s3-bucket:        arn:aws:s3:::amzn-s3-demo-bucket

Note that if the environment has no CloudWatch access-log rate yet, editing
sets it to 5. To see the current settings without changing them, use
``aws amplifygen3 logs-config get``.
