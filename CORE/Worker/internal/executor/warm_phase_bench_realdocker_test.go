//go:build warmphasebench

package executor

// KEEP-WARM-CONTAINERS-1.1.3 slice d: M1 phase split, warm OFF vs ON, against a
// REAL Docker daemon. Opt-in (build tag), run on a test VM (gpu2), never cpu4:
//   go test -tags warmphasebench -count=1 -run TestWarmPhaseBench -v ./internal/executor
// It drives the same executor functions Run() calls, in Run()'s order, for a
// trivial alpine node with no inputs: createVolume + prepareDataVolume (volume
// prep, identical in both modes), then EITHER the cold runContainerWithCreds
// call OR warmAcquire + warmRunExec, then the post leg (cold: volume removal;
// warm: warmFinishCall wipe-and-verify, then volume removal). The API claim and
// the MinIO scan/upload legs are not in this path and are not measured here.
// Resources: network mcwkw113d-net and the instance label mcwkw113d only,
// removed by the test's own cleanup (label-scoped, no prune).

import (
	"context"
	"fmt"
	"io"
	"log/slog"
	"sort"
	"testing"
	"time"

	"github.com/docker/docker/api/types/container"
	"github.com/docker/docker/api/types/filters"
	"github.com/docker/docker/api/types/network"
	"github.com/docker/docker/api/types/volume"
	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/transport"
	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/tunables"
)

const phaseBenchRuns = 5

type phaseRow struct{ volPrep, start, run, post, total time.Duration }

func phaseMs(d time.Duration) float64 { return float64(d.Microseconds()) / 1000 }

func phaseMedian(rows []phaseRow, f func(phaseRow) time.Duration) float64 {
	var v []float64
	for _, r := range rows {
		v = append(v, phaseMs(f(r)))
	}
	sort.Float64s(v)
	return v[len(v)/2]
}

func printPhaseTable(label string, rows []phaseRow) {
	fmt.Printf("PHASEBENCH %-5s n=%d median_ms volume_prep=%.0f container_start=%.0f run=%.0f post=%.0f total=%.0f\n",
		label, len(rows),
		phaseMedian(rows, func(r phaseRow) time.Duration { return r.volPrep }),
		phaseMedian(rows, func(r phaseRow) time.Duration { return r.start }),
		phaseMedian(rows, func(r phaseRow) time.Duration { return r.run }),
		phaseMedian(rows, func(r phaseRow) time.Duration { return r.post }),
		phaseMedian(rows, func(r phaseRow) time.Duration { return r.total }))
	for i, r := range rows {
		fmt.Printf("PHASEBENCH %-5s run%d volume_prep=%.0f container_start=%.0f run=%.0f post=%.0f total=%.0f (ms)\n",
			label, i+1, phaseMs(r.volPrep), phaseMs(r.start), phaseMs(r.run), phaseMs(r.post), phaseMs(r.total))
	}
}

func TestWarmPhaseBench(t *testing.T) {
	cli := dockerOrSkip(t)
	ctx := context.Background()
	const inst = "mcwkw113d"
	netName := "mcwkw113d-net"
	netResp, nerr := cli.NetworkCreate(ctx, netName, network.CreateOptions{Driver: "bridge"})
	if nerr != nil {
		t.Fatal("network create: ", nerr)
	}
	store := tunables.New()
	store.Apply(map[string]interface{}{warmPoolEnabledTunableKey: true, warmPoolMaxContainersTunableKey: 64})
	e := &Executor{docker: cli, workerName: "mcwkw113d", instanceID: inst, network: netName, userNetwork: netName, egressNetwork: netName,
		log: slog.New(slog.NewTextHandler(io.Discard, nil)), tunables: store}
	t.Cleanup(func() {
		cctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
		defer cancel()
		var list container.ListOptions
		list.All = true
		list.Filters = filters.NewArgs(filters.Arg("label", warmPoolLabel))
		if cs, err := cli.ContainerList(cctx, list); err == nil {
			for _, c := range cs {
				if c.Labels[sidecarInstanceLabel] == inst {
					cli.ContainerRemove(cctx, c.ID, container.RemoveOptions{Force: true})
				}
			}
		}
		vf := filters.NewArgs(filters.Arg("label", warmPoolLabel))
		if vs, err := cli.VolumeList(cctx, volume.ListOptions{Filters: vf}); err == nil {
			for _, v := range vs.Volumes {
				if v.Labels[sidecarInstanceLabel] == inst {
					cli.VolumeRemove(cctx, v.Name, true)
				}
			}
		}
		cli.NetworkRemove(cctx, netResp.ID)
	})

	p := transport.TaskPayload{NodeKind: "mcwkw113d.trivial", ProcessingImage: "alpine:latest",
		Cmd:          []string{"sh", "-c", "echo hello"},
		ContainerEnv: map[string]string{"INPUT_DIR": "/data/input", "OUTPUT_DIR": "/data/output"}}
	pol := &transport.WarmPolicy{IdleSeconds: 300, MaxMemoryMB: 512, MaxCalls: 50, Protocol: "exec"}
	creds := &transport.Credentials{}
	env := e.warmExecEnv(p, creds, "alpine:latest")
	timeout := 60 * time.Second

	prep := func() (string, time.Duration) {
		t0 := time.Now()
		vol, err := e.createVolume(ctx, p.NodeKind)
		if err != nil {
			t.Fatal("create volume: ", err)
		}
		if err := e.prepareDataVolume(ctx, "alpine:latest", vol, transport.MinIOCredentials{}); err != nil {
			t.Fatal("prep volume: ", err)
		}
		return vol, time.Since(t0)
	}
	cold := func() phaseRow {
		var r phaseRow
		t0 := time.Now()
		vol, d := prep()
		r.volPrep = d
		var eg *transport.EgressReport
		var eph ephemeralApplied
		var lk LockdownReportOut
		t1 := time.Now()
		tail, code, _, err := e.runContainerWithCredsLabel(ctx, 9100, "alpine:latest", vol, p, timeout,
			&creds.MinIO, &creds.Harbor, "", Callbacks{}, &eg, &eph, &lk)
		r.run = time.Since(t1) // create + start + run + collect: not separable on this path
		if err != nil || code != 0 || tail == "" {
			t.Fatal("cold run: ", err, code, tail)
		}
		t2 := time.Now()
		e.cleanupVolume(vol)
		r.post = time.Since(t2)
		r.total = time.Since(t0)
		return r
	}
	warm := func(id int) phaseRow {
		var r phaseRow
		t0 := time.Now()
		vol, d := prep()
		r.volPrep = d
		t1 := time.Now()
		ent, err := e.warmAcquire(ctx, id, 901, "alpine:latest", p, pol, netName, env)
		r.start = time.Since(t1)
		if err != nil || ent == nil {
			t.Fatal("warmAcquire: ", err)
		}
		t2 := time.Now()
		tail, code, _, rerr := e.warmRunExec(ctx, ent, p, env, timeout, Callbacks{})
		r.run = time.Since(t2)
		if rerr != nil || code != 0 || tail == "" {
			t.Fatal("warm run: ", rerr, code, tail)
		}
		t3 := time.Now()
		if ferr := e.warmFinishCall(ent); ferr != nil {
			t.Fatal("warm finish: ", ferr)
		}
		e.cleanupVolume(vol)
		r.post = time.Since(t3)
		r.total = time.Since(t0)
		return r
	}

	cold() // warm-up: image cached, daemon paths hot
	var coldRows []phaseRow
	for i := 0; i < phaseBenchRuns; i++ {
		coldRows = append(coldRows, cold())
	}
	first := warm(9200) // creates the warm container: a cold-equivalent first call
	fmt.Printf("PHASEBENCH warm-first-call volume_prep=%.0f container_start=%.0f run=%.0f post=%.0f total=%.0f (ms)\n",
		phaseMs(first.volPrep), phaseMs(first.start), phaseMs(first.run), phaseMs(first.post), phaseMs(first.total))
	var warmRows []phaseRow
	for i := 0; i < phaseBenchRuns; i++ {
		warmRows = append(warmRows, warm(9201+i))
	}
	printPhaseTable("OFF", coldRows)
	printPhaseTable("ON", warmRows)
}
