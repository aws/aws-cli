Configure AWS CLI options. If this command is run with no
arguments, you will be prompted for configuration values such as your AWS
Access Key Id and your AWS Secret Access Key.  You can configure a named
profile using the ``--profile`` argument.  If your config file does not exist
(the default location is ``~/.aws/config``), the AWS CLI will create it
for you.  To keep an existing value, hit enter when prompted for the value.
When you are prompted for information, the current value will be displayed in
``[brackets]``.  If the config item has no value, it be displayed as
``[None]``.  Note that the ``configure`` command only works with values from the
config file.  It does not use any configuration values from environment
variables or the IAM role.

Tip: You can deliver temporary credentials to the AWS CLI using your AWS
Console session by running the command ``aws login``. For more information, see
`Login for AWS local development using console credentials <https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sign-in.html>`__.

Note: the values you provide for the AWS Access Key ID and the AWS Secret
Access Key will be written to the shared credentials file
(``~/.aws/credentials``), unless they are stored in the credential daemon.
When the keys are stored there, the profile's old keys are removed from the
files. A profile that names this one as its ``source_profile``, with a
``role_arn``, keeps working: the AWS CLI gets its source credentials from the
credential daemon too. Keys the AWS CLI doesn't read for the profile, such as
a second pair in the other file or a key split across the files, and
temporary keys stay in the files, with a note. For a profile already in the
credential daemon, the keys you enter replace the stored ones, or move the
profile back to files when ``credential_storage`` is ``file``. To store the
keys with an MFA device, set ``mfa_serial`` on the profile before you run
``aws configure``. The device is fixed once the keys are stored; to use
another device, set ``mfa_serial`` and enter the keys again. For more
information, see ``aws help config-vars``.


=======================
Configuration Variables
=======================

The following configuration variables are supported in the config file:

* **aws_access_key_id** - The AWS access key part of your credentials
* **aws_secret_access_key** - The AWS secret access key part of your credentials
* **aws_session_token** - The session token part of your credentials (session tokens only)
* **metadata_service_timeout** - The number of seconds to wait until the metadata service
  request times out.  This is used if you are using an IAM role to provide
  your credentials.
* **metadata_service_num_attempts** - The number of attempts to try to retrieve
  credentials.  If you know for certain you will be using an IAM role on an
  Amazon EC2 instance, you can set this value to ensure any intermittent
  failures are retried.  By default this value is 1.

For more information on configuration options, see `Configuring the AWS Command Line Interface`_ in the *AWS CLI User Guide*.

.. _`Configuring the AWS Command Line Interface`: https://docs.aws.amazon.com/cli/latest/userguide/cli-chap-getting-started.html
