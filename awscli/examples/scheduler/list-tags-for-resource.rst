**To list tags for a schedule group**

The following ``list-tags-for-resource`` example lists the tags associated with the specified schedule group. ::

    aws scheduler list-tags-for-resource \
        --resource-arn arn:aws:scheduler:us-west-2:123456789012:schedule-group/my-schedule-group

Output::

    {
        "Tags": [
            {
                "Key": "Environment",
                "Value": "Production"
            }
        ]
    }

For more information, see `Managing a schedule group in EventBridge Scheduler <https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule-group.html>`__ in the *EventBridge Scheduler User Guide*.
