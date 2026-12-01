# Job: PMR Remediation Analysis (scheduled discovery run)

This is the scheduled CronJob entry point for the `pmr-remediation-analysis` skill.
It runs in **discovery/triage mode** — no specific issue key is given.

## What this job does

Load and follow the `pmr-remediation-analysis` skill, starting from the
**"Ticket Discovery and Triage"** section (Step D1 onward). Do not wait for
a human to provide a ticket key — the skill's discovery mode finds all eligible
tickets automatically via JQL.

The job completes when all discovered tickets have been either:
- Analyzed and tagged `pmr-ai-ready` (proposal posted as Jira comment), or
- Skipped with a readiness comment (brief incomplete), or
- Skipped because a recent comment already exists (idempotency check)

## This job does NOT trigger pmr-action-item

The grooming gate (human review of the proposal) sits between this job and
implementation. After this job tags a ticket `pmr-ai-ready`, a human must
review the proposal and transition the ticket to "To Do" before
`job-pmr-action-item` picks it up.
