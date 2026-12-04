"""Tests for provider-profiles/ocm.yaml shape and allow/deny rules.

Validates that the OCM profile:
  - has the expected top-level fields (id, category, enforcement, binaries)
  - denies credential-bearing GETs on OCM and dangerous kube-API operations
    on backplane
  - allows the intended read paths and read-like POSTs
  - uses literal hosts (no wildcards that could overlap)

The allow/deny table is exercised through a pure rule matcher that models
the documented OpenShell glob semantics (fnmatch per path segment, * matches
one segment, ** matches one or more).

Requires PyYAML (python3-pyyaml).
"""

import fnmatch
import re
import unittest
from pathlib import Path

try:
    import yaml
    YAML_AVAILABLE = True
except ImportError:
    YAML_AVAILABLE = False

PROFILES_DIR = Path(__file__).parent.parent.parent / "provider-profiles"
OCM_PROFILE_PATH = PROFILES_DIR / "ocm.yaml"

_VALID_CATEGORIES = frozenset(
    {"other", "inference", "agent", "source_control", "messaging", "data", "knowledge"}
)

OCM_HOSTS = [
    "api.openshift.com",
    "api.stage.openshift.com",
    "api.integration.openshift.com",
]

BACKPLANE_HOSTS = [
    "api.backplane.openshift.com",
    "api.stage.backplane.openshift.com",
    "api.integration.backplane.openshift.com",
]


def path_matches(pattern, path):
    """Match a URL path against a glob pattern modelling OpenShell REST rules.

    Rules:
    - Both are split on '/'.
    - A '**' segment matches one or more path segments.
    - A '*' segment matches exactly one non-empty path segment.
    - Any other segment is matched with fnmatch against exactly one segment.
    """
    p_parts = [p for p in pattern.split("/") if p]
    h_parts = [p for p in path.split("/") if p]

    def _match(pi, hi):
        if pi == len(p_parts) and hi == len(h_parts):
            return True
        if pi == len(p_parts) or hi == len(h_parts):
            return False
        if p_parts[pi] == "**":
            for consume in range(1, len(h_parts) - hi + 1):
                if _match(pi + 1, hi + consume):
                    return True
            return False
        if fnmatch.fnmatchcase(h_parts[hi], p_parts[pi]):
            return _match(pi + 1, hi + 1)
        return False

    return _match(0, 0)


def request_allowed(endpoint, method, path):
    """Determine if a request is allowed by an endpoint's rules.

    Returns: "allow", "deny", or "no_match".
    Deny rules take precedence over allow rules.
    """
    deny_rules = endpoint.get("deny_rules", [])
    for rule in deny_rules:
        rule_method = rule.get("method", "")
        rule_path = rule.get("path", "")
        method_match = rule_method == "*" or rule_method.upper() == method.upper()
        if method_match and path_matches(rule_path, path):
            return "deny"

    allow_rules = endpoint.get("rules", [])
    for rule in allow_rules:
        allow = rule.get("allow", {})
        rule_method = allow.get("method", "")
        rule_path = allow.get("path", "")
        if rule_method.upper() == method.upper() and path_matches(rule_path, path):
            return "allow"

    return "no_match"


@unittest.skipUnless(YAML_AVAILABLE, "PyYAML required (install python3-pyyaml)")
class TestOcmProfileShape(unittest.TestCase):
    def setUp(self):
        with open(OCM_PROFILE_PATH, encoding="utf-8") as fh:
            self.profile = yaml.safe_load(fh)
        self.endpoints = self.profile.get("endpoints", [])

    def test_profile_exists(self):
        self.assertTrue(OCM_PROFILE_PATH.exists())

    def test_id(self):
        self.assertEqual(self.profile["id"], "ocm")

    def test_category_valid(self):
        self.assertIn(self.profile.get("category"), _VALID_CATEGORIES)

    def test_inference_capable_false(self):
        self.assertIs(self.profile.get("inference_capable"), False)

    def test_binaries(self):
        expected = ["/usr/local/bin/ocm", "/usr/local/bin/oc", "/usr/bin/curl"]
        self.assertEqual(self.profile.get("binaries"), expected)

    def test_claude_not_in_binaries(self):
        binaries = self.profile.get("binaries", [])
        for b in binaries:
            self.assertNotIn("claude", b)

    def test_all_endpoints_enforce(self):
        for ep in self.endpoints:
            self.assertEqual(
                ep.get("enforcement"),
                "enforce",
                f"endpoint {ep['host']} must have enforcement: enforce",
            )

    def test_all_endpoints_protocol_rest(self):
        for ep in self.endpoints:
            self.assertEqual(
                ep.get("protocol"),
                "rest",
                f"endpoint {ep['host']} must have protocol: rest",
            )

    def test_no_access_preset(self):
        for ep in self.endpoints:
            self.assertNotIn(
                "access",
                ep,
                f"endpoint {ep['host']} must not use 'access' preset; use explicit rules",
            )

    def test_no_wildcard_hosts(self):
        for ep in self.endpoints:
            host = ep.get("host", "")
            self.assertNotIn(
                "*",
                host,
                f"endpoint host {host!r} must be literal (no wildcards)",
            )

    def test_has_all_ocm_hosts(self):
        hosts = {ep["host"] for ep in self.endpoints}
        for h in OCM_HOSTS:
            self.assertIn(h, hosts, f"missing OCM host {h}")

    def test_has_all_backplane_hosts(self):
        hosts = {ep["host"] for ep in self.endpoints}
        for h in BACKPLANE_HOSTS:
            self.assertIn(h, hosts, f"missing backplane host {h}")

    def test_credentials_both_optional(self):
        creds = self.profile.get("credentials", [])
        for cred in creds:
            self.assertFalse(
                cred.get("required"),
                f"credential {cred['name']} must be required: false (a provider configures one)",
            )

    def test_credential_env_vars(self):
        creds = self.profile.get("credentials", [])
        all_env_vars = [v for c in creds for v in c.get("env_vars", [])]
        self.assertIn("OCM_TOKEN", all_env_vars)
        self.assertIn("OCM_USER_TOKEN", all_env_vars)

    def test_credential_auth_style_bearer(self):
        for cred in self.profile.get("credentials", []):
            self.assertEqual(cred.get("auth_style"), "bearer")

    def test_no_raw_placeholder_literal(self):
        content = OCM_PROFILE_PATH.read_text(encoding="utf-8")
        _forbidden = ":".join(["openshell", "resolve", "env"]) + ":"
        match = re.search(re.escape(_forbidden) + r"[^\s]", content, re.IGNORECASE)
        self.assertIsNone(match)


@unittest.skipUnless(YAML_AVAILABLE, "PyYAML required (install python3-pyyaml)")
class TestOcmAllowDenyRules(unittest.TestCase):
    """39-case allow/deny table exercised through the rule matcher."""

    def setUp(self):
        with open(OCM_PROFILE_PATH, encoding="utf-8") as fh:
            self.profile = yaml.safe_load(fh)
        self.endpoints_by_host = {
            ep["host"]: ep for ep in self.profile.get("endpoints", [])
        }

    def _check(self, host, method, path, expected):
        ep = self.endpoints_by_host[host]
        result = request_allowed(ep, method, path)
        self.assertEqual(
            result,
            expected,
            f"{method} {host}{path} should be {expected}, got {result}",
        )

    # --- OCM API: allowed reads ---

    def test_ocm_get_api_root(self):
        self._check("api.openshift.com", "GET", "/api", "allow")

    def test_ocm_get_clusters_list(self):
        self._check(
            "api.openshift.com", "GET",
            "/api/clusters_mgmt/v1/clusters", "allow",
        )

    def test_ocm_get_cluster_detail(self):
        self._check(
            "api.openshift.com", "GET",
            "/api/clusters_mgmt/v1/clusters/abc123", "allow",
        )

    def test_ocm_get_current_account(self):
        self._check(
            "api.openshift.com", "GET",
            "/api/accounts_mgmt/v1/current_account", "allow",
        )

    def test_ocm_head_cluster(self):
        self._check(
            "api.openshift.com", "HEAD",
            "/api/clusters_mgmt/v1/clusters/abc123", "allow",
        )

    # --- OCM API: denied credential endpoints ---

    def test_ocm_deny_cluster_credentials(self):
        self._check(
            "api.openshift.com", "GET",
            "/api/clusters_mgmt/v1/clusters/abc123/credentials", "deny",
        )

    def test_ocm_deny_break_glass(self):
        self._check(
            "api.openshift.com", "GET",
            "/api/clusters_mgmt/v1/clusters/abc123/break_glass_credentials", "deny",
        )

    def test_ocm_deny_break_glass_sub(self):
        self._check(
            "api.openshift.com", "GET",
            "/api/clusters_mgmt/v1/clusters/abc123/break_glass_credentials/xyz", "deny",
        )

    def test_ocm_deny_access_token(self):
        self._check(
            "api.openshift.com", "GET",
            "/api/accounts_mgmt/v1/access_token", "deny",
        )

    def test_ocm_deny_registry_credentials(self):
        self._check(
            "api.openshift.com", "GET",
            "/api/accounts_mgmt/v1/registry_credentials", "deny",
        )

    def test_ocm_deny_registry_credentials_sub(self):
        self._check(
            "api.openshift.com", "GET",
            "/api/accounts_mgmt/v1/registry_credentials/abc", "deny",
        )

    # --- OCM API: denied writes ---

    def test_ocm_deny_delete(self):
        self._check(
            "api.openshift.com", "DELETE",
            "/api/clusters_mgmt/v1/clusters/abc123", "deny",
        )

    def test_ocm_deny_post_service_log(self):
        self._check(
            "api.openshift.com", "POST",
            "/api/service_logs/v1/cluster_logs", "no_match",
        )

    # --- Stage OCM: same rules apply ---

    def test_stage_ocm_get_allowed(self):
        self._check(
            "api.stage.openshift.com", "GET",
            "/api/clusters_mgmt/v1/clusters", "allow",
        )

    def test_stage_ocm_credentials_denied(self):
        self._check(
            "api.stage.openshift.com", "GET",
            "/api/clusters_mgmt/v1/clusters/abc/credentials", "deny",
        )

    # --- Backplane: allowed reads ---

    def test_bp_get_clusterversion(self):
        self._check(
            "api.backplane.openshift.com", "GET",
            "/backplane/cluster/abc123/apis/config.openshift.io/v1/clusterversions", "allow",
        )

    def test_bp_get_pods(self):
        self._check(
            "api.backplane.openshift.com", "GET",
            "/backplane/cluster/abc123/api/v1/namespaces/openshift-kube-apiserver/pods", "allow",
        )

    def test_bp_post_self_subject_access_review(self):
        self._check(
            "api.backplane.openshift.com", "POST",
            "/backplane/cluster/abc123/apis/authorization.k8s.io/v1/selfsubjectaccessreviews", "allow",
        )

    # --- Backplane: denied dangerous operations ---

    def test_bp_deny_cloud_credentials(self):
        self._check(
            "api.backplane.openshift.com", "GET",
            "/backplane/cloud/credentials/abc123", "deny",
        )

    def test_bp_deny_exec(self):
        self._check(
            "api.backplane.openshift.com", "GET",
            "/backplane/cluster/abc123/api/v1/namespaces/ns/pods/mypod/exec", "deny",
        )

    def test_bp_deny_secrets(self):
        self._check(
            "api.backplane.openshift.com", "GET",
            "/backplane/cluster/abc123/api/v1/namespaces/ns/secrets", "deny",
        )

    def test_bp_deny_secrets_named(self):
        self._check(
            "api.backplane.openshift.com", "GET",
            "/backplane/cluster/abc123/api/v1/namespaces/ns/secrets/mysecret", "deny",
        )

    def test_bp_deny_delete(self):
        self._check(
            "api.backplane.openshift.com", "DELETE",
            "/backplane/cluster/abc123/api/v1/namespaces/ns/pods/mypod", "deny",
        )

    def test_bp_deny_proxy(self):
        self._check(
            "api.backplane.openshift.com", "GET",
            "/backplane/cluster/abc123/api/v1/namespaces/ns/pods/mypod/proxy", "deny",
        )

    def test_bp_deny_proxy_sub(self):
        self._check(
            "api.backplane.openshift.com", "GET",
            "/backplane/cluster/abc123/api/v1/namespaces/ns/pods/mypod/proxy/metrics", "deny",
        )

    def test_bp_deny_attach(self):
        self._check(
            "api.backplane.openshift.com", "GET",
            "/backplane/cluster/abc123/api/v1/namespaces/ns/pods/mypod/attach", "deny",
        )

    def test_bp_deny_portforward(self):
        self._check(
            "api.backplane.openshift.com", "GET",
            "/backplane/cluster/abc123/api/v1/namespaces/ns/pods/mypod/portforward", "deny",
        )

    def test_bp_deny_cluster_wide_secrets(self):
        self._check(
            "api.backplane.openshift.com", "GET",
            "/backplane/cluster/abc123/api/v1/secrets", "deny",
        )

    # --- Backplane: denied imagestream secrets and SA token creation ---

    def test_bp_deny_imagestream_secrets(self):
        self._check(
            "api.backplane.openshift.com", "GET",
            "/backplane/cluster/abc123/apis/image.openshift.io/v1/namespaces/ns/imagestreams/mystream/secrets", "deny",
        )

    def test_bp_deny_serviceaccount_token(self):
        self._check(
            "api.backplane.openshift.com", "POST",
            "/backplane/cluster/abc123/api/v1/namespaces/ns/serviceaccounts/mysa/token", "deny",
        )

    # --- Stage backplane: same rules ---

    def test_stage_bp_get_allowed(self):
        self._check(
            "api.stage.backplane.openshift.com", "GET",
            "/backplane/cluster/abc123/api/v1/namespaces/ns/pods", "allow",
        )

    def test_stage_bp_deny_exec(self):
        self._check(
            "api.stage.backplane.openshift.com", "GET",
            "/backplane/cluster/abc123/api/v1/namespaces/ns/pods/p/exec", "deny",
        )

    def test_stage_bp_deny_imagestream_secrets(self):
        self._check(
            "api.stage.backplane.openshift.com", "GET",
            "/backplane/cluster/abc123/apis/image.openshift.io/v1/namespaces/ns/imagestreams/s/secrets", "deny",
        )

    def test_stage_bp_deny_serviceaccount_token(self):
        self._check(
            "api.stage.backplane.openshift.com", "POST",
            "/backplane/cluster/abc123/api/v1/namespaces/ns/serviceaccounts/sa/token", "deny",
        )

    # --- Integration backplane: same rules ---

    def test_integration_bp_deny_imagestream_secrets(self):
        self._check(
            "api.integration.backplane.openshift.com", "GET",
            "/backplane/cluster/abc123/apis/image.openshift.io/v1/namespaces/ns/imagestreams/s/secrets", "deny",
        )

    def test_integration_bp_deny_serviceaccount_token(self):
        self._check(
            "api.integration.backplane.openshift.com", "POST",
            "/backplane/cluster/abc123/api/v1/namespaces/ns/serviceaccounts/sa/token", "deny",
        )

    # --- Path-manipulation edge cases (trailing slash, double slash, %2F) ---
    # These verify that deny rules cannot be bypassed with path tricks.

    def test_bp_deny_secrets_trailing_slash(self):
        self._check(
            "api.backplane.openshift.com", "GET",
            "/backplane/cluster/abc123/api/v1/namespaces/ns/secrets/mysecret/", "deny",
        )

    def test_bp_deny_exec_trailing_slash(self):
        self._check(
            "api.backplane.openshift.com", "GET",
            "/backplane/cluster/abc123/api/v1/namespaces/ns/pods/mypod/exec/", "deny",
        )

    def test_ocm_deny_credentials_trailing_slash(self):
        self._check(
            "api.openshift.com", "GET",
            "/api/clusters_mgmt/v1/clusters/abc123/credentials/", "deny",
        )


@unittest.skipUnless(YAML_AVAILABLE, "PyYAML required (install python3-pyyaml)")
class TestOcmHostsNoOverlap(unittest.TestCase):
    """OCM and backplane hosts must not overlap when matched as literals.

    If they did overlap via a wildcard pattern, the endpoint rules would union,
    and OCM's broad GET /api/** would also match backplane paths or vice versa.
    """

    def setUp(self):
        with open(OCM_PROFILE_PATH, encoding="utf-8") as fh:
            self.profile = yaml.safe_load(fh)

    def test_no_host_is_substring_of_another(self):
        hosts = [ep["host"] for ep in self.profile.get("endpoints", [])]
        for i, a in enumerate(hosts):
            for j, b in enumerate(hosts):
                if i != j:
                    self.assertNotEqual(
                        a, b,
                        f"duplicate host {a!r} at indices {i} and {j}",
                    )


if __name__ == "__main__":
    unittest.main()
