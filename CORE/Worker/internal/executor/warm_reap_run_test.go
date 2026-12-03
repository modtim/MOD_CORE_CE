package executor

import (
	"strings"
	"testing"
	"time"
)

// KEEP-WARM-CONTAINERS-1.1.3 (a) reaper wiring and (b) drain retire, against the
// same fake engine the slice-1 tests use.

func reapRemoved(f *warmFake) int { f.mu.Lock(); defer f.mu.Unlock(); return len(f.ctrRms) }

func TestWarmReaperRetiresIdleEntryNeverCalledAgain(t *testing.T) {
	f := newWarmFake()
	e, _ := newWarmExec(t, f, true)
	a, err := warmAcq(e, 1, "sha256:aaa", basePayload())
	if err != nil || a == nil { t.Fatalf("acquire: %v", err) }
	e.warmFinishCall(a)
	// Fresh: nothing to reap.
	if n := e.warmReapTick(time.Now(), 0, false); n != 0 {
		t.Fatalf("fresh idle entry must stay warm, retired=%d", n)
	}
	// 301 s later (idle_seconds 300): retired with no further call for the key.
	if n := e.warmReapTick(time.Now().Add(301*time.Second), 0, false); n != 1 {
		t.Fatalf("idle entry past idle_seconds must be retired, retired=%d", n)
	}
	if reapRemoved(f) != 1 || len(f.volRms) != 1 {
		t.Fatalf("container AND pool volume must be removed: ctr=%d vol=%d", reapRemoved(f), len(f.volRms))
	}
	// The next call gets a NEW container, never the removed one.
	b, err := warmAcq(e, 1, "sha256:aaa", basePayload())
	if err != nil || b == nil || b.containerID == a.containerID {
		t.Fatalf("retired entry must not be handed out again: %v", err)
	}
}

func TestWarmReaperNeverRetiresBusyEntry(t *testing.T) {
	f := newWarmFake()
	e, _ := newWarmExec(t, f, true)
	a, err := warmAcq(e, 1, "sha256:aaa", basePayload()) // busy until finish
	if err != nil || a == nil { t.Fatalf("acquire: %v", err) }
	far := time.Now().Add(100 * time.Hour)
	if n := e.warmReapTick(far, 1, false); n != 0 {
		t.Fatalf("busy entry must never be reaped, retired=%d", n)
	}
	if n := e.warmReapTick(far, 0, true); n != 0 {
		t.Fatalf("kill switch must not retire a busy entry either, retired=%d", n)
	}
	if reapRemoved(f) != 0 { t.Fatalf("busy container was removed") }
}

func TestWarmReaperKillSwitchRetiresEveryIdleEntry(t *testing.T) {
	f := newWarmFake()
	e, _ := newWarmExec(t, f, true)
	for tenant := 1; tenant <= 2; tenant++ {
		a, err := warmAcq(e, tenant, "sha256:aaa", basePayload())
		if err != nil || a == nil { t.Fatalf("acquire t%d: %v", tenant, err) }
		e.warmFinishCall(a)
	}
	if n := e.warmReapTick(time.Now(), 0, true); n != 2 {
		t.Fatalf("kill switch must retire both idle entries, retired=%d", n)
	}
	if reapRemoved(f) != 2 { t.Fatalf("containers removed=%d want 2", reapRemoved(f)) }
}

func TestWarmReaperMemoryPressureEvictsLRUIdle(t *testing.T) {
	f := newWarmFake()
	e, _ := newWarmExec(t, f, true)
	var ids []string
	for tenant := 1; tenant <= 3; tenant++ { // MaxMemoryMB 512 each = 1536
		a, err := warmAcq(e, tenant, "sha256:aaa", basePayload())
		if err != nil || a == nil { t.Fatalf("acquire t%d: %v", tenant, err) }
		e.warmFinishCall(a)
		a.lastUse = time.Now().Add(time.Duration(tenant) * time.Second) // 1 = LRU
		ids = append(ids, a.containerID)
	}
	if n := e.warmReapTick(time.Now().Add(10*time.Second), 1100, false); n != 1 {
		t.Fatalf("1536 > 1100: exactly the LRU entry goes, retired=%d", n)
	}
	removed := strings.Join(f.ctrRms, ",")
	if !strings.Contains(removed, ids[0]) || strings.Contains(removed, ids[1]) || strings.Contains(removed, ids[2]) {
		t.Fatalf("wrong victim: removed=%s ids=%v", removed, ids)
	}
}

func TestWarmDrainRetiresIdleNowAndBusyWhenCallFinishes(t *testing.T) {
	f := newWarmFake()
	e, _ := newWarmExec(t, f, true)
	idle, err := warmAcq(e, 1, "sha256:aaa", basePayload())
	if err != nil || idle == nil { t.Fatalf("acquire idle: %v", err) }
	e.warmFinishCall(idle)
	busy, err := warmAcq(e, 2, "sha256:aaa", basePayload()) // mid-call
	if err != nil || busy == nil { t.Fatalf("acquire busy: %v", err) }

	e.WarmPoolSetDraining(true)
	if reapRemoved(f) != 1 || !strings.Contains(strings.Join(f.ctrRms, ","), idle.containerID) {
		t.Fatalf("drain must retire the idle entry now: removed=%v", f.ctrRms)
	}
	// A new call during drain gets NO warm container (runs cold).
	if x, err := warmAcq(e, 3, "sha256:aaa", basePayload()); err == nil || x != nil {
		t.Fatalf("draining pool must hand out nothing, got %v %v", x, err)
	}
	// The in-flight call finishes: its container is retired, not returned to the pool.
	e.warmFinishCall(busy)
	if reapRemoved(f) != 2 || len(f.volRms) != 2 {
		t.Fatalf("finished busy call must retire on drain: ctr=%d vol=%d", reapRemoved(f), len(f.volRms))
	}
	// Cancelled drain re-opens the pool.
	e.WarmPoolSetDraining(false)
	if x, err := warmAcq(e, 3, "sha256:aaa", basePayload()); err != nil || x == nil {
		t.Fatalf("pool must reopen after drain is cancelled: %v", err)
	}
}

func TestWarmRetireAllOnShutdownRemovesBusyAndIdle(t *testing.T) {
	f := newWarmFake()
	e, _ := newWarmExec(t, f, true)
	a, _ := warmAcq(e, 1, "sha256:aaa", basePayload())
	e.warmFinishCall(a)
	if _, err := warmAcq(e, 2, "sha256:aaa", basePayload()); err != nil { t.Fatal(err) } // left busy
	if n := e.WarmPoolRetireAll("worker shutdown"); n != 2 {
		t.Fatalf("shutdown must retire both, n=%d", n)
	}
	if reapRemoved(f) != 2 || len(f.volRms) != 2 {
		t.Fatalf("no warm container or volume may outlive the worker: ctr=%d vol=%d", reapRemoved(f), len(f.volRms))
	}
}

func TestWarmSlotKeysReportIdleSlotsOnlyAndDropTheFingerprint(t *testing.T) {
	f := newWarmFake()
	e, _ := newWarmExec(t, f, true)
	if got := e.WarmSlotKeys(); len(got) != 0 {
		t.Fatalf("empty pool must report no slots, got %v", got)
	}
	a, err := warmAcq(e, 1, "sha256:aaa", basePayload())
	if err != nil || a == nil { t.Fatalf("acquire: %v", err) }
	if got := e.WarmSlotKeys(); len(got) != 0 {
		t.Fatalf("a BUSY container is not a slot, got %v", got)
	}
	e.warmFinishCall(a)
	got := e.WarmSlotKeys()
	if len(got) != 1 || !strings.HasPrefix(got[0], "1|sha256:aaa|") || strings.Count(got[0], "|") != 2 {
		t.Fatalf("want one slot tenant|digest|node, got %v", got)
	}
	if strings.Contains(got[0], a.containerID) || strings.Contains(got[0], a.volumeName) {
		t.Fatalf("slot key must not leak container or volume ids: %v", got)
	}
	e.WarmPoolSetDraining(true)
	if got := e.WarmSlotKeys(); len(got) != 0 {
		t.Fatalf("a draining pool advertises no slots, got %v", got)
	}
}
