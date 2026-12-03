package executor

import (
	"context"
	"strings"
	"testing"

	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/transport"
)

// KEEP-WARM-DAEMON-MODE-1.1.3 (owner Tim 12-02): daemon mode against the same
// fake engine as the slice-1 tests.

func daemonPol() *transport.WarmPolicy {
	return &transport.WarmPolicy{IdleSeconds: 300, MaxMemoryMB: 512, MaxCalls: 3,
		Protocol: "daemon", DaemonCmd: []string{"python", "server.py"}, Stateless: true}
}

func daemonAcq(e *Executor, tenant int, digest string, p transport.TaskPayload, pol *transport.WarmPolicy) (*warmEntry, error) {
	env := e.warmExecEnv(p, warmCreds(), digest)
	return e.warmAcquire(context.Background(), 11, tenant, digest, p, pol, "net1", env)
}

func (f *warmFake) execJoined() []string {
	f.mu.Lock(); defer f.mu.Unlock()
	var out []string
	for _, c := range f.execCreates { out = append(out, warmJsonOf(c["Cmd"])) }
	return out
}

func TestWarmDaemonEligibilityNeedsAttestationAndCmd(t *testing.T) {
	p := basePayload()
	if r := warmEligibility(p, daemonPol()); r != "" { t.Fatalf("valid daemon policy refused: %s", r) }
	a := daemonPol(); a.Stateless = false
	if r := warmEligibility(p, a); !strings.Contains(r, "stateless") { t.Fatalf("no attestation must refuse, got %q", r) }
	b := daemonPol(); b.DaemonCmd = nil
	if r := warmEligibility(p, b); !strings.Contains(r, "daemon_cmd") { t.Fatalf("no daemon_cmd must refuse, got %q", r) }
	c := daemonPol(); c.Protocol = "socket"
	if r := warmEligibility(p, c); r == "" { t.Fatalf("unknown protocol must refuse") }
}

func TestWarmDaemonStartedOnceAndReusedAcrossCalls(t *testing.T) {
	f := newWarmFake()
	e, _ := newWarmExec(t, f, true)
	p := basePayload()
	a, err := daemonAcq(e, 1, "sha256:aaa", p, daemonPol())
	if err != nil || a == nil { t.Fatalf("acquire: %v", err) }
	if !a.daemon { t.Fatalf("entry must be flagged daemon") }
	e.warmFinishCall(a)
	b, err := daemonAcq(e, 1, "sha256:aaa", p, daemonPol())
	if err != nil || b != a { t.Fatalf("same tenant+digest must reuse the daemon container: %v", err) }
	starts := 0
	for _, c := range f.execJoined() {
		if strings.Contains(c, "server.py") && strings.Contains(c, "daemon.log") { starts++ }
	}
	if starts != 1 { t.Fatalf("daemon must be started exactly once, got %d", starts) }
	if len(f.creates) != 1 { t.Fatalf("one container expected, got %d", len(f.creates)) }
}

func TestWarmDaemonNeverCrossTenantAndNeverSharedWithExec(t *testing.T) {
	f := newWarmFake()
	e, _ := newWarmExec(t, f, true)
	p := basePayload()
	a, err := daemonAcq(e, 1, "sha256:aaa", p, daemonPol())
	if err != nil { t.Fatalf("t1: %v", err) }
	e.warmFinishCall(a)
	b, err := daemonAcq(e, 2, "sha256:aaa", p, daemonPol())
	if err != nil || b == nil || b.containerID == a.containerID {
		t.Fatalf("a daemon container must never serve another tenant: %v", err)
	}
	e.warmFinishCall(b)
	x, err := daemonAcq(e, 1, "sha256:aaa", p, warmPol()) // same tenant, exec mode
	if err != nil || x == nil || x.containerID == a.containerID || x.daemon {
		t.Fatalf("an exec call must never land on the daemon container: %v", err)
	}
}

func TestWarmDaemonKeyKeepsSlotKeyShape(t *testing.T) {
	f := newWarmFake()
	e, _ := newWarmExec(t, f, true)
	a, err := daemonAcq(e, 7, "sha256:aaa", basePayload(), daemonPol())
	if err != nil { t.Fatalf("acquire: %v", err) }
	e.warmFinishCall(a)
	got := e.WarmSlotKeys()
	if len(got) != 1 || got[0] != "7|sha256:aaa|some.node" {
		t.Fatalf("slot key must stay tenant|digest|node, got %v", got)
	}
}

func TestWarmDaemonStartFailureRetiresAndErrors(t *testing.T) {
	f := newWarmFake()
	f.daemonOut = "DAEMON_DOWN"
	e, _ := newWarmExec(t, f, true)
	old := warmDaemonReadyWaitForTest(0)
	defer warmDaemonReadyWaitForTest(old)
	a, err := daemonAcq(e, 1, "sha256:aaa", basePayload(), daemonPol())
	if err == nil || a != nil { t.Fatalf("a daemon that never becomes ready must fail the acquire") }
	if reapRemoved(f) != 1 || len(f.volRms) != 1 { t.Fatalf("failed start must remove container and volume") }
}

func TestWarmDaemonDiedBetweenCallsRetires(t *testing.T) {
	f := newWarmFake()
	e, _ := newWarmExec(t, f, true)
	p := basePayload()
	a, err := daemonAcq(e, 1, "sha256:aaa", p, daemonPol())
	if err != nil { t.Fatalf("acquire: %v", err) }
	e.warmFinishCall(a)
	f.mu.Lock(); f.daemonOut = "DAEMON_DOWN"; f.mu.Unlock()
	b, err := daemonAcq(e, 1, "sha256:aaa", p, daemonPol())
	if err != nil || b != a { t.Fatalf("reacquire: %v", err) }
	env := e.warmExecEnv(p, warmCreds(), "sha256:aaa")
	_, _, _, rerr := e.warmRunExec(context.Background(), b, p, env, 5e9, Callbacks{})
	if rerr == nil { t.Fatalf("a dead daemon must fail the call") }
	if reapRemoved(f) != 1 { t.Fatalf("dead-daemon container must be retired") }
}

func TestWarmDaemonResetHookRunsAndFailureRetires(t *testing.T) {
	f := newWarmFake()
	e, _ := newWarmExec(t, f, true)
	pol := daemonPol(); pol.ResetCmd = []string{"python", "reset.py"}
	a, err := daemonAcq(e, 1, "sha256:aaa", basePayload(), pol)
	if err != nil { t.Fatalf("acquire: %v", err) }
	if ferr := e.warmFinishCall(a); ferr != nil { t.Fatalf("finish: %v", ferr) }
	found := false
	for _, c := range f.execJoined() { if strings.Contains(c, "reset.py") { found = true } }
	if !found { t.Fatalf("reset hook must run after the call") }
	b, _ := daemonAcq(e, 1, "sha256:aaa", basePayload(), pol)
	f.mu.Lock(); f.failNodeExec = false; f.execExit = 1; f.mu.Unlock()
	if ferr := e.warmFinishCall(b); ferr == nil { t.Fatalf("failing reset hook must error") }
	if reapRemoved(f) != 1 { t.Fatalf("failed reset hook must retire the container") }
}

func TestWarmDaemonSurvivingProcessBeyondBaselineRetires(t *testing.T) {
	f := newWarmFake()
	e, _ := newWarmExec(t, f, true)
	a, err := daemonAcq(e, 1, "sha256:aaa", basePayload(), daemonPol())
	if err != nil { t.Fatalf("acquire: %v", err) }
	f.mu.Lock(); f.pidOut = "9"; f.mu.Unlock()
	if ferr := e.warmFinishCall(a); ferr == nil { t.Fatalf("extra process must retire") }
}
