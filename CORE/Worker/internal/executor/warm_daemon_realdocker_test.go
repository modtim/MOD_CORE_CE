package executor

// KEEP-WARM-DAEMON-MODE-1.1.3 LIVE proof against a REAL Docker daemon (skips
// when none answers). Uses the helpers and the mcw113c label/network of
// warm_reap_realdocker_test.go, so it runs under keepwarm_live_hosttest.sh
// (the regex matches LiveWarm) and every resource is label-scoped cleaned up.

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/docker/docker/api/types/container"
	"github.com/docker/docker/pkg/stdcopy"
	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/transport"
)

// A one-process daemon: publishes its own pid, then becomes `sleep`.
func liveDaemonPolicy() *transport.WarmPolicy {
	return &transport.WarmPolicy{IdleSeconds: 300, MaxMemoryMB: 512, MaxCalls: 50,
		Protocol: "daemon", Stateless: true,
		DaemonCmd: []string{"sh", "-c", "echo $$ > /run/mod-daemon/ready; exec sleep 100000000"}}
}

func liveDaemonCall(t *testing.T, e *Executor, netName string, task, tenant int, cmd string) (*warmEntry, string, error) {
	var p = livePayload(cmd)
	var env = e.warmExecEnv(p, &transport.Credentials{}, "alpine:latest")
	var a, err = e.warmAcquire(context.Background(), task, tenant, "alpine:latest", p, liveDaemonPolicy(), netName, env)
	if err != nil || a == nil { t.Fatal("warmAcquire: ", err) }
	if !a.daemon { t.Fatal("entry must be a daemon entry") }
	var tail, code, oom, rerr = e.warmRunExec(context.Background(), a, p, env, 60*time.Second, Callbacks{})
	if rerr != nil { return a, "", rerr }
	if code != 0 || oom { t.Fatal("exec code=", code) }
	if ferr := e.warmFinishCall(a); ferr != nil { t.Fatal("finish: ", ferr) }
	return a, tail, nil
}

func livePid(tail string) string {
	for _, l := range strings.Split(tail, "\n") {
		if strings.HasPrefix(strings.TrimSpace(l), "PID=") { return strings.TrimSpace(l) }
	}
	return ""
}

func TestLiveWarmDaemonSameProcessAcrossCallsFilesWipedTenantIsolated(t *testing.T) {
	var e, cli, net = liveExec(t)
	var a, tail1, err1 = liveDaemonCall(t, e, net, 1, 601,
		"echo secret > /data/input/s.txt; echo x > /tmp/s.tmp; echo PID=$(cat /run/mod-daemon/ready)")
	if err1 != nil { t.Fatal(err1) }
	var pid1 = livePid(tail1)
	if pid1 == "" || pid1 == "PID=" { t.Fatal("daemon pid not visible to the client call: ", tail1) }
	var b, tail2, err2 = liveDaemonCall(t, e, net, 2, 601,
		"if [ -e /data/input/s.txt ] || [ -e /tmp/s.tmp ]; then echo LEAK; else echo CLEAN; fi; echo PID=$(cat /run/mod-daemon/ready)")
	if err2 != nil { t.Fatal(err2) }
	if b.containerID != a.containerID { t.Fatal("same tenant+digest must reuse the daemon container") }
	if livePid(tail2) != pid1 { t.Fatalf("daemon must be the SAME process across calls: %q vs %q", pid1, livePid(tail2)) }
	if !strings.Contains(tail2, "CLEAN") || strings.Contains(tail2, "LEAK") { t.Fatal("call-1 files visible in call 2: ", tail2) }
	if !aliveOnDaemon(cli, b) { t.Fatal("container must be running") }
	var c, tail3, err3 = liveDaemonCall(t, e, net, 3, 602, "echo PID=$(cat /run/mod-daemon/ready)")
	if err3 != nil { t.Fatal(err3) }
	if c.containerID == a.containerID { t.Fatal("daemon container served another tenant") }
	if livePid(tail3) == "" { t.Fatal("tenant 2 must get its own running daemon: ", tail3) }
}

func TestLiveWarmDaemonKilledDaemonRetiresContainer(t *testing.T) {
	var e, cli, net = liveExec(t)
	var a, tail, err = liveDaemonCall(t, e, net, 1, 611, "echo PID=$(cat /run/mod-daemon/ready)")
	if err != nil { t.Fatal(err) }
	var pid = strings.TrimPrefix(livePid(tail), "PID=")
	// kill -9 the daemon from outside (as root, via the engine)
	var ctx, cancel = context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	var ex, xerr = cli.ContainerExecCreate(ctx, a.containerID, container.ExecOptions{
		Cmd: []string{"sh", "-c", "kill -9 " + pid}, User: "0", AttachStdout: true, AttachStderr: true})
	if xerr != nil { t.Fatal(xerr) }
	var at, aerr = cli.ContainerExecAttach(ctx, ex.ID, container.ExecAttachOptions{})
	if aerr != nil { t.Fatal(aerr) }
	stdcopy.StdCopy(&discardW{}, &discardW{}, at.Reader)
	at.Close()
	// the next call for the same key reuses the entry, finds the daemon dead
	var _, _, cerr = liveDaemonCall(t, e, net, 2, 611, "echo PID=$(cat /run/mod-daemon/ready)")
	if cerr == nil { t.Fatal("a dead daemon must fail the warm call (task then runs cold)") }
	if !goneOnDaemon(cli, a) { t.Fatal("dead-daemon container and volume must be retired") }
}

type discardW struct{}

func (discardW) Write(p []byte) (int, error) { return len(p), nil }
