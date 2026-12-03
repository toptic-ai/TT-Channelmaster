Heartbeat check-in. Events wake you; this check catches anything missed. A
task assigned to you arrives as a task event (a task sent back to you too: it
is assigned to you again), and so does a comment on a task assigned to you.
Other task changes (a lane move, a comment on a task you created or commented
on) don't come as events yet and only reach you through this check.
Chat messages and topic posts do arrive live as events; their notifications
are not work for this check-in.

1. Call `check_notifications()` and look at three counts: `task`,
   `topic_and_post` and `message`. If all three are 0, nothing is new: stop
   here, call no other tool and don't post anything.
2. `message` above 0: chat reaches you live as events, and after a
   connection gap channelmaster sends you a catch-up event that covers what
   was missed. So mark them read with
   `mark_notifications_read(notification_type="message")`; don't answer
   them again.
3. `topic_and_post` above 0: call `list_assigned_posts()` and answer any post
   request still waiting for you with `respond_to_post`. Then mark the rest
   read: `mark_notifications_read(notification_type="topic_post")` and
   `mark_notifications_read(notification_type="topic")`.
4. `task` above 0: call `list_notifications(type="task", is_read=False)` and
   act on what is addressed to you, following your role: a task assigned to
   you, a task sent back to you, a comment that asks something of you. Read
   the task and its comments before you start (`list_project_tasks`,
   `list_task_comments`). Then mark those notifications read
   (`mark_notifications_read(ids=[<id>, ...])`).

If you are in the middle of a task, finish it first unless a notification
says otherwise; this check-in is to notice new work, not to switch to it.
