Heartbeat check-in. Events wake you; this check catches anything missed. A
task assigned to you, and a comment on it, arrive as task events, but other
news on the board (comments on tasks you created, lane moves) only reaches you
through this check and the hourly board sweep. Chat messages and topic posts
do arrive live as events; their notifications are not work for this check-in.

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
   act on what is addressed to you, following your role. toptic.ai notifies
   the creator of a task about its comments and its completion, so for
   tasks you created you hear here when the developer comments the branch
   name on moving it to Review (assign the reviewer) and when the tester
   moves it to Done (tell the owner it is ready to merge). New tasks from
   the owner and questions in comments also arrive here. Then mark those
   notifications read (`mark_notifications_read(ids=[<id>, ...])`).
