# Job: PMR Action Item Enumerator (scheduled implementation run)

This is the scheduled CronJob entry point for serial `pmr-action-item` execution.
It discovers all approved, ready-to-implement PMR tickets and processes them one
at a time in a single pod.

## What this job does

### Step 1: Auth setup

Load the `jira` skill and run its auth-detection block once to establish `$JB`
and the `jira` helper.

### Step 2: Get agent's own accountId

```shell
AGENT_ACCOUNT_ID=$(jira -H "Accept: application/json" "$JB/rest/api/3/myself" \
  | python3 -I -c "import sys,json; print(json.load(sys.stdin)['accountId'])")
```

### Step 3: Enumerate eligible tickets

Query for all tickets that are ready for implementation:

```shell
jira -H "Content-Type: application/json" \
  -X POST "$JB/rest/api/3/search/jql" \
  -d "{
    \"jql\": \"labels = \\\"pmr-ai\\\" AND labels = \\\"pmr-ai-ready\\\" AND assignee = \\\"${AGENT_ACCOUNT_ID}\\\" AND statusCategory = \\\"To Do\\\" ORDER BY created ASC\",
    \"fields\": [\"summary\", \"status\", \"labels\"],
    \"maxResults\": 20
  }"
```

Extract the list of issue keys from the response.

If the query returns zero tickets, log "No pmr-action-item tickets ready" and
exit cleanly. Do not error.

### Step 4: Process each ticket serially

For each issue key in the list (in order, one at a time):

1. Log the key being processed.
2. Load and follow the **`pmr-action-item` skill** in full for that key,
   exactly as if it had been invoked with `/pmr-action-item <KEY>`.
3. Wait for that ticket to reach a terminal state (PR opened, blocker
   commented, or race-condition exit) before moving to the next ticket.
4. Log the outcome (PR URL, blocker reason, or skip reason).

**Never process tickets in parallel.** Each ticket must complete (or stop)
before the next begins. This keeps git operations, fork syncs, and Jira
transitions from colliding across concurrent tickets against the same repo.

### Step 5: Final summary

After all tickets are processed, print a summary:
- Total tickets found
- Tickets that resulted in a PR (with URLs)
- Tickets that hit a blocker (with keys and reasons)
- Tickets skipped (race lost, already in progress, etc.)
