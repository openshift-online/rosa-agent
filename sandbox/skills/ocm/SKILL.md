---
name: ocm
description: Use the OCM API and Backplane to query OpenShift clusters via ocm, oc, and curl in an OpenShell sandbox. Use when the user references an OCM cluster, cluster ID, asks to run ocm or oc commands, or needs cluster-level SRE read access. Trigger keywords - ocm, cluster, backplane, oc, openshift, clusterversion, nodes, pods, cluster-info.
---

# OCM and Backplane in this sandbox

Credentials are pre-injected. Do NOT attempt `ocm login`, `oc login`,
`ocm backplane login`, OAuth flows, or ask the user for a token -- the gateway
already mints and refreshes the OCM token for you.

## Environment

| Variable | Meaning |
| --- | --- |
| `OCM_TOKEN` | OCM access token (service account). Its value is an opaque credential placeholder -- use it exactly as a Bearer token. The proxy substitutes the real value at egress. Never print, decode, or work around it. |
| `OCM_USER_TOKEN` | OCM access token (personal SRE identity). Same rules as `OCM_TOKEN`. Only one of the two is set per sandbox. |
| `BACKPLANE_API_URL` | Base URL of the backplane API (plain env var, not a credential). Used to build kubeconfig servers. |
| `OCM_API_URL` | Base URL of the OCM API (defaults to `https://api.openshift.com` if unset). |

## Bootstrap: configure `ocm` (run once per session)

The `ocm` CLI must be configured before first use. It runs in opaque-token
mode so it sends the placeholder as-is without trying to parse or refresh it:

```bash
tok="${OCM_USER_TOKEN:-${OCM_TOKEN:?attach an ocm provider}}"
export OCM_CONFIG=/tmp/ocm.json
ocm config set url "${OCM_API_URL:-https://api.openshift.com}"
ocm config set token_url https://sso.redhat.com/auth/realms/redhat-external/protocol/openid-connect/token
ocm config set access_token "$tok"
ocm config set opaque_token true
ocm whoami
```

**NEVER print $OCM_CONFIG, $OCM_TOKEN, $OCM_USER_TOKEN, or run `env`.**
The placeholder literal in the output trips the supervisor's body guard and
the request is rejected.

## Connect to a cluster via backplane (per cluster)

Build a kubeconfig directly against the backplane cluster proxy. No
`ocm backplane login` -- the backplane CLI is not available.

The cluster ID is the OCM internal ID (a UUID-like string). Resolve a
cluster name or external ID first:

```bash
ocm describe cluster <name-or-external-id> --json | jq -r .id
```

Then build the kubeconfig:

```bash
cluster_id="<OCM-INTERNAL-ID>"
export KUBECONFIG="/tmp/kubeconfig-${cluster_id}"
oc config set-cluster "$cluster_id" \
  --server="${BACKPLANE_API_URL}/backplane/cluster/${cluster_id}"
oc config set-credentials ocm --token="$tok"
oc config set-context "$cluster_id" \
  --cluster="$cluster_id" --user=ocm
oc config use-context "$cluster_id"
```

After this, `oc` commands target the cluster:

```bash
oc get clusterversion
oc get nodes
oc get pods -n openshift-kube-apiserver
oc auth can-i --list
oc logs -n <namespace> <pod>
oc adm inspect clusteroperator/kube-apiserver --dest-dir=/tmp/inspect
```

## What is allowed (proxy-enforced)

### OCM API (api.openshift.com, api.stage.openshift.com, api.integration.openshift.com)

Reads:

- `ocm list clusters`, `ocm describe cluster`, `ocm get /api/...`
- `ocm whoami`
- `curl -H "Authorization: Bearer $OCM_TOKEN" https://api.openshift.com/api/...`

### Backplane (via BACKPLANE_API_URL)

Reads through the kube proxy:

- `oc get`, `oc describe`, `oc logs` (including `oc logs -f` -- plain GET with streaming response, no upgrade)
- `oc adm inspect` (partial -- see limitations below)
- `oc auth can-i`, `oc auth whoami`

## What is NOT allowed

- **Credential endpoints**: cluster admin kubeconfig (`/credentials`),
  break-glass kubeconfigs, pull secrets, registry tokens -- all denied.
- **Cloud credentials**: `GET /backplane/cloud/**` -- denied.
- **Exec/attach/port-forward/proxy**: denied on all clusters.
- **Secrets**: `GET /api/v1/secrets`, `GET /api/v1/namespaces/*/secrets` -- denied.
- **ImageStream secrets**: `GET /apis/image.openshift.io/v1/namespaces/*/imagestreams/*/secrets` -- denied (returns pull secrets).
- **ServiceAccount token creation**: `POST /api/v1/namespaces/*/serviceaccounts/*/token` -- denied.
- **Deletes**: all DELETE methods -- denied.
- **OCM writes**: service logs, limited support, access requests -- OFF in v1.
- **Managed scripts**: `/backplane/script/**` -- OFF in v1.
- **Elevation**: `oc --as backplane-cluster-admin` -- whether this works is
  decided by backplane server-side, not by the proxy. The service account
  should not have elevation.

A denied request returns HTTP `403` with `policy_denied`. Do not retry
variations or attempt to bypass the proxy.

## Troubleshooting

- **`ocm` commands fail with token errors** -- ensure bootstrap ran. Check
  `echo $OCM_CONFIG` is set to `/tmp/ocm.json`.
- **`oc` commands time out** -- the cluster may be hibernating. Backplane
  pre-checks (hibernation, access protection) are skipped when kubeconfig is
  built directly. Check cluster state with `ocm describe cluster <id>`.
  If all backplane requests time out, the gateway may be missing its upstream
  proxy configuration (backplane is reachable only via
  `squid.corp.redhat.com:3128`). This is a gateway operator issue, not
  something fixable from inside the sandbox.
- **403 from proxy** -- the operation is not allowed by the profile. Report
  the denied path and do not retry.
- **`oc adm inspect` produces a partial bundle** -- most resource gathering
  works (all GETs), but two categories are missing: rotated pod logs
  (`nodes/<name>/proxy/logs/...` -- denied by the `/proxy` guard) and
  secrets (denied by the secrets guard). Inspect handles both gracefully
  and continues. The bundle is still useful for clusteroperator and pod
  status diagnostics.
- **`oc adm node-logs`** -- denied as a side effect of the `/proxy` guard.
  Use `oc logs` for pod logs instead.
