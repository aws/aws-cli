**To create a schedule**

The following ``create-schedule`` example creates a recurring schedule that invokes an Amazon SQS queue every five minutes. ::

    aws scheduler create-schedule \
        --name my-schedule \
        --schedule-expression "rate(5 minutes)" \
        --flexible-time-window '{"Mode": "OFF"}' \
        --target '{"Arn": "arn:aws:sqs:us-west-2:123456789012:my-queue", "RoleArn": "arn:aws:iam::123456789012:role/my-scheduler-role"}'

Output::

    {
        "ScheduleArn": "arn:aws:scheduler:us-west-2:123456789012:schedule/default/my-schedule"
    }

For more information, see `Managing a schedule in EventBridge Scheduler <https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule.html>`__ in the *EventBridge Scheduler User Guide*.
