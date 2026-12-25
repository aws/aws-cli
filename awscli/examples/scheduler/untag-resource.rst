**To remove tags from a schedule group**

The following ``untag-resource`` example removes the ``Environment`` tag from the specified schedule group. ::

    aws scheduler untag-resource \
        --resource-arn arn:aws:scheduler:us-west-2:123456789012:schedule-group/my-schedule-group \
        --tag-keys Environment

This command produces no output.

For more information, see `Managing a schedule group in EventBridge Scheduler <https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule-group.html>`__ in the *EventBridge Scheduler User Guide*.
