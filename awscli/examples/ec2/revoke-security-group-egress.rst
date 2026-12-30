**Example 1: To remove the rule that allows outbound traffic to a specific address range**

The following ``revoke-security-group-egress`` example removes the rule that allows outbound TCP port 80 traffic to the ``10.0.0.0/16`` address range. ::

    aws ec2 revoke-security-group-egress \
        --group-id sg-026c12253ce15eff7 \
        --ip-permissions 'IpProtocol=tcp,FromPort=80,ToPort=80,IpRanges=[{CidrIp=10.0.0.0/16}]'

Output::

    {
        "Return": true,
        "RevokedSecurityGroupRules": [
            {
                "SecurityGroupRuleId": "sgr-0abcdef1234567890",
                "GroupId": "sg-026c12253ce15eff7",
                "IsEgress": true,
                "IpProtocol": "tcp",
                "FromPort": 80,
                "ToPort": 80,
                "CidrIpv4": "10.0.0.0/16"
            }
        ]
    }

For more information, see `Security groups <https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-security-groups.html>`__ in the *Amazon EC2 User Guide*.

**Example 2: To remove the rule that allows outbound traffic to a specific security group**

The following ``revoke-security-group-egress`` example removes the rule that allows outbound TCP port 443 traffic to the security group ``sg-06df23a01ff2df86d``. ::

    aws ec2 revoke-security-group-egress \
        --group-id sg-026c12253ce15eff7 \
        --ip-permissions '[{"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443, "UserIdGroupPairs": [{"GroupId": "sg-06df23a01ff2df86d"}]}]'

Output::

    {
        "Return": true,
        "RevokedSecurityGroupRules": [
            {
                "SecurityGroupRuleId": "sgr-0fedcba9876543210",
                "GroupId": "sg-026c12253ce15eff7",
                "IsEgress": true,
                "IpProtocol": "tcp",
                "FromPort": 443,
                "ToPort": 443,
                "ReferencedGroupId": "sg-06df23a01ff2df86d"
            }
        ]
    }

For more information, see `Security groups <https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-security-groups.html>`__ in the *Amazon EC2 User Guide*.
