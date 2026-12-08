package executor

// 12-03.KEEPWARM-POOL-OWNERSHIP (FIX-KEEPWARM-POOL-VOLUME-OWNERSHIP-114-1203):
// the REAL-DOCKER proof behind the pool-volume ownership fix. On an image whose
// OWN /data is pre-populated and owned by a NON-ROOT image user
// (ghcr.io/modtim/base-python:3.12, the MOD base image most nodes run on), the
// pool volume Docker fills from the image on first mount, and the post-call
// wipe used to fail closed (WARMWIPEFAIL) so EVERY warm call for such an image
// retired the entry and the node always ran cold
// (MEASURE-KEEPWARM-REAL-IMAGE-114-1203 finding F-1).
//
//   1. TestWarmPoolOwnershipWipeOnNonRootImage  = the red-before / green-after
//      row: a warm call (both shapes) on base-python:3.12 must FINISH (wipe +
//      verify clean), not retire.
//   2. TestWarmPoolOwnershipWipeStillFailsClosed = the wipe is NOT weakened: a
//      leftover file in the pool volume still fails the verify and RETIRES.
//
// Skips when no daemon answers or the image cannot be pulled. Every resource
// carries the kwown114 instance label and is removed by the test (label-scoped,
// no prune). Run: CORE/startup/tests/keepwarm_pool_ownership_hosttest.sh
// (MCW_HOST=vm r9700-run.sh hosttest ...).

import (
	"bytes"
	"context"
	"fmt"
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

// kwOwnImage is the non-root-user image the finding was measured on; kwOwnInstance
// stamps every container/volume/network this file owns.
const kwOwnImage = "ghcr.io/modtim/base-python:3.12"
const kwOwnInstance = "kwown114"

// kwOwnSh runs one sh script in a throwaway alpine container with the volume
// mounted READ-ONLY and returns stdout+stderr (the ownership probe of the pool
// volume from OUTSIDE the warm container).
func kwOwnSh(t *testing.T, cli *client.Client, vol, script string) string {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	resp, err := cli.ContainerCreate(ctx, &container.Config{Image: "alpine:latest",
		Cmd: []string{"sh", "-c", script}},
		&container.HostConfig{Binds: []string{vol + ":/data:ro"}}, nil, nil, "")
	if err != nil { t.Fatal("probe create: ", err) }
	defer cli.ContainerRemove(context.Background(), resp.ID, container.RemoveOptions{Force: true})
	if err := cli.ContainerStart(ctx, resp.ID, container.StartOptions{}); err != nil { t.Fatal(err) }
	waitC, errC := cli.ContainerWait(ctx, resp.ID, container.WaitConditionNotRunning)
	select {
	case <-waitC:
	case err := <-errC:
		t.Fatal("probe wait: ", err)
	}
	rc, lerr := cli.ContainerLogs(ctx, resp.ID, container.LogsOptions{
		ShowStdout: true, ShowStderr: true})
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

// kwOwnHost: one Executor + network stamped kwown114 for the image.
type kwOwnHost struct {
	cli *client.Client
	ctx context.Context
	e   *Executor
	net string
}

func kwOwnSetup(t *testing.T) *kwOwnHost {
	if !warmRealAvailable() { t.Skip("no docker daemon") }
	cli, err := client.NewClientWithOpts(client.FromEnv)
	if err != nil { t.Fatal(err) }
	ctx := context.Background()
	// The hosttest script pulls the image first; a still-missing image is a SKIP.
	if _, _, ierr := cli.ImageInspectWithRaw(ctx, kwOwnImage); ierr != nil {
		t.Skipf("image %s not present on this host: %v", kwOwnImage, ierr)
	}
	netName := kwOwnInstance + "-net"
	if _, nerr := cli.NetworkCreate(ctx, netName, network.CreateOptions{Driver: "bridge"}); nerr != nil {
		t.Fatal("network create: ", nerr)
	}
	store := tunables.New()
	store.Apply(map[string]interface{}{warmPoolEnabledTunableKey: true,
		warmPoolMaxContainersTunableKey: 8})
	var logs bytes.Buffer
	e := &Executor{docker: cli, workerName: "kwownlane", instanceID: kwOwnInstance,
		network: netName, userNetwork: netName, egressNetwork: netName,
		log: slog.New(slog.NewTextHandler(&logs, nil)), tunables: store}
	t.Cleanup(func() {
		cctx, cc := context.WithTimeout(context.Background(), 60*time.Second)
		defer cc()
		cs, _ := cli.ContainerList(cctx, container.ListOptions{All: true,
			Filters: filters.NewArgs(filters.Arg("label", warmPoolLabel))})
		for _, c := range cs {
			if c.Labels[sidecarInstanceLabel] == kwOwnInstance {
				cli.ContainerRemove(cctx, c.ID, container.RemoveOptions{Force: true})
			}
		}
		vs, _ := cli.VolumeList(cctx, volume.ListOptions{})
		for _, v := range vs.Volumes {
			if v.Labels[sidecarInstanceLabel] == kwOwnInstance {
				cli.VolumeRemove(cctx, v.Name, true)
			}
		}
		cli.NetworkRemove(cctx, netName)
	})
	return &kwOwnHost{cli: cli, ctx: ctx, e: e, net: netName}
}

// kwOwnDigest is the identity warmAcquire keys on for the image.
func kwOwnDigest(h *kwOwnHost, t *testing.T) string {
	img, _, ierr := h.cli.ImageInspectWithRaw(h.ctx, kwOwnImage)
	if ierr != nil { t.Fatal("inspect: ", ierr) }
	for _, rd := range img.RepoDigests { if rd != "" { return rd } }
	return img.ID
}

// kwOwnPayload is the node payload for one shape ("in" stages input files).
func kwOwnPayload(shape string) transport.TaskPayload {
	cmd := []string{"sh", "-c", "cat /data/input/* > /data/output/combined.txt 2>/dev/null; echo kwown done"}
	p := transport.TaskPayload{NodeKind: "kwown114." + shape, ProcessingImage: kwOwnImage,
		Cmd: cmd,
		ContainerEnv: map[string]string{"INPUT_DIR": "/data/input", "OUTPUT_DIR": "/data/output"}}
	if shape == "in" {
		p.SourceFileLocation = "kwown"
		p.InputFiles = []transport.InputFile{{CogID: 1}, {CogID: 2}}
	}
	return p
}

// seed writes a script's bytes into the task volume (the cold path's staged inputs).
func (h *kwOwnHost) seed(vol, script string) error {
	ctx, cancel := context.WithTimeout(h.ctx, 60*time.Second)
	defer cancel()
	resp, err := h.cli.ContainerCreate(ctx, &container.Config{Image: "alpine:latest",
		Cmd: []string{"sh", "-c", script}},
		&container.HostConfig{Binds: []string{vol + ":/data:rw"}}, nil, nil, "")
	if err != nil { return err }
	defer h.cli.ContainerRemove(context.Background(), resp.ID, container.RemoveOptions{Force: true})
	if err := h.cli.ContainerStart(ctx, resp.ID, container.StartOptions{}); err != nil { return err }
	waitC, errC := h.cli.ContainerWait(ctx, resp.ID, container.WaitConditionNotRunning)
	select {
	case <-waitC:
	case err := <-errC:
		return err
	}
	ins, ierr := h.cli.ContainerInspect(ctx, resp.ID)
	if ierr != nil { return ierr }
	code := -1
	if ins.State != nil { code = ins.State.ExitCode }
	if code != 0 { return fmt.Errorf("seed container exit %d", code) }
	return nil
}

// oneWarmCall runs ONE full warm call (acquire + exec + finish) on the image
// through the same bridge the worker uses, and returns the finish error ("" =
// clean) plus the pool volume's ownership as seen from outside.
func (h *kwOwnHost) oneWarmCall(t *testing.T, shape string, taskID int) (string, string) {
	p := kwOwnPayload(shape)
	digest := kwOwnDigest(h, t)
	vol, verr := h.e.createVolume(h.ctx, p.NodeKind)
	if verr != nil { t.Fatal("task volume: ", verr) }
	if perr := h.e.prepareDataVolume(h.ctx, "alpine:3.20", vol, transport.MinIOCredentials{}); perr != nil {
		h.e.cleanupVolume(vol)
		t.Fatal("task volume prep: ", perr)
	}
	if shape == "in" {
		if serr := h.seed(vol, "mkdir -p /data/input /data/output; chmod 0777 /data/input /data/output; "+
			"i=1; while [ $i -le 2 ]; do dd if=/dev/zero of=/data/input/f$i.bin bs=1024 count=1 2>/dev/null; i=$((i+1)); done"); serr != nil {
			h.e.cleanupVolume(vol)
			t.Fatal("seed: ", serr)
		}
	}
	env := h.e.warmExecEnv(p, warmCreds(), digest)
	pol := &transport.WarmPolicy{IdleSeconds: 300, MaxMemoryMB: 512, MaxCalls: 50, Protocol: "exec"}
	ent, aerr := h.e.warmAcquire(h.ctx, taskID, 911, digest, p, pol, h.net, env)
	if aerr != nil || ent == nil {
		h.e.cleanupVolume(vol)
		t.Fatalf("warmAcquire: %v", aerr)
	}
	ent.io = &warmCallIO{taskVolume: vol, helperImage: "alpine:3.20",
		stageIn: hasInputStaging(p)}
	_, code, _, rerr := h.e.warmRunExec(h.ctx, ent, p, env, 60*time.Second, Callbacks{})
	// READ-ONLY probe INSIDE the warm container, as the wipe's own user (root)
	// and as the image's default user: what the wipe sees (uid, ownership, modes).
	insideRoot, ierr := h.e.warmExecSh(h.ctx, ent.containerID,
		"echo uid=$(id -u) gid=$(id -g); ls -ld /data /data/input /data/output 2>&1; "+
			"ls -l /data/input /data/output 2>&1")
	insideImg, ierr2 := h.e.warmExecShAs(h.ctx, ent.containerID, "", nil,
		"echo uid=$(id -u) gid=$(id -g); ls -ld /data /data/input /data/output 2>&1")
	fmt.Printf("KWOWN DIAG shape=%s as_root=%s (%v) as_image_user=%s (%v)\n",
		shape, insideRoot, ierr, insideImg, ierr2)
	poolProbe := kwOwnSh(t, h.cli, ent.volumeName,
		"ls -ld /data /data/input /data/output 2>&1; find /data -mindepth 1 2>/dev/null | sort | head -10")
	if rerr != nil || code != 0 {
		h.e.cleanupVolume(vol)
		t.Fatalf("warm call: %v code=%v pool=%s", rerr, code, poolProbe)
	}
	ferr := h.e.warmFinishCall(ent)
	h.e.cleanupVolume(vol)
	var ferrS string
	if ferr != nil { ferrS = ferr.Error() }
	return ferrS, poolProbe
}

// ---- 1. RED-BEFORE / GREEN-AFTER: a warm call on the MOD base image (its /data
// ----    owned by the image's non-root `mod` user) must FINISH, not retire. ----
func TestWarmPoolOwnershipWipeOnNonRootImage(t *testing.T) {
	h := kwOwnSetup(t)
	for _, shape := range []string{"in", "none"} {
		ferr, poolProbe := h.oneWarmCall(t, shape, 9110)
		fmt.Printf("KWOWN shape=%s finish=%s pool=%s\n", shape, ferr, poolProbe)
		if ferr != "" {
			t.Fatalf("warm call on %s shape=%s must finish clean, got: %s (pool: %s)",
				kwOwnImage, shape, ferr, poolProbe)
		}
	}
}

// ---- 2. THE WIPE IS NOT WEAKENED: a leftover in the pool volume still fails
// ----    the verify and RETIRES the entry (fail-closed, unchanged). ----
func TestWarmPoolOwnershipWipeStillFailsClosed(t *testing.T) {
	h := kwOwnSetup(t)
	p := kwOwnPayload("none")
	digest := kwOwnDigest(h, t)
	env := h.e.warmExecEnv(p, warmCreds(), digest)
	pol := &transport.WarmPolicy{IdleSeconds: 300, MaxMemoryMB: 512, MaxCalls: 50, Protocol: "exec"}
	ent, aerr := h.e.warmAcquire(h.ctx, 9112, 912, digest, p, pol, h.net, env)
	if aerr != nil || ent == nil { t.Fatal("acquire: ", aerr) }
	// Leave something the wipe CANNOT remove: a directory owned by the IMAGE's
	// non-root user at mode 0555 with a file inside it. The warm container runs
	// CapDrop ALL, so even the wipe's uid 0 has no DAC override and cannot unlink
	// inside it — the verify must count it and fail closed.
	if _, werr := h.e.warmExecShAs(h.ctx, ent.containerID, "", nil,
		"mkdir -p /data/output/sub && touch /data/output/sub/x.bin && chmod 0555 /data/output/sub"); werr != nil {
		t.Fatal("leftover exec: ", werr)
	}
	ferr := h.e.warmFinishCall(ent)
	if ferr == nil {
		t.Fatal("a leftover in the pool volume must fail the wipe verify")
	}
	fmt.Printf("KWOWN failclosed finish=%s\n", ferr)
	// and the entry must be gone from the pool (retired, never reused)
	pool := h.e.warmPool()
	pool.mu.Lock()
	var held = pool.entries[ent.key] == ent
	pool.mu.Unlock()
	if held { t.Fatal("a failed wipe must RETIRE the entry") }
}
