**To request a new one-time passcode for an invitation**

The following ``resend-one-time-passcode`` example requests a new one-time passcode for an invitation to join an organization. Run this command from the invited account. AWS sends the new passcode to the primary email address of the invited account. ::

    aws organizations resend-one-time-passcode \
        --resource-id h-examplehandshakeid111

Output::

    {
        "PasscodesRemaining": 2
    }

The output shows that you can request two more passcodes for this invitation.

For more information, see `Accepting or declining account invitations with AWS Organizations <https://docs.aws.amazon.com/organizations/latest/userguide/orgs_manage_accounts_accept-decline-invite.html>`__ in the *AWS Organizations User Guide*.
