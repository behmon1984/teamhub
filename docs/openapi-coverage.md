# OpenAPI coverage map

Maps product features to operationIds in `docs/openapi.yaml`.
Non-REST surfaces (`/ws`, `/mcp`) are documented in `x-websocket` / `x-mcp`.

## Core features
| # | Feature | operationIds |
|---|---|---|
| 1 | OTP login, JWT + rotating refresh, device sessions, rate limits | sendOtp, verifyOtp, refreshTokens, logout, getMe, updateMe, listSessions, revokeSession |
| 2 | Spaces / projects / members / invitations (superadmin) | adminListSpaces, adminCreateSpace, adminGetSpace, adminUpdateSpace, adminDeleteSpace, adminListProjects, adminCreateProject, adminGetProject, adminUpdateProject, adminDeleteProject, adminListInvitations, adminCreateInvitation, adminRevokeInvitation, adminListMembers, adminChangeMemberRole, adminRemoveMember, adminGetPlaneLink, adminCheckPlaneLink, adminPlaneInvite, adminListPlaneMembers, adminMapPlaneMember; member side: listSpaces, getSpace, listSpaceMembers, listSpaceProjects, getProject, listProjectMembers |
| 3 | Progress (done/total, features, bugs, cycle, KPIs, sync health) | getProjectProgress, getSpaceProgress |
| 4 | Messaging (channels, threads, kinds, attachments, mentions, unread, realtime) | listChannels, listMessages, postMessage, editMessage, deleteMessage, markChannelRead, getUnreadCounts, `/ws` (x-websocket) |
| 5 | Message to work item, live status badge | createWorkItemFromMessage, getWorkItem (`live_status`), `work_item.updated` on /ws |
| 6 | Bug/task form | createBugReport, uploadAttachment, getAttachment, uploadVoice |
| 7 | Voice everywhere | uploadVoice, getVoice, claimSttJob, submitSttResult, `voice.updated` on /ws |
| 8 | Notifications (centre, email, Web Push) | listNotifications, getNotificationUnreadCount, markNotificationRead, markAllNotificationsRead, getNotificationPreferences, setNotificationPreferences, getVapidKey, createPushSubscription, deletePushSubscription |
| 9 | MCP server + tokens | `/mcp` (x-mcp), listMcpTokens, createMcpToken, revokeMcpToken |
| 10 | Weekly digest | getDigest (+ MCP `weekly_digest`) |
| 11 | Infra (health, webhook signature) | getHealthz, getReadyz, receivePlaneWebhook |

## Extras
| Extra | operationIds |
|---|---|
| Task detail mirror (status, priority, cycle, estimate, due date, labels, checklist, attachments, comments) | getWorkItem, listWorkItems, updateWorkItem, listComments, createComment |
| Dependencies (blocked by / blocks) | addRelation, removeRelation, getWorkItem, createBugReport (`blocked_by_ids`) |
| Handover note on reassignment (text or voice) | updateWorkItem (`handover_note`, `handover_voice_id`) |
| Personal notes + move to Plane | listNotes, createNote, getNote, updateNote, deleteNote, noteToWorkItem |
| Personal daily to-dos + week strip | listTodos (`week_of`), createTodo, updateTodo, deleteTodo |
| Sync/event log feed | listEvents |
| Unread counts, presence, read receipts | getUnreadCounts, markChannelRead, listChannels (`unread_count`), `presence` / `read.updated` on /ws |
