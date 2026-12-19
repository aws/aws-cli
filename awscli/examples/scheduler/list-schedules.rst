**To list schedules**

The following ``list-schedules`` example lists the schedules in the default schedule group. ::

    aws scheduler list-schedules \
        --group-name default

Output::

    {
        "Schedules": [
            {
                "Arn": "arn:aws:scheduler:us-west-2:123456789012:schedule/default/my-schedule",
                "CreationDate": "2023-05-01T12:00:00+00:00",
                "GroupName": "default",
                "LastModificationDate": "2023-05-01T12:00:00+00:00",
                "Name": "my-schedule",
                "State": "ENABLED",
                "Target": {
                    "Arn": "arn:aws:sqs:us-west-2:123456789012:my-queue"
                }
            }
        ]
    }

For more information, see `Managing a schedule in EventBridge Scheduler <https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule.html>`__ in the *EventBridge Scheduler User Guide*.
