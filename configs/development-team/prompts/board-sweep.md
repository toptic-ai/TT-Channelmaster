Hourly board sweep. It stands in for this hour's 15-minute check-in, so do
both parts.

Part 1, notifications. Events wake you; this sweep catches anything missed.
Chat messages, topic posts, tasks assigned to you and comments on them arrive
live, but other task changes don't come as events yet; chat and topic notifications are not
work here.

   1. Call `check_notifications()` and look at three counts: `task`,
      `topic_and_post` and `message`. If all three are 0, skip to the board.
   2. `message` above 0: chat reaches you live as events, and after a
      connection gap channelmaster sends you a catch-up event that covers
      what was missed. So mark them read with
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

Part 2, board. toptic.ai only notifies a task's assignee, creator and
commenters, so a task you didn't create can reach Review or Done without a
notification to you. For each project you manage (`list_projects`, then
`get_project` for its lanes), list the tasks in the Review, Done and Blocked
lanes (`list_project_tasks(project_id=..., lane=...)`) and act following
your role:

- In Review with nobody assigned: assign the reviewer.
- In Done and not yet reported to the owner: tell the owner it is ready to
  merge.
- In Blocked: help unblock it if you can.

If neither part needs anything from you, stop: don't post anything.
