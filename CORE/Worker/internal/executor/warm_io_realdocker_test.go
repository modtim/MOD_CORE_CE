package executor

// KEEPWARM-ANY-NODE-113 REAL-DOCKER proof of the file bridge (warm_io.go): two
// calls with DIFFERENT staged input files reuse one warm container, each sees
// only its own files, and each call's output lands in ITS task volume. Skips
// when no daemon answers. Resources are named kw5-* / carry the kw5inst label
// and are removed by the test (label-scoped, no prune).
// Run (host docker socket): CORE/startup/tests/keepwarm_live_hosttest.sh.

import (
	"bytes"
	"context"
	"log/slog"
	"strings"
	"testing"
	"time"

	"github.com/docker/docker/api/types/container"
	"github.com/docker/docker/api/types/filters"
	"github.com/docker/docker/api/types/volume"
	"github.com/docker/docker/client"
	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/transport"
	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/tunables"
)

// kw5Sh runs one alpine shell script with the volume mounted and returns stdout.
func kw5Sh(t *testing.T, cli *client.Client, vol, mode, script string) string {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	resp, err := cli.ContainerCreate(ctx, &container.Config{Image: "alpine:latest",
		Cmd: []string{"sh", "-c", script}},
		&container.HostConfig{Binds: []string{vol + ":/data:" + mode}}, nil, nil, "")
	if err != nil { t.Fatal("helper create: ", err) }
	defer cli.ContainerRemove(context.Background(), resp.ID, container.RemoveOptions{Force: true})
	if err := cli.ContainerStart(ctx, resp.ID, container.StartOptions{}); err != nil { t.Fatal(err) }
	waitC, errC := cli.ContainerWait(ctx, resp.ID, container.WaitConditionNotRunning)
	select {
	case <-waitC:
	case err := <-errC:
		t.Fatal("helper wait: ", err)
	}
	rc, lerr := cli.ContainerLogs(ctx, resp.ID, container.LogsOptions{ShowStdout: true})
	if lerr != nil { t.Fatal(lerr) }
	defer rc.Close()
	var out bytes.Buffer
	buf := make([]byte, 4096)
	for {
		n, rerr := rc.Read(buf)
		if n > 8 { out.Write(buf[8:n]) }
		if rerr != nil { break }
	}
	return strings.TrimSpace(out.String())
}

func TestWarmRealFileBridgeTwoCallsDifferentInputs(t *testing.T) {
	if !warmRealAvailable() { t.Skip("no docker daemon") }
	cli, err := client.NewClientWithOpts(client.FromEnv)
	if err != nil { t.Fatal(err) }
	ctx := context.Background()
	volA, volB := "kw5-tv-a", "kw5-tv-b"
	for _, v := range []string{volA, volB} {
		if _, err := cli.VolumeCreate(ctx, volume.CreateOptions{Name: v,
			Labels: map[string]string{sidecarInstanceLabel: "kw5inst"}}); err != nil { t.Fatal(err) }
	}
	var logs bytes.Buffer
	store := tunables.New()
	store.Apply(map[string]interface{}{warmPoolEnabledTunableKey: true, warmPoolMaxContainersTunableKey: 8})
	e := &Executor{docker: cli, workerName: "kw5lane", instanceID: "kw5inst", network: "bridge",
		log: slog.New(slog.NewTextHandler(&logs, nil)), tunables: store}
	t.Cleanup(func() {
		cctx, cc := context.WithTimeout(context.Background(), 60*time.Second)
		defer cc()
		cs, _ := cli.ContainerList(cctx, container.ListOptions{All: true,
			Filters: filters.NewArgs(filters.Arg("label", warmPoolLabel))})
		for _, c := range cs {
			if c.Labels[sidecarInstanceLabel] == "kw5inst" {
				cli.ContainerRemove(cctx, c.ID, container.RemoveOptions{Force: true})
			}
		}
		vs, _ := cli.VolumeList(cctx, volume.ListOptions{})
		for _, v := range vs.Volumes {
			if v.Labels[sidecarInstanceLabel] == "kw5inst" { cli.VolumeRemove(cctx, v.Name, true) }
		}
	})
	// task volumes seeded like the cold path leaves them
	seed := "mkdir -p /data/input /data/output; chmod 0777 /data/input /data/output; "
	kw5Sh(t, cli, volA, "rw", seed+"echo one > /data/input/a1.txt; echo two > /data/input/a2.txt")
	kw5Sh(t, cli, volB, "rw", seed+"echo three > /data/input/b1.txt")

	img, ierr := e.imageInspect(ctx, "alpine:latest")
	if ierr != nil { t.Fatal("inspect: ", ierr) }
	digest := imageDigestForInspect(img)
	p := transport.TaskPayload{NodeKind: "kw5.bridge", ProcessingImage: "alpine:latest",
		SourceFileLocation: "x", InputFiles: []transport.InputFile{{}},
		Cmd: []string{"sh", "-c", "ls /data/input | sort | tr '\\n' ',' > /data/output/seen.txt"},
		ContainerEnv: map[string]string{"INPUT_DIR": "/data/input", "OUTPUT_DIR": "/data/output"}}
	pol := &transport.WarmPolicy{IdleSeconds: 300, MaxMemoryMB: 256, MaxCalls: 5, Protocol: "exec"}
	env := e.warmExecEnv(p, warmCreds(), digest)
	var ids []string
	for i, vol := range []string{volA, volB} {
		ent, aerr := e.warmAcquire(ctx, 7000+i, 77, digest, p, pol, "bridge", env)
		if aerr != nil || ent == nil { t.Fatal("acquire: ", aerr) }
		ent.io = &warmCallIO{taskVolume: vol, helperImage: "alpine:latest", stageIn: true}
		_, code, _, rerr := e.warmRunExec(ctx, ent, p, env, 60*time.Second, Callbacks{})
		if rerr != nil || code != 0 { t.Fatalf("call %d: %v code=%d logs=%s", i, rerr, code, logs.String()) }
		if ferr := e.warmFinishCall(ent); ferr != nil { t.Fatal("finish: ", ferr) }
		ids = append(ids, ent.containerID)
	}
	if ids[0] != ids[1] { t.Fatalf("call 2 must reuse the warm container: %v", ids) }
	if got := kw5Sh(t, cli, volA, "ro", "cat /data/output/seen.txt"); got != "a1.txt,a2.txt," {
		t.Fatalf("task volume A output %q", got)
	}
	if got := kw5Sh(t, cli, volB, "ro", "cat /data/output/seen.txt"); got != "b1.txt," {
		t.Fatalf("call 2 saw foreign files or lost its output: %q", got)
	}
}
