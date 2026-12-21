**Example 1: To move a profile's access keys into the credential daemon**

The following ``secure-credentials`` example moves the keys of profile ``ci`` from ``~/.aws/credentials`` into the credential daemon. ::

    aws configure secure-credentials \
        --profile ci

Output::

    Note: The credential daemon support in this build is a developer preview under active development. Don't use it in production environments. For more information, see https://docs.aws.amazon.com/cli/latest/userguide/cli-authentication-credsd.html
    Move profile 'ci' into the credential daemon?
      ci: keys move into the credential daemon and are removed from ~/.aws/credentials [ci].
      ci: a [profile ci] section is added to ~/.aws/config to point it at the credential daemon.
    Programs will get temporary credentials instead of these keys, so IAM calls without MFA fail and presigned URLs expire with the temporary credentials.
    Older AWS SDKs can't use this profile: they don't read the credential daemon. For a workaround, see https://docs.aws.amazon.com/cli/latest/userguide/cli-authentication-credsd.html#cli-authentication-credsd-older-sdks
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
    Programs will get temporary credentials instead of these keys, so IAM calls without MFA fail and presigned URLs expire with the temporary credentials.
    Older AWS SDKs can't use this profile: they don't read the credential daemon. For a workaround, see https://docs.aws.amazon.com/cli/latest/userguide/cli-authentication-credsd.html#cli-authentication-credsd-older-sdks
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
    Programs will get temporary credentials instead of these keys, so IAM calls without MFA fail and presigned URLs expire with the temporary credentials.
    Older AWS SDKs can't use this profile: they don't read the credential daemon. For a workaround, see https://docs.aws.amazon.com/cli/latest/userguide/cli-authentication-credsd.html#cli-authentication-credsd-older-sdks
    Moved profile 'ci' to the credential daemon (added [profile ci] to ~/.aws/config).
    Removed the old keys for profile 'ci' from ~/.aws/credentials [ci].
    Profile 'admin' uses these keys through source_profile and now gets them from the credential daemon too.

**Example 4: To pick the profiles to move**

The following ``secure-credentials`` example lists the profiles that have access keys in the files, all checked, after the two warnings about what changes. Here ``legacy`` is unchecked with space before enter; the list then closes and the plan names the profiles that move, without the warnings again. ::

    aws configure secure-credentials

Output::

    Note: The credential daemon support in this build is a developer preview under active development. Don't use it in production environments. For more information, see https://docs.aws.amazon.com/cli/latest/userguide/cli-authentication-credsd.html
    Programs will get temporary credentials instead of these keys, so IAM calls without MFA fail and presigned URLs expire with the temporary credentials.
    Older AWS SDKs can't use these profiles: they don't read the credential daemon. For a workaround, see https://docs.aws.amazon.com/cli/latest/userguide/cli-authentication-credsd.html#cli-authentication-credsd-older-sdks
    These profiles have access keys in plaintext files (space to toggle, up/down arrows to navigate, enter to confirm):
      [ ] legacy    ~/.aws/config [profile legacy]
      [x] default   ~/.aws/credentials [default]
      [x] ci        ~/.aws/credentials [ci]

After enter::

    Move 2 profiles into the credential daemon?
      default: keys move into the credential daemon and are removed from ~/.aws/credentials [default].
      default: a [default] section is added to ~/.aws/config to point it at the credential daemon.
      ci: keys move into the credential daemon and are removed from ~/.aws/credentials [ci].
      ci: a [profile ci] section is added to ~/.aws/config to point it at the credential daemon.
    Continue? [Y/n] y
    Moved profile 'default' to the credential daemon (added [default] to ~/.aws/config).
    Removed the old keys for profile 'default' from ~/.aws/credentials [default].
    Moved profile 'ci' to the credential daemon (added [profile ci] to ~/.aws/config).
    Removed the old keys for profile 'ci' from ~/.aws/credentials [ci].
    Moved 2 profiles.

**Example 5: To move every profile**

The following ``secure-credentials`` example moves every profile that has access keys in the files. Profile ``dev`` has a key pair and ``role_arn``, so it isn't moved. ::

    aws configure secure-credentials \
        --all

Output::

    Note: The credential daemon support in this build is a developer preview under active development. Don't use it in production environments. For more information, see https://docs.aws.amazon.com/cli/latest/userguide/cli-authentication-credsd.html
    Not moved: Profile 'dev': It has role_arn, so this command doesn't move its keys.
    Move 2 profiles into the credential daemon?
      default: keys move into the credential daemon and are removed from ~/.aws/credentials [default].
      default: a [default] section is added to ~/.aws/config to point it at the credential daemon.
      ci: keys move into the credential daemon and are removed from ~/.aws/credentials [ci].
      ci: a [profile ci] section is added to ~/.aws/config to point it at the credential daemon.
    Programs will get temporary credentials instead of these keys, so IAM calls without MFA fail and presigned URLs expire with the temporary credentials.
    Older AWS SDKs can't use these profiles: they don't read the credential daemon. For a workaround, see https://docs.aws.amazon.com/cli/latest/userguide/cli-authentication-credsd.html#cli-authentication-credsd-older-sdks
    Continue? [Y/n] y
    Moved profile 'default' to the credential daemon (added [default] to ~/.aws/config).
    Removed the old keys for profile 'default' from ~/.aws/credentials [default].
    Moved profile 'ci' to the credential daemon (added [profile ci] to ~/.aws/config).
    Removed the old keys for profile 'ci' from ~/.aws/credentials [ci].
    Moved 2 profiles.

From a script, add ``--yes``: ``aws configure secure-credentials --all --yes``.

**Example 6: To move every profile when no profile has access keys**

The following ``secure-credentials`` example runs on a machine whose profiles have no access keys in the files. ::

    aws configure secure-credentials \
        --all

Output::

    No profile has access keys in ~/.aws/config or ~/.aws/credentials to move.

For more information, see `Sealing credentials with AWS Credential Daemon <https://docs.aws.amazon.com/cli/latest/userguide/cli-authentication-credsd.html>`__ in the *AWS CLI User Guide*.
