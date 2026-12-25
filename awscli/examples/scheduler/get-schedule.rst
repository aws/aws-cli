**To retrieve details about a schedule**

The following ``get-schedule`` example retrieves the configuration details for the specified schedule. ::

    aws scheduler get-schedule \
        --name my-schedule

Output::

    {
        "ActionAfterCompletion": "NONE",
        "Arn": "arn:aws:scheduler:us-west-2:123456789012:schedule/default/my-schedule",
        "CreationDate": "2023-05-01T12:00:00+00:00",
        "FlexibleTimeWindow": {
            "Mode": "OFF"
        },
        "GroupName": "default",
        "LastModificationDate": "2023-05-01T12:00:00+00:00",
        "Name": "my-schedule",
        "ScheduleExpression": "rate(5 minutes)",
        "ScheduleExpressionTimezone": "UTC",
        "State": "ENABLED",
        "Target": {
            "Arn": "arn:aws:sqs:us-west-2:123456789012:my-queue",
            "RetryPolicy": {
                "MaximumEventAgeInSeconds": 86400,
                "MaximumRetryAttempts": 185
            },
            "RoleArn": "arn:aws:iam::123456789012:role/my-scheduler-role"
        }
    }

For more information, see `Managing a schedule in EventBridge Scheduler <https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule.html>`__ in the *EventBridge Scheduler User Guide*.
