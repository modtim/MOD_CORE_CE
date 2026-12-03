package executor

// KEEP-WARM-CONTAINERS-1.1.3 slices (a) and (b): the reaper wiring and the
// drain retire. warm_reap.go holds the PURE policy (warmReapPlan); this file
// applies it to the live pool.
//
//   (a) warmReapTick runs on a timer (warmReaperLoop, started from
//       StartBackgroundJobs): idle_seconds / max_calls / memory-pressure
//       retirement of IDLE entries, plus the platform kill switch: when
//       worker.warm_pool_allowed (heartbeat key worker.warm_pool_enabled) is
//       false every idle warm container is retired at once.
//   (b) WarmPoolSetDraining(true) (called by the worker job loop while the
//       manager says "drain") stops the pool handing out warm containers, retires
//       every idle one immediately and retires each busy one the moment its call
//       finishes (warmFinishCall). WarmPoolRetireAll is the shutdown form: it
//       is called from Close() and retires everything, busy or not, because
//       the process is going away and the containers must not outlive it.
//
// Safety: a busy entry is never retired by the reaper (the plan skips it and
// the apply step re-checks busy under the pool lock). Retire = warmRetireEntry,
// the same fail-closed path every other retire uses (container + pool volume,
// entry dropped from the map first so it can never be handed out again).
// No licence gate, no quantity cap: the limits are the node author's policy.

import (
	"context"
	"sort"
	"strings"
	"time"
)

const warmPoolMemoryBudgetTunableKey = "worker.warm_pool_memory_budget_mb"

// warmReapInterval is how often the reaper looks at the pool. It is a polling
// period, not a policy value: the policy values (idle_seconds etc.) are per node.
const warmReapInterval = 15 * time.Second

// warmMemoryBudgetMB is the pool-wide declared-memory budget for eviction under
// pressure. <= 0 (the default) disables memory eviction.
func (e *Executor) warmMemoryBudgetMB() int {
	if e.tunables == nil {
		return 0
	}
	return e.tunables.Int(warmPoolMemoryBudgetTunableKey, 0)
}

// warmSnapshot copies the live entries into reaper items (nil map slots skipped).
func (p *WarmPool) warmSnapshot() ([]warmReapItem, map[string]*warmEntry) {
	p.mu.Lock()
	defer p.mu.Unlock()
	items := make([]warmReapItem, 0, len(p.entries))
	byKey := make(map[string]*warmEntry, len(p.entries))
	for k, ent := range p.entries {
		if ent == nil {
			continue
		}
		items = append(items, warmReapItem{key: k, calls: ent.calls, maxCalls: ent.maxCalls,
			idleSeconds: ent.idleSeconds, memoryMB: ent.memoryMB, busy: ent.busy, lastUse: ent.lastUse})
		byKey[k] = ent
	}
	return items, byKey
}

// warmClaimIdle atomically removes an entry from the pool IF it is still
// registered and idle, and returns it for retirement; false if it became busy
// (or went away) since the snapshot.
func (p *WarmPool) warmClaimIdle(key string, want *warmEntry) bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	cur := p.entries[key]
	if cur == nil || cur != want || cur.busy {
		return false
	}
	p.entries[key] = nil
	return true
}

// warmReapTick applies one reaper pass and returns the number retired. now and
// budgetMB are inputs so tests are deterministic; killSwitch retires every idle entry.
func (e *Executor) warmReapTick(now time.Time, budgetMB int, killSwitch bool) int {
	pool := e.warmPool()
	items, byKey := pool.warmSnapshot()
	if len(items) == 0 {
		return 0
	}
	var plan []warmReapDecision
	if killSwitch {
		sort.Slice(items, func(i, j int) bool { return items[i].key < items[j].key })
		for _, it := range items {
			if !it.busy {
				plan = append(plan, warmReapDecision{it.key, "kill_switch"})
			}
		}
	} else {
		plan = warmReapPlan(items, now, budgetMB)
	}
	n := 0
	for _, d := range plan {
		ent := byKey[d.key]
		if ent == nil || !pool.warmClaimIdle(d.key, ent) {
			continue
		}
		e.warmRetire(ent, d.reason)
		n++
	}
	return n
}

// warmReaperLoop runs warmReapTick until ctx ends. Cheap when the pool is empty.
func (e *Executor) warmReaperLoop(ctx context.Context) {
	t := time.NewTicker(warmReapInterval)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			e.warmReapTick(time.Now(), e.warmMemoryBudgetMB(), !e.warmEnabled())
		}
	}
}

// WarmPoolSetDraining flips the pool's drain flag. draining=true retires every
// IDLE entry now; busy entries retire when their call finishes. false re-opens
// the pool (a cancelled drain). Idempotent and cheap: the job loop calls it
// every pass.
func (e *Executor) WarmPoolSetDraining(draining bool) {
	pool := e.warmPool()
	pool.mu.Lock()
	pool.draining = draining
	pool.mu.Unlock()
	if !draining {
		return
	}
	// Retire idle entries on every pass while draining (a call that finished
	// retired itself; this catches anything left idle).
	items, byKey := pool.warmSnapshot()
	for _, it := range items {
		if it.busy {
			continue
		}
		if ent := byKey[it.key]; ent != nil && pool.warmClaimIdle(it.key, ent) {
			e.warmRetire(ent, "worker draining")
		}
	}
}

// WarmPoolRetireAll is the shutdown path: close the pool to new calls and retire
// EVERY entry, busy or not (the process is exiting; a container must never
// outlive the worker that owns it, and its call is lost with the worker anyway).
func (e *Executor) WarmPoolRetireAll(reason string) int {
	pool := e.warmPool()
	pool.mu.Lock()
	pool.draining = true
	var all []*warmEntry
	for k, ent := range pool.entries {
		if ent != nil {
			all = append(all, ent)
			pool.entries[k] = nil
		}
	}
	pool.mu.Unlock()
	for _, ent := range all {
		e.warmRetire(ent, reason)
	}
	return len(all)
}

// WarmSlotKeys lists the warm slots this worker can serve RIGHT NOW as
// "<tenant>|<image digest>|<node>" strings (the config fingerprint is dropped:
// the API-side placement term matches on tenant, digest and node only; the
// worker still re-checks the full key at acquire time, so a placement hint can
// never cause a reuse that the pool would refuse). Idle entries only, none
// while draining, sorted for a stable heartbeat payload. No secrets, no ids of
// containers or volumes.
func (e *Executor) WarmSlotKeys() []string {
	pool := e.warmPool()
	pool.mu.Lock()
	defer pool.mu.Unlock()
	if pool.draining {
		return nil
	}
	seen := map[string]bool{}
	var out []string
	for k, ent := range pool.entries {
		if ent == nil || ent.busy {
			continue
		}
		i := strings.LastIndex(k, "|")
		if i <= 0 {
			continue
		}
		s := k[:i]
		if !seen[s] {
			seen[s] = true
			out = append(out, s)
		}
	}
	sort.Strings(out)
	return out
}
