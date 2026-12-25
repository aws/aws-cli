**To retrieve details about a schedule group**

The following ``get-schedule-group`` example retrieves details for the specified schedule group. ::

    aws scheduler get-schedule-group \
        --name my-schedule-group

Output::

    {
        "Arn": "arn:aws:scheduler:us-west-2:123456789012:schedule-group/my-schedule-group",
        "CreationDate": "2023-05-01T12:00:00+00:00",
        "LastModificationDate": "2023-05-01T12:00:00+00:00",
        "Name": "my-schedule-group",
        "State": "ACTIVE"
    }

For more information, see `Managing a schedule group in EventBridge Scheduler <https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule-group.html>`__ in the *EventBridge Scheduler User Guide*.
