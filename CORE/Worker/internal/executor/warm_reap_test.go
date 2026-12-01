package executor

import (
	"reflect"
	"testing"
	"time"
)

// V112-KEEP-WARM first slice: unit tests for the pure reaper policy.

var reapNow = time.Date(2026, 11, 30, 12, 0, 0, 0, time.UTC)

func reapItem(key string, ageSec, calls int) warmReapItem {
	return warmReapItem{key: key, calls: calls, maxCalls: 50, idleSeconds: 300,
		memoryMB: 1024, lastUse: reapNow.Add(-time.Duration(ageSec) * time.Second)}
}

func TestWarmReapEmptyAndFreshRetireNothing(t *testing.T) {
	if got := warmReapPlan(nil, reapNow, 4096); len(got) != 0 {
		t.Fatalf("empty pool: %v", got)
	}
	fresh := []warmReapItem{reapItem("a", 10, 1), reapItem("b", 299, 49)}
	if got := warmReapPlan(fresh, reapNow, 4096); len(got) != 0 {
		t.Fatalf("fresh entries within limits must stay: %v", got)
	}
}

func TestWarmReapIdleBoundaryIsStrictlyGreater(t *testing.T) {
	at := reapItem("at", 300, 1)  // exactly idle_seconds: still warm (slice 1 uses >)
	past := reapItem("past", 301, 1)
	got := warmReapPlan([]warmReapItem{at, past}, reapNow, 0)
	want := []warmReapDecision{{"past", warmReapIdle}}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %v want %v", got, want)
	}
}

func TestWarmReapMaxCallsWinsOverIdle(t *testing.T) {
	it := reapItem("x", 9999, 50) // both limits hit: one decision, max_calls first
	got := warmReapPlan([]warmReapItem{it}, reapNow, 0)
	want := []warmReapDecision{{"x", warmReapMaxCalls}}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %v want %v", got, want)
	}
}

func TestWarmReapBusyNeverRetiredForAnyReason(t *testing.T) {
	it := reapItem("busy", 9999, 99)
	it.busy = true
	if got := warmReapPlan([]warmReapItem{it}, reapNow, 1); len(got) != 0 {
		t.Fatalf("busy entry retired: %v", got)
	}
}

func TestWarmReapMemoryPressureEvictsLRUIdleOnly(t *testing.T) {
	a := reapItem("a", 100, 1) // oldest idle-valid
	b := reapItem("b", 50, 1)
	c := reapItem("c", 10, 1)
	// 3 x 1024 = 3072 > 2048: retire exactly the LRU one.
	got := warmReapPlan([]warmReapItem{c, a, b}, reapNow, 2048)
	want := []warmReapDecision{{"a", warmReapMemory}}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %v want %v", got, want)
	}
}

func TestWarmReapMemoryPressureSkipsBusyAndMayStayOverBudget(t *testing.T) {
	a := reapItem("a", 100, 1)
	a.busy = true
	b := reapItem("b", 50, 1)
	// 2048 > 1024: b is the only legal victim; a is busy.
	got := warmReapPlan([]warmReapItem{a, b}, reapNow, 1024)
	want := []warmReapDecision{{"b", warmReapMemory}}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %v want %v", got, want)
	}
	// Both busy: nothing retired even though over budget.
	b.busy = true
	if got := warmReapPlan([]warmReapItem{a, b}, reapNow, 1); len(got) != 0 {
		t.Fatalf("all busy must retire nothing: %v", got)
	}
}

func TestWarmReapMemoryCountsOnlySurvivorsOfPassOne(t *testing.T) {
	old := reapItem("old", 1000, 1) // idle-retired in pass 1, frees its 1024
	b := reapItem("b", 20, 1)
	c := reapItem("c", 10, 1)
	// survivors b+c = 2048 <= 2048: no extra memory eviction.
	got := warmReapPlan([]warmReapItem{old, b, c}, reapNow, 2048)
	want := []warmReapDecision{{"old", warmReapIdle}}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %v want %v", got, want)
	}
}

func TestWarmReapBudgetZeroDisablesMemoryEviction(t *testing.T) {
	items := []warmReapItem{reapItem("a", 5, 1), reapItem("b", 4, 1), reapItem("c", 3, 1)}
	if got := warmReapPlan(items, reapNow, 0); len(got) != 0 {
		t.Fatalf("budget 0 must not evict: %v", got)
	}
	if got := warmReapPlan(items, reapNow, -5); len(got) != 0 {
		t.Fatalf("negative budget must not evict: %v", got)
	}
}

func TestWarmReapDeterministicTieBreakAndInputUntouched(t *testing.T) {
	x := reapItem("zz", 400, 1)
	y := reapItem("aa", 400, 1) // same lastUse: key order decides
	in := []warmReapItem{x, y}
	got := warmReapPlan(in, reapNow, 0)
	want := []warmReapDecision{{"aa", warmReapIdle}, {"zz", warmReapIdle}}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %v want %v", got, want)
	}
	if in[0].key != "zz" || in[1].key != "aa" {
		t.Fatalf("input slice was reordered: %v", in)
	}
}
