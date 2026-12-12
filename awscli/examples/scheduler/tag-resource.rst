**To add tags to a schedule group**

The following ``tag-resource`` example assigns a tag to the specified schedule group. ::

    aws scheduler tag-resource \
        --resource-arn arn:aws:scheduler:us-west-2:123456789012:schedule-group/my-schedule-group \
        --tags Key=Environment,Value=Production

This command produces no output.

For more information, see `Managing a schedule group in EventBridge Scheduler <https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule-group.html>`__ in the *EventBridge Scheduler User Guide*.
