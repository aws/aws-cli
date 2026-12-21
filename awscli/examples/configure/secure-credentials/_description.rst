Moves the long-term access keys that a profile has in the plaintext files (``~/.aws/credentials`` or ``~/.aws/config``) into the AWS credential daemon, then points the profile at them and removes the plaintext copy. The credential daemon is a developer preview.

Choose the profiles to move in one of three ways:

* ``--profile`` moves that one profile.
* ``--all`` moves every profile that has access keys in the files.
* With neither, in a terminal, the command lists the profiles it can move, all checked. Press space to uncheck or check a profile and enter to confirm. Without a terminal, or with ``--yes``, name the profiles with ``--profile`` or ``--all``; otherwise the command changes nothing and exits with an error.

For each profile, the command stores the profile's access key ID and secret access key in the credential daemon, asks it for credentials with them, and only then sets ``credential_daemon`` in the profile's section of ``~/.aws/config`` (adding the section if the profile has none) and removes the keys from the files. If the credential daemon can't get credentials with the keys, the files aren't changed, and the keys stay in the credential daemon until running the command again replaces them. If the credential daemon already has keys the AWS CLI stored under the profile's name, and no profile names them, the command replaces them and the keys stored there are discarded. The credential daemon may ask you to approve the replace first; the command then says so and doesn't move that profile.

Before anything changes, the command prints what it will do and asks ``Continue? [Y/n]``. Without a terminal, add ``--yes``; without it the command changes nothing and exits with an error.

The command removes only the key pair the AWS CLI uses for the profile. A profile that assumes a role with those keys through ``source_profile`` doesn't keep them in the files: it keeps working, because the AWS CLI gets its source credentials from the moved profile's ``credential_daemon``. The plan and the result name each such profile.

These stay in the files, each with a note: a second pair the AWS CLI doesn't read for the profile (such as keys in both files, where the credentials file wins), key pieces split across the files or in another section, and keys in a section the AWS CLI can't edit as it's written. If the profile's settings or keys change while the command waits for an answer, or another profile starts using its keys through ``source_profile``, the profile isn't moved and the command exits with an error.

After the move, programs using the profile get temporary credentials from the credential daemon instead of the keys, so IAM calls without MFA fail and presigned URLs expire with the temporary credentials. Older AWS SDKs can't use the profile: they don't read the credential daemon. For a workaround, see the `AWS CLI User Guide <https://docs.aws.amazon.com/cli/latest/userguide/cli-authentication-credsd.html#cli-authentication-credsd-older-sdks>`__. To move a profile back to files, set ``credential_storage = file`` for it and run ``aws configure --profile NAME`` to enter the keys again; the credential daemon never hands the long-term keys back.

A profile isn't moved, and nothing changes for it, when it has temporary keys, has another credential setting (such as ``role_arn``, ``credential_process`` or SSO), has ``credential_storage = file``, has ``mfa_serial`` (not supported yet), or has a ``credential_daemon`` setting that names nothing in the credential daemon.

With ``--all`` or the list, a profile that isn't moved prints a line that starts with ``Not moved:`` and says why, and the other profiles still move. Profiles with no access keys in the files print nothing, unless their ``credential_daemon`` setting isn't valid. The command exits with an error when a profile needs fixing first (such as a key pair split across the files) or a move fails, even if other profiles moved. A profile that is fine as it is, such as one with temporary keys or ``role_arn``, doesn't make the command fail.
