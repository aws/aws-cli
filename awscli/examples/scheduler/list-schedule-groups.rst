**To list schedule groups**

The following ``list-schedule-groups`` example lists the schedule groups in your AWS account. ::

    aws scheduler list-schedule-groups

Output::

    {
        "ScheduleGroups": [
            {
                "Arn": "arn:aws:scheduler:us-west-2:123456789012:schedule-group/default",
                "CreationDate": "2023-05-01T12:00:00+00:00",
                "LastModificationDate": "2023-05-01T12:00:00+00:00",
                "Name": "default",
                "State": "ACTIVE"
            },
            {
                "Arn": "arn:aws:scheduler:us-west-2:123456789012:schedule-group/my-schedule-group",
                "CreationDate": "2023-05-01T12:05:00+00:00",
                "LastModificationDate": "2023-05-01T12:05:00+00:00",
                "Name": "my-schedule-group",
                "State": "ACTIVE"
            }
        ]
    }

For more information, see `Managing a schedule group in EventBridge Scheduler <https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule-group.html>`__ in the *EventBridge Scheduler User Guide*.
