**Example 1: To move a profile's access keys into the credential daemon**

The following ``secure-credentials`` example moves the keys of profile ``ci`` from ``~/.aws/credentials`` into the credential daemon. ::

    aws configure secure-credentials \
        --profile ci

Output::

    Note: The credential daemon support in this build is a developer preview under active development. Don't use it in production environments. For more information, see https://docs.aws.amazon.com/cli/latest/userguide/cli-authentication-credsd.html
    Move profile 'ci' into the credential daemon?
      ci: keys move into the credential daemon and are removed from ~/.aws/credentials [ci].
      ci: a [profile ci] section is added to ~/.aws/config to point it at the credential daemon.
    Programs will get temporary credentials, so some things stop working (IAM calls without MFA, long presigned URLs).
    Older AWS SDKs can't use this profile (see docs for a workaround).
    Continue? [Y/n] y
    Moved profile 'ci' to the credential daemon (added [profile ci] to ~/.aws/config).
    Removed the old keys for profile 'ci' from ~/.aws/credentials [ci].

**Example 2: To move a profile's access keys from a script**

The following ``secure-credentials`` example moves the keys of profile ``ci`` without asking. Without a terminal, ``--yes`` is required. ::

    aws configure secure-credentials \
        --profile ci \
        --yes

Output::

    Note: The credential daemon support in this build is a developer preview under active development. Don't use it in production environments. For more information, see https://docs.aws.amazon.com/cli/latest/userguide/cli-authentication-credsd.html
    Move profile 'ci' into the credential daemon?
      ci: keys move into the credential daemon and are removed from ~/.aws/credentials [ci].
      ci: a [profile ci] section is added to ~/.aws/config to point it at the credential daemon.
    Programs will get temporary credentials, so some things stop working (IAM calls without MFA, long presigned URLs).
    Older AWS SDKs can't use this profile (see docs for a workaround).
    Moved profile 'ci' to the credential daemon (added [profile ci] to ~/.aws/config).
    Removed the old keys for profile 'ci' from ~/.aws/credentials [ci].

**Example 3: To move a profile that another profile uses through source_profile**

The following ``secure-credentials`` example moves the keys of profile ``ci``, which profile ``admin`` uses to assume a role. ``~/.aws/config`` has::

    [profile admin]
    role_arn = arn:aws:iam::123456789012:role/Admin
    source_profile = ci

The keys are removed from the files, and ``admin`` gets them from the credential daemon through ``ci``. ::

    aws configure secure-credentials \
        --profile ci \
        --yes

Output::

    Note: The credential daemon support in this build is a developer preview under active development. Don't use it in production environments. For more information, see https://docs.aws.amazon.com/cli/latest/userguide/cli-authentication-credsd.html
    Move profile 'ci' into the credential daemon?
      ci: keys move into the credential daemon and are removed from ~/.aws/credentials [ci].
      Profile 'admin' uses these keys through source_profile and will get them from the credential daemon too.
      ci: a [profile ci] section is added to ~/.aws/config to point it at the credential daemon.
    Programs will get temporary credentials, so some things stop working (IAM calls without MFA, long presigned URLs).
    Older AWS SDKs can't use this profile (see docs for a workaround).
    Moved profile 'ci' to the credential daemon (added [profile ci] to ~/.aws/config).
    Removed the old keys for profile 'ci' from ~/.aws/credentials [ci].
    Profile 'admin' uses these keys through source_profile and now gets them from the credential daemon too.

For more information, see `Sealing credentials with AWS Credential Daemon <https://docs.aws.amazon.com/cli/latest/userguide/cli-authentication-credsd.html>`__ in the *AWS CLI User Guide*.
