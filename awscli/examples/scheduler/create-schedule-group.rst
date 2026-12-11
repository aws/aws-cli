**To create a schedule group**

The following ``create-schedule-group`` example creates a schedule group named ``my-schedule-group``. ::

    aws scheduler create-schedule-group \
        --name my-schedule-group

Output::

    {
        "ScheduleGroupArn": "arn:aws:scheduler:us-west-2:123456789012:schedule-group/my-schedule-group"
    }

For more information, see `Managing a schedule group in EventBridge Scheduler <https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule-group.html>`__ in the *EventBridge Scheduler User Guide*.
