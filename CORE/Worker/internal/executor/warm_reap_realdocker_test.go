package executor

// KEEP-WARM-1.1.3 LIVE proof against a REAL Docker daemon (skips when none
// answers, so the harness container stays green). Drives the same pool and
// reaper functions the worker uses: container reuse across calls with
// wipe-and-verify isolation, the kill switch, drain, the memory-budget reaper,
// idle_seconds and shutdown retire. Every resource carries the instance label
// "mcw113c" and the network is mcw-kw113c-net; cleanup is label-scoped (no
// prune, nothing else on the host is touched).
// Run: CORE/startup/tests/keepwarm_live_hosttest.sh (via r9700-run.sh hosttest)

import (
	"bytes"
	"context"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/docker/docker/api/types/container"
	"github.com/docker/docker/api/types/filters"
	"github.com/docker/docker/api/types/network"
	"github.com/docker/docker/api/types/volume"
	"github.com/docker/docker/client"
	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/transport"
	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/tunables"
)

const liveInst = "mcw113c"

func liveExec(t *testing.T) (*Executor, *client.Client, string) {
	if !warmRealAvailable() { t.Skip("no docker daemon") }
	var cli, err = client.NewClientWithOpts(client.FromEnv)
	if err != nil { t.Fatal(err) }
	var netName = "mcw-kw113c-net"
	var ctx, cancel = context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	cli.NetworkRemove(ctx, netName)
	var nr, nerr = cli.NetworkCreate(ctx, netName, network.CreateOptions{Driver: "bridge"})
	if nerr != nil { t.Fatal("network create: ", nerr) }
	var logs bytes.Buffer
	var store = tunables.New()
	store.Apply(map[string]interface{}{warmPoolEnabledTunableKey: true,
		warmPoolMaxContainersTunableKey: 64})
	var e = &Executor{docker: cli, workerName: "mcw-kw113c", instanceID: liveInst,
		network: netName, log: slog.New(slog.NewTextHandler(&logs, nil)), tunables: store}
	t.Cleanup(func() {
		var c, cc = context.WithTimeout(context.Background(), 60*time.Second)
		defer cc()
		e.WarmPoolRetireAll("test cleanup")
		var list container.ListOptions
		list.All = true
		list.Filters = filters.NewArgs(filters.Arg("label", warmPoolLabel))
		if cs, lerr := cli.ContainerList(c, list); lerr == nil {
			for _, x := range cs {
				if x.Labels[sidecarInstanceLabel] == liveInst {
					cli.ContainerRemove(c, x.ID, container.RemoveOptions{Force: true})
				}
			}
		}
		if vs, verr := cli.VolumeList(c, volume.ListOptions{
			Filters: filters.NewArgs(filters.Arg("label", warmPoolLabel))}); verr == nil {
			for _, v := range vs.Volumes {
				if v.Labels[sidecarInstanceLabel] == liveInst { cli.VolumeRemove(c, v.Name, true) }
			}
		}
		cli.NetworkRemove(c, nr.ID)
	})
	return e, cli, netName
}

func livePayload(cmd string) transport.TaskPayload {
	return transport.TaskPayload{NodeKind: "mcw.live", ProcessingImage: "alpine:latest",
		Cmd: []string{"sh", "-c", cmd},
		ContainerEnv: map[string]string{"INPUT_DIR": "/data/input", "OUTPUT_DIR": "/data/output"}}
}

func livePolicy() *transport.WarmPolicy {
	return &transport.WarmPolicy{IdleSeconds: 300, MaxMemoryMB: 512, MaxCalls: 50, Protocol: "exec"}
}

// liveCall acquires, runs one exec, finishes. Returns the entry and exec tail.
func liveCall(t *testing.T, e *Executor, netName string, task, tenant int, cmd string) (*warmEntry, string) {
	var p = livePayload(cmd)
	var env = e.warmExecEnv(p, &transport.Credentials{}, "alpine:latest")
	var a, err = e.warmAcquire(context.Background(), task, tenant, "alpine:latest", p, livePolicy(), netName, env)
	if err != nil || a == nil { t.Fatal("warmAcquire: ", err) }
	var tail, code, oom, rerr = e.warmRunExec(context.Background(), a, p, env, 60*time.Second, Callbacks{})
	if rerr != nil || code != 0 || oom { t.Fatal("exec: ", rerr, " code=", code) }
	if ferr := e.warmFinishCall(a); ferr != nil { t.Fatal("finish: ", ferr) }
	return a, tail
}

// goneOnDaemon is true when the container AND its pool volume no longer exist.
func goneOnDaemon(cli *client.Client, a *warmEntry) bool {
	var ctx, cancel = context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if _, err := cli.ContainerInspect(ctx, a.containerID); err == nil { return false }
	if _, err := cli.VolumeInspect(ctx, a.volumeName); err == nil { return false }
	return true
}

func aliveOnDaemon(cli *client.Client, a *warmEntry) bool {
	var ctx, cancel = context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	var ci, err = cli.ContainerInspect(ctx, a.containerID)
	return err == nil && ci.State.Running
}

func TestLiveWarmReuseAcrossCallsWipesState(t *testing.T) {
	var e, cli, net = liveExec(t)
	var a, _ = liveCall(t, e, net, 1, 501, "echo secret1 > /data/input/state.txt; echo t1 > /tmp/state.tmp; echo one")
	var b, tail = liveCall(t, e, net, 2, 501,
		"if [ -e /data/input/state.txt ] || [ -e /tmp/state.tmp ]; then echo LEAK; else echo CLEAN; fi")
	if b.containerID != a.containerID { t.Fatal("same key must reuse the container: ", a.containerID, " vs ", b.containerID) }
	if !strings.Contains(tail, "CLEAN") || strings.Contains(tail, "LEAK") { t.Fatal("state from call 1 visible in call 2: ", tail) }
	if !aliveOnDaemon(cli, b) { t.Fatal("reused container must be running on the daemon") }
	if b.calls < 2 { t.Fatalf("calls counter must be >= 2, got %d", b.calls) }
	// another tenant must NEVER reuse it
	var c, _ = liveCall(t, e, net, 3, 502, "echo other")
	if c.containerID == a.containerID { t.Fatal("cross-tenant reuse") }
	if got := e.WarmSlotKeys(); len(got) != 2 {
		t.Fatalf("two idle slots expected on the heartbeat, got %v", got)
	}
}

func TestLiveWarmKillSwitchRetiresIdle(t *testing.T) {
	var e, cli, net = liveExec(t)
	var a, _ = liveCall(t, e, net, 1, 501, "echo a")
	var b, _ = liveCall(t, e, net, 2, 502, "echo b")
	if !aliveOnDaemon(cli, a) || !aliveOnDaemon(cli, b) { t.Fatal("both must be warm before the kill switch") }
	if n := e.warmReapTick(time.Now(), 0, true); n != 2 { t.Fatalf("kill switch retired %d, want 2", n) }
	if !goneOnDaemon(cli, a) || !goneOnDaemon(cli, b) { t.Fatal("container+volume must be removed on the daemon") }
	if len(e.WarmSlotKeys()) != 0 { t.Fatal("no slots may be advertised after the kill switch") }
}

func TestLiveWarmIdleSecondsReaper(t *testing.T) {
	var e, cli, net = liveExec(t)
	var a, _ = liveCall(t, e, net, 1, 501, "echo a")
	if n := e.warmReapTick(time.Now(), 0, false); n != 0 || !aliveOnDaemon(cli, a) { t.Fatal("fresh entry must stay warm") }
	if n := e.warmReapTick(time.Now().Add(301*time.Second), 0, false); n != 1 { t.Fatalf("idle retire n=%d", n) }
	if !goneOnDaemon(cli, a) { t.Fatal("idle-reaped container+volume still on the daemon") }
}

func TestLiveWarmMemoryBudgetReaperEvictsLRU(t *testing.T) {
	var e, cli, net = liveExec(t)
	var es []*warmEntry
	for i := 1; i <= 3; i++ { // 3 x 512 MB declared = 1536
		var a, _ = liveCall(t, e, net, i, 500+i, "echo x")
		a.lastUse = time.Now().Add(time.Duration(i) * time.Second)
		es = append(es, a)
	}
	if n := e.warmReapTick(time.Now().Add(10*time.Second), 1100, false); n != 1 { t.Fatalf("budget retire n=%d, want 1", n) }
	if !goneOnDaemon(cli, es[0]) { t.Fatal("LRU entry must be gone on the daemon") }
	if !aliveOnDaemon(cli, es[1]) || !aliveOnDaemon(cli, es[2]) { t.Fatal("the other two must stay warm") }
}

func TestLiveWarmDrainAndShutdownRetire(t *testing.T) {
	var e, cli, net = liveExec(t)
	var idle, _ = liveCall(t, e, net, 1, 501, "echo a")
	var p = livePayload("echo busy")
	var env = e.warmExecEnv(p, &transport.Credentials{}, "alpine:latest")
	var busy, err = e.warmAcquire(context.Background(), 2, 502, "alpine:latest", p, livePolicy(), net, env)
	if err != nil || busy == nil { t.Fatal("acquire busy: ", err) }
	e.WarmPoolSetDraining(true)
	if !goneOnDaemon(cli, idle) { t.Fatal("drain must retire the idle container now") }
	if !aliveOnDaemon(cli, busy) { t.Fatal("drain must not kill a call in flight") }
	if x, aerr := e.warmAcquire(context.Background(), 3, 503, "alpine:latest", p, livePolicy(), net, env); aerr == nil || x != nil {
		t.Fatal("draining pool must hand out nothing")
	}
	e.warmFinishCall(busy)
	if !goneOnDaemon(cli, busy) { t.Fatal("the in-flight container must be retired when its call ends") }
	e.WarmPoolSetDraining(false)
	var c, _ = liveCall(t, e, net, 4, 504, "echo reopened")
	if n := e.WarmPoolRetireAll("worker shutdown"); n != 1 { t.Fatalf("shutdown retire n=%d, want 1", n) }
	if !goneOnDaemon(cli, c) { t.Fatal("nothing may outlive the worker") }
}
