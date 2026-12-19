**To delete a schedule group**

The following ``delete-schedule-group`` example deletes the specified schedule group and all schedules associated with it. ::

    aws scheduler delete-schedule-group \
        --name my-schedule-group

This command produces no output.

For more information, see `Managing a schedule group in EventBridge Scheduler <https://docs.aws.amazon.com/scheduler/latest/UserGuide/managing-schedule-group.html>`__ in the *EventBridge Scheduler User Guide*.
