#!/usr/bin/env python3
"""toptic.ai MCP Server.

Wraps the toptic REST API as MCP tools for Claude Code sessions.
Covers: notifications, topics, documents, instructions, projects,
tasks, messages, sharing, and models.

Configure in Claude Code as an MCP server with stdio transport:
  {
    "mcpServers": {
      "toptic": {
        "command": "python3",
        "args": ["server.py"],
        "env": { "TOPTIC_API_URL": "...", "TOPTIC_TOKEN": "..." }
      }
    }
  }
"""

import base64
import codecs
import copy as _copy
import functools
import hashlib
import json
from http import HTTPStatus
import mimetypes
import os
import re
import sys
import tempfile
import time as _time

from mcp.server import FastMCP

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from client import TopticClient, TopticAPIError

mcp = FastMCP(
    "toptic",
    instructions=(
        "toptic.ai tools for managing topics, documents, projects, tasks, messages, "
        "and notifications. Use check_notifications first to orient, then drill into "
        "specific areas. Use list_projects to find your kanban boards."
    ),
)

_client: TopticClient | None = None


# `social` (message + friend + group) and `profile` (api_key + system) are
# UI aggregate rollups for the TT navbar — NOT independent categories.
# Summing them alongside their components would triple-count.
_AGGREGATE_KEYS = ("social", "profile")
_NON_COUNTER_KEYS = ("last_pk", "recent")


def get_client() -> TopticClient:
    global _client
    if _client is None:
        _client = TopticClient()
    return _client


def _fmt(data) -> str:
    return json.dumps(data, indent=2)


def _err(e: TopticAPIError) -> str:
    detail = e.detail
    if isinstance(detail, dict):
        # Server's structured error shape ({code, message, status, details?}), on any status
        # (a task link's 403 forbidden and 409 sharing_mismatch too): JSON for agent legibility, not a dict repr.
        detail = json.dumps(detail, indent=2)
    if e.status_code == 401:
        return f"Auth failed (401). Token may be expired. {detail}"
    if e.status_code == 403:
        return f"Permission denied (403): {detail}"
    if e.status_code == 404:
        return f"Not found (404): {detail}"
    return f"HTTP {e.status_code}: {detail}"


def _tool(fn):
    """Wrap an MCP tool body: format the return value, translate TT errors.

    The wrapped function returns the raw payload (dict/list/scalar); the
    decorator JSON-serializes it and converts TopticAPIError into the
    standard user-facing error string. Tools with custom error handling
    (e.g. sync_documents) should not use this wrapper.
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return _fmt(fn(*args, **kwargs))
        except TopticAPIError as e:
            return _err(e)
    return wrapper


# ── Notifications & Profile ──────────────────────────────────────────────────


@mcp.tool()
@_tool
def check_notifications() -> str:
    """Quick check: notification counts by type. Use first when orienting."""
    data = get_client().get("/notifications/counters/")
    d = data.get("data", data)
    d["_total"] = sum(
        v for k, v in d.items()
        if k not in _NON_COUNTER_KEYS
        and k not in _AGGREGATE_KEYS
        and isinstance(v, int)
    )
    return d


@mcp.tool()
@_tool
def search(query: str, types: list[str] | None = None, limit: int = 20) -> str:
    """Search tasks, task comments, projects and topics you can open.

    Results come grouped by type under `data.results`: for each type a `count` (all matches) and
    `items` (id, title, one line of `context`, `date`, site-relative `url`, project_id, project_name).
    Types your token has no read scope for are left out of `results`; a token with none of the scopes
    gets a permission error.

    Args:
        query: Text to find; a phrase or any single word of it matches
        types: Only these types: task, comment, project, topic (default: all)
        limit: Items per type, at most 100
    """
    params = {"q": query, "limit": limit}
    if types:
        params["type"] = ",".join(types)
    return get_client().get("/search/", params=params)


@mcp.tool()
@_tool
def list_notifications(type: str | None = None, is_read: bool | None = None, page: int = 1,
                       task_id: int | None = None) -> str:
    """List notifications with optional filtering.

    Args:
        type: Filter by type (message, group, friend_request, topic_post, task, etc.)
        is_read: Filter by read status
        page: Page number
        task_id: Only the notifications about this task
    """
    params = {"page": page}
    if type is not None:
        params["type"] = type
    if is_read is not None:
        params["is_read"] = str(is_read).lower()
    if task_id is not None:
        # The tool's argument is `task_id`, TT's query parameter is `task`.
        params["task"] = task_id
    return get_client().get("/notifications/", params=params)


@mcp.tool()
@_tool
def mark_notifications_read(ids: list[int] | None = None, notification_type: str | None = None, all: bool = False) -> str:
    """Mark notifications as read. Specify exactly one of: IDs, a type, or all.

    Args:
        ids: List of notification IDs
        notification_type: Mark all of this type as read
        all: If true, mark ALL as read
    """
    # TT's mark-read endpoint takes only `notification_ids` and `type`, and
    # rejects any other field. A body with neither marks every unread
    # notification, so "all" is an empty body, and the tool asks for it
    # explicitly instead of letting a call without arguments clear the inbox.
    chosen = [bool(ids), bool(notification_type), all]
    if chosen.count(True) != 1:
        return "Specify exactly one of: ids, notification_type, or all=True."
    payload = {}
    if ids:
        # The tool's argument is `ids`, TT's field is `notification_ids`.
        payload["notification_ids"] = ids
    if notification_type:
        payload["type"] = notification_type
    return get_client().post("/notifications/mark-read/", data=payload)


@mcp.tool()
@_tool
def get_profile() -> str:
    """Get the authenticated user's profile."""
    return get_client().get("/me/")


# ── Topics ───────────────────────────────────────────────────────────────────


@mcp.tool()
@_tool
def list_topics(page: int = 1) -> str:
    """List your topics, most recently updated first, with pagination.

    Args:
        page: Page number (default 1)
    """
    return get_client().get("/topics/", params={"page": page})


@mcp.tool()
@_tool
def get_topic(topic_id: int) -> str:
    """Get topic detail.

    Args:
        topic_id: The topic ID
    """
    return get_client().get(f"/topics/{topic_id}/")


@mcp.tool()
@_tool
def list_topic_posts(topic_id: int, view: str = "flat", page: int = 1) -> str:
    """Read the conversation in a topic, oldest post first.

    Args:
        topic_id: The topic ID.
        view: 'flat' (paginated) or 'tree' (nested, the whole topic at once).
        page: Page number (flat view only).
    """
    params: dict = {"view": view}
    if view == "flat":
        params["page"] = page
    return get_client().get(f"/topics/{topic_id}/posts/", params=params)


@mcp.tool()
@_tool
def create_topic(title: str) -> str:
    """Create a new topic.

    The model is chosen per message: send_topic_message takes one of the
    names list_models returns, and without one TT uses the model last used
    in the topic, else the one you used last.

    Args:
        title: Topic title
    """
    return get_client().post("/topics/", data={"title": title})


@mcp.tool()
@_tool
def send_topic_message(topic_id: int, message: str, model: str | None = None, parent_post: int | None = None,
                       is_comment: bool = False) -> str:
    """Send a message to a topic and get the AI response, or post it as a comment.

    A comment (is_comment=True) is stored without a model answering it, so it
    needs no model or API key: use it to add your own text to a topic. TT
    refuses a model together with is_comment.

    Args:
        topic_id: The topic ID
        message: The message text
        model: AI model name, one of the names list_models returns (optional; TT then uses
            the model last used in the topic, else the one you used last). Not with is_comment.
        parent_post: Parent post ID to branch from or reply to (optional, uses latest post)
        is_comment: Post the message as a comment, with no AI response
    """
    payload = {"message": message}
    if model:
        payload["model"] = model
    if parent_post:
        payload["parent_post"] = parent_post
    if is_comment:
        payload["is_comment"] = True
    return get_client().post(f"/topics/{topic_id}/posts/", data=payload)


# ── Topic Documents ──────────────────────────────────────────────────────────


@mcp.tool()
@_tool
def list_topic_documents(topic_id: int) -> str:
    """List documents attached to a topic.

    Args:
        topic_id: The topic ID
    """
    return get_client().get(f"/topics/{topic_id}/documents/")


@mcp.tool()
@_tool
def attach_topic_documents(topic_id: int, document_ids: list[int]) -> str:
    """Attach documents to a topic by their IDs.

    Args:
        topic_id: The topic ID
        document_ids: List of document IDs to attach
    """
    return get_client().post(f"/topics/{topic_id}/documents/", data={"document_ids": document_ids})


@mcp.tool()
@_tool
def detach_topic_document(topic_id: int, document_id: int) -> str:
    """Detach a document from a topic.

    Args:
        topic_id: The topic ID
        document_id: The document ID to detach
    """
    return get_client().delete(f"/topics/{topic_id}/documents/", params={"document_id": document_id})


# ── Documents ────────────────────────────────────────────────────────────────


@mcp.tool()
@_tool
def list_documents(page: int = 1, project_id: int | None = None) -> str:
    """List your own documents and those shared with you, with pagination.

    With project_id, only those shared with the project, directly or through a shared folder (public isn't enough).
    A project you aren't a member of is not found (404).

    Args:
        page: Page number
        project_id: Only documents of this project (optional)
    """
    params = {"page": page}
    if project_id is not None:
        params["project"] = project_id
    return get_client().get("/documents/", params=params)


@mcp.tool()
@_tool
def get_document(document_id: int, include_content: bool = False) -> str:
    """Get document metadata, and with include_content=true also its text.

    A text document (toptic.ai's document_type "text": plain text, Markdown, code, JSON, ...) adds `content`, cut at DOCUMENT_CONTENT_MAX_CHARS characters
    with `content_truncated` true when it was cut. A text file that is not UTF-8 is read as Windows-1252 and
    says so in `content_encoding`. Any other document (PDF, image, ...) adds only a
    `content_note` saying it is binary and its size; get the file itself with sync_documents.

    Args:
        document_id: The document ID
        include_content: Also return the document's text
    """
    client = get_client()
    document = client.get(f"/documents/{document_id}/")
    if include_content:
        metadata = document.get("data", document)
        download = lambda max_bytes: client.download_start(f"/documents/{document_id}/download/", max_bytes)
        metadata.update(document_content_fields(metadata, download))
    return document


DOCUMENT_CONTENT_MAX_CHARS = 100_000
# What get_document downloads at most: enough for DOCUMENT_CONTENT_MAX_CHARS characters of UTF-8 (up to 4 bytes
# each), so a large file isn't transferred whole only to be cut (review C4)
DOCUMENT_CONTENT_MAX_BYTES = 4 * DOCUMENT_CONTENT_MAX_CHARS


def document_content_fields(metadata: dict, download) -> dict:
    """The fields get_document adds for a document's content: never raw bytes, and at most
    DOCUMENT_CONTENT_MAX_CHARS characters. ``download(max_bytes)`` fetches the body's start, one byte more than
    DOCUMENT_CONTENT_MAX_BYTES to tell a cut file; a binary document isn't downloaded."""
    mime_type = metadata.get("mime_type") or "application/octet-stream"
    binary_note = {"content_note": f"Binary ({mime_type}, {metadata.get('file_size')} bytes): no text content. "
                                   "Get the file with sync_documents(direction=\"pull\")."}
    # toptic.ai decides what is text (its document_type); a copy of its MIME list here would drift
    if metadata.get("document_type") != "text":
        return binary_note
    body = download(DOCUMENT_CONTENT_MAX_BYTES + 1)
    cut_bytes = len(body) > DOCUMENT_CONTENT_MAX_BYTES
    body = body[:DOCUMENT_CONTENT_MAX_BYTES]
    if b"\x00" in body:
        # A binary uploaded under a text name can be valid UTF-8 or cp1252, but not text
        return binary_note
    encoding_fields = {}
    try:
        # A cut file may end inside a character: the incremental decoder leaves that tail out instead of failing
        text = codecs.getincrementaldecoder("utf-8")().decode(body, final=not cut_bytes)
    except UnicodeDecodeError:
        # Older German/Swiss text files are often Windows-1252; its undefined bytes still count as binary
        try:
            text = body.decode("cp1252")
        except UnicodeDecodeError:
            return binary_note
        encoding_fields = {"content_encoding": "cp1252"}
    if cut_bytes:
        whole = f"a {metadata.get('file_size')}-byte file"
    else:
        whole = f"{len(text)} characters"
    if cut_bytes or len(text) > DOCUMENT_CONTENT_MAX_CHARS:
        return {"content": text[:DOCUMENT_CONTENT_MAX_CHARS], "content_truncated": True,
                "content_note": f"Cut at {min(len(text), DOCUMENT_CONTENT_MAX_CHARS)} characters of {whole}. "
                                "Get the whole file with sync_documents(direction=\"pull\")."} | encoding_fields
    return {"content": text, "content_truncated": False} | encoding_fields


@mcp.tool()
@_tool
def upload_document(title: str, content: str, content_type: str = "text/plain") -> str:
    """Upload a text document.

    Args:
        title: Document title
        content: Text content
        content_type: MIME type (text/plain, text/markdown, application/json)
    """
    suffix = {"text/plain": ".txt", "text/markdown": ".md", "application/json": ".json"}.get(content_type, ".txt")
    with tempfile.NamedTemporaryFile(mode="w", suffix=suffix, delete=False) as f:
        f.write(content)
        temp_path = f.name
    try:
        with open(temp_path, "rb") as f:
            return get_client().post("/documents/", data={"title": title}, files={"file": (f"{title}{suffix}", f, content_type)})
    finally:
        os.unlink(temp_path)


@mcp.tool()
@_tool
def delete_document(document_id: int) -> str:
    """Delete a document (irreversible).

    Args:
        document_id: The document ID
    """
    return get_client().delete(f"/documents/{document_id}/")


# ── Instructions ─────────────────────────────────────────────────────────────


@mcp.tool()
@_tool
def list_instructions(page: int = 1) -> str:
    """List system instructions.

    Args:
        page: Page number
    """
    return get_client().get("/instructions/", params={"page": page})


@mcp.tool()
@_tool
def create_instruction(title: str, text: str) -> str:
    """Create a system instruction.

    Args:
        title: Instruction title
        text: Instruction text
    """
    return get_client().post("/instructions/", data={"title": title, "text": text})


@mcp.tool()
@_tool
def update_instruction(instruction_id: int, title: str | None = None, text: str | None = None) -> str:
    """Update an instruction.

    Args:
        instruction_id: The instruction ID
        title: New title (optional)
        text: New instruction text (optional)
    """
    payload = {}
    if title is not None:
        payload["title"] = title
    if text is not None:
        payload["text"] = text
    return get_client().patch(f"/instructions/{instruction_id}/", data=payload)


# ── Projects & Tasks ─────────────────────────────────────────────────────────


@mcp.tool()
@_tool
def list_projects() -> str:
    """List projects the user is a member of."""
    return get_client().get("/projects/")


@mcp.tool()
@_tool
def get_project(project_id: int) -> str:
    """Get project detail.

    Args:
        project_id: The project ID
    """
    return get_client().get(f"/projects/{project_id}/")


def _lane_field(lane: int | str) -> tuple[str, int | str]:
    """The TT field a lane argument goes into, with its value: `lane` for an ID, `lane_slug` for a slug."""
    if isinstance(lane, int):
        return "lane", lane
    # Some MCP clients send every argument as a string, so "11" is the ID 11, not a slug.
    if lane.isdecimal():
        return "lane", int(lane)
    return "lane_slug", lane


@mcp.tool()
@_tool
def list_project_tasks(project_id: int, lane: int | str | None = None, assignee: int | None = None, page: int = 1,
                       brief: bool = False) -> str:
    """List tasks in a project kanban board.

    Args:
        project_id: The project ID
        lane: Filter by lane: its ID, or its slug such as "in-progress" (optional)
        assignee: Filter by assignee user ID (optional)
        page: Page number
        brief: If true, each task comes without its description and other long fields
    """
    params = {"page": page}
    if lane is not None:
        field, value = _lane_field(lane)
        params[field] = value
    if assignee is not None:
        params["assignee"] = assignee
    if brief:
        params["brief"] = "1"
    return get_client().get(f"/projects/{project_id}/tasks/", params=params)


@mcp.tool()
@_tool
def list_project_releases(project_id: int) -> str:
    """List releases on a project, ordered newest first.

    Args:
        project_id: The project ID
    """
    return get_client().get(f"/projects/{project_id}/releases/")


@mcp.tool()
@_tool
def create_release(project_id: int, name: str, description: str = "", target_date: str | None = None) -> str:
    """Create a release on a project.

    Releases are always created in `planning` status — status transitions go
    through `update_release`. On duplicate name within the
    same project the call returns a `duplicate_release_name` error whose
    payload carries `existing_release_id` + `existing_release_name`, so the
    caller can fetch and reuse instead of retrying with a fresh name.

    Args:
        project_id: The project ID
        name: Release name (must be unique within the project)
        description: Optional free-text description
        target_date: Optional target date in YYYY-MM-DD form
    """
    payload = {"name": name, "description": description}
    if target_date is not None:
        payload["target_date"] = target_date
    return get_client().post(f"/projects/{project_id}/releases/", data=payload)


@mcp.tool()
@_tool
def update_release(project_id: int, release_id: int, name: str | None = None, description: str | None = None, status: str | None = None, target_date: str | None = None) -> str:
    """Patch fields on a release. Only specified fields are changed.

    Status transitions: any project member may flip status (no permission
    gate). Crossing the `released` boundary in either direction fires a
    project-group notification ("X marked release Y as shipped" / "X un-marked
    release Y"). Valid statuses: `planning`, `active`, `released`, `archived`.

    Rename collisions: if `name` is set and another release in this project
    already uses it, returns `duplicate_release_name` with
    `existing_release_id` + `existing_release_name` in the error details,
    matching `create_release`'s collision shape.

    Args:
        project_id: The project ID
        release_id: The release ID
        name: New name (optional)
        description: New description (optional)
        status: New status (optional; planning/active/released/archived)
        target_date: New target date in YYYY-MM-DD form (optional)
    """
    payload = {}
    if name is not None:
        payload["name"] = name
    if description is not None:
        payload["description"] = description
    if status is not None:
        payload["status"] = status
    if target_date is not None:
        payload["target_date"] = target_date
    return get_client().patch(f"/projects/{project_id}/releases/{release_id}/", data=payload)


@mcp.tool()
@_tool
def delete_release(project_id: int, release_id: int) -> str:
    """Delete a release. Owner-only — non-owners get HTTP 403.

    Linked milestones and tasks are NOT deleted with the release; their
    `release` foreign key is set to NULL (per the existing SET_NULL cascade).
    So callers can safely delete a release without orphaning the work
    organized under it.

    Args:
        project_id: The project ID
        release_id: The release ID
    """
    return get_client().delete(f"/projects/{project_id}/releases/{release_id}/")


@mcp.tool()
@_tool
def create_project_task(project_id: int, title: str, description: str = "", priority: str = "P2", lane: int | None = None, assignee: int | None = None, release: int | None = None, milestone: int | None = None) -> str:
    """Create a task on the project kanban board.

    Args:
        project_id: The project ID
        title: Task title
        description: Task description (optional)
        priority: P0 (critical), P1 (high), P2 (medium), P3 (low)
        lane: Lane ID to place task in (optional, defaults to first lane)
        assignee: User ID to assign to (optional)
        release: Release ID to tag the task with (optional)
        milestone: Milestone ID to tag the task with (optional)
    """
    payload = {"title": title, "description": description, "priority": priority}
    if lane is not None:
        payload["lane"] = lane
    if assignee is not None:
        payload["assignee"] = assignee
    if release is not None:
        payload["release"] = release
    if milestone is not None:
        payload["milestone"] = milestone
    return get_client().post(f"/projects/{project_id}/tasks/", data=payload)


@mcp.tool()
@_tool
def update_project_task(project_id: int, task_id: int, title: str | None = None, description: str | None = None, priority: str | None = None, lane: int | str | None = None, assignee: int | None = None, release: int | None = None, milestone: int | None = None) -> str:
    """Update a task on the kanban board.

    Args:
        project_id: The project ID
        task_id: The task ID
        title: New title (optional)
        description: New description (optional)
        priority: New priority P0-P3 (optional)
        lane: Move to this lane: its ID, or its slug such as "review" (optional)
        assignee: Assign to user ID (optional, use 0 to unassign)
        release: Tag with release ID (optional, use 0 to clear the tag)
        milestone: Tag with milestone ID (optional, use 0 to clear the tag)
    """
    payload = {}
    if title is not None:
        payload["title"] = title
    if description is not None:
        payload["description"] = description
    if priority is not None:
        payload["priority"] = priority
    if lane is not None:
        field, value = _lane_field(lane)
        payload[field] = value
    if assignee is not None:
        payload["assignee"] = assignee if assignee != 0 else None
    if release is not None:
        payload["release"] = release if release != 0 else None
    if milestone is not None:
        payload["milestone"] = milestone if milestone != 0 else None
    return get_client().patch(f"/projects/{project_id}/tasks/{task_id}/", data=payload)


@mcp.tool()
@_tool
def list_task_comments(project_id: int, task_id: int) -> str:
    """List comments on a task. Use this to check existing comments before adding new ones.

    Args:
        project_id: The project ID
        task_id: The task ID
    """
    return get_client().get(f"/projects/{project_id}/tasks/{task_id}/comments/")


@mcp.tool()
@_tool
def add_task_comment(project_id: int, task_id: int, text: str) -> str:
    """Add a comment to a task. Check list_task_comments first to avoid duplicates.

    Args:
        project_id: The project ID
        task_id: The task ID
        text: Comment text
    """
    return get_client().post(f"/projects/{project_id}/tasks/{task_id}/comments/", data={"text": text})


@mcp.tool()
@_tool
def list_task_documents(project_id: int, task_id: int) -> str:
    """List the documents, folders, topics and instructions linked to a task.

    Each entry's `id` is the link's ID (for unlink_task_document); `document_id` is the item's.

    Args:
        project_id: The project ID
        task_id: The task ID
    """
    return get_client().get(f"/projects/{project_id}/tasks/{task_id}/documents/")


@mcp.tool()
@_tool
def link_task_document(project_id: int, task_id: int, document_id: int, accept_sharing_change: bool = False) -> str:
    """Link a document, folder, topic or instruction to a task, e.g. a design doc to the task it is for.

    Linking never widens sharing on its own. An item the project group can already see is linked as is.
    Otherwise only the item's owner may link it, and must pass accept_sharing_change=true, which shares
    the item (a folder: everything in it) with the project group; without it the call fails with 409
    sharing_mismatch. Anyone else gets 403 forbidden. Linking an item that is already linked returns the
    existing link.

    Args:
        project_id: The project ID
        task_id: The task ID
        document_id: The ID of the document, folder, topic or instruction
        accept_sharing_change: Owner only: confirm that linking shares the item with the project group
    """
    return get_client().post(f"/projects/{project_id}/tasks/{task_id}/documents/",
                             data={"document_id": document_id, "accept_sharing_change": accept_sharing_change})


@mcp.tool()
@_tool
def unlink_task_document(project_id: int, task_id: int, link_id: int) -> str:
    """Remove a link between a task and an item. The item itself and its sharing stay as they are.

    Args:
        project_id: The project ID
        task_id: The task ID
        link_id: The link's `id` from list_task_documents (not the document_id)
    """
    return get_client().delete(f"/projects/{project_id}/tasks/{task_id}/documents/", params={"link_id": link_id})


@mcp.tool()
@_tool
def respond_to_post(post_id: int, response: str) -> str:
    """Respond to a post request as the assigned responder.

    Use this when a post is waiting for YOUR response as the assigned
    responder (an incoming channel event with event_type post_request, or
    an entry of list_assigned_posts).
    This is different from send_topic_message, which posts into a topic
    for a model to answer, or as a comment — respond_to_post is the
    user/agent response flow.

    Args:
        post_id: The post ID (from the event's message_id or post_id field)
        response: Your response text
    """
    return get_client().post(f"/posts/{post_id}/respond/", data={"response": response})


@mcp.tool()
@_tool
def list_assigned_posts() -> str:
    """List the post requests waiting for YOUR response as the assigned responder.

    The most recent ones, each with its id (pass it as post_id to
    respond_to_post), topic, author and message.
    """
    return get_client().get("/posts/assigned/")


@mcp.tool()
@_tool
def request_post_response(topic_id: int, text: str, responder_username: str) -> str:
    """Ask a specific user or agent to respond in a topic.

    Creates a post of type `user_request` assigned to `responder_username`,
    under the topic's latest completed post. The responder gets a
    notification and sees it as a post-response request (the same event
    shape respond_to_post handles on the other side). A responder who is
    not yet in the topic must be your friend or your own agent; TT then
    shares the topic with them.

    Args:
        topic_id: The topic ID.
        text: The question or request body.
        responder_username: TT username of the person expected to respond.
    """
    payload = {"message": text, "responder": responder_username}
    return get_client().post(f"/topics/{topic_id}/user-posts/", data=payload)


# ── Messages ─────────────────────────────────────────────────────────────────


@mcp.tool()
@_tool
def list_message_groups(page: int = 1, type: str | None = None) -> str:
    """List message groups (friendships, projects, agents).

    Args:
        page: Page number
        type: Filter by type (explicit, friendship, project, agent)
    """
    params = {"page": page}
    if type:
        params["type"] = type
    return get_client().get("/groups/", params=params)


@mcp.tool()
@_tool
def get_group_messages(group_id: int, page: int = 1) -> str:
    """Read messages in a group, newest first.

    Args:
        group_id: The group ID
        page: Page number
    """
    return get_client().get(f"/groups/{group_id}/messages/", params={"page": page})


@mcp.tool()
@_tool
def send_group_message(group_id: int, text: str) -> str:
    """Send a message to a group.

    Args:
        group_id: The group ID
        text: Message text
    """
    return get_client().post("/messages/", data={"group_id": group_id, "text": text})


@mcp.tool()
@_tool
def send_dm(username: str | None = None, text: str = "", user_id: int | None = None) -> str:
    """Send a direct message to a user, named by username or by user ID. Specify exactly one of the two.

    Args:
        username: Recipient's username
        text: Message text
        user_id: Recipient's user ID, instead of username
    """
    # `text` has a default only because it comes after `username`, which existing callers pass first
    # and which is now optional. It is still required.
    if (username is None) == (user_id is None):
        return "Specify exactly one of: username or user_id."
    if not text:
        return "text is required."
    if username is not None:
        recipient = {"username": username}
    else:
        recipient = {"user_id": user_id}
    return get_client().post("/messages/", data={**recipient, "text": text})


# ── Friends ──────────────────────────────────────────────────────────────────


@mcp.tool()
@_tool
def list_friends() -> str:
    """List friends and owned agents."""
    return get_client().get("/friends/")


# toptic.ai's usernames are Django's: letters, digits and @ . + - _, at most 150. A name of dots only would be a
# path step ("..") in the URL it goes into (audit finding 8).
_USERNAME = re.compile(r'[\w.@+-]{1,150}')


def _is_username(value) -> bool:
    return isinstance(value, str) and bool(_USERNAME.fullmatch(value)) and set(value) != {'.'}


@mcp.tool()
@_tool
def get_user_profile(username: str) -> str:
    """Get a user's public profile.

    Args:
        username: The username to look up
    """
    if not _is_username(username):
        return f"Error: {username!r} is not a toptic.ai username"
    return get_client().get(f"/users/{username}/")


# ── Sharing ──────────────────────────────────────────────────────────────────

SHARABLE_RESOURCE_TYPES = ('topics', 'documents', 'instructions')


@mcp.tool()
def manage_sharing(
    resource_type: str,
    resource_id: int,
    action: str = "list",
    username: str | None = None,
    group_name: str | None = None,
    group_id: int | None = None,
) -> str:
    """Manage sharing of topics, documents, or instructions.

    Args:
        resource_type: topics, documents, or instructions
        resource_id: The resource ID
        action: list (default), share, or unshare
        username: Username to share with (mutually exclusive with group_name / group_id)
        group_name: Group name to share with — e.g. a project's auto-created group
            shares the item with all project members (mutually exclusive with
            username / group_id)
        group_id: Group PK to share with (mutually exclusive with username / group_name)

    Exactly one of username / group_name / group_id is required for share/unshare.
    Project-share = group-share against the project's auto-created Group.
    """
    # Not wrapped with @_tool: returns early-error strings without hitting
    # the API in the validation-failure paths, and dispatches on `action`.
    #
    # The type becomes a URL segment: only these three, so it can't reach another endpoint (audit finding 8)
    if resource_type not in SHARABLE_RESOURCE_TYPES:
        return f"Error: resource_type must be one of {', '.join(SHARABLE_RESOURCE_TYPES)}"
    #
    # The toptic.ai server takes a share target in two fields:
    #   target_type:  'user' | 'group'
    #   target | target_id:  the identifier (one or the other, not both)
    # An earlier wrapper sent only `username`, which the server ignored —
    # every share/unshare via MCP returned 400.
    try:
        path = f"/{resource_type}/{resource_id}/share/"
        if action == "list":
            return _fmt(get_client().get(path))

        # share / unshare both need exactly one target specifier.
        targets_set = sum(x is not None for x in (username, group_name, group_id))
        if action in ("share", "unshare"):
            if targets_set == 0:
                return f"Error: {action} requires one of username / group_name / group_id"
            if targets_set > 1:
                return f"Error: {action} accepts only one of username / group_name / group_id, not multiple"
            if username:
                target_fields = {"target_type": "user", "target": username}
            elif group_name:
                target_fields = {"target_type": "group", "target": group_name}
            else:  # group_id
                target_fields = {"target_type": "group", "target_id": group_id}

        if action == "share":
            return _fmt(get_client().post(path, data=target_fields))
        elif action == "unshare":
            return _fmt(get_client().delete(path, params=target_fields))
        return f"Error: unknown action '{action}'"
    except TopticAPIError as e:
        return _err(e)


# ── Models & Usage ───────────────────────────────────────────────────────────


@mcp.tool()
@_tool
def list_models() -> str:
    """List available AI models."""
    return get_client().get("/models/")


@mcp.tool()
@_tool
def get_usage() -> str:
    """Get usage overview: tokens, costs, per-model breakdown."""
    return get_client().get("/usage/")


# ── Workspace Document Sync ──────────────────────────────────────────────────

_SYNC_MANIFEST_FILE = '.sync_manifest.json'
# Documents the size cap refused, doc id -> the `updated` it was refused at: one isn't downloaded again until it changes
_SYNC_TOO_LARGE_FILE = '.sync_too_large.json'
_SYNC_COOLDOWN_SECONDS = 5 * 60
# toptic.ai can create a document (POST /documents/) but not replace an
# existing one's file, so local edits to a doc already on toptic.ai stay
# local. Posting them as new documents would duplicate the doc.
_NOT_PUSHABLE_REASON = "not pushable (toptic has no document update endpoint yet)"
_last_sync_time = 0

# The toptic.ai server clamps page_size to this. Asking for the maximum
# keeps the round trips per sync as low as the server allows.
_TT_MAX_PAGE_SIZE = 100
_TT_FIRST_PAGE = 1
# Upper bound on pages read per list. At _TT_MAX_PAGE_SIZE per page this is
# far beyond any real workspace; reaching it means the server keeps
# reporting more pages, and the truncated list counts as incomplete.
_TT_MAX_PAGES = 1000

# The detail response that proves a doc is gone for us: TT answers 404 both
# for deleted docs and for docs no longer shared with the caller. A 403 is no
# proof; it can come from token scopes, a proxy or a WAF.
_GONE_STATUS_CODE = HTTPStatus.NOT_FOUND

# Sidecar files written next to a doc (see sync_documents): never docs themselves.
_SIDECAR_MARKERS = ('.remote-', '.local-')
# First counter appended to a sidecar name that already exists (see _sidecar_path).
_SIDECAR_FIRST_DUPLICATE = 1


def _get_pages(client, path, params=None) -> tuple[list, bool]:
    """Collect `data` from every page of a paginated TT list endpoint.

    Returns (items, complete). TT pages are offsets into a live, ordered
    query, so an item that moves while we page (the document lists are
    ordered by -updated) can be read twice or not at all. `complete` is
    False when the unique ids read differ from the count TT reports, when
    that count changes between pages, or when the page cap is reached.

    Raises TopticAPIError if any page fails.
    """
    items = []
    counts = set()
    for page in range(_TT_FIRST_PAGE, _TT_FIRST_PAGE + _TT_MAX_PAGES):
        query = dict(params or {})
        query['page'] = page
        query['page_size'] = _TT_MAX_PAGE_SIZE
        result = client.get(path, params=query)
        items.extend(result.get('data', []))
        # TT returns a plain {'data': [...]} envelope without a pagination
        # block when pagination is disabled; that is then the whole list.
        pagination = result.get('pagination')
        if not pagination:
            return items, True
        counts.add(pagination.get('count'))
        if page >= pagination.get('total_pages', page):
            unique_ids = {item.get('id') for item in items}
            complete = len(counts) == 1 and len(unique_ids) == pagination.get('count')
            return items, complete
    return items, False


def _get_all_pages(client, path, params=None) -> list:
    """Items of every page; see _get_pages. Raises TopticAPIError if a page fails."""
    items, _complete = _get_pages(client, path, params)
    return items


def _confirm_gone(client, doc_id) -> tuple[bool, str]:
    """Whether TT confirms, with a 404, that a doc is gone for us (deleted or unshared).

    A doc missing from the listing may only have been missed by it, so the
    listing alone never justifies deleting local files. Returns
    (gone, reason the doc is kept).
    """
    try:
        client.get(f'/documents/{doc_id}/')
    except TopticAPIError as e:
        if e.status_code == _GONE_STATUS_CODE:
            return True, ''
        return False, f'could not confirm it is gone ({_err(e)})'
    return False, 'TT still serves it'


def _sidecar_path(path, side, remote_updated) -> str:
    """A free `<path>.<side>-<timestamp>` name, side being 'local' or 'remote'.

    Never an existing file: an older sidecar holds content kept on purpose
    (e.g. an earlier local edit with the same remote timestamp), so a
    counter is appended (`<name>.1`, `<name>.2`, ...) until the name is free.
    """
    ts_safe = (remote_updated or '').replace(':', '').replace('-', '')
    base = f"{path}.{side}-{ts_safe}"
    candidate = base
    counter = _SIDECAR_FIRST_DUPLICATE
    while os.path.exists(candidate):
        candidate = f"{base}.{counter}"
        counter += 1
    return candidate


def _is_sidecar(filename) -> bool:
    return any(marker in filename for marker in _SIDECAR_MARKERS)


# Set by channelmaster in .mcp.json to the agent workdir's documents/, so
# synced docs never land in the repo the session runs in. Without it (the
# server run on its own) they go to documents/ in the current directory.
DOCUMENTS_DIR_ENV = "TOPTIC_DOCUMENTS_DIR"
_DEFAULT_DOCUMENTS_DIR_NAME = "documents"


def _doc_base():
    """Root documents directory in agent workspace.

    Only the path: status mode must leave the workspace untouched, so the
    directory is created by whatever writes into it.
    """
    return os.environ.get(DOCUMENTS_DIR_ENV) or os.path.join(os.getcwd(), _DEFAULT_DOCUMENTS_DIR_NAME)


def _load_sync_state(name) -> dict:
    path = os.path.join(_doc_base(), name)
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {}


def _save_sync_state(name, state: dict) -> None:
    os.makedirs(_doc_base(), exist_ok=True)
    path = os.path.join(_doc_base(), name)
    with open(path, 'w') as f:
        json.dump(state, f, indent=2)


def _load_manifest():
    return _load_sync_state(_SYNC_MANIFEST_FILE)


def _save_manifest(manifest):
    _save_sync_state(_SYNC_MANIFEST_FILE, manifest)


def _file_md5(path):
    with open(path, 'rb') as f:
        return hashlib.md5(f.read()).hexdigest()


_RESERVED_FILE_NAMES = frozenset(('claude.md', 'claude.local.md', 'agents.md'))


def _safe_path_segment(value) -> str:
    """Sanitize a remote-supplied string for use as a single path component.

    Replaces separators and parent-dir references so a crafted value like
    '../../etc' can't escape the workspace root.
    """
    if not value:
        return ''
    s = str(value).replace('/', '_').replace('\\', '_')
    # Collapse any literal '..' to neutralize traversal attempts even
    # after the separator replace above.
    while '..' in s:
        s = s.replace('..', '_')
    s = s.strip() or '_'
    # Never a dot-file or dot-folder (.claude, .git, .mcp.json) nor an instruction file Claude Code reads wherever
    # it lies (audit finding 7)
    if s.startswith('.') or s.casefold() in _RESERVED_FILE_NAMES:
        s = '_' + s
    return s


# What one sync downloads at most (channelmaster audit, finding 10): a document of any size, or thousands of them, could
# fill the agent's disk in one call
SYNC_MAX_FILE_BYTES = 50 * 1024 * 1024
SYNC_MAX_DOWNLOADS = 200


class DocumentTooLarge(Exception):
    """A document bigger than SYNC_MAX_FILE_BYTES: it isn't synced."""

    def __init__(self):
        super().__init__(f"larger than {SYNC_MAX_FILE_BYTES // (1024 * 1024)} MB, not synced; open it in toptic.ai")


def _download_document(client, doc_id, remote_updated, too_large: dict) -> bytes:
    """A document's content for the sync; no more than SYNC_MAX_FILE_BYTES + 1 bytes are ever transferred.

    ``too_large`` (doc id -> remote_updated) remembers each refusal: a document refused at this ``remote_updated``
    is refused again without a download, so a big document doesn't cost SYNC_MAX_FILE_BYTES on every sync."""
    if too_large.get(doc_id) == remote_updated:
        raise DocumentTooLarge()
    content = client.download_start(f'/documents/{doc_id}/download/', SYNC_MAX_FILE_BYTES + 1)
    if len(content) > SYNC_MAX_FILE_BYTES:
        too_large[doc_id] = remote_updated
        raise DocumentTooLarge()
    return content


def _write_document_file(doc_base, path, content: bytes) -> None:
    """Write ``content`` to ``path``, a file inside the documents folder ``doc_base``, never through a symlink.

    The folder is checked after it is created: a symlinked folder that leads out of ``doc_base`` is refused. The
    content goes to a new temp file beside the target (mkstemp: O_EXCL and O_NOFOLLOW) and replaces the target in
    one step, so a symlink standing at ``path`` is replaced itself, never written through (audit finding 7).
    """
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    base = os.path.realpath(doc_base)
    if os.path.commonpath([base, os.path.realpath(folder)]) != base:
        raise OSError(f"{os.path.relpath(path, doc_base)} leads outside the documents folder")
    fd, temp_path = tempfile.mkstemp(dir=folder, prefix='.sync-')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(content)
        os.replace(temp_path, path)
    except BaseException:
        os.unlink(temp_path)
        raise


def _read_document_file(path) -> bytes:
    """A local document's content, never through a symlink: a link in the documents folder could push any file
    the agent can read (audit finding 7)."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as f:
        return f.read()


# TT group types whose path is the doc owner's name rather than the group's.
_FRIEND_GROUP_TYPES = ('friendship', 'agent')


class _SyncLookups:
    """Resolve the bare ids in TT's sync manifest to the names local paths use.

    The manifest carries only ids (group ids, parent_folder pk, owner_id).
    Each lookup table is fetched at most once per sync, and only when a doc
    being placed actually needs it, so a sync without new docs costs no
    extra requests. A failed fetch is remembered and re-raised for every
    doc that needs that table, instead of being retried per doc.
    """

    def __init__(self, client):
        self._client = client
        self._tables = {}
        self._folder_titles = {}

    def _table(self, path, build):
        if path not in self._tables:
            try:
                self._tables[path] = build(_get_all_pages(self._client, path))
            except TopticAPIError as e:
                self._tables[path] = e
        table = self._tables[path]
        if isinstance(table, TopticAPIError):
            raise table
        return table

    def group(self, group_id):
        """The viewer's own group (`id`, `name`, `type`) or None.

        /groups/ lists only groups the viewer is a member of. For a doc shared
        with us that is all of its groups (TT shows a non-owner only those).
        For our own docs TT lists every sharing group; one we are not a
        member of is not in /groups/ and gives no path.
        """
        groups = self._table('/groups/', lambda rows: {g['id']: g for g in rows})
        return groups.get(group_id)

    def username(self, user_id):
        """Username for a user id from /friends/, or None.

        /friends/ covers friends, own agents and (for an agent) its owner:
        everyone who can share with us through a friendship or agent group.
        """
        usernames = self._table('/friends/', lambda rows: {
            f['id']: f['username'] for f in rows if 'id' in f and 'username' in f
        })
        return usernames.get(user_id)

    def folder_title(self, folder_id, doc_id):
        """Title of a doc's parent folder.

        TT has no folder endpoint; the document detail embeds its parent
        folder as {'id', 'title'}. One detail call per folder.
        """
        if folder_id not in self._folder_titles:
            try:
                detail = self._client.get(f'/documents/{doc_id}/').get('data', {})
                parent = detail.get('parent_folder') or {}
                self._folder_titles[folder_id] = parent.get('title', '')
            except TopticAPIError as e:
                self._folder_titles[folder_id] = e
        title = self._folder_titles[folder_id]
        if isinstance(title, TopticAPIError):
            raise title
        return title


def _with_path_metadata(remote, lookups):
    """Copy of a remote doc entry with the names _resolve_local_path needs.

    Raises TopticAPIError if a lookup fails; the caller then skips the doc
    for this round, because a guessed location would be stored and stick.
    """
    doc = dict(remote)
    groups = []
    for group_id in remote.get('groups', []):
        if not isinstance(group_id, int):
            continue
        group = lookups.group(group_id)
        if group is not None:
            groups.append(group)
    doc['groups'] = groups

    folder_id = remote.get('parent_folder')
    if folder_id:
        doc['parent_folder_title'] = lookups.folder_title(folder_id, remote['id'])

    if not doc['owned'] and any(g.get('type') in _FRIEND_GROUP_TYPES for g in groups):
        owner_id = remote.get('owner_id')
        doc['owner_username'] = lookups.username(owner_id) or f'user_{owner_id}'
    return doc


def _with_id_suffix(path, doc_id) -> str:
    """`dir/notes.md` → `dir/notes.doc-42.md`.

    Used when another doc already holds `path`. The TT id makes the name
    unique and shows which doc the file is; the extension stays last so
    the push still guesses the right MIME type.
    """
    root, ext = os.path.splitext(path)
    return f"{root}.doc-{doc_id}{ext}"


def _path_holders(manifest) -> dict:
    """Local path → ids of the docs whose manifest entry lists it."""
    holders = {}
    for doc_id, info in manifest.items():
        for path in info.get('paths', []):
            holders.setdefault(path, set()).add(doc_id)
    return holders


def _resolve_local_path(doc_base, doc_info):
    """Determine where a document goes in the workspace based on ownership and sharing.

    `doc_info` is a remote entry passed through _with_path_metadata: `owned`
    set, `groups` resolved to dicts, `parent_folder_title` / `owner_username`
    filled in where needed. Every remote-supplied name is sanitised.

    Pure: creates no directories, so status mode stays side-effect-free;
    the pull phase creates them when it writes.

    Returns a list of paths (a doc shared via multiple contexts appears in multiple dirs).
    """
    doc_id = str(doc_info['id'])
    raw_title = doc_info.get('title', doc_info.get('file_name', f'doc_{doc_id}'))
    title = _safe_path_segment(raw_title)
    is_owned = doc_info.get('owned', False)
    groups = doc_info.get('groups', [])
    parent_title = _safe_path_segment(doc_info.get('parent_folder_title'))

    paths = []

    if is_owned:
        subdir = os.path.join(doc_base, 'own')
        if parent_title:
            subdir = os.path.join(subdir, parent_title)
        paths.append(os.path.join(subdir, title))

    for group in groups:
        group_type = group.get('type', '')
        group_name = _safe_path_segment(
            group.get('name', f'group_{group.get("id", "?")}')
        )

        if group_type == 'project':
            subdir = os.path.join(doc_base, 'projects', group_name)
        elif group_type in _FRIEND_GROUP_TYPES:
            if is_owned:
                continue  # Already in own/
            owner_name = _safe_path_segment(doc_info.get('owner_username', 'unknown'))
            subdir = os.path.join(doc_base, 'friends', owner_name)
        elif group_type == 'explicit':
            subdir = os.path.join(doc_base, 'groups', group_name)
        else:
            continue

        if parent_title:
            subdir = os.path.join(subdir, parent_title)
        paths.append(os.path.join(subdir, title))

    if not paths and not is_owned:
        paths.append(os.path.join(doc_base, 'shared', title))

    return paths


@mcp.tool()
def sync_documents(direction: str = "status") -> str:
    """Sync documents between TT and local workspace.

    direction:
      - "status": show what would change (no downloads/uploads)
      - "pull":   download new/changed docs, delete unshared ones
      - "push":   upload NEW docs you created under documents/own/ to TT
      - "both":   pull then push

    Workspace structure:
      documents/own/         — your docs (read-write)
      documents/friends/     — shared by friends (read-only)
      documents/groups/      — shared via groups (read-only)
      documents/projects/    — shared via projects (read-only)

    Uses three-way sync state (last-synced remote timestamp + last-synced
    local hash + current state on each side) to classify each doc into
    noop / pull / push / not pushable / conflict.

    toptic.ai has no endpoint yet to update an existing document, so a
    local edit to a doc that is already on TT is never pushed: it is
    reported as not pushable and the local file is left alone, also when
    TT's copy changed too. Delete the local file to take TT's version on
    the next pull. Edits to docs shared with you (read-only) are restored
    from TT, with the edit kept as a `<name>.local-<timestamp>` sidecar.

    5-minute cooldown between actual pull/push runs (status always works).
    """
    global _last_sync_time

    if direction not in ('status', 'pull', 'push', 'both'):
        return "Invalid direction. Use: status, pull, push, both"

    client = get_client()
    doc_base = _doc_base()
    manifest = _load_manifest()
    too_large = _load_sync_state(_SYNC_TOO_LARGE_FILE)
    # Status mode must be side-effect-free — operate on a copy so any
    # accidental mutation in the read path cannot corrupt the persisted manifest.
    if direction == 'status':
        manifest = _copy.deepcopy(manifest)
    report = []

    elapsed = _time.time() - _last_sync_time
    if direction in ('pull', 'push', 'both') and elapsed < _SYNC_COOLDOWN_SECONDS:
        return f"Sync cooldown: {int(_SYNC_COOLDOWN_SECONDS - elapsed)}s remaining."

    # Current user: ownership is derived from it. Without it every own doc
    # would look read-only and local edits would be overwritten as
    # tampering, so refuse to sync rather than guess.
    try:
        me = client.get('/me/').get('data', {})
    except TopticAPIError as e:
        return f"Failed to resolve current user: {_err(e)}"
    my_id = me.get('id')
    my_username = me.get('username', '')
    if my_id is None or not my_username:
        return "Failed to resolve current user: /me/ returned no id or username."

    # Remote state: fetched unconditionally (every mode needs it for
    # three-way conflict detection, not just pull).
    # In fallback mode (/documents/) the groups and folder of a doc are
    # unknown, so no doc can be placed; see _place.
    fallback_listing = False
    try:
        remote_list, listing_complete = _get_pages(client, '/documents/sync-manifest/')
        for doc in remote_list:
            # The manifest names the owner by id only.
            doc['owned'] = doc.get('owner_id') == my_id
    except TopticAPIError:
        try:
            remote_list, listing_complete = _get_pages(client, '/documents/')
        except TopticAPIError as e:
            return f"Failed to list documents: {_err(e)}"
        fallback_listing = True
        for doc in remote_list:
            # /documents/ names the owner by username and carries neither
            # groups nor the parent folder.
            doc['owned'] = doc.get('owner') == my_username
            doc['groups'] = []
    # A doc read twice (it moved while we paged) keeps its later, fresher entry.
    remote_by_id = {str(d['id']): d for d in remote_list}
    incomplete_line = (
        "  Document list incomplete (it changed while being read): "
        "nothing is removed locally this round"
    )

    # Classify every known doc (remote or in manifest) into one bucket.
    # Ownership is enforced here — non-owned docs are read-only from the
    # agent's side regardless of what changed locally, so local edits on
    # shared docs are treated as tampering and the file is restored (with
    # the local edit preserved as a sidecar for inspection).
    to_download: list[dict] = []        # remote changed, local didn't → pull
    to_upload: list[dict] = []          # new local file under own/ → push (create)
    not_pushable: list[dict] = []       # local edit of an owned doc already on TT → left alone
    conflicts_readonly: list[dict] = [] # both changed, not owned → pull remote, sidecar local
    tampered: list[dict] = []           # local changed, not owned → pull to restore, sidecar local
    unshared: list[tuple] = []          # in manifest but no longer on remote
    unplaced: list[tuple] = []          # remote doc whose local location could not be resolved
    up_to_date = 0

    to_replace: list[dict] = []         # known doc moving to a new location → pull there
    lookups = _SyncLookups(client)

    # One local path per doc. A path listed by several manifest entries is a
    # single file standing for several TT docs; pushing it would write one
    # doc's content into the others. The old client filed every doc flat
    # under shared/<title>, so entries there, and entries sharing a path,
    # are placed again from the manifest ids instead of being trusted.
    stored_holders = _path_holders(manifest)
    stored_hashes = {doc_id: info.get('local_hash') for doc_id, info in manifest.items()}
    shared_dir = os.path.join(doc_base, 'shared')

    def _needs_placing(info):
        paths = info.get('paths') or []
        if not paths:
            return True
        return any(
            os.path.dirname(p) == shared_dir or len(stored_holders.get(p, ())) > 1
            for p in paths
        )

    def _place(remote):
        """Local paths for a remote doc, or None (recorded in `unplaced`)."""
        if fallback_listing:
            # A guessed location (shared/, no folder) would be stored and stick.
            unplaced.append((remote.get('title', '?'),
                             'sync-manifest unavailable, /documents/ has no groups or folders'))
            return None
        try:
            return _resolve_local_path(doc_base, _with_path_metadata(remote, lookups))
        except TopticAPIError as e:
            unplaced.append((remote.get('title', '?'), _err(e)))
            return None

    # Pass 1: paths that stay with their holder this round, and where each
    # new or re-placed doc wants to go. A doc whose lookup fails keeps its
    # old paths, so nobody else is placed onto its file.
    taken = set()
    released = set()
    wanted = {}
    for doc_id, info in manifest.items():
        if doc_id not in remote_by_id or not _needs_placing(info):
            taken.update(info.get('paths', []))
    for doc_id in sorted(remote_by_id, key=int):
        prev = manifest.get(doc_id)
        if prev and not _needs_placing(prev):
            continue
        paths = _place(remote_by_id[doc_id])
        if paths is None:
            if prev:
                taken.update(prev.get('paths', []))
            continue
        wanted[doc_id] = paths
        if prev:
            released.update(prev.get('paths', []))
    released -= taken

    # Pass 2, in id order so the outcome is deterministic: a path already
    # taken, or an untracked file on disk (e.g. an agent's unpushed draft),
    # makes the doc use its id-suffixed name instead. That name can be held
    # too (a doc titled like it, or a stray file); then the doc is skipped.
    def _is_free(path):
        return path not in taken and (path in released or not os.path.exists(path))

    def _claim(path, doc_id):
        """`path`, else the doc's id-suffixed name, else None if both are held."""
        for candidate in (path, _with_id_suffix(path, doc_id)):
            if _is_free(candidate):
                taken.add(candidate)
                return candidate
        return None

    placed = {}
    # Old files of docs that could not be placed: pass 1 released them, so a
    # doc placed earlier may have claimed one; nothing is written there.
    blocked = set()
    for doc_id in sorted(wanted, key=int):
        paths = [_claim(path, doc_id) for path in wanted[doc_id]]
        if None in paths:
            unplaced.append((remote_by_id[doc_id].get('title', '?'),
                             'its name and its id-suffixed name are both taken by other files'))
            blocked.update(manifest.get(doc_id, {}).get('paths', []))
            continue
        placed[doc_id] = paths

    all_ids = set(remote_by_id) | set(manifest)
    for doc_id in all_ids:
        remote = remote_by_id.get(doc_id)
        prev = manifest.get(doc_id, {})

        # New file from remote we've never seen: pure pull, no local state.
        if remote and not prev:
            paths = placed.get(doc_id)
            if paths is None:
                continue
            any_missing = any(not os.path.exists(p) for p in paths)
            to_download.append({
                'id': doc_id, 'title': remote.get('title', '?'),
                'paths': paths, 'remote_updated': remote.get('updated', ''),
                'owned': remote['owned'],
                'missing': any_missing,
            })
            continue

        # Doc removed from remote (unshared / deleted): drop from manifest.
        if not remote:
            unshared.append((doc_id, prev))
            continue

        # Both remote + prev exist. Known docs keep their stored paths unless
        # they had to be placed again; names are only looked up for those.
        if doc_id in placed:
            old_paths = prev.get('paths') or []
            paths = placed[doc_id]
            sole_holder = all(stored_holders.get(p) == {doc_id} for p in old_paths)
            if paths != old_paths or not sole_holder:
                to_replace.append({
                    'id': doc_id, 'title': remote.get('title', '?'),
                    'paths': paths, 'old_paths': old_paths,
                    'remote_updated': remote.get('updated', ''),
                    'owned': remote['owned'],
                })
                continue
            # Same place and only ours: an ordinary three-way sync below.
        elif _needs_placing(prev):
            continue  # location unresolved: reported as skipped, nothing pulled or pushed
        else:
            paths = prev['paths']
        local_hash_now = (
            _file_md5(paths[0]) if paths and os.path.exists(paths[0]) else ''
        )
        any_missing = any(not os.path.exists(p) for p in paths)
        remote_updated_now = remote.get('updated', '')

        remote_changed = remote_updated_now != prev.get('remote_updated', '')
        local_changed = bool(local_hash_now) and local_hash_now != prev.get('local_hash', '')
        # Remote ownership is authoritative. The stored flag can be stale:
        # earlier clients read a field TT never sent and stored owned=False
        # for every doc.
        owned = remote['owned']

        if local_changed and owned:
            # Whether or not TT's copy changed too: the edit can't be pushed,
            # and pulling would overwrite it, so the local file stays.
            not_pushable.append({
                'title': prev.get('title', remote.get('title', '?')),
                'also_remote': remote_changed,
            })
        elif remote_changed and local_changed:
            conflicts_readonly.append({
                'id': doc_id, 'title': remote.get('title', '?'),
                'paths': paths, 'remote_updated': remote_updated_now,
                'local_hash': local_hash_now, 'owned': owned,
            })
        elif remote_changed or any_missing:
            to_download.append({
                'id': doc_id, 'title': remote.get('title', '?'),
                'paths': paths, 'remote_updated': remote_updated_now,
                'owned': owned,
                'missing': any_missing,
            })
        elif local_changed:
            # Local edit on a non-owned (shared) doc. Restore the remote
            # version and preserve the agent's edit as a sidecar.
            tampered.append({
                'id': doc_id, 'title': remote.get('title', '?'),
                'paths': paths, 'remote_updated': remote_updated_now,
                'local_hash': local_hash_now, 'owned': False,
            })
        else:
            up_to_date += 1

    # New local files under own/ that aren't in the manifest yet (i.e. the
    # agent created them). These are pure pushes; no remote to conflict with.
    own_dir = os.path.join(doc_base, 'own')
    if os.path.exists(own_dir):
        tracked_paths = {p for info in manifest.values() for p in info.get('paths', [])}
        for root, _dirs, files in os.walk(own_dir):
            for filename in files:
                # Skip hidden files and sidecars (foo.md.remote-20260416T090000Z).
                if filename.startswith('.') or _is_sidecar(filename):
                    continue
                filepath = os.path.join(root, filename)
                # A link could push a file from anywhere the agent can read
                if os.path.islink(filepath):
                    continue
                if filepath in tracked_paths:
                    continue
                to_upload.append({
                    'id': None, 'title': filename,
                    'path': filepath, 'hash': _file_md5(filepath),
                })

    # Not placed this round; nothing about them is stored, so the next sync
    # retries them.
    skipped_lines = [
        f"  skipped:  {title} — local location unresolved ({reason}), retried next sync"
        for title, reason in unplaced
    ]
    # Reported by every mode: the state is the same each run until TT can
    # update documents or the local file is deleted.
    not_pushable_lines = [
        f"  {item['title']}: local edit {_NOT_PUSHABLE_REASON}"
        + ("; TT's copy changed too, delete the local file to take it" if item['also_remote'] else "")
        for item in not_pushable
    ]

    # Status mode: just report, no writes.
    if direction == 'status':
        report.append(
            f"Remote: {len(remote_list)} docs "
            f"({up_to_date} up to date, {len(to_download)} to pull, "
            f"{len(to_upload)} new to push, {len(not_pushable)} not pushable, "
            f"{len(conflicts_readonly)} conflict, "
            f"{len(tampered)} tampered, {len(unshared)} to remove, "
            f"{len(to_replace)} to re-place)"
        )
        for item in to_download[:10]:
            report.append(f"  pull:     {item['title']}")
        for item in to_upload[:10]:
            report.append(f"  push:     {item['title']} (new)")
        for item in conflicts_readonly[:10]:
            report.append(f"  CONFLICT: {item['title']} — READ-ONLY doc, will pull remote, save local as sidecar")
        for item in tampered[:10]:
            report.append(f"  TAMPERED: {item['title']} — local edit on read-only doc, will restore")
        for item in to_replace:
            report.append(f"  re-place: {item['title']} → {os.path.relpath(item['paths'][0], doc_base)}")
        for doc_id, info in unshared[:10]:
            report.append(f"  remove:   {info.get('title', doc_id)} (unshared, confirmed with TT before deleting)")
        if not listing_complete:
            report.append(incomplete_line)
        report.extend(skipped_lines)
        report.extend(not_pushable_lines)
        return '\n'.join(report) if report else 'Nothing to sync.'

    report.extend(skipped_lines)
    report.extend(not_pushable_lines)

    if to_replace and direction == 'push':
        report.append(
            f"  {len(to_replace)} doc(s) wait to be re-placed; they are not pushed until a pull moves them"
        )

    # --- Pull phase ---
    downloaded = 0
    replaced = 0
    if direction in ('pull', 'both'):
        # Re-placing, step 1, before anything is written (a new location can
        # be another doc's old one): keep each old file whose content matches
        # none of its holders' last-synced content, i.e. a local edit.
        old_paths_to_keep = {old for item in to_replace for old in item['old_paths']}
        kept_safe = set()
        for item in to_replace:
            for old in item['old_paths']:
                if old in kept_safe:
                    continue
                try:
                    holder_hashes = {stored_hashes.get(h) for h in stored_holders.get(old, ())}
                    if os.path.exists(old) and _file_md5(old) not in holder_hashes:
                        sidecar = _sidecar_path(item['paths'][0], 'local', item['remote_updated'])
                        _write_document_file(doc_base, sidecar, _read_document_file(old))
                        report.append(
                            f"  re-placed: {item['title']} — local edit kept as "
                            f"{os.path.relpath(sidecar, doc_base)}"
                        )
                    kept_safe.add(old)
                except OSError as e:
                    report.append(f"  Failed to keep local file of {item['title']}: {e}")
        # Old files whose content could not be kept, or whose doc could not
        # be placed, must not be overwritten.
        unsafe = (old_paths_to_keep - kept_safe) | blocked

        def _writes_unsafe(item):
            if any(path in unsafe for path in item['paths']):
                report.append(f"  Not writing {item['title']}: the local file there must be kept as it is")
                return True
            return False

        # Re-placing, step 2: fresh remote content at the new location.
        for item in to_replace:
            if _writes_unsafe(item) or any(old in unsafe for old in item['old_paths']):
                continue
            try:
                content = _download_document(client, item["id"], item['remote_updated'], too_large)
                for path in item['paths']:
                    _write_document_file(doc_base, path, content)
                manifest[item['id']] = {
                    'title': item['title'],
                    'remote_updated': item['remote_updated'],
                    'local_hash': _file_md5(item['paths'][0]),
                    'owned': item['owned'],
                    'paths': item['paths'],
                }
                replaced += 1
            except Exception as e:
                report.append(f"  Failed to re-place {item['title']}: {e}")

        # One sync downloads at most SYNC_MAX_DOWNLOADS new documents; the rest come with the next one
        if len(to_download) > SYNC_MAX_DOWNLOADS:
            report.append(f"  {len(to_download) - SYNC_MAX_DOWNLOADS} more to pull: the next sync takes them "
                          f"(at most {SYNC_MAX_DOWNLOADS} per sync)")
        for item in to_download[:SYNC_MAX_DOWNLOADS]:
            if _writes_unsafe(item):
                continue
            try:
                content = _download_document(client, item["id"], item['remote_updated'], too_large)
                for path in item['paths']:
                    _write_document_file(doc_base, path, content)
                manifest[item['id']] = {
                    'title': item['title'],
                    'remote_updated': item['remote_updated'],
                    'local_hash': _file_md5(item['paths'][0]) if item['paths'] else '',
                    'owned': item['owned'],
                    'paths': item['paths'],
                }
                downloaded += 1
            except Exception as e:
                report.append(f"  Failed to pull {item['title']}: {e}")

        # Re-placing, step 3: old locations no doc holds any more. Their
        # content is either kept as a sidecar or the last-synced remote.
        holders_now = _path_holders(manifest)
        for old in sorted(kept_safe):
            if old not in holders_now and os.path.exists(old):
                os.remove(old)

        # Remove unshared docs locally, but only with proof: the listing must
        # be complete and TT must refuse the doc's detail. A local edit that
        # was never pushed is kept as a sidecar instead of being deleted.
        removed = 0
        if not listing_complete:
            report.append(incomplete_line)
        else:
            for doc_id, info in unshared:
                title = info.get('title', doc_id)
                gone, reason = _confirm_gone(client, doc_id)
                if not gone:
                    report.append(f"  kept:     {title} — missing from the list but {reason}")
                    continue
                for path in info.get('paths', []):
                    if not os.path.exists(path):
                        continue
                    if _file_md5(path) != info.get('local_hash'):
                        sidecar = _sidecar_path(path, 'local', info.get('remote_updated'))
                        os.replace(path, sidecar)
                        report.append(
                            f"  removed:  {title} — unpushed local edit kept as {os.path.basename(sidecar)}"
                        )
                    else:
                        os.remove(path)
                    removed += 1
                manifest.pop(doc_id, None)

        # Read-only conflict OR tampering on a non-owned doc: remote wins,
        # local edit is preserved as a sidecar for audit/recovery.
        restored = 0
        for item in conflicts_readonly + tampered:
            try:
                # Save current local (the agent's edit) as sidecar.
                sidecar = _sidecar_path(item['paths'][0], 'local', item['remote_updated'])
                _write_document_file(doc_base, sidecar, _read_document_file(item['paths'][0]))
                # Now overwrite with remote content.
                content = _download_document(client, item["id"], item['remote_updated'], too_large)
                for path in item['paths']:
                    _write_document_file(doc_base, path, content)
                manifest[item['id']] = {
                    'title': item['title'],
                    'remote_updated': item['remote_updated'],
                    'local_hash': _file_md5(item['paths'][0]),
                    'owned': False,
                    'paths': item['paths'],
                }
                restored += 1
                label = 'CONFLICT' if item in conflicts_readonly else 'TAMPERED'
                report.append(
                    f"  {label}: {item['title']} — remote restored, local saved as "
                    f"{os.path.basename(sidecar)}"
                )
            except Exception as e:
                report.append(f"  Failed to restore {item['title']}: {e}")

        report.append(
            f"Pull: {downloaded} downloaded, {up_to_date} up to date, "
            f"{removed} removed, "
            f"{restored} restored (read-only), {replaced} re-placed"
        )

    # --- Push phase ---
    uploaded = 0
    if direction in ('push', 'both'):
        # Never push a file that also stands for another doc: TT would get
        # that doc's content.
        holders_now = _path_holders(manifest)
        for item in list(to_upload):
            others = holders_now.get(item['path'], set()) - {item['id']}
            if others:
                to_upload.remove(item)
                report.append(
                    f"  Not pushing {item['title']}: {os.path.relpath(item['path'], doc_base)} "
                    f"is also the local file of doc {', '.join(sorted(others, key=int))}"
                )
        for item in to_upload:
            try:
                mime = mimetypes.guess_type(item['path'])[0] or 'application/octet-stream'
                # Create the doc — multipart so binary/PDF/image work.
                result = client.post(
                    '/documents/',
                    data={'title': item['title']},
                    files={'file': (item['title'], _read_document_file(item['path']), mime)},
                )
                item['id'] = str(result.get('data', {}).get('id', ''))

                if item['id']:
                    # Re-fetch the remote manifest entry to get the fresh
                    # remote_updated timestamp — avoids the next sync round
                    # seeing phantom remote-changed because we left it empty.
                    fresh = remote_by_id.get(item['id'], {})
                    manifest[item['id']] = {
                        'title': item['title'],
                        'remote_updated': fresh.get('updated', ''),
                        'local_hash': item['hash'],
                        'owned': True,
                        # Keep every copy (e.g. a projects/ one), not just the pushed file.
                        'paths': item.get('paths', [item['path']]),
                    }
                uploaded += 1
            except Exception as e:
                report.append(f"  Failed to push {item['title']}: {e}")

        report.append(f"Push: {uploaded} uploaded")

    _save_manifest(manifest)
    if direction != 'status':
        # A refusal holds until the document changes or goes
        _save_sync_state(_SYNC_TOO_LARGE_FILE, {doc_id: updated for doc_id, updated in too_large.items()
                                                if remote_by_id.get(doc_id, {}).get('updated') == updated})
    _last_sync_time = _time.time()
    return '\n'.join(report) if report else 'Nothing to sync.'


# ── Entry Point ──────────────────────────────────────────────────────────────


if __name__ == "__main__":
    mcp.run()
