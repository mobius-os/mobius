"""Google Workspace MCP services Möbius connects with one Google sign-in.

Each service is one of Google's MCP servers, the permissions (OAuth scopes)
Möbius asks for, and which permission allows which tool (from Google's MCP
tool reference, each tool listing the scopes it accepts). The permissions are
the ones Google documents for each server, so the agent never holds broader
access than its tools use. The one consent screen lists each permission as its
own line, so the owner decides there and Google enforces it; a permission left
unticked can be added later, when an agent first needs it.

Settings › Google manages these connections (``connection_managers``), which
is how the rest of Möbius reads services, permissions and the sign-in that
adds one. Adding a service or a permission is data here.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from app import connection_managers, gmail_sender
from app.connection_files import FileInput

_AUTH = "https://www.googleapis.com/auth/"

# The account's email, so Settings can show which Google account is connected.
IDENTITY_SCOPES = ("openid", "email")


@dataclass(frozen=True)
class Permission:
  label: str  # what the owner reads when an agent asks for it
  name: str   # the Google scope without its prefix, as the tool tables name it

  @property
  def scope(self) -> str:
    return _AUTH + self.name


@dataclass(frozen=True)
class Service:
  key: str
  name: str
  url: str
  permissions: tuple[Permission, ...]
  # tool -> the scopes that allow it, narrowest first; a tool Google adds later
  # and this table does not know yet stays visible, and Google still enforces it.
  tools: dict[str, tuple[str, ...]] = field(default_factory=dict)
  # tool -> where it takes a file, for the tools an agent may give one by path.
  files: dict[str, FileInput] = field(default_factory=dict)
  # What the service's tools lack and Möbius adds around their calls.
  adapter: connection_managers.ToolAdapter | None = None

  @property
  def scopes(self) -> tuple[str, ...]:
    return tuple(p.scope for p in self.permissions)

  def granted(self, granted_scopes) -> list[Permission]:
    held = set(granted_scopes or [])
    return [p for p in self.permissions if p.scope in held]

  def permission_for(self, tool: str) -> Permission | None:
    """The narrowest permission Möbius asks for that allows ``tool``."""
    by_name = {p.name: p for p in self.permissions}
    return next((by_name[n] for n in self.tools.get(tool, ()) if n in by_name), None)

  def knows_tool(self, tool: str) -> bool:
    return tool in self.tools

  def allows_tool(self, tool: str, granted_scopes) -> bool:
    allowed_by = self.tools.get(tool)
    if allowed_by is None:
      return True
    held = set(granted_scopes or [])
    return any(_AUTH + name in held for name in allowed_by)


_GMAIL_TOOLS = {
  "apply_sensitive_message_label": ('gmail.modify',),
  "apply_sensitive_thread_label": ('gmail.modify',),
  "create_draft": ('gmail.compose', 'gmail.modify'),
  "create_filter": ('gmail.settings.basic', 'gmail.settings.filters'),
  "create_label": ('gmail.labels', 'gmail.modify'),
  "forward": ('gmail.modify',),
  "get_draft": ('gmail.readonly', 'gmail.compose', 'gmail.modify'),
  "get_message": ('gmail.readonly', 'gmail.modify'),
  "get_thread": ('gmail.readonly', 'gmail.modify'),
  "label_message": ('gmail.messages.modify', 'gmail.modify'),
  "label_thread": ('gmail.messages.modify', 'gmail.modify'),
  "list_drafts": ('gmail.readonly', 'gmail.compose', 'gmail.modify'),
  "list_filters": ('gmail.readonly', 'gmail.settings.basic', 'gmail.settings.filters', 'gmail.modify'),
  "list_labels": ('gmail.readonly', 'gmail.labels', 'gmail.modify'),
  "mark_message_spam": ('gmail.modify',),
  "mark_thread_spam": ('gmail.modify',),
  "reply": ('gmail.compose', 'gmail.modify'),
  "search_threads": ('gmail.readonly', 'gmail.modify'),
  "send_message": ('gmail.compose', 'gmail.modify'),
  "trash_message": ('gmail.messages.delete', 'gmail.modify'),
  "trash_thread": ('gmail.messages.delete', 'gmail.modify'),
  "unlabel_message": ('gmail.messages.modify', 'gmail.modify'),
  "unlabel_thread": ('gmail.messages.modify', 'gmail.modify'),
  "unmark_message_spam": ('gmail.modify',),
  "unmark_thread_spam": ('gmail.modify',),
  "untrash_message": ('gmail.messages.delete', 'gmail.modify'),
  "untrash_thread": ('gmail.messages.delete', 'gmail.modify'),
  "update_draft": ('gmail.compose', 'gmail.modify'),
  "update_label": ('gmail.labels', 'gmail.modify'),
  "update_message_labels": ('gmail.messages.modify', 'gmail.modify'),
}
# Google documents 25 MB for all the attachments of one email.
_ATTACHMENTS = FileInput(
  content="content", mime_type="mimeType", name="filename", items="attachments",
  max_bytes=25 * 1024 * 1024,
)
_GMAIL_FILES = {
  tool: _ATTACHMENTS for tool in ("create_draft", "update_draft", "send_message", "reply", "forward")
}
_CALENDAR_TOOLS = {
  "create_event": ('calendar.events', 'calendar'),
  "delete_event": ('calendar.events', 'calendar'),
  "get_event": ('calendar.events.readonly', 'calendar.events', 'calendar.readonly', 'calendar'),
  "list_calendars": ('calendar.calendarlist.readonly', 'calendar.calendarlist', 'calendar.readonly', 'calendar'),
  "list_events": ('calendar.events.readonly', 'calendar.events', 'calendar.readonly', 'calendar'),
  "respond_to_event": ('calendar.events', 'calendar'),
  "search_events": ('calendar.events.readonly', 'calendar.events', 'calendar.readonly', 'calendar'),
  "suggest_time": ('calendar.events.freebusy', 'calendar.freebusy', 'calendar.events', 'calendar.readonly', 'calendar'),
  "update_event": ('calendar.events', 'calendar'),
}
_DRIVE_TOOLS = {
  "add_comment_reply": ('drive.file', 'drive'),
  "copy_file": ('drive.file', 'drive'),
  "create_file": ('drive.file', 'drive'),
  "download_file_content": ('drive.readonly', 'drive.file', 'drive'),
  "get_file_metadata": ('drive.readonly', 'drive.file', 'drive'),
  "get_file_permissions": ('drive.readonly', 'drive.file', 'drive'),
  "get_shared_drive_metadata": ('drive.readonly', 'drive'),
  "list_file_revisions": ('drive.readonly', 'drive.file', 'drive'),
  "list_recent_files": ('drive.readonly', 'drive.file', 'drive'),
  "list_shared_drives": ('drive.readonly', 'drive'),
  "read_file_content": ('drive.readonly', 'drive.file', 'drive'),
  "request_access": ('drive.file', 'drive'),
  "resolve_comment_thread": ('drive.file', 'drive'),
  "search_files": ('drive.readonly', 'drive.file', 'drive'),
  "share_file": ('drive.file', 'drive'),
  "trash_file": ('drive.file', 'drive'),
  "update_file": ('drive.file', 'drive'),
  "upload_file_revision": ('drive.file', 'drive'),
}
# Drive's server answers 413 to a request of about 10 MB, which base64 makes
# of a 7.5 MB file (measured; Google documents no figure).
_DRIVE_REVISION = FileInput(
  content="base64Content", mime_type="contentMimeType", max_bytes=7 * 1024 * 1024,
)
_DRIVE_FILES = {
  "create_file": replace(_DRIVE_REVISION, keep_as_is="disableConversionToGoogleType"),
  "upload_file_revision": _DRIVE_REVISION,
}


# The permissions Google documents for each server (Configure the Google
# Workspace MCP servers), minus Gmail's filter settings, which only
# create_filter uses: read apart from write wherever Google separates them.
SERVICES = (
  Service("gmail", "Gmail", "https://gmailmcp.googleapis.com/mcp/v1", (
    Permission("Read", "gmail.readonly"),
    Permission("Drafts and sending", "gmail.compose"),
    Permission("Full access", "gmail.modify"),
  ), _GMAIL_TOOLS, _GMAIL_FILES, gmail_sender),
  Service("calendar", "Google Calendar", "https://calendarmcp.googleapis.com/mcp/v1", (
    Permission("View events", "calendar.events.readonly"),
    Permission("Edit events", "calendar.events"),
    Permission("See your calendars", "calendar.calendarlist.readonly"),
    Permission("See free and busy times", "calendar.events.freebusy"),
  ), _CALENDAR_TOOLS),
  Service("drive", "Google Drive", "https://drivemcp.googleapis.com/mcp/v1", (
    Permission("Read", "drive.readonly"),
    Permission("Files used with Möbius", "drive.file"),
  ), _DRIVE_TOOLS, _DRIVE_FILES),
)


def consent_scopes() -> list[str]:
  """Every permission the one Google sign-in asks for, one consent line each."""
  return [*IDENTITY_SCOPES, *(scope for service in SERVICES for scope in service.scopes)]


async def _add_permission(db, scope: str) -> str:
  from app.routes.google_connection import permission_sign_in_url
  return await permission_sign_in_url(db, scope)


# Settings › Google manages these connections: one client and one sign-in for
# all, Google's incremental consent to add a permission, and servers that
# hold actions reaching other people (sending, sharing) for the owner's OK.
connection_managers.register(connection_managers.Manager(
  key="google",
  name="Settings › Google",
  settings_section="google",
  connection="Google",
  services=SERVICES,
  add_permission=_add_permission,
  holds_actions=True,
))
