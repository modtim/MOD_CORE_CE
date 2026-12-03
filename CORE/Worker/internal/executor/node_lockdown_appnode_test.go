// APP-HANDOFF-RUNTIME-113 [V:1.1.3] — the APP-AUTHORED NODE PROFILE.
//
// An app-authored node (the API stamped MOD_APP_AUTHORED_NODE into container_env)
// ALWAYS runs in the hardened profile: every p1a/p1b knob resolves to enforce
// whatever the fleet setting says, the per-node exception table can never relax
// one for it, an app node is never exempt, the seccomp profile is the worker's
// own embedded node profile, and an uncapped resource still gets the profile's
// floor. Platform/system nodes and ordinary tenant nodes keep their existing
// per-setting behaviour byte-for-byte.
//
// Pure functions, no Docker client — this package's existing convention (see
// node_lockdown_test.go).
package executor

import (
	"testing"

	"github.com/docker/docker/api/types/container"
	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/sockproxy"
	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/transport"
	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/tunables"
)

// allKnobs applies one mode to every p1a/p1b lockdown knob.
func allKnobs(mode string) *tunables.Store {
	// ONE Apply: Store.Apply REPLACES the whole map, so per-key calls would
	// leave only the last key set.
	m := map[string]interface{}{}
	for _, k := range []string{nonrootKey, capDropAllKey, noNewPrivsKey,
		seccompKey, rootfsKey, limitsPidsKey, limitsMemoryKey, limitsCpuKey} {
		m[k] = mode
	}
	s := tunables.New()
	s.Apply(m)
	return s
}

// appPayloadFor builds a payload the API stamped as app-authored.
func appPayloadFor(kind string) transport.TaskPayload {
	var p transport.TaskPayload
	p.NodeKind = kind
	p.ContainerEnv = map[string]string{appAuthoredMarker: "1"}
	return p
}

// tenantPayloadFor builds the same kind WITHOUT the stamp (the ordinary case).
func tenantPayloadFor(kind string) transport.TaskPayload {
	var p transport.TaskPayload
	p.NodeKind = kind
	p.ContainerEnv = map[string]string{"SOME_TENANT_VAR": "x"}
	return p
}

func TestAppNode_AppAuthoredReadsTheStamp(t *testing.T) {
	if !appAuthored(appPayloadFor("app7_widget")) {
		t.Errorf("the stamped payload must read as app-authored")
	}
	if appAuthored(tenantPayloadFor("app7_widget")) {
		t.Errorf("an unstamped payload must NOT read as app-authored")
	}
	var bare transport.TaskPayload
	bare.NodeKind = "app7_widget"
	if appAuthored(bare) {
		t.Errorf("a nil ContainerEnv must read as not app-authored")
	}
}

// A fleet with EVERY knob off still gets the full hardened profile for an app
// node — this is the whole point of the slice: the profile is not opt-in.
func TestAppNode_FleetOffStillEnforcesForAppNode(t *testing.T) {
	var hc container.HostConfig
	plan := applyNodeLockdown(nil, &hc, allKnobs("off"), appPayloadFor("app7_widget"))
	if !plan.AppNode {
		t.Errorf("AppNode must be true for a stamped payload")
	}
	modes := []string{string(plan.Nonroot.Mode), string(plan.CapDrop.Mode),
		string(plan.NoPrivs.Mode), string(plan.Seccomp.Mode), string(plan.Rootfs.Mode),
		string(plan.Pids.Mode), string(plan.Memory.Mode), string(plan.CPU.Mode)}
	for _, m := range modes {
		if m != "enforce" {
			t.Errorf("every knob must be enforce for an app node even with the fleet off: got %v", modes)
		}
	}
}

// The SAME store on an UNSTAMPED node changes nothing: fleet-off stays off,
// no writes. This is the byte-identical guarantee for tenant/platform nodes.
func TestAppNode_UnstampedNodeKeepsFleetBehaviour(t *testing.T) {
	var hc container.HostConfig
	config := &container.Config{}
	plan := applyNodeLockdown(config, &hc, allKnobs("off"), tenantPayloadFor("widget"))
	if plan.AppNode {
		t.Errorf("an unstamped node must not be flagged app-authored")
	}
	if string(plan.Nonroot.Mode) != "off" || string(plan.Rootfs.Mode) != "off" {
		t.Errorf("fleet-off must stay off for a tenant node: got %s/%s",
			plan.Nonroot.Mode, plan.Rootfs.Mode)
	}
	if config.User != "" || hc.ReadonlyRootfs {
		t.Errorf("nothing may be written for an off tenant node")
	}
}

// enforce actually WRITES the posture for an app node: non-root uid, read-only
// rootfs + writable scratch tmpfs, cap-drop ALL, no-new-privileges.
func TestAppNode_WritesTheHardenedPosture(t *testing.T) {
	var hc container.HostConfig
	hc.Binds = []string{"vol1:/data:rw"}
	config := &container.Config{}
	plan := applyNodeLockdown(config, &hc, allKnobs("off"), appPayloadFor("app7_widget"))
	if config.User != nodeLockdownUID {
		t.Errorf("app node must drop to uid %s: got %q", nodeLockdownUID, config.User)
	}
	if !hc.ReadonlyRootfs {
		t.Errorf("app node rootfs must be read-only")
	}
	if hc.Tmpfs == nil || hc.Tmpfs["/tmp"] == "" {
		t.Errorf("app node needs writable scratch tmpfs (/tmp)")
	}
	if !hasCapDropAll(&hc) {
		t.Errorf("app node must carry CapDrop=ALL")
	}
	if !hasNoNewPrivs(&hc) {
		t.Errorf("app node must carry no-new-privileges")
	}
	if !plan.Nonroot.Applied || !plan.Rootfs.Applied ||
		!plan.CapDrop.Applied || !plan.NoPrivs.Applied {
		t.Errorf("the plan must report the writes it made")
	}
}

// The exception table is a tenant convenience: a whole-node exemption and a
// per-flag relaxation are both REFUSED for an app node, and named in the report
// so the owner sees the row was ignored rather than silently honoured.
func TestAppNode_ExceptionTableCannotRelaxIt(t *testing.T) {
	s := tunables.New()
	s.Apply(map[string]interface{}{
		exemptListKey: "app7_widget, app7_widget:rootfs, app7_widget:nonroot",
	})
	var hc container.HostConfig
	hc.Binds = []string{"vol1:/data:rw"}
	config := &container.Config{}
	plan := applyNodeLockdown(config, &hc, s, appPayloadFor("app7_widget"))
	if plan.Exempt {
		t.Errorf("an app node must never be exempt, even when the list names it")
	}
	if !plan.AppExemptBlocked {
		t.Errorf("the whole-node row must be reported as blocked")
	}
	if len(plan.RelaxedFlags) != 0 {
		t.Errorf("no flag may be relaxed for an app node: got %v", plan.RelaxedFlags)
	}
	if len(plan.RelaxedFlagsIgnored) != 2 {
		t.Errorf("the two per-flag rows must be reported as ignored: got %v",
			plan.RelaxedFlagsIgnored)
	}
	if config.User != nodeLockdownUID || !hc.ReadonlyRootfs {
		t.Errorf("the relaxed rows must not have loosened the posture")
	}
	// The SAME spelling on an unstamped node DOES relax (tenant behaviour intact).
	s2 := tunables.New()
	s2.Apply(map[string]interface{}{
		nonrootKey: "enforce", rootfsKey: "enforce",
		exemptListKey: "widget:rootfs",
	})
	var hc2 container.HostConfig
	cfg2 := &container.Config{}
	plan2 := applyNodeLockdown(cfg2, &hc2, s2, tenantPayloadFor("widget"))
	if string(plan2.Rootfs.Mode) != "off" || cfg2.User != nodeLockdownUID {
		t.Errorf("a tenant node's relaxation must still work: rootfs=%s uid=%q",
			plan2.Rootfs.Mode, cfg2.User)
	}
	if len(plan2.RelaxedFlags) != 1 || plan2.RelaxedFlags[0] != "rootfs" {
		t.Errorf("the tenant relaxation must still be reported: got %v",
			plan2.RelaxedFlags)
	}
}

// An uncapped resource still gets the profile's floor for an app node, and a
// cap the node already declared is never rewritten in either direction.
func TestAppNode_ResourceFloors(t *testing.T) {
	var hc container.HostConfig
	plan := applyNodeLockdown(nil, &hc, allKnobs("off"), appPayloadFor("app7_widget"))
	if hc.Resources.PidsLimit == nil || *hc.Resources.PidsLimit != appNodePidsFloor {
		t.Errorf("app node pids floor missing: %v", hc.Resources.PidsLimit)
	}
	if hc.Resources.Memory != appNodeMemoryFloorMB*1024*1024 {
		t.Errorf("app node memory floor wrong: %v", hc.Resources.Memory)
	}
	if hc.Resources.NanoCPUs != appNodeCpuFloorCores*1000*1000*1000 {
		t.Errorf("app node cpu floor wrong: %v", hc.Resources.NanoCPUs)
	}
	if plan.PidsCap != appNodePidsFloor || plan.MemoryCapMB != appNodeMemoryFloorMB ||
		plan.CPUCores != appNodeCpuFloorCores {
		t.Errorf("the plan must echo the floors it required")
	}
	// A node that declared its OWN memory cap keeps it (never widened, never
	// tightened) even under the app profile.
	var hc2 container.HostConfig
	hc2.Resources.Memory = 64 * 1024 * 1024
	plan2 := applyNodeLockdown(nil, &hc2, allKnobs("off"), appPayloadFor("app7_widget"))
	if hc2.Resources.Memory != 64*1024*1024 {
		t.Errorf("an existing cap must not be rewritten: %v", hc2.Resources.Memory)
	}
	if plan2.Memory.Missing {
		t.Errorf("a capped resource is not Missing")
	}
}

// The app profile never steps the seccomp posture DOWN onto Docker's built-in
// default: the fleet default profile name "docker" is overridden to the worker's
// own embedded node profile for an app node.
func TestAppNode_SeccompNeverStepsDown(t *testing.T) {
	var hc container.HostConfig
	plan := applyNodeLockdown(nil, &hc, allKnobs("off"), appPayloadFor("app7_widget"))
	if plan.SeccompProfile != modNodeProfileName {
		t.Errorf("app node seccomp profile must be %q, never docker: got %q",
			modNodeProfileName, plan.SeccompProfile)
	}
	plan2 := applyNodeLockdown(nil, &hc, allKnobs("off"), tenantPayloadFor("widget"))
	if plan2.SeccompProfile != "docker" {
		t.Errorf("tenant node profile must stay docker: got %q", plan2.SeccompProfile)
	}
}

// "No host mounts" is AUDITED, not silently rewritten: the bind SOURCES that
// are host paths are listed for an app node, and a named volume never counts.
func TestAppNode_HostBindAudit(t *testing.T) {
	var hc container.HostConfig
	hc.Binds = []string{"vol1:/data:rw", "/dev/dri:/dev/dri:ro", "/host/lib:/x:ro"}
	plan := applyNodeLockdown(nil, &hc, allKnobs("off"), appPayloadFor("app7_widget"))
	if plan.HostBinds == nil || len(plan.HostBinds) != 2 {
		t.Errorf("the two host-path binds must be reported: got %v", plan.HostBinds)
	}
	if plan.HostBinds[0] != "/dev/dri" || plan.HostBinds[1] != "/host/lib" {
		t.Errorf("host binds must be sorted and exclude the named volume: got %v",
			plan.HostBinds)
	}
	// A normal node's named-volume-only binds report nothing.
	var hc2 container.HostConfig
	hc2.Binds = []string{"vol1:/data:rw"}
	plan2 := applyNodeLockdown(nil, &hc2, allKnobs("off"), appPayloadFor("app7_widget"))
	if plan2.HostBinds == nil || len(plan2.HostBinds) != 0 {
		t.Errorf("named volumes are not host mounts: got %v", plan2.HostBinds)
	}
}

// The socket-proxy decision is payload-aware: an app node is ALWAYS enforce,
// every other node takes the fleet value verbatim (off stays off).
func TestAppNode_SocketProxyModeFor(t *testing.T) {
	for _, fleet := range []string{"off", "report", "enforce"} {
		got := sockProxyModeFor(appPayloadFor("app7_widget"),
			sockproxy.Mode(fleet))
		if got != sockproxy.ModeEnforce {
			t.Errorf("app node socket mode must be enforce regardless of fleet %s: got %q",
				fleet, string(got))
		}
	}
	for _, fleet := range []string{"off", "report", "enforce"} {
		got := sockProxyModeFor(tenantPayloadFor("widget"), sockproxy.Mode(fleet))
		if string(got) != fleet {
			t.Errorf("tenant socket mode must pass the fleet value through: %s -> %q",
				fleet, string(got))
		}
	}
}

// planMap carries the app verdict so the API can aggregate per node kind that
// the hardened profile was in force (and that an exception row was refused).
func TestAppNode_PlanMapCarriesVerdict(t *testing.T) {
	var hc container.HostConfig
	config := &container.Config{}
	plan := applyNodeLockdown(config, &hc, allKnobs("off"), appPayloadFor("app7_widget"))
	m := planMap(plan)
	if m["app_node"] != true {
		t.Errorf("planMap must carry app_node=true: got %v", m["app_node"])
	}
	if m["nonroot_applied"] != true || m["rootfs_applied"] != true {
		t.Errorf("planMap must show the hardened writes were applied")
	}
	if m["app_host_binds"] == nil {
		t.Errorf("planMap must carry the host-bind audit list")
	}
}
