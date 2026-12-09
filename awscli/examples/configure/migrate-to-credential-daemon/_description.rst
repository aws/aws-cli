Moves the long-term access keys that a profile has in the plaintext files (``~/.aws/credentials`` or ``~/.aws/config``) into the AWS credential daemon, then points the profile at them and removes the plaintext copy. The credential daemon is a developer preview.

Choose the profiles to move in one of three ways:

* ``--profile`` moves that one profile.
* ``--all`` moves every profile that has access keys in the files.
* With neither, in a terminal, the command lists the profiles it can move, all checked. Press space to uncheck or check a profile and enter to go on. Without a terminal, or with ``--yes``, name the profiles with ``--profile`` or ``--all``; otherwise the command changes nothing and exits with an error.

For each profile, the command stores the profile's access key ID and secret access key in the credential daemon, asks it for credentials with them, and only then sets ``credential_daemon`` in the profile's section of ``~/.aws/config`` (adding the section if the profile has none) and removes the keys from the files. If the credential daemon can't get credentials with the keys, the files aren't changed. If an earlier run already stored a profile's keys, the command replaces them; the credential daemon asks for approval only when the keys belong to a different IAM user, were stored with a different region, or were stored before it recorded who they belong to.

Before anything changes, the command prints what it will do and asks ``Continue? [Y/n]``. Without a terminal, add ``--yes``; without it the command changes nothing and exits with an error.

The command removes only the key pair the AWS CLI uses for the profile. A profile that assumes a role with those keys through ``source_profile`` doesn't keep them in the files: it keeps working, because the AWS CLI gets its source credentials from the moved profile's ``credential_daemon``. The plan and the result name each such profile.

These stay in the files, each with a note: a second pair the AWS CLI doesn't read for the profile (such as keys in both files, where the credentials file wins), key pieces split across the files or in another section, and keys in a section the AWS CLI can't edit as it's written. If the keys change, or another profile starts using them through ``source_profile``, while the command waits for an answer, the keys stay and the command exits with an error.

After the move, programs using the profile get temporary credentials from the credential daemon instead of the keys. Some SDKs and tools that read ``~/.aws/credentials`` directly can't use the profile after this. To move a profile back to files, set ``credential_storage = file`` for it and run ``aws configure --profile`` to enter the keys again; the credential daemon never hands the long-term keys back.

A profile isn't moved, and nothing changes for it, when it has temporary keys, gets its credentials another way (such as ``role_arn``, ``credential_process`` or SSO), has ``credential_storage = file``, or has ``mfa_serial`` (not supported yet).

With ``--all`` or the list, a profile that isn't moved prints a line that starts with ``Not moved:`` and says why, and the other profiles still move. Profiles with no access keys in the files print nothing, unless their ``credential_daemon`` setting isn't valid. The command exits with an error when a profile needs fixing first (such as a key pair split across the files) or a move fails, even if other profiles moved. A profile that is fine as it is, such as one with temporary keys or ``role_arn``, doesn't make the command fail.
