package executor

// V112-KEEP-WARM first slice (1.1.2): the PURE decision core for the warm pool
// reaper. It answers one question and does nothing else: given a snapshot of the
// pool, which idle containers must be retired right now, and why.
//
// What this closes versus KEEP-WARM-SLICE-1 (warm_pool.go): slice 1 checks
// idle_seconds / max_calls only lazily, inside warmAcquire for the SAME key, so
// an idle warm container whose node is never called again stays running (and
// holds its memory) until the worker exits. This function is the policy the
// reaper will apply on a timer and under memory pressure.
//
// NOT WIRED (by design, this slice): nothing in the dispatch path calls
// warmReapPlan. The live path is byte-identical with the warm pool OFF or ON.
// Wiring (a timer goroutine behind warmEnabled(), a drain hook) is the next
// slice (see results-1110/V112-KEEP-WARM-DESIGN-1130.md section 7).
//
// Safety rules encoded here (each has a unit test in warm_reap_test.go):
//   - a BUSY entry (mid-call) is never retired, whatever the reason;
//   - max_calls and idle_seconds are per-entry limits copied from the node's
//     warm_policy at creation, exactly as slice 1 stores them;
//   - memory pressure retires least-recently-used IDLE entries only, until the
//     pool's declared memory sum fits the budget, or no idle entry is left (a
//     busy entry is never sacrificed; the pool may stay over budget);
//   - the result is deterministic (ties broken by key) so tests and logs are
//     stable.
// No licence gate and no quantity cap: budgetMB <= 0 means "no memory
// eviction", and the per-entry limits come from the node author's policy.

import (
	"sort"
	"time"
)

// warmReapItem is one pool entry as the reaper sees it. memoryMB is the entry's
// create-time memory limit (policy.max_memory_mb), a declared ceiling, not a
// live reading.
type warmReapItem struct {
	key         string
	calls       int
	maxCalls    int
	idleSeconds int
	memoryMB    int
	busy        bool
	lastUse     time.Time
}

// warmReapDecision is one retire order. reason is a stable token used in logs:
// "max_calls", "idle", or "memory_pressure".
type warmReapDecision struct {
	key    string
	reason string
}

const (
	warmReapMaxCalls = "max_calls"
	warmReapIdle     = "idle"
	warmReapMemory   = "memory_pressure"
)

// warmReapPlan returns the entries to retire, in the order they should be
// retired. now and budgetMB are inputs so the function is pure. budgetMB is the
// pool-wide declared-memory budget; <= 0 disables memory eviction.
func warmReapPlan(items []warmReapItem, now time.Time, budgetMB int) []warmReapDecision {
	sorted := make([]warmReapItem, len(items))
	copy(sorted, items)
	// Oldest use first, key as the tie-break: LRU order and a stable output.
	sort.Slice(sorted, func(i, j int) bool {
		if !sorted[i].lastUse.Equal(sorted[j].lastUse) {
			return sorted[i].lastUse.Before(sorted[j].lastUse)
		}
		return sorted[i].key < sorted[j].key
	})

	var out []warmReapDecision
	retired := map[string]bool{}

	// Pass 1: per-entry limits (never touch a busy entry).
	for _, it := range sorted {
		if it.busy {
			continue
		}
		if it.maxCalls > 0 && it.calls >= it.maxCalls {
			out = append(out, warmReapDecision{it.key, warmReapMaxCalls})
			retired[it.key] = true
			continue
		}
		if it.idleSeconds > 0 && now.Sub(it.lastUse).Seconds() > float64(it.idleSeconds) {
			out = append(out, warmReapDecision{it.key, warmReapIdle})
			retired[it.key] = true
		}
	}

	// Pass 2: memory pressure over what is left (busy entries count, but are
	// never victims).
	if budgetMB > 0 {
		total := 0
		for _, it := range sorted {
			if !retired[it.key] {
				total += it.memoryMB
			}
		}
		for _, it := range sorted { // LRU first
			if total <= budgetMB {
				break
			}
			if it.busy || retired[it.key] {
				continue
			}
			out = append(out, warmReapDecision{it.key, warmReapMemory})
			retired[it.key] = true
			total -= it.memoryMB
		}
	}
	return out
}
