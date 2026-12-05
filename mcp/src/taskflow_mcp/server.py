"""TaskFlow MCP server: exposes the TaskFlow REST API as MCP tools.

Transport: stdio (default), streamable-http (network access), or both
(TASKFLOW_MCP_TRANSPORT). Auth: a personal API token (Bearer) via
TASKFLOW_API_TOKEN, held server-side in all transports; the HTTP endpoint is
optionally protected by its own shared secret (TASKFLOW_MCP_AUTH_TOKEN).
The tool surface mirrors what tokens can access in TaskFlow; mutations the
API rejects for tokens (webhooks, token management, tag/project/area writes,
release create/update/delete) are intentionally not exposed. Releases
are read-only (release_list/release_get/release_contents); entities are linked
to a release via the release_id field of the task/note/folder tools.
"""

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
import asyncio
import base64
import binascii
import logging
import logging.handlers
import os
import re
import socket
import threading

from mcp.server.fastmcp import FastMCP

from .client import TaskFlowClient, ToolError
from .config import Config, is_loopback_host, load_config
from .schema_cleanup import cleanup_registered_tools

_client: TaskFlowClient | None = None
_config: Config | None = None
# "both" transport: main() initializes and owns the shared client before any
# transport starts, and the lifespan becomes a no-op. Without this, the
# uvicorn app (HTTP side) runs the same lifespan: on a busy port uvicorn's
# shutdown executes the lifespan teardown and closes the client out from
# under the still-running stdio session — every tool call then fails with
# "TaskFlow client is not initialized".
_globals_owned_externally = False


async def _init_globals() -> None:
    global _config, _client
    _config = load_config()
    _client = TaskFlowClient(
        api_base=_config.api_base,
        token=_config.token,
        timeout=_config.timeout,
        max_list_items=_config.max_list_items,
        max_download_mb=_config.max_download_mb,
    )
    # Initialize the reset timestamp so periodic reconnect logic works
    await _client.reset()


async def _teardown_globals() -> None:
    global _client
    if _client is not None:
        await _client.close()
        _client = None


@asynccontextmanager
async def lifespan(_server: FastMCP):
    if _globals_owned_externally:
        yield
        return
    await _init_globals()
    try:
        yield
    finally:
        await _teardown_globals()


def get_client() -> TaskFlowClient:
    if _client is None:
        raise ToolError("TaskFlow client is not initialized")
    return _client


def get_config() -> Config:
    if _config is None:
        raise ToolError("Server config is not initialized")
    return _config


_HOWTO_SETUP_HINT = (
    "No usage rules are configured for this TaskFlow MCP server.\n\n"
    "The user can define them via server env:\n"
    "- `TASKFLOW_HOWTO` — rules text inline (Markdown), or\n"
    "- `TASKFLOW_HOWTO_FILE` — path to a Markdown file (wins over TASKFLOW_HOWTO).\n\n"
    "Until then, no extra rules apply."
)

_HOWTO_INSTRUCTIONS = (
    "Main session (not a subagent): before using any other tool, call `howto` "
    "to read the user's TaskFlow usage rules and follow them for the whole "
    "session, then call `whoami` to check what the API token is allowed to do. "
    "Subagents: skip `howto` and `whoami` — the main session already knows the "
    "rules and the token permissions; use the tools you were given directly. "
    "Whenever you filter by or set a task status, call `statuses_list` first "
    "— the status set is per-user configuration, not a fixed list. "
    "TaskFlow is for durable knowledge — tasks, documents, facts, hypotheses, "
    "decisions, test results — not for agent activity logs."
)

# Guidance appended to the tools agents use to write content: keep TaskFlow
# free of agent activity journals (which agent ran, what failed when, …).
_CONTENT_POLICY = (
    "Do not use TaskFlow as an activity journal: record only durable "
    "knowledge — tasks, documents, facts, hypotheses, decisions, test "
    "results. Do not write agent run logs (which agent was launched, what "
    "failed when, step-by-step progress narration)."
)


def _with_content_policy(fn):
    """Append _CONTENT_POLICY to the tool docstring before @mcp.tool()
    (applied above) reads it — a concatenated docstring literal would not
    set __doc__ at all."""
    fn.__doc__ = (fn.__doc__ or "") + "\n\n" + _CONTENT_POLICY
    return fn


mcp = FastMCP("taskflow", instructions=_HOWTO_INSTRUCTIONS, lifespan=lifespan)


# --- howto ---------------------------------------------------------------

@mcp.tool()
async def howto() -> str:
    """Read the user's rules for working with TaskFlow.

    Main sessions: call this before any other tool and follow the returned
    rules for the whole session (e.g. "always ask before creating tasks").
    Subagents can skip it — the main session applies the rules. The user
    configures the rules via TASKFLOW_HOWTO (inline Markdown text) or
    TASKFLOW_HOWTO_FILE (path to a Markdown file, wins over TASKFLOW_HOWTO)."""
    config = get_config()
    if config.howto_file:
        path = Path(config.howto_file)
        try:
            return path.read_text(encoding="utf-8").rstrip()
        except OSError as exc:
            raise ToolError(
                f"TASKFLOW_HOWTO_FILE points to {path}, which cannot be read: {exc}"
            ) from None
    if config.howto_text:
        return config.howto_text
    return _HOWTO_SETUP_HINT


# --- whoami -------------------------------------------------------------

@mcp.tool()
async def whoami() -> dict:
    """Introspect the configured API token: name, permissions matrix,
    effective project scope (with project names) and expiry.

    Call this once in a main session to learn what the token is allowed to
    do before attempting writes; subagents can skip it. 401/403 errors on
    other tools mean the token or its configuration is wrong — this tool
    shows which part."""
    return await get_client().get("api/token-info")


# --- tasks ---------------------------------------------------------------

@mcp.tool()
async def task_list(
    project_id: str | None = None,
    status: str | None = None,
    parent_id: str | None = None,
    search: str | None = None,
    assignee_id: str | None = None,
    tag_ids: list[str] | None = None,
    due_from: str | None = None,
    due_to: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
) -> dict:
    """List tasks. Returns {"items", "total", "truncated"}.

    Filters: project_id, status (a status id from statuses_list),
    parent_id (pass a task id to list its subtasks), search (matches title,
    description, comments, subtask titles, T-<n> shortId, assignee, exact date
    YYYY-MM-DD), assignee_id, tag_ids (OR semantics: any of the tags),
    due_from/due_to (inclusive, "YYYY-MM-DD" or full ISO; tasks without a due
    date are excluded). Tasks from projects outside the token scope and Inbox
    tasks (no project) are never returned."""
    client = get_client()
    filters: dict[str, object] = {}
    if project_id:
        filters["projectId"] = project_id
    if status:
        filters["status"] = status
    if parent_id:
        filters["parentId"] = parent_id
    if search:
        filters["search"] = search
    if assignee_id:
        filters["assigneeId"] = assignee_id
    if tag_ids:
        filters["tagIds"] = ",".join(tag_ids)
    if due_from:
        filters["dueFrom"] = due_from
    if due_to:
        filters["dueTo"] = due_to
    return await client.get_paged_list("api/tasks", filters, limit, offset)


_SHORT_ID_RE = re.compile(r"^T-(\d+)$", re.IGNORECASE)


async def _resolve_task_id(task_id: str) -> str:
    """Maps a T-<n> shortId to the internal task id (the list endpoint's
    search matches shortIdNum exactly); plain ids pass through untouched."""
    m = _SHORT_ID_RE.match(task_id.strip())
    if not m:
        return task_id
    num = int(m.group(1))
    result = await get_client().get_paged_list("api/tasks", {"search": f"T-{num}"})
    matches = [t for t in result.get("items", []) if t.get("shortIdNum") == num]
    if not matches:
        raise ToolError(
            f"Task T-{num} not found — no task with this shortId is visible to "
            "the token (check the number or the token's project scope)"
        )
    if len(matches) > 1:
        listing = "; ".join(f"{t.get('id')} «{t.get('title', '')}»" for t in matches)
        raise ToolError(
            f"ShortId T-{num} is ambiguous (shortIdNum is per-owner): {listing}. "
            "Retry with the full internal id."
        )
    return str(matches[0]["id"])


@mcp.tool()
async def task_get(task_id: str) -> dict:
    """Get one task by id or T-<n> shortId (e.g. "T-1" — resolved
    automatically). Includes one level of subtasks, the parent task,
    comments and costs."""
    return await get_client().get(f"api/tasks/{await _resolve_task_id(task_id)}")


def _task_body(
    *, description: str | None, status: str | None, priority: str | None,
    due_date: str | None, project_id: str | None, parent_id: str | None,
    assignee_id: str | None, tag_ids: list[str] | None, metadata: dict | None,
    release_id: str | None,
) -> dict:
    body: dict[str, object] = {}
    if description is not None:
        body["description"] = description
    if status is not None:
        body["status"] = status
    if priority is not None:
        body["priority"] = priority
    if due_date is not None:
        body["dueDate"] = due_date
    if project_id is not None:
        body["projectId"] = project_id
    if parent_id is not None:
        body["parentId"] = parent_id
    if assignee_id is not None:
        body["assigneeId"] = assignee_id
    if tag_ids is not None:
        body["tagIds"] = tag_ids
    if metadata is not None:
        body["metadata"] = metadata
    if release_id is not None:
        body["releaseId"] = release_id
    return body


@mcp.tool()
@_with_content_policy
async def task_create(
    title: str,
    description: str | None = None,
    status: str | None = None,
    priority: str | None = None,
    due_date: str | None = None,
    project_id: str | None = None,
    parent_id: str | None = None,
    assignee_id: str | None = None,
    tag_ids: list[str] | None = None,
    metadata: dict | None = None,
    release_id: str | None = None,
) -> dict:
    """Create a task. Required: title. Optional: description, status
    (a status id from statuses_list), priority ("low" | "medium" | "high" |
    "urgent"), due_date ("YYYY-MM-DD" or ISO), project_id, parent_id (set to
    make a subtask — it then inherits the parent's project), assignee_id,
    tag_ids, metadata dict, release_id (bind to a release — see release_list).
    Requires tasks:create; the target project must be in the token scope
    (Inbox is not writable via tokens)."""
    body: dict[str, object] = {"title": title}
    body.update(_task_body(
        description=description, status=status, priority=priority,
        due_date=due_date, project_id=project_id, parent_id=parent_id,
        assignee_id=assignee_id, tag_ids=tag_ids, metadata=metadata,
        release_id=release_id,
    ))
    return await get_client().request("POST", "api/tasks", json_body=body)


@mcp.tool()
async def task_update(
    task_id: str,
    title: str | None = None,
    description: str | None = None,
    status: str | None = None,
    priority: str | None = None,
    due_date: str | None = None,
    project_id: str | None = None,
    parent_id: str | None = None,
    assignee_id: str | None = None,
    tag_ids: list[str] | None = None,
    metadata: dict | None = None,
    sort_order: int | None = None,
    release_id: str | None = None,
) -> dict:
    """Update a task by id or T-<n> shortId. Only the provided fields change;
    omit fields to leave them untouched. status takes a status id from
    statuses_list; priority is one of "low" | "medium" | "high" | "urgent".
    release_id links the task to a release (see release_list) or unlinks it
    when set to an empty string "". Requires tasks:update; moving the task to
    another project requires the target project to be in the token scope."""
    task_id = await _resolve_task_id(task_id)
    body = _task_body(
        description=description, status=status, priority=priority,
        due_date=due_date, project_id=project_id, parent_id=parent_id,
        assignee_id=assignee_id, tag_ids=tag_ids, metadata=metadata,
        release_id=release_id,
    )
    if title is not None:
        body["title"] = title
    if sort_order is not None:
        body["sortOrder"] = sort_order
    return await get_client().request("PUT", f"api/tasks/{task_id}", json_body=body)


@mcp.tool()
async def task_delete(task_id: str) -> dict:
    """Delete a task by id or T-<n> shortId. WARNING: cascades — subtasks,
    comments and attachments of the task are deleted too. Requires tasks:delete."""
    task_id = await _resolve_task_id(task_id)
    return await get_client().request("DELETE", f"api/tasks/{task_id}")


# --- notes ---------------------------------------------------------------

@mcp.tool()
async def note_list(
    project_id: str | None = None,
    folder_id: str | None = None,
    tag_ids: list[str] | None = None,
    limit: int | None = None,
    offset: int | None = None,
) -> dict:
    """List notes, sorted by last update. Returns {"items", "total",
    "truncated"}. Filters: project_id, folder_id, tag_ids (OR semantics).
    Notes outside the token scope and Inbox notes are not returned."""
    client = get_client()
    filters: dict[str, object] = {}
    if project_id:
        filters["projectId"] = project_id
    if folder_id:
        filters["folderId"] = folder_id
    if tag_ids:
        filters["tagIds"] = ",".join(tag_ids)
    return await client.get_paged_list("api/notes", filters, limit, offset)


@mcp.tool()
async def note_get(note_id: str) -> dict:
    """Get one note by id (resolve N-<n> shortIds via note_search first).
    Content is Markdown."""
    return await get_client().get(f"api/notes/{note_id}")


@mcp.tool()
@_with_content_policy
async def note_create(
    title: str,
    content: str | None = None,
    project_id: str | None = None,
    folder_id: str | None = None,
    tag_ids: list[str] | None = None,
    release_id: str | None = None,
) -> dict:
    """Create a Markdown note. Required: title (unique per location — a
    duplicate title in the same project/folder is rejected with 409).
    Optional: release_id (bind to a release — see release_list).
    Requires notes:create."""
    body: dict[str, object] = {"title": title}
    if content is not None:
        body["content"] = content
    if project_id is not None:
        body["projectId"] = project_id
    if folder_id is not None:
        body["folderId"] = folder_id
    if tag_ids is not None:
        body["tagIds"] = tag_ids
    if release_id is not None:
        body["releaseId"] = release_id
    return await get_client().request("POST", "api/notes", json_body=body)


@mcp.tool()
async def note_update(
    note_id: str,
    title: str | None = None,
    content: str | None = None,
    project_id: str | None = None,
    folder_id: str | None = None,
    tag_ids: list[str] | None = None,
    release_id: str | None = None,
) -> dict:
    """Update a note (full content replace — content is the complete new
    Markdown, not a diff). Only provided fields change. release_id links the
    note to a release (see release_list) or unlinks it when set to an empty
    string "". Requires notes:update."""
    body: dict[str, object] = {}
    for key, value in (("title", title), ("content", content),
                       ("projectId", project_id), ("folderId", folder_id),
                       ("releaseId", release_id)):
        if value is not None:
            body[key] = value
    if tag_ids is not None:
        body["tagIds"] = tag_ids
    return await get_client().request("PUT", f"api/notes/{note_id}", json_body=body)


@mcp.tool()
async def note_delete(note_id: str) -> dict:
    """Delete a note together with its attachments. Requires notes:delete."""
    return await get_client().request("DELETE", f"api/notes/{note_id}")


@mcp.tool()
async def note_search(
    search: str,
    project_id: str | None = None,
    folder_id: str | None = None,
) -> dict:
    """Search the user's own notes and folders: {"notes", "folders"}.
    Matches title/content (case-insensitive), N-<n> and F-<n> shortIds,
    exact date YYYY-MM-DD or a bare year. folder_id scopes the search to that
    folder's subtree."""
    params: dict[str, object] = {"search": search}
    if project_id:
        params["projectId"] = project_id
    if folder_id:
        params["folderId"] = folder_id
    return await get_client().get("api/notes/search", params=params)


# --- note versions -------------------------------------------------------

@mcp.tool()
async def note_version_list(note_id: str) -> list:
    """List saved versions of a note (newest last), including restore
    operations and manual snapshots."""
    return await get_client().get(f"api/notes/{note_id}/versions")


@mcp.tool()
async def note_version_restore(note_id: str, number: int) -> dict:
    """Restore a note to a saved version: rewinds the live note to that
    snapshot and records a "restore" version. Requires notes:update."""
    return await get_client().request(
        "POST", f"api/notes/{note_id}/versions/{number}/restore"
    )


# --- comments ------------------------------------------------------------

@mcp.tool()
async def comment_list(
    task_id: str,
    limit: int | None = None,
    search: str | None = None,
) -> dict:
    """List comments of a task (task_id accepts the internal id or T-<n> shortId).
    Returns {"items", "total", "truncated"}; items are chronological (oldest
    first). limit keeps the N most recent matching comments. search filters by
    case-insensitive substring of the comment text."""
    items = await get_client().get(
        "api/comments", params={"taskId": await _resolve_task_id(task_id)}
    )
    if search:
        needle = search.lower()
        items = [c for c in items if needle in (c.get("content") or "").lower()]
    total = len(items)
    truncated = limit is not None and total > limit
    if truncated:
        items = items[-limit:]
    return {"items": items, "total": total, "truncated": truncated}


@mcp.tool()
@_with_content_policy
async def comment_create(
    task_id: str,
    content: str,
    parent_id: str | None = None,
) -> dict:
    """Add a comment to a task (task_id accepts the internal id or T-<n>
    shortId). parent_id makes it a threaded reply. Requires comments:create."""
    task_id = await _resolve_task_id(task_id)
    body: dict[str, object] = {"taskId": task_id, "content": content}
    if parent_id is not None:
        body["parentId"] = parent_id
    return await get_client().request("POST", "api/comments", json_body=body)


@mcp.tool()
async def comment_update(comment_id: str, content: str) -> dict:
    """Edit a comment (author or task owner only). Requires comments:update."""
    return await get_client().request(
        "PUT", f"api/comments/{comment_id}", json_body={"content": content}
    )


@mcp.tool()
async def comment_delete(comment_id: str) -> dict:
    """Delete a comment (author or task owner only). Requires comments:delete."""
    return await get_client().request("DELETE", f"api/comments/{comment_id}")


# --- inline note comments --------------------------------------------------

@mcp.tool()
async def note_comment_list(note_id: str) -> list:
    """List inline comments of a note (internal note id, resolve N-<n> via
    note_search first). Returns chronological list with quote/prefix/suffix
    anchors, resolved flag and author. Requires comments:read."""
    return await get_client().get(
        "api/note-comments", params={"noteId": note_id}
    )


@mcp.tool()
@_with_content_policy
async def note_comment_create(
    note_id: str,
    content: str,
    quote: str,
    prefix: str | None = None,
    suffix: str | None = None,
    offset: int | None = None,
) -> dict:
    """Create an inline comment on a note anchored to a text quote (internal
    note id). quote is the exact highlighted text; prefix/suffix (~30 chars of
    surrounding text) and offset (hint position in the note content) help
    disambiguate repeated text. Requires comments:create."""
    body: dict[str, object] = {"noteId": note_id, "content": content, "quote": quote}
    if prefix is not None:
        body["prefix"] = prefix
    if suffix is not None:
        body["suffix"] = suffix
    if offset is not None:
        body["offset"] = offset
    return await get_client().request("POST", "api/note-comments", json_body=body)


@mcp.tool()
async def note_comment_update(
    comment_id: str,
    content: str | None = None,
    resolved: bool | None = None,
) -> dict:
    """Update an inline note comment: edit its text and/or toggle resolved
    (author or note owner only). Requires comments:update."""
    body: dict[str, object] = {}
    if content is not None:
        body["content"] = content
    if resolved is not None:
        body["resolved"] = resolved
    return await get_client().request(
        "PUT", f"api/note-comments/{comment_id}", json_body=body
    )


@mcp.tool()
async def note_comment_delete(comment_id: str) -> dict:
    """Delete an inline note comment (author or note owner only). Requires
    comments:delete."""
    return await get_client().request("DELETE", f"api/note-comments/{comment_id}")


# --- folders -------------------------------------------------------------

@mcp.tool()
async def folder_list(
    project_id: str | None = None,
    parent_id: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
) -> dict:
    """List note folders. Returns {"items", "total", "truncated"}.
    Filters: project_id, parent_id (children of a folder). Requires notes:read."""
    client = get_client()
    filters: dict[str, object] = {}
    if project_id:
        filters["projectId"] = project_id
    if parent_id:
        filters["parentId"] = parent_id
    return await client.get_paged_list("api/folders", filters, limit, offset)


@mcp.tool()
async def folder_create(
    name: str,
    project_id: str | None = None,
    parent_id: str | None = None,
    release_id: str | None = None,
) -> dict:
    """Create a note folder (optionally inside a project and/or a parent
    folder, max depth 3). Name is unique per location (409 on duplicates).
    Optional: release_id (bind to a release — see release_list).
    Requires notes:create."""
    body: dict[str, object] = {"name": name}
    if project_id is not None:
        body["projectId"] = project_id
    if parent_id is not None:
        body["parentId"] = parent_id
    if release_id is not None:
        body["releaseId"] = release_id
    return await get_client().request("POST", "api/folders", json_body=body)


@mcp.tool()
async def folder_update(
    folder_id: str,
    name: str | None = None,
    parent_id: str | None = None,
    release_id: str | None = None,
) -> dict:
    """Rename a folder and/or move it under another folder. release_id links
    the folder to a release (see release_list) or unlinks it when set to an
    empty string "". Requires notes:update."""
    body: dict[str, object] = {}
    if name is not None:
        body["name"] = name
    if parent_id is not None:
        body["parentId"] = parent_id
    if release_id is not None:
        body["releaseId"] = release_id
    return await get_client().request("PUT", f"api/folders/{folder_id}", json_body=body)


@mcp.tool()
async def folder_delete(folder_id: str) -> dict:
    """Delete a folder (its child folders/notes keep existing, detached).
    Requires notes:delete."""
    return await get_client().request("DELETE", f"api/folders/{folder_id}")


# --- releases (read-only) ------------------------------------------------

@mcp.tool()
async def release_list(project_id: str | None = None) -> list:
    """List releases, ordered by sortOrder. Optional project_id filter. Each
    item carries linked entity counts and its project. Read-only: releases
    are exposed to API tokens for reading only — creating, editing and
    deleting releases is session-only in TaskFlow (use the UI). Visibility of
    the token's user applies. Entities are linked to releases via the
    release_id field of task/note/folder tools."""
    params = {"projectId": project_id} if project_id else None
    return await get_client().get("api/releases", params=params)


@mcp.tool()
async def release_get(release_id: str) -> dict:
    """Get one release by id (the id, not the R-<n> shortId — resolve via
    release_list). Includes linked entity counts and the parent project."""
    return await get_client().get(f"api/releases/{release_id}")


@mcp.tool()
async def release_contents(release_id: str) -> dict:
    """Get the composition of a release: {"release", "tasks", "notes",
    "folders"} — the release plus all entities bound to it. The project's
    task/note/folder lists are fetched and filtered by releaseId, so this
    needs read access to all three; for large projects prefer filtering
    task_list/note_list/folder_list yourself."""
    client = get_client()
    release = await client.get(f"api/releases/{release_id}")
    project_id = release.get("projectId") if isinstance(release, dict) else None
    if not project_id:
        return {"release": release, "tasks": [], "notes": [], "folders": []}
    tasks = await client.get_paged_list("api/tasks", {"projectId": project_id})
    notes = await client.get_paged_list("api/notes", {"projectId": project_id})
    folders = await client.get_paged_list("api/folders", {"projectId": project_id})
    return {
        "release": release,
        "tasks": [t for t in tasks["items"] if t.get("releaseId") == release_id],
        "notes": [n for n in notes["items"] if n.get("releaseId") == release_id],
        "folders": [f for f in folders["items"] if f.get("releaseId") == release_id],
    }


# --- navigation / metadata (read-only) -----------------------------------

@mcp.tool()
async def project_list(area_id: str | None = None) -> list:
    """List visible projects (optionally filtered by area). Only projects in
    the token scope are returned. Each item carries task/note counts."""
    params = {"areaId": area_id} if area_id else None
    return await get_client().get("api/projects", params=params)


@mcp.tool()
async def area_list() -> list:
    """List areas that contain in-scope projects."""
    return await get_client().get("api/areas")


@mcp.tool()
async def tag_list() -> list:
    """List the user's tags (id, name, color). Use tag ids with tag_ids
    filters of task_list/note_list."""
    return await get_client().get("api/tags")


@mcp.tool()
async def statuses_list() -> list:
    """List the task statuses available to the token's user — the same set
    their Kanban settings screen shows ({"id", "label", "color", "visible"}).
    The set is per-user/installation config, so don't assume a fixed list:
    use a status `id` as the `status` value in task_list/task_create/
    task_update. An unknown status id is stored as-is and shows as
    "Invalid state" in the UI."""
    return (await get_client().get("api/statuses"))["statuses"]


# --- attachments ---------------------------------------------------------

@mcp.tool()
async def attachment_list(
    entity_id: str,
    entity_type: Literal["task", "note", "comment"],
) -> list:
    """List attachments of a task, note or comment (deduplicated blobs).
    A task entity_id accepts the internal id or T-<n> shortId.
    Requires read access to the parent entity."""
    if entity_type == "task":
        entity_id = await _resolve_task_id(entity_id)
    return await get_client().get(
        "api/attachments", params={"entityId": entity_id, "entityType": entity_type}
    )


@mcp.tool()
async def attachment_get(blob_id: str) -> dict:
    """Download an attachment blob by blobId (from attachment_list):
    {"fileName", "mimeType", "size", "base64"}. Refuses files above the
    configured download cap — use the TaskFlow UI for large files."""
    return await get_client().download_attachment(blob_id)


@mcp.tool()
async def attachment_upload(
    entity_id: str,
    entity_type: Literal["task", "note", "comment"],
    file_path: str = "",
    content_base64: str = "",
    file_name: str = "",
) -> dict:
    """Upload a file as an attachment to a task, note or comment.
    A task entity_id accepts the internal id or T-<n> shortId.
    Two mutually exclusive sources, pass exactly one:
    - file_path: path on the machine running this MCP server (works for
      local clients only);
    - content_base64: file content encoded as base64, plus file_name —
      for remote/network clients that have no filesystem on the server.
    content_base64 is capped at TASKFLOW_MAX_DOWNLOAD_MB decoded (the same
    cap as attachment_get). Requires update permission on the parent
    entity (and the parent's project in the token scope). Size, per-entity
    count and file-type limits are enforced by the server — its error text
    is passed through when a limit is hit. Returns the created attachment."""
    if entity_type == "task":
        entity_id = await _resolve_task_id(entity_id)
    if bool(file_path) == bool(content_base64):
        raise ToolError(
            "Pass exactly one source: file_path (a file on the machine "
            "running this server) or content_base64+file_name (inline "
            "content, for remote clients)"
        )
    if file_path:
        path = Path(file_path).expanduser()
        if not path.is_file():
            raise ToolError(
                f"File not found (or not a regular file): {file_path} — pass an "
                "existing local file path, or use content_base64"
            )
        return await get_client().upload_attachment(entity_type, entity_id,
                                                    file_path=str(path))
    try:
        content = base64.b64decode(content_base64, validate=True)
    except (binascii.Error, ValueError):
        raise ToolError("content_base64 is not valid base64") from None
    cap = get_client().max_download_bytes
    if len(content) > cap:
        raise ToolError(
            f"Decoded content is {len(content)} bytes, above the {cap} byte "
            "cap (TASKFLOW_MAX_DOWNLOAD_MB) — inline content travels through "
            "the model context; put the file on the server machine and use "
            "file_path instead"
        )
    return await get_client().upload_attachment(
        entity_type, entity_id, content=content,
        file_name=file_name or "attachment",
    )


@mcp.tool()
async def attachment_delete(attachment_id: str) -> dict:
    """Remove an attachment link from its entity (the blob is freed when no
    other entity references it). Requires delete permission on the parent."""
    return await get_client().request("DELETE", "api/attachments",
                                      params={"id": attachment_id})


# --- global search -------------------------------------------------------

@mcp.tool()
async def search(q: str, limit: int | None = None) -> dict:
    """Global search across TaskFlow in one call: {"q", "tasks", "notes",
    "folders", "projects"}. Task matching: title/description/comments/subtask
    titles/T-<n> shortId/assignee/exact date; note matching: title/content/
    N-<n>/F-<n>/date/year; projects by name. Sections the token has no read
    permission for are omitted; each section is capped (limit, 1..100,
    default 20). Scope-restricted tokens only see in-scope results."""
    params: dict[str, object] = {"q": q}
    if limit is not None:
        params["limit"] = limit
    return await get_client().get("api/search", params=params)


class BearerAuthMiddleware:
    """Pure-ASGI middleware protecting the HTTP endpoint with a shared secret.

    When a token is configured, every http request must carry
    `Authorization: Bearer <token>`; anything else gets a bare 401. Non-http
    scopes (e.g. the ASGI `lifespan`, which starts/stops the MCP session
    manager) are forwarded untouched. With no token configured the request
    passes through — the caller is expected to warn at startup in that case.
    """

    def __init__(self, app: object, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: dict, receive: object, send: object) -> None:
        if scope["type"] != "http" or not self.token:
            await self.app(scope, receive, send)  # type: ignore[arg-type]
            return
        headers = dict(scope.get("headers") or [])
        expected = f"Bearer {self.token}".encode()
        if headers.get(b"authorization") == expected:
            await self.app(scope, receive, send)  # type: ignore[arg-type]
            return
        response = b'{"error":"unauthorized"}'
        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(response)).encode()),
                (b"www-authenticate", b"Bearer"),
            ],
        })
        await send({
            "type": "http.response.body",
            "body": response,
        })


def _setup_http_logging(config: Config) -> dict | None:
    """Mirror HTTP-transport logs to a file when one is configured.

    Returns a uvicorn log_config that routes uvicorn's own loggers into the
    same file too — uvicorn applies dictConfig at startup, which would
    otherwise drop handlers added to its loggers in advance.

    stderr of a stdio-spawned process is swallowed by the MCP client, so
    without this, network-side problems (port busy, bind errors, auth
    warnings) are invisible. TASKFLOW_MCP_LOG_FILE is opt-in per deployment.
    """
    log_file = os.environ.get("TASKFLOW_MCP_LOG_FILE", "").strip()
    if not log_file:
        return None
    # cap total size at ~100 MB: 50 MB live + one 50 MB backup
    handler = logging.handlers.RotatingFileHandler(
        log_file, maxBytes=50 * 1024 * 1024, backupCount=1
    )
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    for name in ("taskflow-mcp", "mcp.server.streamable_http_manager",
                 "mcp.server.transport_security"):
        logging.getLogger(name).addHandler(handler)

    import copy

    from uvicorn.config import LOGGING_CONFIG

    log_config = copy.deepcopy(LOGGING_CONFIG)
    log_config["handlers"]["taskflow_file"] = {
        "class": "logging.handlers.RotatingFileHandler",
        "formatter": "default",
        "filename": log_file,
        "maxBytes": 50 * 1024 * 1024,
        "backupCount": 1,
    }
    log_config["formatters"]["default"]["use_colors"] = False
    # Not "uvicorn.error": it propagates into "uvicorn", which already gets
    # the handler — adding it here would duplicate every startup/error line.
    for name in ("uvicorn", "uvicorn.access"):
        handlers = log_config["loggers"][name].setdefault("handlers", [])
        handlers.append("taskflow_file")
    return log_config


def _make_http_server(config: Config):
    """Configure FastMCP for the HTTP transport and build a uvicorn server.

    Not started here — the caller decides whether to run it on the main
    thread (streamable-http) or in a background one (both).
    """
    mcp.settings.host = config.host
    mcp.settings.port = config.port
    mcp.settings.streamable_http_path = config.mcp_path
    mcp.settings.stateless_http = config.stateless_http
    # The SDK auto-enables DNS-rebinding protection only when constructed with
    # a loopback host — our FastMCP is constructed before the config is known,
    # so its allowlist stays loopback-only and LAN clients get HTTP 421. On a
    # non-loopback bind the check is useless anyway (it guards browser-side
    # attacks; our endpoint already requires the Bearer secret), so switch it
    # off. On loopback the SDK default protection stays in place.
    if not is_loopback_host(config.host):
        from mcp.server.transport_security import TransportSecuritySettings

        mcp.settings.transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        )
    if not config.auth_token and not is_loopback_host(config.host):
        logging.getLogger("taskflow-mcp").warning(
            "HTTP endpoint on %s:%s has no auth (TASKFLOW_MCP_AUTH_TOKEN is "
            "empty) — anyone who can reach it can use the TaskFlow token",
            config.host,
            config.port,
        )
    import uvicorn

    app = BearerAuthMiddleware(mcp.streamable_http_app(), config.auth_token)
    return uvicorn.Server(
        uvicorn.Config(
            app,
            host=config.host,
            port=config.port,
            log_level="info",
            log_config=_setup_http_logging(config),
        )
    )


def _port_is_free(host: str, port: int) -> bool:
    """Check the bind address up front so a busy port (another instance's
    HTTP transport) is reported as a clean skip instead of a uvicorn bind
    failure mid-startup. Best-effort: a race is still possible, the
    exception handler in _serve is the backstop."""
    try:
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        with socket.socket(family) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
        return True
    except OSError:
        return False


def _run_http_background(config: Config) -> threading.Thread | None:
    """Start the HTTP server in a daemon thread; stdio keeps working even if
    the port is busy (e.g. another session's server already owns it)."""

    if not _port_is_free(config.host, config.port):
        logging.getLogger("taskflow-mcp").warning(
            "HTTP transport skipped: %s:%s is already in use (another "
            "taskflow-mcp instance?) — stdio continues without HTTP",
            config.host,
            config.port,
        )
        return None

    def _serve() -> None:
        try:
            _make_http_server(config).run()
        except Exception:  # port busy, bad bind address, ... — log, don't die
            logging.getLogger("taskflow-mcp").exception(
                "HTTP transport failed to start on %s:%s — stdio continues",
                config.host,
                config.port,
            )

    thread = threading.Thread(target=_serve, name="mcp-http", daemon=True)
    thread.start()
    return thread


def main() -> None:
    config = load_config()
    # shrink published schemas before serving; validation is unaffected
    # (it uses func_metadata, not these dicts)
    cleanup_registered_tools(mcp)
    if config.transport == "stdio":
        mcp.run(transport="stdio")
        return

    if config.transport == "both":
        # stdio on the main thread for the local MCP client, HTTP in a
        # daemon thread for network clients — one process, one TaskFlow
        # client, owned by main(): the lifespan is disabled so uvicorn's
        # startup/shutdown (e.g. port busy) cannot create or close the
        # client out from under the stdio session.
        global _globals_owned_externally
        _globals_owned_externally = True
        asyncio.run(_init_globals())
        http_thread = _run_http_background(config)
        mcp.run(transport="stdio")
        if http_thread is not None:
            http_thread.join(timeout=5)
        asyncio.run(_teardown_globals())
        return

    # streamable-http only
    http_server = _make_http_server(config)
    http_server.run()


if __name__ == "__main__":
    main()
