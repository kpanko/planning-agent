# Decisions

## Branching strategy

**Decision:** One branch and PR per milestone (not per issue).

**Rationale:** Solo project, so per-issue PRs add friction without benefit.
A milestone-scoped PR gives a clean unit of history and a reviewable
diff for each meaningful chunk of work.

**Convention:** Branch name `milestone-N` (e.g. `milestone-2`). Merge
via PR into `main` when all milestone tasks are checked off.

## Observability platform

**Decision:** Pydantic Logfire over Langfuse for tracing and
observability (#36/#37).

**Rationale:** First-party PydanticAI integration (zero config —
just `instrument_pydantic_ai()`), also instruments FastAPI for
full-stack tracing, 10M free spans/month vs Langfuse's 50k units,
and built on OpenTelemetry so the tracing layer survives a future
framework switch (e.g. to Anthropic Agent SDK).

**Trade-off:** Logfire's eval tooling may be less mature than
Langfuse's. If eval needs outgrow it, evals can use a separate
tool while Logfire handles tracing.

## Nightly replan host

**Decision:** Run nightly replan via an authenticated
`POST /internal/nightly-replan` endpoint on the existing web app
Machine, triggered by a minimal Fly scheduled Machine that curls it
with a bearer token (#54).

**Rationale:** The replan logic touches `/data` (planning-agent state),
and Fly volumes attach to one Machine at a time, so a standalone
scheduled Machine that runs the full job would need its own copy of the
volume. Keeping the logic on the web Machine and using the scheduler as
a dumb cron-curl avoids that, keeps secrets in one place, and lets the
endpoint double as a manual ad-hoc trigger. Local cron / Task Scheduler
was rejected because it requires the laptop to be on at midnight.

## Secrets on scheduled Fly Machines

**Decision:** Any auth token or credential consumed by a scheduled Fly
Machine must be stored as a Fly secret and injected into the Machine at
runtime, never baked into the Machine's static env config.

**Rationale:** The nightly cron deployed under #54 put the bearer token
directly in the Machine env (visible via `flyctl machine status -d`),
which defeats Fly's secret storage — the value was readable in cleartext
by anyone with app read access, and was captured in any config dump or
backup of the Machine. Discovered 2026-04-08 while responding to #55;
the affected token had to be treated as fully leaked and rotated
(tracked in #57). Fly secrets are encrypted at rest and not exposed in
`machine status` output, which is the behavior we assumed when
acceptance criteria for #54 said "stored as a Fly secret".

**How to apply:** When redeploying the nightly cron (or adding any
future scheduled Machine that calls an authenticated endpoint), verify
that `flyctl machine status -d` shows no token values in the Machine
env block before considering the work done. Reviewers of scheduled-
Machine PRs should require this check explicitly.

## Recurring task time placement (#62)

**Decision:** When rescheduling a recurring task with a target time,
emit `<pattern> at HH:MM starting on YYYY-MM-DD`, not
`<pattern> starting on YYYY-MM-DD HH:MM`. `compute_due_string` strips
any pre-existing `at <time>` from the original pattern before
re-attaching the new time.

**Rationale:** Discovered 2026-04-26 by direct API repro against a
Todoist test project. The latter format causes Todoist to silently
ignore the date in `starting on` and snap to the recurrence anchor's
existing weekday — across `daily`, `every week`, `every! week`,
`every N weeks`, and `every month`. Putting the time inside the
pattern makes Todoist honor the requested date. This is independent
of the `every`/`every!` distinction.

**Defensive partner:** `reschedule_task` now also re-fetches the task
after `update_task` and raises `DueDateMismatchError` if Todoist
stored a different date than we asked for. This catches future
quirks of the same shape and semantic conflicts (e.g. asking to move
an `every Monday` task to a Tuesday — Todoist snaps back to Monday,
and we'd otherwise report success on a wrong date).

## Deferral counter never auto-clears (M-R3)

**Decision:** `deferral_counts.json` entries are never auto-removed
by the nightly job. Counts accumulate indefinitely, even if a task
slides off the overdue list (because the user rescheduled it,
because it was completed, or because it was deleted). The Sunday
review's `tasks_with_count_at_least(threshold)` filter is what
keeps the signal clean at read time.

**Rationale:** The whole point of tracking deferrals is to detect
tasks the user is treating as low-priority — repeatedly rescheduled
without completion. Pruning on "left the overdue set today" would
zero the count on every reschedule and defeat the signal. The other
extreme — clearing only on observed completion — requires an
out-of-band Todoist API check (no completion-event endpoint, would
need a per-id `get_task` 404 sweep) that costs API calls without
solving the reschedule case. The threshold filter at read time
trades JSON-file growth (cheap) for signal preservation (load-
bearing).

**How to apply:** Do not add `deferrals.clear()` or
`deferrals.prune_to()` calls to `run_nightly` or any other
scheduled job. If `deferral_counts.json` ever becomes large enough
to slow nightly reads, the right response is a manual cleanup
script — not silent auto-pruning that loses history.

## Lazy preload optimizes prompt tokens, not API calls (#73)

**Decision:** In lazy mode, `build_context()` still calls
`api.filter_tasks(query="overdue")` and the upcoming-tasks filter at
startup. The Todoist snapshot string is dropped from the system
prompt; the counts feed the shape summary in #74. Only the Google
Calendar fetch is fully skipped.

**Rationale:** The cost we are reducing is Anthropic input tokens,
not Todoist quota. The Todoist API is free to the user and the
filter calls are fast. The shape summary needs exact counts
("27 overdue, 18 in next 14 days") to be useful for the agent's
fetch-decision; bucketing into "you have some" would force the
agent to call `find_tasks` even when the user's question doesn't
need them. Calendar is different: GCal latency is high enough
that we accept the loss of "X events today" for the latency win.

**How to apply:** When adding new lazy-aware data sources,
default to fetching at startup and dropping from the prompt
unless (a) the upstream fetch is genuinely slow, or (b) the
data source is rate-limited. Only skip the fetch outright when
the cost of fetching outweighs the prompt-design value of having
exact shape numbers.

## P1 tasks are never auto-rescheduled (#97)

**Decision:** `reschedule_task` raises `PriorityProtectedError`
when called on a Todoist priority-4 (P1) task, before any API
mutation. The Todoist MCP `reschedule_tasks` tool surfaces the
refusal to the agent in its per-task results line.

**Rationale:** Discovered 2026-05-24. A P1 weekly-recurring task
was overdue from the previous Friday. The user asked the Sunday
agent to move it to today. Todoist silently snapped the recurrence
forward to next Friday (the pattern anchor), at which point the
read-after-write defense (#62) correctly raised
`DueDateMismatchError` — but the call should not have been
attempted at all. Original `todoist_scheduler` already had the
"never touch P1" rule at the fetch-filter layer
(`overdue & ! p1` in `overdue.py`); the redesign's Sunday/Today
agents bypass that filter by reading the snapshot directly and
calling `reschedule_task` themselves. Putting the guard in the
tool layer means policy survives any future change to context
assembly or prompts.

**How to apply:** To move a P1 task, the user downgrades the
priority first or does it manually. The agent should explain
this to the user when the refusal comes back. Do not add an
override flag — leaving a P1 overdue is the user's signal to do
it now (Todoist sorts overdue items to the top of the Today view).

## XSS defense-in-depth in static chat UIs

**Decision:** Both `static/index.html` and `static/today.html`
sanitize all rendered Markdown through DOMPurify and never
interpolate untrusted strings into innerHTML. Tool names,
confirm details, and the calendar-reconnect URL go through
`createElement` + `textContent` / a `safeUrl(...)` helper that
only accepts http/https or same-origin paths.

**Rationale:** The app is single-user and Google-OAuth-gated;
no realistic attacker path exists today. CodeRabbit flagged
`marked.parse(...)` without DOMPurify and innerHTML
interpolation as critical XSS risks. We added the hardening
anyway because (a) the content being rendered comes from an
LLM whose outputs we don't fully control, (b) if a future
change accidentally exposes a route to a second user or to
unauthenticated traffic, the unsafe primitives become a real
hole, and (c) the cost is small — one CDN script tag and a
shared `renderMarkdown` / `safeUrl` helper.

**How to apply:** Any new markdown-rendering site must go
through `renderMarkdown(text)` (sanitizes via DOMPurify) — do
not call `marked.parse(...)` directly. Any new dynamic
`<a href>`, `<iframe src>`, etc. must run the URL through
`safeUrl(...)` first. Do not use `innerHTML` to inject content
that contains values from the WebSocket payload — use
`createElement` + `textContent`. If a future requirement
needs to render trusted HTML (e.g. a server-rendered help
page), prefer a separate route that doesn't share this script.

## Calendar source is a curated calendar, not `primary`

**Decision:** `fetch_calendar_snapshot()` reads from the Google
Calendar identified by the `GOOGLE_CALENDAR_ID` env var (a Fly
secret in prod, `.env` value locally), not from `primary`. When
the env var is unset or empty, the function short-circuits to
`"(GOOGLE_CALENDAR_ID not set)"` without calling the API — fail
loud, no silent fallback to `primary`.

**Rationale:** Discovered 2026-05-24 during the first real Sunday
review on prod. The user's `primary` calendar carries enough
non-commitment events (high-frequency recurring "wake up" entries,
auto-imported contact birthdays from people the user doesn't know
well, placeholder events with low intent) that the agent's
calendar context block became noise. The user follows GTD-style
"only put things on the calendar that have to happen at a
specific time", but `primary` is not the same set as "real
commitments". Curating a separate Google Calendar with only the
"do not schedule on top of these" events solves the noise problem
in user-space without code-level filtering rules (title regex,
all-day suppression, color rules, etc.) that would need ongoing
maintenance.

Fail-loud over silent-fallback because the whole point of the
redesign is that `primary` is too noisy. A silent fallback would
defeat it and would also mask deploy-time config drift (e.g. a
Fly deploy that loses the secret).

**How to apply:** Set `GOOGLE_CALENDAR_ID` to the calendar's ID
(found in Google Calendar Settings → "Integrate calendar" →
Calendar ID) before deploying. On Fly:
`flyctl secrets set GOOGLE_CALENDAR_ID=<id>`. If the agent's
calendar context block ever starts saying
`"(GOOGLE_CALENDAR_ID not set)"`, the secret was lost or the
local `.env` is missing the value. Do not add a code-level
fallback to `primary`. If the curated calendar approach proves
insufficient (e.g. user can never finish the cleanup), add a
title-pattern skip list as a second layer in a follow-up — do
not silently re-introduce the primary calendar.

## Tasks move from Todoist to Nudge behind `NUDGE_API_TOKEN` (nudge#55)

**Decision (2026-12-11):** planning-agent uses Nudge
(kpanko/nudge) for tasks when `NUDGE_API_TOKEN` is set, and
Todoist otherwise. The chat agents get Nudge's nine task tools
from its MCP server (`/mcp`) through PydanticAI's `MCPToolset`,
rebuilt per run; a `process_tool_call` hook asks before every
tool that is not one of the four reads (so a tool Nudge adds
later asks too) and sends the same debug events as the Todoist
tools. A refusal from Nudge reaches the model as a failed tool
result (`tool_error_behavior="failed"`), like the Todoist tools'
`Error:` strings, without using up retries. The context
snapshot and the nightly replan use a small REST client
(`nudge_client.py`) instead, because they need fields (priority,
`doNotAutoReschedule`, time of day) that the MCP tools return
only as text. The inbox is Nudge's `inbox` id, with no lookup.

**Rationale:** The switch lets the change merge and deploy
before the owner's final Todoist import, and makes the cutover
(and a rollback) a Fly secret rather than a deploy. Nudge's MCP
tools already keep planning-agent's names, parameters and text
format, so the prompts need no new tool guidance.

**Limits:** Nudge has no durations or deadlines yet, so the
nightly replan places every Nudge item at
`NIGHTLY_DEFAULT_TASK_HOURS` with no deadline. Overdue means due
before today; high priority (p1), `doNotAutoReschedule` items
and items with a `no_reschedule` context are left alone. Remove
the Todoist path once Todoist is cancelled (Nudge M6).

## The overdue backlog is worked through in small groups

**Decision (2026-12-21, owner's choice):** The Sunday review sums
up a long overdue list, then takes up to 8 tasks at a time. For
tasks more than about 60 days overdue it suggests a restart, a
rarer rhythm or dropping the task instead of just a new date.
Two rules are in code (`reschedule_guard.py`), for both backends:
a `reschedule_tasks` call with more than 8 tasks is refused, and so
is a group the agent has said nothing about (once, so it cannot
loop). Neither reaches the user as an approval prompt. Overdue
lines in the snapshot say how many days overdue they are, so this
does not need the deferral counter, which only the nightly job
feeds and which is off. Tasks marked "no auto-reschedule" are left
alone unless the user names them; that is a prompt rule, and the
approval prompt flags them.

**Rationale:** Most of the backlog was repeating tasks about six
months old. Giving each a new date rebuilt the pile, and one
approval for all of it could not be judged.

## Chat runs on Opus 5.6 and shows text written before tool calls

**Decision (2026-12-21):** The default model is `claude-opus-5-6`
for chat and extraction. From Opus 5.5 on, longer text the model
writes before a tool call comes back as a thinking block, empty
unless the request asks for it, so an approval prompt could appear
with no explanation. The chat agents now send thinking display
`updates` (beta `thinking-display-updates-2026-08-18`), and web and
CLI show those blocks. Reasoning stays hidden.

**Limits:** Opus 5.6 needs 30-day data retention on the API
account. It also rejects a conversation whose system prompt, tools
or earlier messages change. Ours only appends
(`test_requests_ask_for_updates_and_only_append`), but a Nudge
deploy that changes its tools in the middle of a chat can break
that chat; tap "New session" to start another. To go back, set the
Fly secret `LLM_MODEL=anthropic:claude-opus-5-5` (and
`EXTRACTION_MODEL`).

## A chat outlives its connection

**Decision (2026-12-25, owner's choice):** A phone drops the page's
WebSocket when its screen turns off or another app comes forward,
and that used to end the session. The conversation now lives in a
`ChatSession` (`chat_session.py`), one per planning mode. A page that
connects gets the whole chat back, a running turn goes on without a
page, and an approval prompt waits instead of counting as "no". The
page reconnects by itself and keeps the screen on for 30 minutes
after the last touch. A session ends with "New session", or when a
new day has begun and it has been idle for 3 hours. A second page
takes the session over from the first.

**On disk:** the Fly machine stops when nobody is connected, so each
session is also written to `sessions/` in the data directory. It
holds whole conversations, so a `.gitignore` there keeps it out of
that directory's git history. If a turn was cut off by a restart, its
open tool calls are answered with "may or may not have happened",
and the model checks and asks again. Nothing is run twice by itself.

**Notes:** extraction used to run on disconnect. It now runs once the
page has been away for a minute, or on "New session". If the chat
goes on later, it runs again, and the summary replaces the first
one (`session_id` in the conversation file).

**Limits:** The chat belongs to the mode, not to an account, as the
app has one user. After changing the allowed account, or switching
between Todoist and Nudge, tap "New session".

## Claude reads the planning notes over MCP

**Decision (2026-12-27, owner's choice):** The owner is trying the
weekly review in Claude itself, with Nudge's planning skills. Those are
generic; what is personal stays in this app's data directory. So the
web app serves the existing `planning_context` tools at `/mcp`, on the
same files the chat here uses, and both can be compared on the same
notes.

**Access:** one key, made, replaced and turned off under "Connect
Claude" on the Settings page, so no Fly secret has to be set by hand.
Only its hash is kept, in `mcp/`, which the
history leaves out, so restoring old notes cannot revive a key. The web session does not open
`/mcp`. With no key, everything is refused.

**Safeguards:** reading tools are marked read-only, so Claude can be set
to ask before the others. The three tools that replace a whole document
refuse an empty one. Writes are committed in the data directory, so
"Change history" shows what Claude changed. The deployed image had no
git, so it kept no history until now; the Dockerfile installs it.

**Limits:** two sessions that write the same document at the same time
can overwrite each other; the last one wins, and the first may not be
in the history. A write whose commit fails still succeeds, with a
warning in the log. Rules changed over `/mcp` also steer the nightly
replan, which is off.

**Alternatives considered:** Moving the notes into Nudge now: a larger
change to this app, for a trial. If this app is retired, the notes move
there first.
