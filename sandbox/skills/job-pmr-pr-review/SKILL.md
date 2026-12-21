---
name: job-pmr-pr-review
description: Scheduled job that scans Jira for PMR action-item tickets labeled pmr-pr-pending (PR open, awaiting review) and pmr-pr-changes-requested (revision run needed), checks each linked GitHub PR via REST, and takes tiered action. For pending PRs: no action under 48h; PR comment + Jira status comment at 48h-7 days; CODEOWNERS review request + urgent comment at 7-14 days; failure issue at 14+ days. For stalled revision PRs (pmr-pr-changes-requested with no new commits): same tiers. Validates PR description contains required reviewer context (proposal sub-card, action item, incident evidence). Assigns initial reviewers from CODEOWNERS on new PRs with no reviewer. Detects CHANGES_REQUESTED reviewer state with org-membership trust verification, captures feedback into Jira for context, and swaps pmr-pr-pending to pmr-pr-changes-requested. Enforces a 3-cycle revision limit and sets pmr-ai-blocked on breach. Detects failing CI check runs: retests once first (flaky test guard), then on confirmed failure fetches the log via Prow Deck or GitHub Actions API, captures it into Jira, and sets pmr-pr-ci-failing for pmr-action-item to fix. Closes out tickets when PRs merge and records delivery on the proposal sub-card. Captures close reason and returns proposal sub-card to open state on close-without-merge. Documents gate enforcement per repository. Implements MCS-241 human PR review gate requirements. Use when asked to run the PMR PR review job, check for stalled PMR PRs, or when triggered by a cron/scheduled invocation. Trigger keywords - pmr-pr-pending, pmr-pr-changes-requested, pmr-pr-ci-failing, stalled PMR PR, CI failure, PR review nudge, job-pmr-pr-review, human review gate, MCS-241.
---

# Job: nudge reviewers on stalled PMR action-item PRs

This job is **Stage 7 automation** of the PMR action pipeline (MCS-46). It
closes the gap between a PR being opened by `pmr-action-item` and the PR
actually being reviewed and merged, and surfaces stalled revision runs so
they do not go unnoticed.

This job makes no code changes and opens no PRs. Its outputs are GitHub
comments, Jira label updates, Jira status comments, and — for escalations
or failures — GitHub Issues against `openshift-online/rosa-agent`.

Credentials are pre-injected. Do NOT run `gh auth login`. Per `AGENTS.md`,
all Jira calls go through the `jira` skill and all GitHub calls use
REST-only `gh api` (GraphQL is blocked).

## Label protocol

| Label | Meaning | Set by |
|---|---|---|
| `pmr-ai` | Is a PMR action item | Humans / intake |
| `pmr-ai-ready` | Proposal approved, ready to implement | `pmr-remediation-analysis` |
| `pmr-ai-wip` | Implementation in progress | `pmr-action-item` |
| `pmr-ai-blocked` | Unresolvable blocker or revision limit hit; human must re-queue | `pmr-action-item` / this job |
| `pmr-pr-pending` | PR open, awaiting review | `pmr-action-item` |
| `pmr-pr-changes-requested` | Reviewer left feedback; agent must revise | This job |
| `pmr-pr-ci-failing` | CI confirmed failing after retest; needs code fix | This job |
| `pmr-pr-merged` | PR merged, work complete | This job |
| `pmr-pr-closed-no-merge` | PR closed without merging; human triage required | This job |
| `pmr-pr-incomplete-desc` | PR description missing required reviewer context | This job |

## 1. Auth setup

Load the `jira` skill and run its auth-detection block once. Per `AGENTS.md`,
every Jira call in this skill MUST go through the resulting `$JB` base URL
and `jira` helper function.

For GitHub, all calls use `gh api` with REST endpoints only. No `gh pr view`,
`gh issue list`, or any other subcommand that uses GraphQL.

## 2. Scan Jira — two separate queries

Run both queries and process the results independently.

**Query A — pending PRs:**

```shell
jira -H "Content-Type: application/json" \
  -X POST "$JB/rest/api/3/search/jql" \
  -d '{
    "jql": "project IN (\"ROSAENG\", \"MCS\") AND labels = \"pmr-pr-pending\" AND labels NOT IN (\"pmr-ai-blocked\") AND statusCategory != Done ORDER BY updated ASC",
    "fields": ["summary", "labels", "status", "comment"],
    "maxResults": 50
  }'
```

**Query B — changes-requested (potential stalled revision runs):**

```shell
jira -H "Content-Type: application/json" \
  -X POST "$JB/rest/api/3/search/jql" \
  -d '{
    "jql": "project IN (\"ROSAENG\", \"MCS\") AND labels = \"pmr-pr-changes-requested\" AND labels NOT IN (\"pmr-ai-blocked\") AND statusCategory != Done ORDER BY updated ASC",
    "fields": ["summary", "labels", "status", "comment"],
    "maxResults": 50
  }'
```

If both queries return zero tickets, log totals and stop. This is a normal,
successful outcome.

## 3. For each ticket, resolve the PR URL and proposal sub-card

Fetch remote links on the ticket:

```shell
jira -H "Accept: application/json" \
  "$JB/rest/api/3/issue/<KEY>/remotelink"
```

Scan for a GitHub PR URL matching `https://github.com/<owner>/<repo>/pull/<number>`.
Use the first match.

**Validate the owner against the allow list** before making any GitHub call.
Permitted owners are: `openshift-online`, `openshift`. If the URL's owner is
not in this list, post a Jira comment noting the unexpected owner and skip the
ticket — do not modify labels.

While scanning remote links, also capture the **proposal sub-card URL** — a
Jira link matching `https://redhat.atlassian.net/browse/<KEY>` where the KEY
is not the action-item ticket itself. Store this as `PROPOSAL_KEY` for use in
steps 5a and 5b. If no proposal sub-card link is found, set `PROPOSAL_KEY=""`
and continue; absence is not an error at this stage.

If no PR URL is found:

- Post a Jira comment: "job-pmr-pr-review could not find a linked GitHub PR
  on this ticket. Manual triage required."
- Skip to the next ticket. Do not modify labels — a human needs to investigate.

## 3.5. Validate PR description content (MCS-241)

After resolving the PR URL, fetch the PR body and verify it contains the
required context for a human reviewer.

```shell
gh api repos/<owner>/<repo>/pulls/<pr-number> --jq '.body'
```

Check that the PR body contains **all three** of:

1. A link to the **approved proposal sub-card** (a `redhat.atlassian.net/browse/`
   URL — the sub-card, not the action-item ticket itself).
2. A link to the **parent PMR action item** Jira ticket (a
   `redhat.atlassian.net/browse/<KEY>` URL for this ticket or its parent epic).
3. A reference to **incident evidence** (a URL containing `pagerduty.com`,
   `grafana`, `splunk`, `kibana`, `datadog`, `prometheus`, or the words
   "incident", "alert", or "PMR").

If any are missing, do the following **once** (check for a prior
`🤖 PMR PR incomplete description` comment by `rosa-agent` on the PR — skip
if already posted):

```shell
# Post PR comment listing missing items
gh api repos/<owner>/<repo>/issues/<pr-number>/comments \
  -f body="This PR was opened by the rosa-agent PMR automation. The following required content appears to be missing from the PR description:

$(list each missing item)

A reviewer should be able to judge this change using only the PR description plus linked resources. Please update the description before review.

🤖 PMR PR incomplete description — job-pmr-pr-review"
```

Also post an ADF Jira comment recording the missing content and add label
`pmr-pr-incomplete-desc`:

```shell
jira -H "Content-Type: application/json" \
  -X PUT "$JB/rest/api/3/issue/<KEY>" \
  -d '{"update":{"labels":[{"add":"pmr-pr-incomplete-desc"}]}}'
```

**Do not block further processing** — validation runs alongside nudge logic,
not instead of it. If all three are present, remove `pmr-pr-incomplete-desc`
if it exists (it may have been set on a prior run before the description was
updated).

## 4. Check PR state via GitHub REST

Parse `<owner>`, `<repo>`, and `<pr-number>` from the PR URL, then:

```shell
gh api repos/<owner>/<repo>/pulls/<pr-number> \
  --jq '{state, merged, merged_at, created_at, updated_at,
         title, html_url, draft, head_sha: .head.sha,
         requested_reviewers: [.requested_reviewers[].login],
         requested_teams: [.requested_teams[].slug]}'
```

Fetch the review list (for CHANGES_REQUESTED detection and latest activity):

```shell
gh api "repos/<owner>/<repo>/pulls/<pr-number>/reviews" \
  --jq '[.[] | {user: .user.login, state, submitted_at, body}]'
```

For each reviewer, only their **most-recent** review counts — earlier reviews
are superseded. A PR has active CHANGES_REQUESTED if any reviewer's
most-recent review state is `CHANGES_REQUESTED` (and they have not since
approved).

Fetch inline review comments (line-level feedback):

```shell
gh api "repos/<owner>/<repo>/pulls/<pr-number>/comments" \
  --jq '[.[] | {user: .user.login, path, line, body, created_at}]'
```

Also fetch the commit list to detect revision activity (used in step 5d):

```shell
gh api "repos/<owner>/<repo>/pulls/<pr-number>/commits" \
  --jq '[.[] | {sha: .sha[:8], date: .commit.author.date}]'
```

Also fetch the list of **currently requested reviewers** — used in step 4b to
detect PRs with no reviewer assigned:

```shell
gh api repos/<owner>/<repo>/pulls/<pr-number> \
  --jq '{requested_reviewers: [.requested_reviewers[].login],
         requested_teams: [.requested_teams[].slug]}'
```

Also fetch check runs for the PR's head SHA — used in step 5f to detect CI
failures:

```shell
gh api "repos/<owner>/<repo>/commits/<head_sha>/check-runs?per_page=100" \
  --jq '[.check_runs[] | {id, name, status, conclusion, details_url, app_slug: .app.slug}]'
```

A check run is a **confirmed failure** if `conclusion` is `"failure"` or
`"error"` and `status` is `"completed"`. Ignore check runs that are still
`in_progress` or `queued`.

## 4b. Reviewer assignment (MCS-241)

Applies to tickets from **Query A** (`pmr-pr-pending`) where the PR is open
and has **no requested reviewers and no reviews yet** (both
`requested_reviewers` and `requested_teams` are empty, and the reviews list
from step 4 is empty).

This runs once per PR. Check for a prior `🤖 PMR reviewer assigned` comment
by `rosa-agent` on the PR — skip if already posted.

Fetch and parse CODEOWNERS for the repo:

```shell
gh api repos/<owner>/<repo>/contents/CODEOWNERS \
  | python3 -c "import sys,json,base64; print(base64.b64decode(json.load(sys.stdin)['content']).decode())"
```

Parse all individual GitHub logins from the catch-all (`*`) and any
path-specific lines matching the files changed in this PR:

```shell
gh api repos/<owner>/<repo>/pulls/<pr-number>/files --jq '[.[].filename]'
```

Filter out team slugs (contain `/`) — only request individual logins, as
team review requests require org admin. Deduplicate. If the list is empty
(no CODEOWNERS or no parseable logins), skip assignment and log the reason.

Request review from the resolved logins:

```shell
gh api repos/<owner>/<repo>/pulls/<pr-number>/requested_reviewers \
  -X POST -f "reviewers[]=<login>"
```

If the request succeeds, post a Jira status comment and a brief PR comment:

```shell
gh api repos/<owner>/<repo>/issues/<pr-number>/comments \
  -f body="Reviewer(s) assigned from CODEOWNERS: <logins>.

🤖 PMR reviewer assigned — job-pmr-pr-review"
```

If the request returns non-200, log the reason and skip — do not retry.

## 5. Branch on PR state

### 5a. Merged

When `merged == true`:

1. Remove `pmr-pr-pending` (or `pmr-pr-changes-requested`) and add
   `pmr-pr-merged`:

   ```shell
   jira -H "Content-Type: application/json" \
     -X PUT "$JB/rest/api/3/issue/<KEY>" \
     -d '{"update":{"labels":[{"remove":"pmr-pr-pending"},{"add":"pmr-pr-merged"}]}}'
   ```

2. Transition the ticket to Done:

   ```shell
   jira -H "Accept: application/json" "$JB/rest/api/3/issue/<KEY>/transitions"
   # Pick the transition whose name matches "Done" or "Closed" (case-insensitive)
   jira -H "Content-Type: application/json" \
     -X POST "$JB/rest/api/3/issue/<KEY>/transitions" \
     -d '{"transition":{"id":"<done-transition-id>"}}'
   ```

3. Post an ADF Jira comment: "PR merged: `<PR title>` (`<PR URL>`). Ticket
   is now complete. 🤖 job-pmr-pr-review"

4. **Record delivery on the proposal sub-card** (MCS-241). If `PROPOSAL_KEY`
   was resolved in step 3, post an ADF comment on that sub-card:

   ```shell
   jira -H "Content-Type: application/json" \
     -X POST "$JB/rest/api/3/issue/<PROPOSAL_KEY>/comment" \
     -d '{"body":{"type":"doc","version":1,"content":[{"type":"paragraph","content":[{"type":"text","text":"Delivery recorded: PR <PR URL> merged. Action item <KEY> is complete. Note: merge records delivery only — effectiveness is tracked separately via PMR program review. 🤖 job-pmr-pr-review"}]}]}}'
   ```

   If `PROPOSAL_KEY` is empty, skip this step silently — the merge comment on
   the action-item ticket is sufficient.

5. Skip all other logic for this ticket.

### 5b. Closed without merge (MCS-241)

When `state == "closed"` and `merged == false`:

1. **Capture the close reason.** Fetch the last 5 PR comments to find the
   most recent human comment (exclude `rosa-agent` bot comments) — this is
   the most likely reason for the close:

   ```shell
   gh api "repos/<owner>/<repo>/issues/<pr-number>/comments?per_page=20" \
     --jq '[.[] | select(.user.login != "rosa-agent")] | last | {user: .user.login, body, created_at}'
   ```

   Truncate the body to 500 characters for the Jira comment.

2. Remove `pmr-pr-pending` or `pmr-pr-changes-requested` from the ticket.
   Add label `pmr-pr-closed-no-merge`:

   ```shell
   jira -H "Content-Type: application/json" \
     -X PUT "$JB/rest/api/3/issue/<KEY>" \
     -d '{"update":{"labels":[{"remove":"pmr-pr-pending"},{"remove":"pmr-pr-changes-requested"},{"add":"pmr-pr-closed-no-merge"}]}}'
   ```

3. Post an ADF Jira comment recording the reason and required follow-up:
   "PR `<URL>` closed without merging. Last human comment by `<login>`
   at `<timestamp>`: `<body excerpt>`. Manual triage required: decide whether
   to re-implement (re-queue the action item), close the ticket as won't-fix,
   or escalate. 🤖 job-pmr-pr-review"

4. **Return the proposal sub-card to a defined state** (MCS-241). If
   `PROPOSAL_KEY` is set, post a Jira comment on the sub-card:
   "Associated PR `<URL>` was closed without merging. Reason (last human
   comment): `<excerpt>`. Proposal sub-card returned to open — human triage
   required. 🤖 job-pmr-pr-review"

   If the sub-card is in a Done status, do not transition it — only comment.
   The human reviewer decides the next state.

5. Skip nudge logic.

### 5c. Open with active CHANGES_REQUESTED (from pending query only)

Applies only to tickets from **Query A** (`pmr-pr-pending`) where any
reviewer's most-recent review state is `CHANGES_REQUESTED`.

**Reviewer trust check (MCS-241 / MCS-242).** Before acting on
CHANGES_REQUESTED, verify that the reviewer is a trusted human — not a bot
or unrecognized actor. For each reviewer with CHANGES_REQUESTED:

```shell
gh api users/<login> --jq '{login, type}'
```

Skip any reviewer where `type` is `"Bot"`. For human reviewers, also check
org membership to filter out external contributors:

```shell
gh api orgs/openshift-online/members/<login> -i 2>/dev/null | head -1
# Returns 204 if member, 404 if not, 302 if requester lacks membership
```

A reviewer is **trusted** if they are a human (`type == "User"`) AND either:

- Are a member of `openshift-online` org (HTTP 204), OR
- Their login appears in the repo's CODEOWNERS file.

If **none** of the CHANGES_REQUESTED reviewers are trusted (all bots or
external actors), do not process CHANGES_REQUESTED for this ticket on this
run. Post a Jira comment: "CHANGES_REQUESTED detected but reviewer(s) `<logins>`
could not be verified as trusted org members. Skipping automated revision
pending MCS-242 trust model. Human review of reviewer identity required.
🤖 job-pmr-pr-review"

If the org membership check returns a non-200/204/404 HTTP code (e.g., 302
or 403, meaning the token lacks org-read scope), treat the reviewer as
trusted by default and proceed — log a note that trust verification was
skipped due to insufficient scope.

**Before acting**, check for a recent bot comment with sentinel
`🤖 PMR PR changes-requested` posted within the last 24 hours — skip if
already flagged.

**Check revision cycle count:** Count this job's prior Jira comments on
this ticket that contain the sentinel `🤖 PMR PR changes-requested`. If the
count is **3 or more**, the revision limit has been reached:

```shell
# Instead of setting changes-requested again:
# 1. Post escalation comment on the PR:
gh api repos/<owner>/<repo>/issues/<pr-number>/comments \
  -f body="**[Revision limit reached]**

This PR has gone through 3 automated revision cycles without satisfying
reviewer requests. Further automated revision attempts have been stopped.
Human triage is required to decide whether to continue, reassign, or close.

🤖 PMR PR changes-requested — job-pmr-pr-review"

# 2. Post Jira comment explaining the limit
# 3. Remove pmr-pr-pending, add pmr-ai-blocked (stops all cron retries)
jira -H "Content-Type: application/json" \
  -X PUT "$JB/rest/api/3/issue/<KEY>" \
  -d '{"update":{"labels":[{"remove":"pmr-pr-pending"},{"add":"pmr-ai-blocked"}]}}'
```

If under the limit, proceed with the normal CHANGES_REQUESTED flow:

1. **Capture reviewer feedback into Jira** (context preservation for the
   revision run). Build a combined summary of all CHANGES_REQUESTED review
   bodies and inline comments, grouped by reviewer. Post as an ADF Jira
   comment including: PR URL and title; for each reviewer: login, review body,
   and inline comments (file:line → body). Close with:
   "Review feedback captured for revision run. 🤖 PMR PR changes-requested
   — job-pmr-pr-review"

2. **Swap the label:**

   ```shell
   jira -H "Content-Type: application/json" \
     -X PUT "$JB/rest/api/3/issue/<KEY>" \
     -d '{"update":{"labels":[{"remove":"pmr-pr-pending"},{"add":"pmr-pr-changes-requested"}]}}'
   ```

3. **Post PR acknowledgment comment:**

   ```shell
   gh api repos/<owner>/<repo>/issues/<pr-number>/comments \
     -f body="Thanks for the review. This PR was opened by the rosa-agent PMR automation. The requested changes have been logged on the Jira ticket and a revision run will address them.

   🤖 PMR PR changes-requested — job-pmr-pr-review"
   ```

4. Skip nudge tiers for this ticket on this run.

### 5d. Open with CHANGES_REQUESTED stalled (from changes-requested query)

Applies to tickets from **Query B** (`pmr-pr-changes-requested`) where the
PR is still open.

Detect whether a revision run has started by comparing the PR's most-recent
commit timestamp against the timestamp of the Jira comment that set the
`pmr-pr-changes-requested` label (the comment containing the sentinel
`🤖 PMR PR changes-requested`).

```text
hours_since_label_set = now - timestamp_of_last_changes_requested_comment
most_recent_commit_date = latest commit's author date from step 4
revision_started = most_recent_commit_date > timestamp_of_last_changes_requested_comment
```

If `revision_started == true`: the agent is actively working the revision.
No action needed — skip this ticket.

If `revision_started == false`: the revision run has not yet started or
stalled. Apply the same tiered escalation as step 6 (nudge tiers), using
`hours_since_label_set` as the age:

- Under 48h: no action (too early).
- 48h–7 days: Tier 1 comment on the PR + Jira status comment.
- 7–14 days: Tier 2 (CODEOWNERS review request + escalated comment + Jira).
- Over 14 days: Tier 3 (all of Tier 2 + failure issue against
  `openshift-online/rosa-agent`).

Use the sentinel `🤖 PMR PR review nudge (revision stalled)` for dedup
checks on this path.

### 5f. Open with failing CI check runs

Applies to tickets from **Query A** (`pmr-pr-pending`) that are open, have no
active CHANGES_REQUESTED (would have been caught by 5c), and have one or more
completed-failed check runs from step 4.

Skip this step if `pmr-pr-ci-failing` is already on the ticket — that means
a fix run has already been triggered and `pmr-action-item` is handling it.

**Check for a prior retest comment** by this bot on the PR — fetch PR comments
and look for the sentinel `🤖 PMR CI retest triggered` posted by `rosa-agent`:

```shell
gh api "repos/<owner>/<repo>/issues/<pr-number>/comments" \
  --jq '[.[] | select(.user.login == "rosa-agent") | {created_at, body}]'
```

**Case A — No prior retest comment (first time seeing this failure):**

Trigger a retest. Determine check runner type from the failing check run's
`details_url`:

- **Prow** (`details_url` contains `prow.ci.openshift.org`): post a `/retest`
  comment on the PR. Prow bot picks this up and re-runs all failed jobs.

  ```shell
  gh api repos/<owner>/<repo>/issues/<pr-number>/comments \
    -f body="/retest"
  ```

- **GitHub Actions** (`details_url` is a `github.com/...` URL): use the
  re-run API. Parse the `run_id` from `details_url`, then:

  ```shell
  gh api repos/<owner>/<repo>/actions/runs/<run_id>/rerun-failed-jobs -X POST
  ```

After triggering, post a PR comment and a Jira comment so the state is
recorded:

```shell
# PR comment
gh api repos/<owner>/<repo>/issues/<pr-number>/comments \
  -f body="CI failure detected on this PMR automation PR. Triggering a retest to rule out flakiness before attempting a code fix.

Failing checks:
$(for each failing check: - <name>)

🤖 PMR CI retest triggered — job-pmr-pr-review"
```

```shell
# Jira comment (ADF)
# "CI failure detected on PR <URL>. Retest triggered for: <check names>.
#  If still failing on next run, failure log will be captured and a fix attempted."
```

Do not set any label yet. Skip remaining steps for this ticket this run.

**Case B — Prior retest comment exists AND checks are still failing:**

This is a confirmed real failure (not flaky). Now fetch the failure log.

**For Prow jobs** — parse `job_name` and `job_id` from `details_url`:

```text
https://prow.ci.openshift.org/view/gs/<bucket>/pr-logs/pull/<org_repo>/<pr>/<job_name>/<job_id>
```

Fetch the log:

```shell
curl -sS "https://prow.ci.openshift.org/log?job=<job_name>&id=<job_id>"
```

**For GitHub Actions jobs** — fetch via the jobs API (returns plain text, no
zip extraction needed):

```shell
gh api repos/<owner>/<repo>/actions/jobs/<job_id>/logs
```

Truncate log output to the last 200 lines if it exceeds that — the tail
contains the actual error.

**Capture the failure into Jira** (context preservation for the fix run, same
pattern as CHANGES_REQUESTED feedback):

Post an ADF Jira comment containing:

- PR URL and failing check names
- Truncated log tail (last 200 lines, in a code block)
- Closing line: "CI failure log captured for fix run.
  🤖 PMR CI retest triggered — job-pmr-pr-review"

**Set the label:**

```shell
jira -H "Content-Type: application/json" \
  -X PUT "$JB/rest/api/3/issue/<KEY>" \
  -d '{"update":{"labels":[{"add":"pmr-pr-ci-failing"}]}}'
```

Note: `pmr-pr-pending` stays on the ticket — the CI fix is an additional
state, not a replacement. `pmr-action-item`'s CI-fix mode will remove
`pmr-pr-ci-failing` and leave `pmr-pr-pending` when it pushes a fix.

**Post a PR comment** noting that the failure is confirmed and a fix run
will be triggered:

```shell
gh api repos/<owner>/<repo>/issues/<pr-number>/comments \
  -f body="CI failure confirmed after retest. The failure log has been captured on the Jira ticket and an automated fix run will be triggered.

🤖 PMR CI retest triggered — job-pmr-pr-review"
```

**Case C — Prior retest comment exists AND checks are now green:**

The failure was flaky. No code fix needed. No action — skip this ticket.

### 5g. Open, CI green, no CHANGES_REQUESTED (awaiting initial review)

Applies to tickets from **Query A** where there is no active CHANGES_REQUESTED
and all check runs are green (or none have completed yet).

Calculate staleness:

```text
hours_open = now - pr.created_at
latest_activity = max(pr.updated_at, most-recent review's submitted_at if any)
hours_stale = now - latest_activity
```

Apply nudge tiers in step 6.

## 6. Nudge tiers (steps 5d and 5g)

Before posting any PR or Jira comment, check for a recent bot comment to
avoid spamming. Fetch existing PR comments:

```shell
gh api "repos/<owner>/<repo>/issues/<pr-number>/comments" \
  --jq '[.[] | select(.user.login == "rosa-agent") | {created_at, body}]'
```

If a comment whose body contains the sentinel `🤖 PMR PR review nudge` was
posted within the last 24 hours, skip all nudge actions for this ticket this
run.

### Tier 0 — Under 48 hours

No action. Too early to nudge. Log "skipped: PR too new".

### Tier 1 — 48 hours to 7 days

**Post a PR comment:**

```shell
gh api repos/<owner>/<repo>/issues/<pr-number>/comments \
  -f body="This PR was opened by the rosa-agent PMR automation and is awaiting review.

**Ticket:** <JIRA-KEY> — <ticket summary>
**PR age:** <N> days

If you have capacity, a review here would prevent this PMR action item from stalling.

🤖 PMR PR review nudge — job-pmr-pr-review"
```

**Post a Jira status comment** noting nudge sent and PR age.

### Tier 2 — 7 to 14 days

**Request review from CODEOWNERS** (if present). Fetch and parse:

```shell
gh api repos/<owner>/<repo>/contents/CODEOWNERS \
  | python3 -c "import sys,json,base64; print(base64.b64decode(json.load(sys.stdin)['content']).decode())"
```

Parse the `*` catch-all line. Request review from individual logins
(team slugs require org admin and may be blocked):

```shell
gh api repos/<owner>/<repo>/pulls/<pr-number>/requested_reviewers \
  -f "reviewers[]=<login>"
```

If CODEOWNERS is absent or the reviewer request returns non-200, skip it
(log the reason) and continue with the comment.

**Post an escalated PR comment** noting urgency and PR age.

**Post an escalated Jira comment** noting Tier 2 escalation.

### Tier 3 — Over 14 days

All Tier 2 actions, plus file a GitHub Issue:

```shell
gh api repos/openshift-online/rosa-agent/issues \
  -f title="PMR PR stalled >14 days: <JIRA-KEY>" \
  -f body="A PMR action-item PR has been open for over 14 days with no review.

- **Jira ticket:** <JIRA-KEY> — <ticket summary>
- **PR:** <PR URL>
- **PR age:** N days
- **Nudges sent:** Tier 1 (48h), Tier 2 (7d), Tier 3 (14d)

Human escalation needed.

🤖 Filed by job-pmr-pr-review"
```

## 7. Output summary

```text
job-pmr-pr-review summary:
  Tickets scanned (pending):          N
  Tickets scanned (changes-req):      M
  Merged (closed):                    K
  Closed no-merge:                    J
  Changes-requested flagged:          X
  Changes-req trust check failed:     T
  Revision limit hit (blocked):       L
  Revision stalled — nudged:          Y
  CI retest triggered:                C
  CI failure confirmed (fix queued):  F
  CI was flaky (resolved):            G
  Reviewers assigned (4b):            A
  Incomplete desc flagged (3.5):      I
  Tier 0 (too new):                   P
  Tier 1 nudged:                      Q
  Tier 2 escalated:                   R
  Tier 3 escalated:                   S
  Deduped (skipped):                  D
  Errors:                             E
```

## 8. Gate enforcement documentation (MCS-241)

This job enforces the **review gate in pipeline logic** by never merging
or approving PRs and by routing all outcomes back to Jira. The complementary
**branch protection gate** (making the GitHub merge button itself non-clickable
without approval) is per-repository and must be configured separately.

Current enforcement status per repository (update this table as branch
protection is added):

| Repository | Branch protection rule | Requires approval | Configured? |
|---|---|---|---|
| `openshift-online/rosa-agent` | `main` | 1 human approval | To be verified — see MCS-208 |
| `openshift/rosa-cli` | `main` | Inherited org default | To be verified — see MCS-208 |

**rosa-agent cannot approve or merge its own PR** because:

- GitHub does not allow a PR author to approve their own PR (enforced by platform).
- This job's guardrails explicitly prohibit merge/approve actions.
- Branch protection `dismiss_stale_reviews` and `require_code_owner_reviews`
  settings, once configured per MCS-208, provide a second enforcement layer.

If you discover a repository where branch protection is absent or misconfigured,
file a GitHub Issue against `openshift-online/rosa-agent` documenting the gap
and reference MCS-208.

## On any failure

If any step fails in a way that stops the job:

```shell
gh api repos/openshift-online/rosa-agent/issues \
  -f title="job-pmr-pr-review failure: <one-line summary>" \
  -f body="The PMR PR review job failed.

- Stage: <auth | scan | resolve-pr | check-state | nudge | ...>
- Ticket (if any): <JIRA-KEY>
- PR (if any): <URL>
- Command that failed: <command>
- Error output: <verbatim error, including HTTP status>

🤖 Filed automatically by a failed job-pmr-pr-review run."
```

Then stop. Never retry around a failure. A run finding no tickets is NOT a failure.

## Guardrails

- Never edit, merge, close, or reopen a PR. This job only comments and
  requests reviewers.
- Never approve a PR. rosa-agent must not approve its own PRs (MCS-241).
- Never remove `pmr-pr-pending` unless the PR is merged, closed, or has
  active CHANGES_REQUESTED. Never remove `pmr-pr-changes-requested` unless
  merged, closed, or revision limit hit.
- `pmr-pr-ci-failing` is added alongside `pmr-pr-pending` (not instead of it)
  — both labels coexist while the fix run is in progress. `pmr-action-item`
  removes `pmr-pr-ci-failing` when it pushes the fix.
- Never attempt a CI fix if `pmr-pr-ci-failing` is already on the ticket —
  a fix run is already in flight.
- Never nudge a PR more than once per 24 hours (the dedup checks in steps 5c
  and 6).
- Revision limit is 3 cycles — do not raise it without updating this skill.
- Never retry past a `403` or `policy_denied` — file failure issue and stop.
- Never act on CHANGES_REQUESTED from a reviewer identified as a bot (`type == "Bot"`).
- Never transition a closed proposal sub-card — only comment on it (MCS-241).
- `pmr-pr-incomplete-desc` is advisory — do not block nudge or revision logic
  on its presence.

## Related

- **`pmr-action-item`**: Opens the PR (sets `pmr-pr-pending`), handles
  revision runs (`pmr-pr-changes-requested`), sets `pmr-ai-wip`/`pmr-ai-blocked`
- **`pmr-remediation-analysis`**: Sets `pmr-ai-ready` (Stage 2)
- **MCS-1516**: Initial design ticket for this job
- **MCS-1517**: Resilience improvements (this implementation)
- **MCS-241**: Human PR review gate and merge criteria (implemented in this skill)
- **MCS-242**: Reviewer trust model spike (trust check in step 5c references this)
- **MCS-208**: Branch protection gate investigation (gate enforcement section 8)
- **MCS-46**: PMR action pipeline (parent epic)

---

🤖 *MCS-1516 / MCS-1517 / MCS-241: PMR PR review nudge job + human review gate*
