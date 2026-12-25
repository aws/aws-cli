**To update a schedule**

The following ``update-schedule`` example updates the schedule expression and flexible time window for an existing schedule. ::

    aws scheduler update-schedule \
        --name my-schedule \
        --schedule-expression "rate(15 minutes)" \
        --flexible-time-window '{"Mode": "FLEXIBLE", "MaximumWindowInMinutes": 5}' \
        --target '{"Arn": "arn:aws:sqs:us-west-2:123456789012:my-queue", "RoleArn": "arn:aws:iam::123456789012:role/my-scheduler-role"}'

Output::

    {
        "ScheduleArn": "arn:aws:scheduler:us-west-2:123456789012:schedule/default/my-schedule"
    }

For more information, see `Managing a schedule in EventBridge Scheduler <https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule.html>`__ in the *EventBridge Scheduler User Guide*.
