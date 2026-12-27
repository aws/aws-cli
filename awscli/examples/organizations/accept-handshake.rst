**Example 1: To accept a handshake from another account**

The following ``accept-handshake`` example accepts a handshake on behalf of Juan's account and thus agrees to the invitation. Bill, the owner of an organization, has previously invited Juan's account to join his organization. ::

    aws organizations accept-handshake \
        --handshake-id h-examplehandshakeid111

Output::

    {
        "Handshake": {
            "Action": "INVITE",
            "Arn": "arn:aws:organizations::123456789012:handshake/o-exampleorgid/invite/h-examplehandshakeid111",
            "RequestedTimestamp": 1481656459.257,
            "ExpirationTimestamp": 1482952459.257,
            "Id": "h-examplehandshakeid111",
            "Parties": [
                {
                    "Id": "o-exampleorgid",
                    "Type": "ORGANIZATION"
                },
                {
                    "Id": "juan@example.com",
                    "Type": "EMAIL"
                }
            ],
            "Resources": [
                {
                    "Resources": [
                        {
                            "Type": "MASTER_EMAIL",
                            "Value": "bill@amazon.com"
                        },
                        {
                            "Type": "MASTER_NAME",
                            "Value": "Org Master Account"
                        },
                        {
                            "Type": "ORGANIZATION_FEATURE_SET",
                            "Value": "ALL"
                        }
                    ],
                    "Type": "ORGANIZATION",
                    "Value": "o-exampleorgid"
                },
                {
                    "Type": "EMAIL",
                    "Value": "juan@example.com"
                }
            ],
            "State": "ACCEPTED"
        }
    }

For more information, see `Accepting or declining account invitations with AWS Organizations <https://docs.aws.amazon.com/organizations/latest/userguide/orgs_manage_accounts_accept-decline-invite.html>`__ in the *AWS Organizations User Guide*.

**Example 2: To accept a handshake that requires a one-time passcode**

The following ``accept-handshake`` example accepts an invitation that requires a one-time passcode. Diego, the owner of an organization, invites Arnav's account (123456789111) to join his organization. Arnav's account accepts the handshake with the passcode that AWS sent to the primary email address of his account. ::

    aws organizations accept-handshake \
        --handshake-id h-examplehandshakeid111 \
        --one-time-passcode a1b2c3

Output::

    {
        "Handshake": {
            "Id": "h-examplehandshakeid111",
            "Arn": "arn:aws:organizations::123456789012:handshake/o-exampleorgid/invite/h-examplehandshakeid111",
            "Parties": [
                {
                    "Id": "exampleorgid",
                    "Type": "ORGANIZATION"
                },
                {
                    "Id": "123456789111",
                    "Type": "ACCOUNT"
                }
            ],
            "State": "ACCEPTED",
            "RequestedTimestamp": "2026-12-07T21:13:16.027000+00:00",
            "ExpirationTimestamp": "2026-12-22T21:13:16.027000+00:00",
            "Action": "INVITE",
            "Resources": [
                {
                    "Value": "o-exampleorgid",
                    "Type": "ORGANIZATION",
                    "Resources": [
                        {
                            "Value": "diego_ramirez@example.com",
                            "Type": "MASTER_EMAIL"
                        },
                        {
                            "Value": "Org management account",
                            "Type": "MASTER_NAME"
                        },
                        {
                            "Value": "ALL",
                            "Type": "ORGANIZATION_FEATURE_SET"
                        }
                    ]
                },
                {
                    "Value": "123456789111",
                    "Type": "ACCOUNT"
                },
                {
                    "Value": "ONE_TIME_PASSCODE",
                    "Type": "VERIFICATION_METHOD"
                }
            ]
        }
    }

For more information, see `Accepting or declining account invitations with AWS Organizations <https://docs.aws.amazon.com/organizations/latest/userguide/orgs_manage_accounts_accept-decline-invite.html>`__ in the *AWS Organizations User Guide*.
