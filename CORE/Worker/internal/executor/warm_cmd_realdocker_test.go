package executor

// KWCMD-113 real-Docker proof: a user node whose image has ONLY an ENTRYPOINT
// script (no payload.Cmd, no max_memory_mb) is warm: two calls with different
// inputs reuse ONE container id, each sees only its own input. The image tag
// comes from KWCMD_IMAGE (built by CORE/startup/tests/keepwarm_usernode_hosttest.sh);
// without it (or without a daemon) the test SKIPS. Label-scoped cleanup, no prune.

import (
	"bytes"
	"context"
	"log/slog"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/docker/docker/api/types/container"
	"github.com/docker/docker/api/types/filters"
	"github.com/docker/docker/api/types/volume"
	"github.com/docker/docker/client"
	"github.com/docker/docker/pkg/stdcopy"
	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/transport"
	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/tunables"
)

func TestWarmRealUserNodeEntrypointReused(t *testing.T) {
	var img = os.Getenv("KWCMD_IMAGE")
	if img == "" || !warmRealAvailable() { t.Skip("KWCMD_IMAGE or docker daemon missing") }
	var cli, err = client.NewClientWithOpts(client.FromEnv)
	if err != nil { t.Fatal(err) }
	var logs bytes.Buffer
	var store = tunables.New()
	store.Apply(map[string]interface{}{warmPoolEnabledTunableKey: true, warmPoolMaxContainersTunableKey: 64})
	var e = &Executor{docker: cli, workerName: "kwcmdlane", instanceID: "kwcmdinst",
		network: "bridge", log: slog.New(slog.NewTextHandler(&logs, nil)), tunables: store}
	t.Cleanup(func() {
		var cctx, ccancel = context.WithTimeout(context.Background(), 60*time.Second)
		defer ccancel()
		var list container.ListOptions
		list.All = true
		list.Filters = filters.NewArgs(filters.Arg("label", warmPoolLabel))
		if cs, lerr := cli.ContainerList(cctx, list); lerr == nil {
			for _, c := range cs {
				if c.Labels[sidecarInstanceLabel] != "kwcmdinst" { continue }
				cli.ContainerRemove(cctx, c.ID, container.RemoveOptions{Force: true})
			}
		}
		if vs, verr := cli.VolumeList(cctx, volume.ListOptions{
			Filters: filters.NewArgs(filters.Arg("label", warmPoolLabel))}); verr == nil {
			for _, v := range vs.Volumes {
				if v.Labels[sidecarInstanceLabel] != "kwcmdinst" { continue }
				cli.VolumeRemove(cctx, v.Name, true)
			}
		}
	})

	var raw = transport.TaskPayload{NodeKind: "kwcmd.user", ProcessingImage: img,
		ContainerEnv: map[string]string{"INPUT_DIR": "/data/input", "OUTPUT_DIR": "/data/output"},
		WarmPolicy:   &transport.WarmPolicy{IdleSeconds: 300, MaxCalls: 5, Protocol: "exec"}}
	var ctx = context.Background()
	var p = e.warmPreparePayload(ctx, raw, img)
	var digest = e.noteExecutedImageDigest(ctx, img)
	if digest == "" { t.Fatal("no image identity") }
	if !e.warmTaskEligible(p, digest) {
		t.Fatal("entrypoint-only user node must be warm eligible: ", warmEligibility(p, p.WarmPolicy))
	}
	var ids []string
	for i, in := range []string{"alpha", "bravo"} {
		var env = e.warmExecEnv(p, warmCreds(), digest)
		var ent, aerr = e.warmAcquire(ctx, 9100+i, 902, digest, p, p.WarmPolicy, "bridge", env)
		if aerr != nil || ent == nil { t.Fatal("acquire: ", aerr) }
		ids = append(ids, ent.containerID)
		// The call's input is staged exactly like production: through the task
		// volume, bridged into the (wiped) warm container by warmStageInputs.
		var vol = "mcw-kwcmd113-task" + string(rune('a'+i))
		cli.VolumeCreate(ctx, volume.CreateOptions{Name: vol,
			Labels: map[string]string{"mcw-kwcmd113": "1"}})
		t.Cleanup(func() { cli.VolumeRemove(context.Background(), vol, true) })
		kwcmdVolRun(t, e, vol, "mkdir -p /data/input /data/output && printf '"+in+"' > /data/input/in.txt")
		ent.io = &warmCallIO{taskVolume: vol, helperImage: "alpine:latest", stageIn: true}
		var tail, code, oom, rerr = e.warmRunExec(ctx, ent, p, env, 60*time.Second, Callbacks{})
		if rerr != nil || code != 0 || oom { t.Fatal("run: ", rerr, " code=", code, " tail=", tail) }
		var out = kwcmdVolRun(t, e, vol, "cat /data/output/out.txt")
		if strings.TrimSpace(out) != strings.ToUpper(in) {
			t.Fatalf("call %d output %q, want %q", i, out, strings.ToUpper(in))
		}
		if ferr := e.warmFinishCall(ent); ferr != nil { t.Fatal("finish: ", ferr) }
	}
	if ids[0] != ids[1] { t.Fatalf("the second call must reuse the container: %v", ids) }
}

// kwcmdVolRun runs a shell snippet in a throwaway alpine helper with the task
// volume at /data (rw, production prep posture) and returns its stdout.
func kwcmdVolRun(t *testing.T, e *Executor, vol, script string) string {
	t.Helper()
	var ctx = context.Background()
	var resp, err = e.docker.ContainerCreate(ctx, &container.Config{Image: "alpine:latest",
		Entrypoint: []string{"sh", "-c", script}, Labels: e.sidecarLabels()},
		e.prepHostConfig(vol), nil, nil, "")
	if err != nil { t.Fatal("helper create: ", err) }
	defer e.docker.ContainerRemove(ctx, resp.ID, container.RemoveOptions{Force: true})
	if err := e.docker.ContainerStart(ctx, resp.ID, container.StartOptions{}); err != nil {
		t.Fatal("helper start: ", err)
	}
	var wc, werr = e.docker.ContainerWait(ctx, resp.ID, container.WaitConditionNotRunning)
	select {
	case r := <-wc:
		if r.StatusCode != 0 { t.Fatal("helper exit ", r.StatusCode) }
	case err := <-werr:
		t.Fatal("helper wait: ", err)
	}
	var rc, lerr = e.docker.ContainerLogs(ctx, resp.ID, container.LogsOptions{ShowStdout: true})
	if lerr != nil { t.Fatal(lerr) }
	defer rc.Close()
	var out, eb bytes.Buffer
	stdcopy.StdCopy(&out, &eb, rc)
	return out.String()
}
