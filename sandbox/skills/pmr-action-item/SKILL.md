---
name: pmr-action-item
description: Investigate and resolve a PMR (Post-Mortem Review) action-item Jira ticket (labels pmr-ai and pmr-ai-ready) assigned to the rosa-agent user - read the ticket, claim it with pmr-ai-wip, transition to In Progress, fork the repo, implement on a feature branch, run security review, then critical code review with a different model, implement review findings, re-run security check, and open a PR. Also handles revision runs (pmr-pr-changes-requested) when a reviewer requests changes, and CI-fix runs (pmr-pr-ci-failing) when job-pmr-pr-review confirms a real CI failure after retest. Sets pmr-ai-blocked when hitting an unresolvable blocker so cron jobs stop retrying. Built for per-ticket invocation (one issue key per run). Trigger keywords - PMR, PMR-AI, PMR action item, pmr-ai, pmr-ai-ready, pmr-pr-changes-requested, pmr-pr-ci-failing, post-mortem action item, investigate ticket, action item ticket, address review feedback, fix CI failure.
---

# PMR action item: investigate a ticket, fix it, PR it

This skill handles one Jira ticket per run - a PMR (Post-Mortem Review)
action item labeled `pmr-ai` and `pmr-ai-ready`, assigned to the `rosa-agent` user. It is not
itself a scheduled job: it takes a single issue key and works that one
ticket end to end. A future enumerator/CronJob could discover every open
`pmr-ai-ready` ticket assigned to `rosa-agent` and invoke this skill once per key
(mirroring how `job-image-vuln-check` fans out over its target list), but
that enumeration is out of scope here.

This skill runs in three modes, detected automatically in step 2:

- **Initial run** (`pmr-ai-ready` label, no other mode labels): fresh
  implementation on a new branch ending with an open PR.
- **Revision run** (`pmr-pr-changes-requested`): a reviewer requested changes.
  The agent returns to the branch, addresses feedback, re-enters review cycle.
- **CI-fix run** (`pmr-pr-ci-failing`): job-pmr-pr-review confirmed a real CI
  failure after retest. The agent checks out the existing branch, reads the
  failure log, fixes the code, and pushes.

**Label protocol for this skill:**

| Label | Meaning | Set by |
|---|---|---|
| `pmr-ai-wip` | Run in progress; skip on cron re-fire | This skill (step 2) |
| `pmr-ai-blocked` | Unresolvable blocker; human must re-queue | This skill (step 10) |
| `pmr-pr-ci-failing` | CI confirmed failing; fix run in progress | This skill removes it (CI-fix mode) |
| `pmr-pr-pending` | PR open, awaiting review | This skill (step 12) |

**The `pmr-ai-ready` label indicates:**

- The ticket has been through the proposal stage (`pmr-remediation-analysis` skill)
- A structured remediation proposal exists as a Jira comment
- The ticket is awaiting human grooming-gate approval (or has already been approved)

**Grooming gate approval — comment-based detection:**

The grooming gate is approved when a human leaves a comment on the ticket that
both mentions `rosa-agent` and contains an approval signal. The check is
case-insensitive and partial-match — it does NOT require an exact phrase.

Approval signals (any one is sufficient): `approved`, `lgtm`, `looks good`,
`go ahead`, `ship it`, `implement`, `proceed`, `yes`.

A matching comment looks like any of these:

- "@rosa-agent approved"
- "lgtm, @rosa-agent go ahead"
- "@rosa-agent looks good to me, ship it"

**For cron/enumerator use:** any script that feeds issue keys to this skill MUST
scan ticket comments for the approval signal described above. Tickets whose
most-recent non-approval comment is *newer* than their most-recent approval
comment are considered "changes requested" and must NOT be handed to this skill.

Example enumerator logic (pseudocode):

```text
# 1. Find candidates: pmr-ai-ready, Refinement or To Do status, not wip/blocked
JQL: project IN ("ROSAENG", "MCS") AND labels = "pmr-ai" AND labels = "pmr-ai-ready"
     AND labels NOT IN ("pmr-ai-wip", "pmr-ai-blocked")
     AND statusCategory IN ("To Do", "In Progress")  -- "Refinement" maps to "To Do"
     ORDER BY created ASC

# 2. For each candidate: fetch comments
GET $JB/rest/api/3/issue/<KEY>/comment

# 3. Scan comments for approval signal (case-insensitive)
#    - body text contains "rosa-agent" (or "@rosa-agent")
#    - AND body text matches one of: approved, lgtm, looks good, go ahead, ship it,
#      implement, proceed, yes
#    Consider only the LATEST approval comment and the LATEST non-bot comment.
#    If the latest non-bot comment is newer than the latest approval comment,
#    assume changes were requested — skip this ticket.

# 4. If approved: hand the issue key to pmr-action-item skill
```

Shell snippet for the approval-comment scan:

```shell
COMMENTS=$(jira -H "Accept: application/json" "$JB/rest/api/3/issue/<KEY>/comment")

# python3 -I approach (safe with untrusted input):
python3 -I - "$COMMENTS" <<'PYEOF'
import sys, json, re

comments_json = sys.argv[1]
data = json.loads(comments_json)
comments = data.get("comments", [])

APPROVAL_RE = re.compile(r'rosa.?agent', re.IGNORECASE)
SIGNAL_RE = re.compile(
    r'\b(approved|lgtm|looks\s+good|go\s+ahead|ship\s+it|implement|proceed|yes)\b',
    re.IGNORECASE)

latest_approval_ts = ""
latest_nonbot_ts = ""

for c in comments:
    ts = c.get("created", "")
    author_type = c.get("author", {}).get("accountType", "atlassian")
    body = ""
    # ADF body — extract plain text from paragraph nodes
    for node in c.get("body", {}).get("content", []):
        for inline in node.get("content", []):
            if inline.get("type") == "text":
                body += inline.get("text", "")

    if author_type != "app":  # skip bot/app comments
        if ts > latest_nonbot_ts:
            latest_nonbot_ts = ts
        if APPROVAL_RE.search(body) and SIGNAL_RE.search(body):
            if ts > latest_approval_ts:
                latest_approval_ts = ts

if latest_approval_ts and latest_approval_ts >= latest_nonbot_ts:
    print("APPROVED")
else:
    print("NOT_APPROVED")
PYEOF
```

Retrieval/mechanics that are genuinely deterministic (fork sync, failure
reporting) are scripted below, exactly like the other job skills in this
repo. Everything else - reading the ticket, finding the right repo, writing
the fix, deciding whether it's safe to ship - is your own judgment, not
scripted.

**This entire run is non-interactive.** It's invoked as `claude
--dangerously-skip-permissions --print "<prompt>"` (directly by a human, or
later by a cron-driven sandbox) with no one watching and no terminal to type
into. There is no human to answer a question or approve a step at any point
before step 8 - the PR itself is the first and only place a human reviews
this run's work. Never pause expecting input, and never phrase anything as a
question you expect a reply to. Every "I don't know X" case below has exactly
two non-interactive outs: a missing/invalid invocation (no issue key, an
unrecognized key, etc.) is a usage error - stop and `file_failure_issue`
(the Failures section below); anything ticket-specific you can't resolve on your own (which
repo, an unsafe finding, failing tests, a blocked endpoint) is a blocker -
stop and comment on the ticket (step 7). Never guess past either case just to
keep moving.

## 1. Get your target

You need a single Jira issue key (e.g. `/pmr-action-item ROSAENG-62312`, or
named in the invoking prompt). **Never guess a key.** If none was given, this
is a usage error, not a blocker to negotiate with the ticket - there's no
ticket yet to comment on. Stop and report it via `file_failure_issue` (see
the Failures section below): a human reads that later, not a live prompt.

**Validate the key format** before using it anywhere. It must match
`^[A-Z][A-Z0-9]+-[0-9]+$` (e.g. `ROSAENG-62312`, `MCS-207`). If it doesn't,
this is a usage error — stop and `file_failure_issue`. Never interpolate an
unvalidated key into shell commands or Jira API paths.

## 2. Read the ticket, claim it, detect run mode

Per `AGENTS.md`, any Jira call MUST go through the `jira` skill - load it now
and run its auth-detection block once. Then:

`GET $JB/rest/api/3/issue/<ISSUE-KEY>`

**Validate labels:**

- Confirm `pmr-ai` is present. If not → stop and report via `file_failure_issue`
  (bad invocation - this skill is only for PMR action items).
- If `pmr-ai-blocked` is present → stop. This ticket is parked for human
  triage. Do not comment; do not `file_failure_issue`. Log "skipped: pmr-ai-blocked" and exit.
- If `pmr-ai-wip` is present → another run is already in progress. Stop
  without action to avoid a duplicate run.
- **Detect run mode:**
  - `pmr-pr-changes-requested` present → **revision run**. Claim the ticket
    (add `pmr-ai-wip`) then skip to [Revision mode](#revision-mode).
  - `pmr-pr-ci-failing` present → **CI-fix run**. Claim the ticket
    (add `pmr-ai-wip`) then skip to [CI-fix mode](#ci-fix-mode).
  - `pmr-ai-ready` present, neither mode label present → **initial run**.
    Claim the ticket and continue with step 3.
  - None of the above → the ticket hasn't completed the proposal stage
    (`pmr-remediation-analysis` skill). This is a ticket-specific condition,
    not a job failure — comment on the ticket (step 10 style) that it's
    missing `pmr-ai-ready` and stop. Do **not** call `file_failure_issue`;
    the enumerator JQL includes `pmr-ai-ready` so cron can't hit this path,
    making `file_failure_issue` spam-on-every-run.

**Claim the ticket** (do this once, immediately after the label checks pass,
before any code or repo work):

```shell
# Add pmr-ai-wip to signal this run is in progress
jira -H "Content-Type: application/json" \
  -X PUT "$JB/rest/api/3/issue/<ISSUE-KEY>" \
  -d '{"update":{"labels":[{"add":"pmr-ai-wip"}]}}'
```

The In Progress transition follows in step 2b.

**Read the ticket content:**

- Read the full description and every comment — the work to do is described
  there, not inferred from the summary line alone.
- **Check for the remediation proposal comment now.** Search the ticket's
  comments for one beginning with the exact marker:
  `PMR Remediation Analysis: Proposal complete — pmr-ai-ready tagged.`
  This comment is posted by `pmr-remediation-analysis` step 8 before the
  `pmr-ai-ready` tag is applied. If no such comment exists, this is a step 10
  blocker — comment on the ticket that the proposal comment is missing and stop.
  Do not proceed to implementation: the ticket may be misconfigured, or the
  skill may have posted to stdout only. Checking here (not at step 7) avoids
  wasting a full implementation run on a misconfigured ticket.
- **Do not self-assign the ticket.** Assignment to `rosa-agent` is expected
  to already be set by whatever triggered this run - never call `PUT
  .../assignee` yourself. If the ticket is assigned to someone else, stop
  there — remove `pmr-ai-wip`, note it in the final output, and exit; don't
  `file_failure_issue` for this, it isn't a failure.

## 2b. Transition ticket to In Progress

Immediately transition the Jira ticket to **In Progress**. This is the
distributed lock: a second cron run that picks up the same ticket from the "To
Do" queue will find it already In Progress and skip it (because the enumerator
filters by `statusCategory = "To Do"`).

**Get the available transitions:**

```shell
jira -H "Accept: application/json" \
  "$JB/rest/api/3/issue/<ISSUE-KEY>/transitions"
```

Find the transition whose `name` is `"In Progress"` (or the nearest equivalent
in this project's workflow — look for `to.statusCategory.key = "indeterminate"`).
Extract its numeric `id`.

**Apply the transition:**

```shell
jira -H "Content-Type: application/json" \
  -X POST "$JB/rest/api/3/issue/<ISSUE-KEY>/transitions" \
  -d '{"transition":{"id":"<id from above>"}}'
```

**Interpret the response by status:**

- **2xx** → transition succeeded; continue.
- **400 or 409** → likely a workflow constraint or race (the ticket left "To Do"
  before this POST arrived). Stop quietly; do not call `file_failure_issue` —
  this is the race-condition guard working as designed.
- **401 or 403** → access error. This is a step 10 blocker: comment on the
  ticket and stop. Do not mistake a proxy denial for a race loss.

**Race condition note:** The Jira transition is a fast-path filter, not a hard
mutex. If "In Progress" is a global transition in this Jira workflow (reachable
from any status), a second run's POST will also succeed and both runs will
proceed past 2b. Jira provides no compare-and-swap for transitions. The hard,
atomic lock comes one step later in git (step 4):

```shell
git push --force-with-lease=refs/heads/${BRANCH}: origin "HEAD:refs/heads/${BRANCH}"
```

The empty expected value after the colon tells the server to reject the push
unless the remote ref does not yet exist. This is evaluated atomically by the
git server — the second run's push is rejected even when both runs are on
identical commits. **A rejected push means this run lost the race: transition
the ticket back to "To Do" and stop.** No ticket comment is needed; the other
run holds the lock and will comment if it hits a blocker.

**After a successful 2xx transition,** continue to step 3.

## 3. Identify the target repository

This is inference, not a script: look for an explicit `owner/repo` or GitHub
URL in the description/comments, the Jira project/component naming
conventions, or linked issues. If you genuinely cannot determine which repo
the ticket concerns, that's a blocker - go to step 10 (comment on the ticket
asking for the repo) rather than guessing one.

From this point on, `$UPSTREAM` is the owner/repo identified above (e.g.
`openshift-online/some-repo`) and `$FORK` is `rosa-agent/<repo-name>`.

## 3a. Check for an existing PR or branch (deduplication)

Now that you know `$UPSTREAM` and `$FORK`, check whether a prior run already
handled this ticket. This step runs after step 3 (not before) because PMR PRs
are opened from the fork against the upstream repo for the ticket's own target —
not against `openshift-online/rosa-agent`.

**Single API call covers all states** — open, merged, and closed-unmerged:

```shell
BRANCH="pmr-action-item/${ISSUE_KEY}"
PR_RESULT=$(gh api \
  "repos/${UPSTREAM}/pulls?head=rosa-agent:${BRANCH}&state=all" \
  --jq '.[0] | {number, html_url, state, merged_at}')
```

**Check for an existing branch** on the fork:

```shell
gh api "repos/${FORK}/branches/${BRANCH}" --jq '.name' >/dev/null 2>&1
BRANCH_EXISTS=$?  # 0 = branch exists; non-zero = 404 / not found
```

**Decision logic — and what to do with the In Progress lock in each case:**

- **PR found, `state=open`** — work is already in review. Leave the ticket In
  Progress (it correctly reflects active work). Ensure the remote link exists on
  the ticket (`POST .../remotelink` if not already there). Stop — not a failure.
- **PR found, `merged_at` not null** — ticket is done. Transition the ticket to
  Done (find a "Done" or "Closed" transition id and POST it), or if that
  transition is unavailable, leave a comment noting the PR is merged and the
  ticket should be closed. Stop.
- **PR found, `state=closed`, `merged_at` null** — prior run was abandoned; this
  is a step 10 blocker. Comment on the ticket noting the closed-unmerged PR
  (include URL), transition back to "To Do" (unlock), and stop. A human must
  clean up the branch and PR before retrying.
- **No PR, `$BRANCH_EXISTS=0`** (branch on fork, no PR) — a prior run may have
  crashed mid-push. This is a step 10 blocker: comment on the ticket noting the
  orphaned branch, transition back to "To Do" (unlock), and stop. Do not
  silently discard — nobody reads cron stdout.
- **No PR, no branch** → clear to proceed.

## 4. Fork and sync, then branch

Before touching anything in the resolved repo, sync your fork to its
upstream default branch (this never assumes `main` - it discovers the real
default branch, and never force-merges a divergence):

```shell
FORK=rosa-agent/<repo-name> UPSTREAM=<owner>/<repo> \
  bash /sandbox/.claude/skills/pmr-action-item/scripts/sync_fork.sh
```

- Exit code 2 means the fork has diverged from upstream; a failure Issue is
  already filed against `openshift-online/rosa-agent`. Stop - don't force a
  merge.
- Do this fresh every run, even against a repo you've synced before.

Then check out a feature branch named from the issue key, and immediately
push it with the atomic lease (the hard mutex against concurrent runs):

```shell
git checkout -b "pmr-action-item/<ISSUE-KEY>"
git push --force-with-lease=refs/heads/pmr-action-item/<ISSUE-KEY>: \
  origin "HEAD:refs/heads/pmr-action-item/<ISSUE-KEY>"
```

If the push is **rejected** (exit code non-zero, remote says the ref already
exists), another run beat you to this branch. Transition the ticket back to
"To Do" and stop — no comment needed, the other run holds the lock.
If the push succeeds, this run owns the branch for the lifetime of the ticket.
(Step 11 does the real content push; this push establishes the lease.)

## 5. Implement the work described in the ticket

Your own inference - there is no script for this step. Before changing
anything, run the target repo's own test suite (however it's invoked there -
`make test`, `go test ./...`, etc.) so you know the baseline is green. Make
the change the ticket describes. Run the same test suite again - it must
still pass. Commit, with a message that references the issue key.

For how the code itself is written and tested - TDD per task, pure functions
behind thin I/O shells, hermetic tests, typed errors, security defaults -
follow sections 2 and 3 of the `implement-ticket` skill. This skill owns the
run, so its mechanics win wherever the two differ: the branch name above,
the step 6 fan-out and its CONFIRMED/PLAUSIBLE finding format, the
non-interactive rules, blockers going on the ticket, and how the PR is
opened in step 8.

## 5a. Spin off manual investigation tickets (if not already done)

After implementing the code work (Step 5), check whether the proposal identified
any items that were explicitly excluded because they require human action
rosa-agent cannot perform — fleet-wide audits, operational checks requiring
direct cluster access, tasks requiring elevated permissions, or work that cannot
be a code PR.

**If `pmr-remediation-analysis` Step 8a already ran** (look for a comment on
the ticket containing "has created" and "pmr-manual" for tracking), those
tickets exist — skip this step.

**If no manual tickets exist yet**, create them now using the same pattern as
`pmr-remediation-analysis` Step 8a. This handles tickets where the analysis
skill ran before Step 8a was added to the skill, or where manual items were
identified during implementation that weren't visible at proposal time.

**Identifying manual items in the proposal:**

Scan the proposal comment (from Step 2) for items that:

- Are explicitly noted as "operational task", "fleet audit", "fleet-wide", or "cannot be represented as a code PR"
- Require `ocm backplane`, direct cluster access, or permissions rosa-agent doesn't have
- Are listed in a "Scope notes" or "Limitations" section as excluded from automation

For each such item, follow the ticket creation pattern from `pmr-remediation-analysis`
Step 8a exactly: same project as the parent, Task issue type, `pmr-manual` label,
reporter as assignee, Related link back to parent, and a @mention comment on the
parent ticket notifying the reporter.

**Reference:** `pmr-remediation-analysis` SKILL.md Step 8a has the full ADF
templates and idempotency check.

## 6. Security fan-out - mandatory, both of the following

Before opening any PR, vet the diff two ways:

1. **Fan out parallel subagents** (the Agent/Task tool) over the diff, each
   with a distinct, narrow focus:
   - secrets or credential leakage (anything that could expose a token,
     password, or the credential placeholders (openshell resolve-env) themselves);
   - injection or unsafe shell/eval/deserialization;
   - authorization or permission widening (e.g. a new endpoint, RBAC rule,
     or policy change that grants more than the ticket called for);
   - supply-chain/dependency risk (a new or bumped dependency, where it
     comes from, whether it's pinned).

   Each subagent reports findings as CONFIRMED or PLAUSIBLE, with an exact
   file/line and a concrete failure scenario - not vague suspicion.

2. **Separately, invoke this harness's own `security-review` skill** against
   the same diff, as a second, independent pass.

Any CONFIRMED finding from either pass means: **do not open the PR.** Either
fix it and re-run both passes until clean, or - if you can't safely fix it
yourself - treat it as a blocker (step 10): comment on the ticket describing
the exact finding, and stop. Never open a PR carrying an unresolved CONFIRMED
finding.

## 7. Two parallel code reviews with independent models - mandatory

After the security fan-out passes, run **two parallel reviews** using different
models. Fan both out simultaneously using the Agent tool so they run concurrently;
collect both sets of findings before proceeding.

### 7a. Code quality review

Spawn a subagent with **`model="fable"`** (or `model="opus"` if Fable is
unavailable, `model="haiku"` as a last fallback) to review code quality,
correctness, and best practices.

**Model availability:** If the preferred model (`fable`) is unavailable and you
fall back, do **not** silently downgrade. If 7a falls to `haiku` and 7b also
falls to `haiku`, both reviewers are the same model and the "independent model"
guarantee collapses — treat that as a step 10 blocker: comment on the ticket
stating the model availability issue and stop.

Give the reviewing agent:

- The full diff (`git diff main...HEAD` or equivalent)
- The original Jira ticket context (what was requested)
- The target repository's conventions (language, style, patterns observed)

Ask it to critically assess:

1. **Correctness** - does the code actually solve the ticket's requirement?
   Does it handle edge cases? Are there logic errors or off-by-one mistakes?
2. **Robustness** - error handling, nil/null checks, boundary conditions
3. **Maintainability** - code clarity, naming, structure, unnecessary complexity
4. **Testing** - are the existing tests sufficient? Are new tests needed for
   new code paths or edge cases?
5. **Integration** - does this fit the existing codebase patterns and
   conventions? Does it break encapsulation or introduce coupling?
6. **Performance** - obvious inefficiencies, unnecessary allocations, N+1
   queries

The reviewer must return **structured findings** with:

- **Severity**: CRITICAL (blocks PR), IMPORTANT (should fix), MINOR (nice-to-have)
- **File and line number**
- **Specific issue** - not vague ("improve error handling") but concrete
  ("function X doesn't check for nil Y before calling Y.Method()")
- **Suggested fix** - what specific change resolves it

### 7b. Proposal adherence review (PMR-specific) - mandatory

Spawn a **second, separate subagent** with **`model="opus"`** (or `model="haiku"`
if Opus is unavailable) to verify the implementation matches the approved
remediation proposal. This reviewer is scoped entirely to proposal adherence —
it does not re-do the quality review above.

**Retrieve the proposal** from the comment you verified in step 2 (the one
starting with `PMR Remediation Analysis: Proposal complete — pmr-ai-ready tagged.`).
By the time you reach step 7b, the proposal is already confirmed to exist.

Give the reviewing agent:

- The approved remediation proposal (the full comment text retrieved from Jira)
- The full diff (`git diff main...HEAD` or equivalent)
- The target repository's conventions (language, style, patterns observed in the codebase)

Ask it to assess:

1. **Failure mechanism addressed** - does the implementation actually prevent
   the failure mechanism identified in the proposal? Or does it treat a symptom
   while leaving the root cause intact?
2. **Scope adherence** - does the diff stay within the files and components
   named in the proposal? Any unexplained scope creep is a finding.
3. **Approach fidelity** - does the implementation follow the "How" described in
   the proposal, or did it take a materially different approach? If different,
   is the deviation justified and at least as sound?
4. **Verification implemented** - does the diff include the tests and
   observability work the proposal specified in its "Verification Approach"?
5. **Workaround check** - if the proposal called for a code/architectural fix,
   does the implementation deliver that (not a workaround)?

The reviewer must return structured findings with:

- **Severity**: CRITICAL (blocks PR), IMPORTANT (should fix), MINOR (noted only)
- **Proposal section** the finding relates to (Failure Mechanism / Proposed
  Change / Verification / Scope)
- **Specific discrepancy** — exact quote from proposal vs what the diff does

**CRITICAL findings from either 7a or 7b block the PR.**

### Handling findings from steps 7a and 7b

Collect all findings from both reviewers before acting. Then:

- **CRITICAL findings from 7a** → proceed to step 8 to implement (code fix).
  If you cannot safely implement, treat it as a step 10 blocker.
- **CRITICAL findings from 7b (adherence)** — two explicit cases:
  - The *implementation* can be changed to match the proposal (e.g. missing a
    test the proposal specified, or a scope-creep file) → proceed to step 8 to
    fix the implementation.
  - The *proposal itself appears wrong* (the approved approach is unsound,
    contradicts the codebase, or is impossible to implement correctly) →
    **do not try to fix the code**. This is a step 10 blocker: comment on the
    ticket with the exact discrepancy (quote the proposal section, explain why
    it is wrong), and stop. A human must update the proposal before this ticket
    can be retried.
- **IMPORTANT findings** should be implemented if straightforward.
- **MINOR findings** can be noted but don't block.

## 8. Implement review findings

For each CRITICAL and IMPORTANT finding from steps 7a and 7b:

1. Read the specific file and line (or proposal section for 7b findings)
2. Implement the fix (or a better alternative if you have one)
3. Run the test suite again - it must still pass
4. Commit with a message like: `Address review: <brief description>`

If you cannot safely implement a CRITICAL finding (it requires domain knowledge
you don't have, or the suggested fix itself seems wrong), treat it as a blocker
(step 10): comment on the ticket with the specific finding and why you can't
resolve it, then stop.

## 9. Re-run security fan-out after implementing review findings

After implementing review changes, **re-run the full security fan-out from
step 6** (parallel subagents + security-review skill) against the updated diff.

The review fixes may have introduced new code that needs security vetting. Any
CONFIRMED security finding at this stage means: fix it and loop back through
steps 7-9 until both security and both code reviews are clean, or treat it as a
blocker (step 10) if you can't safely fix it.

**Only proceed to step 11 (open PR) when security review AND both code reviews
(7a and 7b) are clean with no unresolved CONFIRMED/CRITICAL findings.**

## 10. Blockers - especially access issues - go on the ticket

You are running in an OpenShell sandbox behind a proxy-enforced,
allow-listed egress policy (`policies/default.yaml`) with the credential and
skill constraints in `AGENTS.md`. **Any access issue that stops you doing
the work is a blocker, not something to route around:**

- a `403` / `policy_denied` / `credential_endpoint_mismatch` response from
  anywhere (Jira, GitHub, the target repo's own CI/registry/etc.);
- a host or endpoint you'd need that isn't allow-listed;
- missing permissions on the target repo or fork (e.g. can't push, can't
  open a PR, can't attach a label - compare `job-image-vuln-check`'s and
  `github-labels`' own "report and stop on 403" convention);
- an expired/invalid credential placeholder;

and so are these, non-access blockers that equally stop forward progress:

- an ambiguous or underspecified requirement in the ticket (including "I
  can't tell which repo this is about" from step 3);
- a security finding from step 6 or 9 you can't safely resolve yourself;
- a critical code review finding from step 7 you can't safely resolve yourself;
- failing tests you can't get green;
- anything else that stops you from completing the ticket.

**Do not retry around it, guess past it, or silently stop.** Instead:

1. **Comment on the ticket** (via the `jira` skill) stating plainly what you were
   doing and the exact cause of the issue — the literal error, HTTP status, and
   endpoint/host where relevant — so engineers can triage and unblock.
2. **Transition the ticket back to "To Do"** (or a "Blocked" status if the
   workflow has one). The ticket is currently In Progress (locked by step 2b);
   leaving it In Progress with no PR and no comment means it will never be
   retried by the enumerator and no one will notice. Unlock it:

   ```shell
   # Get transitions again and find the "To Do" (or "Blocked") transition id
   jira -H "Accept: application/json" \
     "$JB/rest/api/3/issue/<ISSUE-KEY>/transitions"
   jira -H "Content-Type: application/json" \
     -X POST "$JB/rest/api/3/issue/<ISSUE-KEY>/transitions" \
     -d '{"transition":{"id":"<to-do transition id>"}}'
   ```

   If the transition back also fails, log it — but do not stop reporting the
   original blocker just because the unlock failed.

This is a normal, expected outcome of hitting the edge of what this sandbox can
reach — not a failure to hide or apologize for.

**After posting the blocker comment, swap labels** so the cron job stops
retrying this ticket until a human re-queues it:

```shell
jira -H "Content-Type: application/json" \
  -X PUT "$JB/rest/api/3/issue/<ISSUE-KEY>" \
  -d '{"update":{"labels":[{"remove":"pmr-ai-wip"},{"add":"pmr-ai-blocked"}]}}'
```

A human removes `pmr-ai-blocked` (and re-adds `pmr-ai-ready` or
`pmr-pr-changes-requested` as appropriate) when the blocker is resolved and
the ticket is ready to be retried.

## 11. Open the PR

Push the branch, then open the PR with this skill's attribution label via
the `github-labels` skill (never construct the label-attach calls yourself):

```shell
git push origin "pmr-action-item/<ISSUE-KEY>"
FORK_OWNER=rosa-agent UPSTREAM=<owner>/<repo> \
  BRANCH="pmr-action-item/<ISSUE-KEY>" \
  TITLE="<ISSUE-KEY>: <short description>" \
  BODY="<summary of the change, referencing <ISSUE-KEY>>" \
  bash /sandbox/.claude/skills/github-labels/open-labeled-pr.sh
```

## 12. Link back to the ticket and signal review-pending

If step 10 didn't already fire for this run: add a Jira remote (web) link on
the ticket pointing at the new PR (`POST .../remotelink`), then post a Jira
comment that summarizes what was changed and why **and @mentions the reporter**
so they are notified the fix is up for review. Use the reporter's `accountId`
from `issue.fields.reporter` (already fetched in step 2):

```shell
# Build ADF comment body with @mention of the reporter
jira -H "Content-Type: application/json" \
  -X POST "$JB/rest/api/3/issue/<ISSUE-KEY>/comment" \
  -d '{
    "body": {
      "type": "doc",
      "version": 1,
      "content": [
        {
          "type": "paragraph",
          "content": [
            {
              "type": "mention",
              "attrs": { "id": "<REPORTER_ACCOUNT_ID>", "text": "@<REPORTER_DISPLAY_NAME>" }
            },
            {
              "type": "text",
              "text": " — a fix for this action item is now open for review: <PR_URL>"
            }
          ]
        },
        {
          "type": "paragraph",
          "content": [
            { "type": "text", "text": "<one-paragraph summary of what was changed and why>" }
          ]
        }
      ]
    }
  }'
```

Then swap labels to signal the handoff to `job-pmr-pr-review`:

```shell
# Replace pmr-ai-wip with pmr-pr-pending
jira -H "Content-Type: application/json" \
  -X PUT "$JB/rest/api/3/issue/<ISSUE-KEY>" \
  -d '{"update":{"labels":[{"remove":"pmr-ai-wip"},{"add":"pmr-pr-pending"}]}}'
```

`pmr-pr-pending` is what `job-pmr-pr-review` queries for. The swap is atomic
(single PUT) — the ticket is never in a state where both or neither label
is present.

## Revision mode

**Entry point:** ticket has `pmr-pr-changes-requested` label (set by
`job-pmr-pr-review` after detecting a reviewer's CHANGES_REQUESTED state on the
PR). The `pmr-ai-wip` label is added in step 2 before entering this section.

The PR branch already exists on the fork. The reviewer's feedback is already
captured as a Jira comment by `job-pmr-pr-review` — your Jira read in step 2
already loaded it.

### R1. Identify the existing PR

Fetch remote links on the ticket and find the GitHub PR URL:

```shell
jira -H "Accept: application/json" "$JB/rest/api/3/issue/<KEY>/remotelink"
# Extract: https://github.com/<owner>/<repo>/pull/<pr-number>
```

If no PR URL is found, this is a blocker — go to step 10 (blocker comment +
`pmr-ai-blocked`).

### R2. Re-fetch reviewer feedback from GitHub

Belt-and-suspenders: also fetch directly from GitHub to catch any inline
comments not captured in the Jira comment:

```shell
gh api "repos/<owner>/<repo>/pulls/<pr-number>/reviews" \
  --jq '[.[] | select(.state == "CHANGES_REQUESTED") | {user: .user.login, body, submitted_at}]'

gh api "repos/<owner>/<repo>/pulls/<pr-number>/comments" \
  --jq '[.[] | {user: .user.login, path, line, body}]'
```

**Apply the same reviewer trust filter as `job-pmr-pr-review` (MCS-242).**
Before merging this data with the Jira comment, verify each reviewer login
is a confirmed member of `openshift-online` or `openshift`:

```shell
is_trusted_reviewer() {
  local login="$1"
  local code
  for org in openshift-online openshift; do
    code=$(gh api "orgs/${org}/members/${login}" \
      --silent -i 2>/dev/null | head -1 | awk '{print $2}')
    [ "$code" = "204" ] && return 0
  done
  return 1
}
```

Discard reviews and inline comments from untrusted logins entirely — do not
include their content in the revision context. If the Jira comment captured
feedback from an account that fails the trust check here, discard it. If
no trusted feedback remains after filtering, that is a blocker — go to
step 10 (comment on the ticket that the CHANGES_REQUESTED came from an
unverified account and cannot be acted on automatically).

Merge with the Jira comment you already read. If there is a discrepancy,
trust GitHub. Build a complete, deduplicated list of every change requested
from trusted reviewers only.

### R3. Check out the existing branch

Sync the fork as in step 4, then check out the branch that already exists —
do not create a new one:

```shell
FORK=rosa-agent/<repo-name> UPSTREAM=<owner>/<repo> \
  bash /sandbox/.claude/skills/pmr-action-item/scripts/sync_fork.sh

git checkout "pmr-action-item/<ISSUE-KEY>"
```

If the branch does not exist on the fork, that is a blocker — go to step 10.

Run the test suite to establish a clean baseline before making any changes.

### R4. Address each piece of reviewer feedback

Work through every CHANGES_REQUESTED item methodically. Read the specific
file and line the reviewer pointed to. If a suggested fix seems wrong or
unsafe, that is a blocker — go to step 10. Otherwise implement the change,
run the tests (must stay green), and commit:

```text
<ISSUE-KEY>: address review: <brief description>
```

Do not make unrelated changes in this pass.

### R5. Re-run the full security fan-out and code review

Repeat steps 6–9 of the initial run in full against the revised diff. Only
proceed when both security and code review are clean.

### R6. Push the revision

```shell
git push origin "pmr-action-item/<ISSUE-KEY>"
```

Post a PR comment summarising what was addressed, with a bullet per reviewer
point and confirmation that security fan-out and code review passed.

### R7. Update Jira and flip labels

Post a Jira comment summarising what changed. Then swap labels to re-enter
the review cycle:

```shell
jira -H "Content-Type: application/json" \
  -X PUT "$JB/rest/api/3/issue/<KEY>" \
  -d '{"update":{"labels":[{"remove":"pmr-ai-wip"},{"remove":"pmr-pr-changes-requested"},{"add":"pmr-pr-pending"}]}}'
```

`job-pmr-pr-review` now monitors the PR again.

**Revision run complete.** Do not follow steps 3–12 of the initial run.

---

## CI-fix mode

**Entry point:** ticket has `pmr-pr-ci-failing` label (set by
`job-pmr-pr-review` after confirming a real CI failure post-retest). The
`pmr-ai-wip` label is added in step 2 before entering this section.
`pmr-pr-pending` remains on the ticket alongside `pmr-pr-ci-failing` — both
labels coexist during the fix run.

The PR branch already exists on the fork. The failure log is already captured
as a Jira comment by `job-pmr-pr-review` — your Jira read in step 2 loaded it.

### CI1. Identify the existing PR

Fetch remote links on the ticket and find the GitHub PR URL (same as R1 in
revision mode). If no PR URL is found, that is a blocker — step 10.

### CI2. Re-fetch the failure log fresh from the CI system

Belt-and-suspenders: re-fetch the log directly to ensure you have the latest
run's output (the Jira comment may have captured an earlier run).

Determine the CI system from the failing check run's `details_url`:

**Prow** (`details_url` matches `prow.ci.openshift.org/view/gs/<bucket>/<path>/<job_name>/<job_id>`):

Extract `job_name` and `job_id` from the URL path, then:

```shell
curl -sS "https://prow.ci.openshift.org/log?job=<job_name>&id=<job_id>"
```

To find the most recent failing check run's `details_url`, fetch check runs
for the PR's head SHA:

```shell
gh api "repos/<owner>/<repo>/commits/<head_sha>/check-runs?per_page=100" \
  --jq '[.check_runs[] | select(.conclusion == "failure" or .conclusion == "error") | {name, details_url}]'
```

**GitHub Actions** (`details_url` matches `github.com/<owner>/<repo>/actions/runs/<run_id>`):

```shell
# Get the failing job ID for the run
gh api "repos/<owner>/<repo>/actions/runs/<run_id>/jobs" \
  --jq '[.jobs[] | select(.conclusion == "failure") | {id, name}]'

# Fetch the log for that job (returns plain text)
gh api repos/<owner>/<repo>/actions/jobs/<job_id>/logs
```

Truncate log to the **last 200 lines** — the error is always at the tail.
Merge with the Jira comment you already read. If there is a discrepancy,
trust the freshly-fetched log.

### CI3. Diagnose the failure type

Classify the failure before writing any code:

- **Lint / style** (markdownlint, golangci-lint, shellcheck): the error message
  names exact files and line numbers. Fix only the flagged lines.
- **Test failure** (unit/integration): identify the failing test name and the
  assertion that failed. Read the relevant test file and the code under test.
- **Build failure** (compile error, missing dependency): read the error and
  locate the import or syntax issue.
- **Infrastructure / transient** (OOM, network timeout, pod eviction): these
  are not fixable by code change. Treat as a blocker — step 10. Do not push
  a spurious commit.

If the failure type is ambiguous, treat as a blocker.

### CI4. Check out the existing branch

Sync the fork as in step 4 of the initial run, then check out the branch that
already exists — do not create a new one:

```shell
FORK=rosa-agent/<repo-name> UPSTREAM=<owner>/<repo> \
  bash /sandbox/.claude/skills/pmr-action-item/scripts/sync_fork.sh

git checkout "pmr-action-item/<ISSUE-KEY>"
```

If the branch does not exist on the fork, that is a blocker — step 10.

### CI5. Fix the failure

Apply the minimal fix that resolves the diagnosed failure. Run the target
repo's local equivalent of the failing check (e.g. `make lint`, `go test ./...`,
`markdownlint-cli2 "**/*.md"`) before and after to verify the fix is real.

Do not make changes unrelated to the CI failure. Commit:

```text
<ISSUE-KEY>: fix CI: <brief description of what failed and what changed>
```

### CI6. Re-run security fan-out and code review

Same as steps 6–9 of the initial run — mandatory even for lint/style fixes,
since any pushed commit goes through the same review gate. Only proceed when
both passes are clean.

### CI7. Push and update the ticket

Push the fix commit:

```shell
git push origin "pmr-action-item/<ISSUE-KEY>"
```

Post a PR comment summarising the failure and what was fixed:

```shell
gh api repos/<owner>/<repo>/issues/<pr-number>/comments \
  -f body="CI failure fixed and pushed.

**Failure:** <check name> — <one-line summary of what failed>
**Fix:** <what was changed and why>

Security fan-out and independent code review passed on the updated diff.

🤖 pmr-action-item CI-fix run"
```

Post a Jira comment with the same summary.

Remove `pmr-pr-ci-failing` and `pmr-ai-wip`; `pmr-pr-pending` stays so
`job-pmr-pr-review` continues monitoring the PR:

```shell
jira -H "Content-Type: application/json" \
  -X PUT "$JB/rest/api/3/issue/<KEY>" \
  -d '{"update":{"labels":[{"remove":"pmr-ai-wip"},{"remove":"pmr-pr-ci-failing"}]}}'
```

### CI-fix cycle limit

Count prior Jira comments on this ticket containing the sentinel
`🤖 pmr-action-item CI-fix run`. After **3 fix attempts**, treat the
failure as an unresolvable blocker: comment on the ticket, set
`pmr-ai-blocked`, and stop. Do not push a fourth fix attempt.

**CI-fix run complete.** Do not follow steps 3–12 of the initial run.

---

## Guardrails

- Never force-push, and never force a fork-sync past a divergence.
- Never skip or weaken the security fan-out in step 6 or 9 to save time.
- Never skip either code review in step 7 (7a quality review and 7b proposal
  adherence review) — both are mandatory. Running them in parallel is efficient
  but sequential execution is also valid; what is not valid is skipping one.
- Never skip the deduplication check (step 3a) or the In Progress transition
  (step 2b) — these are what prevent duplicate PRs on cron-driven runs.
- Never leave a ticket In Progress on exit without either a PR link (step 12)
  or a blocker comment (step 10). If you are stopping for any reason after step
  2b, always comment on the ticket and transition it back to "To Do".
- Never invent a target repository, a Jira host/email, or any credential -
  if you don't know it, that's a blocker (step 10), not something to guess.
- Never retry past a `403` or any other access issue - report the exact
  cause (via a ticket comment if it's ticket-specific per step 10, via
  `file_failure_issue` if it's this job's own mechanics) and stop.
- Always remove `pmr-ai-wip` before exiting, regardless of outcome — replace
  it with `pmr-pr-pending` (initial run success), `pmr-ai-blocked` (blocker),
  or nothing (assigned-to-someone-else skip). In revision/CI-fix runs, remove
  `pmr-ai-wip` alongside the mode label (`pmr-pr-changes-requested` or
  `pmr-pr-ci-failing`). Never leave `pmr-ai-wip` on a ticket after the run ends.
- Never push a CI fix for an infrastructure failure (OOM, network timeout,
  pod eviction) — these are not code problems and a spurious commit makes
  the PR history harder to read.
- One ticket, one PR per run.

## Failures

A genuine technical failure in this job's own mechanics (not a ticket-specific
blocker - see step 10 for those) gets reported via `file_failure_issue`
(sourced from `scripts/common.sh`) against `openshift-online/rosa-agent` -
never retried, never routed around. `sync_fork.sh` already calls it on its
own failure; call it directly for anything else:

```shell
source /sandbox/.claude/skills/pmr-action-item/scripts/common.sh
file_failure_issue "<stage>" "<exact captured error>"
```

If the failure occurs after step 2b (the ticket is In Progress), also
transition the ticket back to "To Do" and add a blocker comment per step 10
before calling `file_failure_issue`. The GitHub issue documents the job
failure; the ticket comment documents what needs unblocking.
