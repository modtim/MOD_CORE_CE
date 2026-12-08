package executor

import (
	"context"
	"errors"
	"strings"
	"testing"
)

// 12-03.KEEPWARM-LRU-DECLINE: a full pool (the per-worker safety cap) is a
// POLICY decline. Idle LRU victims are retired cleanly and the call runs cold;
// when every entry is busy nothing can be evicted, so the call also runs cold.
// Neither is a docker failure, so neither may start the 120 s forced-cold
// cooldown. A REAL create failure still must.

// An idle LRU victim is evicted: errWarmFull, a policy decline, text unchanged.
func TestWarmFullPoolLRUDeclineIsPolicyNotInfra(t *testing.T) {
	var f = newWarmFake()
	var e, _ = newWarmExec(t, f, true)
	e.tunables.Apply(map[string]interface{}{warmPoolMaxContainersTunableKey: 1})
	var a, aerr = warmAcq(e, 1, "sha256:full", basePayload())
	if aerr != nil || a == nil { t.Fatalf("acquire A: %v", aerr) }
	e.warmFinishCall(a) // A is idle, so it is a valid LRU victim

	var q = basePayload(); q.NodeKind = "other.node"
	var b, berr = e.warmAcquire(context.Background(), 12, 1, "sha256:full", q, warmPol(), "net1",
		e.warmExecEnv(q, warmCreds(), "sha256:full"))
	if b != nil || berr == nil {
		t.Fatalf("a full pool must decline the new key, got b=%v err=%v", b, berr)
	}
	if !errors.Is(berr, errWarmFull) {
		t.Fatalf("the LRU eviction decline must be errWarmFull, got %v", berr)
	}
	if !warmDeclinedNoCooldown(berr) {
		t.Fatalf("errWarmFull must be a policy decline (no cooldown), got %v", berr)
	}
	if berr.Error() != "warm pool at safety limit; evicted LRU, retry cold" {
		t.Fatalf("errWarmFull text must be unchanged, got %q", berr.Error())
	}
}

// After an LRU decline the SAME key is still warm-capable: the executor must
// not cool it, so the next call for that key acquires a warm container.
func TestWarmFullPoolLRUDeclineDoesNotCoolKey(t *testing.T) {
	var f = newWarmFake()
	var e, _ = newWarmExec(t, f, true)
	e.tunables.Apply(map[string]interface{}{warmPoolMaxContainersTunableKey: 1})
	var a, aerr = warmAcq(e, 1, "sha256:full2", basePayload())
	if aerr != nil || a == nil { t.Fatalf("acquire A: %v", aerr) }
	e.warmFinishCall(a)

	var q = basePayload(); q.NodeKind = "other.node"
	var _, berr = e.warmAcquire(context.Background(), 12, 1, "sha256:full2", q, warmPol(), "net1",
		e.warmExecEnv(q, warmCreds(), "sha256:full2"))
	if !errors.Is(berr, errWarmFull) { t.Fatalf("expected a full-pool decline, got %v", berr) }
	if !warmDeclinedNoCooldown(berr) { t.Fatalf("the LRU decline must not cool, got %v", berr) }

	// the decline is NOT passed to warmMarkColdOnly (executor.go branch), so
	// the original key acquires warm again.
	var c, cerr = warmAcq(e, 1, "sha256:full2", basePayload())
	if cerr != nil || c == nil {
		t.Fatalf("after an LRU decline the key must not be cooled, got %v", cerr)
	}
	e.warmFinishCall(c)
}

// Every entry BUSY at the cap: nothing can be evicted. The decline is
// errWarmFullRetry (policy) and must not cool the key, because the busy entry
// is still serving a live call for the same key.
func TestWarmFullPoolAllBusyDeclineDoesNotCoolKey(t *testing.T) {
	var f = newWarmFake()
	var e, _ = newWarmExec(t, f, true)
	e.tunables.Apply(map[string]interface{}{warmPoolMaxContainersTunableKey: 1})
	var a, aerr = warmAcq(e, 1, "sha256:full4", basePayload())
	if aerr != nil || a == nil { t.Fatalf("acquire A: %v", aerr) }
	// A stays BUSY (mid-call), so it cannot be evicted.

	var q = basePayload(); q.NodeKind = "other.node"
	var b, berr = e.warmAcquire(context.Background(), 12, 1, "sha256:full4", q, warmPol(), "net1",
		e.warmExecEnv(q, warmCreds(), "sha256:full4"))
	if b != nil || berr == nil { t.Fatalf("an all-busy full pool must decline, got b=%v err=%v", b, berr) }
	if !errors.Is(berr, errWarmFullRetry) {
		t.Fatalf("the all-busy cap decline must be errWarmFullRetry, got %v", berr)
	}
	if !warmDeclinedNoCooldown(berr) {
		t.Fatalf("errWarmFullRetry must be a policy decline (no cooldown), got %v", berr)
	}
	if n := len(e.warmPool().coldOnlyUntil); n != 0 {
		t.Fatalf("a policy decline must not write any cooldown entry, have %d", n)
	}
	e.warmFinishCall(a)
}

// A REAL create failure while the pool is full (the entry is busy, so the cap
// cannot be satisfied by eviction and the pool proceeds to create) must still
// cool the key: the full-pool exemption must not swallow infra errors.
func TestWarmRealCreateErrorStillCoolsWhenPoolFull(t *testing.T) {
	var f = newWarmFake()
	var e, _ = newWarmExec(t, f, true)
	e.tunables.Apply(map[string]interface{}{warmPoolMaxContainersTunableKey: 1})
	var a, aerr = warmAcq(e, 1, "sha256:full3", basePayload())
	if aerr != nil || a == nil { t.Fatalf("acquire A: %v", aerr) }

	f.mu.Lock(); f.failVolCreate = true; f.mu.Unlock()
	var q = basePayload(); q.NodeKind = "other.node"
	var b, berr = e.warmAcquire(context.Background(), 12, 1, "sha256:full3", q, warmPol(), "net1",
		e.warmExecEnv(q, warmCreds(), "sha256:full3"))
	if b != nil || berr == nil { t.Fatalf("a volume-create failure must decline the call") }
	if warmDeclinedNoCooldown(berr) || errors.Is(berr, errWarmFull) || errors.Is(berr, errWarmFullRetry) {
		t.Fatalf("a real create failure must NOT be a policy decline, got %v", berr)
	}
	// executor.go marks cold-only for a non-policy error; the retry is refused.
	e.warmMarkColdOnly(1, "sha256:full3")
	var c, cerr = warmAcq(e, 1, "sha256:full3", basePayload())
	if c != nil || cerr == nil || !strings.Contains(cerr.Error(), "cooling down") {
		t.Fatalf("after a real create failure the retry must be refused by the cooldown, got %v", cerr)
	}
	e.warmFinishCall(a)
}
