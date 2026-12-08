//go:build warmphasebench

package executor

// KEEP-WARM-1.1.3 slice d + MEASURE-KEEPWARM-REAL-IMAGE-114-1203: M1 phase split,
// warm OFF vs ON, against a REAL Docker daemon. Opt-in (build tag), run on a
// test host's own docker through CORE/startup/tests/keepwarm_phasebench_hosttest.sh
// (hosttest), never cpu4:
//   go test -tags warmphasebench -count=1 -run TestWarmPhaseBench -v ./internal/executor
//
// 12-03 (this slice): the bench loops over the image refs in
// testdata/phasebench_images.txt and, for every image, measures TWO payload
// shapes - one whose task volume carries a small staged input (3 files, 1 KB
// each) and one with NO input - N=5 cold and N=5 warm, and adds the two KEEPWARM-
// ANY-NODE-113 bridge legs (copy_in_ms = warmStageInputs, copy_out_ms =
// warmCollectOutputs) to every row. Those legs are what nobody had measured
// with a REAL image yet; the numbers are printed, nothing is claimed about them.
// When the image file is ABSENT the bench behaves exactly as slice d did: alpine
// only, no bridge legs, the original PHASEBENCH line format.
//
// It drives the same executor functions Run() calls, in Run()'s order, for a
// trivial node: createVolume + prepareDataVolume (volume prep, identical in both
// modes), then EITHER the cold runContainerWithCredsLabel call OR warmAcquire +
// warmRunExec (which runs the wipe, the copy-in, the exec, the copy-out), then
// the post leg (cold: volume removal; warm: warmFinishCall wipe-and-verify, then
// volume removal). The API claim and the MinIO scan/upload legs are NOT in this
// path and are NOT measured here; the task volume is seeded with the same bytes
// on both sides so the cold bind and the warm copy-in see the same input.
// Resources: network mcwkw114-net, the instance label mcwkw114 and the seed
// helpers mcwkw114seed*, all removed by the bench's own cleanup (label-scoped,
// no prune). A row whose image cannot be inspected or pulled prints SKIP.

import (
	"context"
	"fmt"
	"io"
	"log/slog"
	"os"
	"sort"
	"strconv"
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

const phaseBenchRuns = 5
const phaseBenchImageFile = "testdata/phasebench_images.txt"
const phaseBenchHelperImage = "alpine:3.20"

type phaseRow struct{ volPrep, start, run, post, total, copyIn, copyOut time.Duration }

func phaseMs(d time.Duration) float64 { return float64(d.Microseconds()) / 1000 }

func phaseMedian(rows []phaseRow, f func(phaseRow) time.Duration) float64 {
	var v []float64
	for _, r := range rows {
		v = append(v, phaseMs(f(r)))
	}
	if len(v) == 0 { return 0 }
	sort.Float64s(v)
	return v[len(v)/2]
}

// printPhaseTable prints the median row plus every individual run. withCopy=false
// keeps slice d's exact line format (the file-absent path); withCopy=true adds
// the two bridge columns. %-5s leaves a longer label byte-identical to slice d
// for the short "OFF"/"ON" labels.
func printPhaseTable(label string, rows []phaseRow, withCopy bool) {
	if withCopy {
		fmt.Printf("PHASEBENCH %-5s n=%d median_ms volume_prep=%.0f container_start=%.0f run=%.0f post=%.0f total=%.0f copy_in_ms=%.0f copy_out_ms=%.0f\n",
			label, len(rows),
			phaseMedian(rows, func(r phaseRow) time.Duration { return r.volPrep }),
			phaseMedian(rows, func(r phaseRow) time.Duration { return r.start }),
			phaseMedian(rows, func(r phaseRow) time.Duration { return r.run }),
			phaseMedian(rows, func(r phaseRow) time.Duration { return r.post }),
			phaseMedian(rows, func(r phaseRow) time.Duration { return r.total }),
			phaseMedian(rows, func(r phaseRow) time.Duration { return r.copyIn }),
			phaseMedian(rows, func(r phaseRow) time.Duration { return r.copyOut }))
		for i, r := range rows {
			fmt.Printf("PHASEBENCH %-5s run%d volume_prep=%.0f container_start=%.0f run=%.0f post=%.0f total=%.0f copy_in_ms=%.0f copy_out_ms=%.0f (ms)\n",
				label, i+1, phaseMs(r.volPrep), phaseMs(r.start), phaseMs(r.run),
				phaseMs(r.post), phaseMs(r.total), phaseMs(r.copyIn), phaseMs(r.copyOut))
		}
		return
	}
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

// medianLine renders ONE row's median line (the same text printPhaseTable's
// first line uses), so the end-of-run block can carry every measured row even
// though the harness keeps only the last 60 lines of hosttest output.
func medianLine(label string, rows []phaseRow, withCopy bool) string {
	if withCopy {
		return fmt.Sprintf("PHASEBENCH ROW %-5s n=%d median_ms volume_prep=%.0f container_start=%.0f run=%.0f post=%.0f total=%.0f copy_in_ms=%.0f copy_out_ms=%.0f",
			label, len(rows),
			phaseMedian(rows, func(r phaseRow) time.Duration { return r.volPrep }),
			phaseMedian(rows, func(r phaseRow) time.Duration { return r.start }),
			phaseMedian(rows, func(r phaseRow) time.Duration { return r.run }),
			phaseMedian(rows, func(r phaseRow) time.Duration { return r.post }),
			phaseMedian(rows, func(r phaseRow) time.Duration { return r.total }),
			phaseMedian(rows, func(r phaseRow) time.Duration { return r.copyIn }),
			phaseMedian(rows, func(r phaseRow) time.Duration { return r.copyOut }))
	}
	return fmt.Sprintf("PHASEBENCH ROW %-5s n=%d median_ms volume_prep=%.0f container_start=%.0f run=%.0f post=%.0f total=%.0f",
		label, len(rows),
		phaseMedian(rows, func(r phaseRow) time.Duration { return r.volPrep }),
		phaseMedian(rows, func(r phaseRow) time.Duration { return r.start }),
		phaseMedian(rows, func(r phaseRow) time.Duration { return r.run }),
		phaseMedian(rows, func(r phaseRow) time.Duration { return r.post }),
		phaseMedian(rows, func(r phaseRow) time.Duration { return r.total }))
}

// benchHost is one measurement session for ONE image: its own Executor (so its
// own warm pool), the daemon client, the network, and the capture the bridge
// timing hook writes into.
type benchHost struct {
	e      *Executor
	cli    *client.Client
	ctx    context.Context
	net    string
	capIn  time.Duration
	capOut time.Duration
	seedN  int
	probe  bool // one-shot: the warm-UP call prints the pool-volume diagnostic
}

// phaseBenchImages returns the image refs to measure: the rows of
// testdata/phasebench_images.txt, or exactly the slice-d row (alpine:latest,
// bridge legs OFF) when that file is absent, so the pre-114 behaviour and the
// pre-114 output format are unchanged.
func phaseBenchImages(t *testing.T) ([]string, bool) {
	raw, rerr := os.ReadFile(phaseBenchImageFile)
	if rerr != nil {
		fmt.Printf("PHASEBENCH IMAGEFILE absent (%v): alpine-only, bridge columns off\n", rerr)
		return []string{"alpine:latest"}, false
	}
	var refs []string
	for _, line := range strings.Split(strings.TrimRight(string(raw), "\n"), "\n") {
		line = strings.TrimSpace(line)
		if line == "" || strings.HasPrefix(line, "#") { continue }
		refs = append(refs, line)
	}
	if len(refs) == 0 {
		fmt.Printf("PHASEBENCH IMAGEFILE empty: alpine-only, bridge columns off\n")
		return []string{"alpine:latest"}, false
	}
	return refs, true
}

// kwSeed runs one shell script in a throwaway alpine container with the task
// volume mounted rw, so BOTH sides of one comparison see the same bytes. Named
// mcwkw114seed<N>, stamped with the executor's sidecar labels so the test's
// label-scoped cleanup can reclaim it.
func (h *benchHost) seed(vol, script string) error {
	h.seedN++
	resp, err := h.cli.ContainerCreate(h.ctx,
		&container.Config{Image: "alpine:latest", Cmd: []string{"sh", "-c", script},
			// Stamped with this bench's instance id so the label-scoped cleanup
			// reclaims it even if the run is interrupted before the defer.
			Labels: map[string]string{sidecarInstanceLabel: phaseBenchInstance}},
		&container.HostConfig{Binds: []string{vol + ":/data:rw"}},
		nil, nil, "mcwkw114seed"+strconv.Itoa(h.seedN))
	if err != nil { return err }
	defer h.cli.ContainerRemove(context.Background(), resp.ID, container.RemoveOptions{Force: true})
	if err := h.cli.ContainerStart(h.ctx, resp.ID, container.StartOptions{}); err != nil { return err }
	waitC, errC := h.cli.ContainerWait(h.ctx, resp.ID, container.WaitConditionNotRunning)
	select {
	case <-waitC:
	case werr := <-errC:
		return werr
	}
	ins, ierr := h.cli.ContainerInspect(h.ctx, resp.ID)
	if ierr != nil { return ierr }
	code := -1
	if ins.State != nil { code = ins.State.ExitCode }
	if code != 0 { return fmt.Errorf("seed container exit %d", code) }
	return nil
}

// benchForImage builds one Executor + network for ONE image and installs the
// bridge timing hook. Returns nil when the image cannot be inspected on this
// host (pull failure / no such image): the caller prints SKIP, never a failure.
func benchForImage(t *testing.T, cli *client.Client, ctx context.Context, netName, image string) *benchHost {
	img, _, ierr := cli.ImageInspectWithRaw(ctx, image)
	if ierr != nil {
		fmt.Printf("PHASEBENCH SKIP image=%s reason=inspect_failed (%v)\n", image, ierr)
		return nil
	}
	var digests []string
	for _, rd := range img.RepoDigests { digests = append(digests, rd) }
	fmt.Printf("PHASEBENCH IMAGE image=%s id=%s repo_digests=%s\n", image, img.ID, strings.Join(digests, ","))
	h := &benchHost{cli: cli, ctx: ctx, net: netName}
	store := tunables.New()
	store.Apply(map[string]interface{}{warmPoolEnabledTunableKey: true, warmPoolMaxContainersTunableKey: 64})
	h.e = &Executor{docker: cli, workerName: "mcwkw114", instanceID: phaseBenchInstance,
		network: netName, userNetwork: netName, egressNetwork: netName,
		log: slog.New(slog.NewTextHandler(io.Discard, nil)), tunables: store}
	h.e.warmIOTimingHook = func(leg string, elapsed time.Duration) {
		if leg == "copy_in" { h.capIn = elapsed }
		if leg == "copy_out" { h.capOut = elapsed }
	}
	return h
}

// phaseBenchInstance stamps every container/volume this bench owns.
const phaseBenchInstance = "mcwkw114"

// phaseBenchPayload builds the trivial node payload for one shape: "in" (the task
// stages input files) or "none" (it does not). Cmd is portable sh (works on
// alpine and debian images), reads the staged inputs and writes one output.
// Named phaseBench* so it cannot collide with the unit tests' payloadFor.
func phaseBenchPayload(image, shape string) transport.TaskPayload {
	cmd := []string{"sh", "-c", "cat /data/input/* > /data/output/combined.txt 2>/dev/null; echo kw114 done"}
	p := transport.TaskPayload{NodeKind: "mcwkw114." + shape, ProcessingImage: image,
		Cmd: cmd,
		ContainerEnv: map[string]string{"INPUT_DIR": "/data/input", "OUTPUT_DIR": "/data/output"}}
	if shape == "in" {
		// The same gate Run() uses for the cold download leg and for the
		// warm stageIn decision (hasInputStaging).
		p.SourceFileLocation = "kw114"
		p.InputFiles = []transport.InputFile{{CogID: 1}, {CogID: 2}, {CogID: 3}}
	}
	return p
}

// seedInputs writes the 3 x 1 KB staged input files into the task volume,
// exactly the bytes the cold bind mount and the warm copy-in both see.
func (h *benchHost) seedInputs(vol string) error {
	return h.seed(vol, "mkdir -p /data/input /data/output; chmod 0777 /data/input /data/output; "+
		"i=1; while [ $i -le 3 ]; do dd if=/dev/zero of=/data/input/f$i.bin bs=1024 count=1 2>/dev/null; i=$((i+1)); done")
}

// cold runs the cold path once: createVolume + prepareDataVolume, [seed],
// runContainerWithCredsLabel, cleanupVolume. The copy legs do not exist here.
func (h *benchHost) cold(p transport.TaskPayload, image, shape string) (phaseRow, bool) {
	var r phaseRow
	t0 := time.Now()
	tPrep := time.Now()
	vol, verr := h.e.createVolume(h.ctx, p.NodeKind)
	if verr != nil { return r, false }
	if perr := h.e.prepareDataVolume(h.ctx, phaseBenchHelperImage, vol, transport.MinIOCredentials{}); perr != nil {
		h.e.cleanupVolume(vol)
		return r, false
	}
	r.volPrep = time.Since(tPrep)
	if shape == "in" {
		if serr := h.seedInputs(vol); serr != nil {
			h.e.cleanupVolume(vol)
			return r, false
		}
	}
	var creds = &transport.Credentials{}
	var eg *transport.EgressReport
	var eph ephemeralApplied
	var lk LockdownReportOut
	t1 := time.Now()
	tail, code, _, err := h.e.runContainerWithCredsLabel(h.ctx, 9100, image, vol, p, 60*time.Second,
		&creds.MinIO, &creds.Harbor, "", Callbacks{}, &eg, &eph, &lk)
	r.run = time.Since(t1) // create + start + run + collect: not separable on this path
	t2 := time.Now()
	h.e.cleanupVolume(vol)
	r.post = time.Since(t2)
	if err != nil || code != 0 || tail == "" {
		fmt.Printf("PHASEBENCH SKIP cold image=%s shape=%s reason=run_failed (%v code=%v)\n", image, shape, err, code)
		return r, false
	}
	r.total = time.Since(t0)
	return r, true
}

// warm runs the warm path once: createVolume + prepareDataVolume, [seed],
// warmAcquire, warmRunExec (wipe + copy-in + exec + copy-out), warmFinishCall,
// cleanupVolume. copy_in/copy_out come from the bridge timing hook.
func (h *benchHost) warm(p transport.TaskPayload, image, shape, digest string, taskID int) (phaseRow, bool) {
	var r phaseRow
	h.capIn = time.Duration(0)
	h.capOut = time.Duration(0)
	t0 := time.Now()
	tPrep := time.Now()
	vol, verr := h.e.createVolume(h.ctx, p.NodeKind)
	if verr != nil { return r, false }
	if perr := h.e.prepareDataVolume(h.ctx, phaseBenchHelperImage, vol, transport.MinIOCredentials{}); perr != nil {
		h.e.cleanupVolume(vol)
		return r, false
	}
	r.volPrep = time.Since(tPrep)
	if shape == "in" {
		if serr := h.seedInputs(vol); serr != nil {
			h.e.cleanupVolume(vol)
			return r, false
		}
	}
	var creds = &transport.Credentials{}
	env := h.e.warmExecEnv(p, creds, digest)
	pol := &transport.WarmPolicy{IdleSeconds: 300, MaxMemoryMB: 512, MaxCalls: 50, Protocol: "exec"}
	t1 := time.Now()
	ent, aerr := h.e.warmAcquire(h.ctx, taskID, 901, digest, p, pol, h.net, env)
	r.start = time.Since(t1)
	if aerr != nil || ent == nil {
		fmt.Printf("PHASEBENCH SKIP warm image=%s shape=%s reason=warmAcquire_failed (%v)\n", image, shape, aerr)
		return r, false
	}
	ent.io = &warmCallIO{taskVolume: vol, helperImage: phaseBenchHelperImage,
		stageIn: hasInputStaging(p)}
	t2 := time.Now()
	tail, code, _, rerr := h.e.warmRunExec(h.ctx, ent, p, env, 60*time.Second, Callbacks{})
	r.run = time.Since(t2)
	r.copyIn, r.copyOut = h.capIn, h.capOut
	// Diagnostic probe (read-only: id + ls, never mutates) of the pool volume inside
	// the still-live warm container. Runs ONLY on the bench's warm-UP call (h.probe
	// is set by the caller for that one call), so no MEASURED row pays an extra
	// docker exec; the finish retires the container, so this is the only moment
	// a warm-finish SKIP can be explained.
	// probe/perr are declared OUTSIDE the `if h.probe` block so the warm-finish
	// SKIP line below can still name them (they were block-scoped before, which
	// broke compilation of this tagged file: `undefined: probe` / `undefined: perr`).
	var probe string
	var perr error
	if h.probe {
		var pout, perr2 = h.e.warmExecSh(h.ctx, ent.containerID,
			"echo uid=$(id -u); ls -ld /data /data/input /data/output; ls -l /data/input /data/output")
		probe, perr = pout, perr2
		fmt.Printf("PHASEBENCH PROBE image=%s shape=%s %s (%v)\n", image, shape, probe, perr)
		h.probe = false
	}
	t3 := time.Now()
	if ferr := h.e.warmFinishCall(ent); ferr != nil {
		// Diagnostic for a warm-finish SKIP: the wipe is fail-closed, so this row
		// is NOT MEASURED on this host; the probe names what the wipe could not remove.
		fmt.Printf("PHASEBENCH SKIP warm image=%s shape=%s reason=warmFinish_failed (%v) probe=%s (%v)\n",
			image, shape, ferr, probe, perr)
		h.e.cleanupVolume(vol)
		return r, false
	}
	h.e.cleanupVolume(vol)
	r.post = time.Since(t3)
	if rerr != nil || code != 0 || tail == "" {
		fmt.Printf("PHASEBENCH SKIP warm image=%s shape=%s reason=run_failed (%v code=%v)\n", image, shape, rerr, code)
		return r, false
	}
	r.total = time.Since(t0)
	return r, true
}

func TestWarmPhaseBench(t *testing.T) {
	cli := dockerOrSkip(t)
	ctx := context.Background()
	const inst = phaseBenchInstance
	netName := "mcwkw114-net"
	netResp, nerr := cli.NetworkCreate(ctx, netName, network.CreateOptions{Driver: "bridge"})
	if nerr != nil {
		t.Fatal("network create: ", nerr)
	}
	t.Cleanup(func() {
		cctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
		defer cancel()
		// Label-scoped: only containers/volumes stamped with THIS bench's instance
		// id are touched (no prune, nothing another lane owns).
		own := filters.NewArgs(filters.Arg("label", sidecarInstanceLabel+"="+inst))
		var list container.ListOptions
		list.All = true
		list.Filters = own
		if cs, err := cli.ContainerList(cctx, list); err == nil {
			for _, c := range cs {
				cli.ContainerRemove(cctx, c.ID, container.RemoveOptions{Force: true})
			}
		}
		if vs, err := cli.VolumeList(cctx, volume.ListOptions{Filters: own}); err == nil {
			for _, v := range vs.Volumes {
				cli.VolumeRemove(cctx, v.Name, true)
			}
		}
		cli.NetworkRemove(cctx, netResp.ID)
	})

	// Host + daemon facts the numbers are quoted against.
	var facts []string
	if hi, herr := cli.Info(ctx); herr == nil {
		facts = append(facts, fmt.Sprintf("PHASEBENCH HOST docker_server_version=%s docker_os=%s docker_arch=%s daemon_id=%s",
			hi.ServerVersion, hi.OperatingSystem, hi.Architecture, hi.ID))
	} else {
		facts = append(facts, "PHASEBENCH HOST docker_server_version=unknown")
	}

	images, withCopy := phaseBenchImages(t)
	var measured, skipped int
	var rowLines, skipLines []string
	for _, image := range images {
		h := benchForImage(t, cli, ctx, netName, image)
		if h == nil { skipped++; continue }
		img, _, ierr2 := cli.ImageInspectWithRaw(ctx, image)
		if ierr2 != nil { continue }
		digest := imageDigestForInspect(img)
		var rds []string
		for _, rd := range img.RepoDigests { rds = append(rds, rd) }
		facts = append(facts, fmt.Sprintf("PHASEBENCH IMAGE image=%s id=%s repo_digests=%s",
			image, img.ID, strings.Join(rds, ",")))
		if digest == "" {
			fmt.Printf("PHASEBENCH SKIP image=%s reason=no_digest\n", image)
			skipLines = append(skipLines, "PHASEBENCH SKIP image="+image+" reason=no_digest")
			skipped++
			continue
		}
		for _, shape := range []string{"in", "none"} {
			p := phaseBenchPayload(image, shape)
			// Warm-up first: image cached, daemon paths hot (slice d's rule).
			if _, ok := h.cold(p, image, shape); !ok {
				skipLines = append(skipLines, "PHASEBENCH SKIP image="+image+" shape="+shape+" side=cold")
				continue
			}
			var coldRows []phaseRow
			for i := 0; i < phaseBenchRuns; i++ {
				var r phaseRow
				var ok bool
				r, ok = h.cold(p, image, shape)
				if !ok { break }
				coldRows = append(coldRows, r)
			}
			if len(coldRows) == 0 { skipped++; continue }
			printPhaseTable(image+"."+shape+".OFF", coldRows, withCopy)
			rowLines = append(rowLines, medianLine(image+"."+shape+".OFF", coldRows, withCopy))

			h.probe = true // warm-UP call only: prints the pool-volume diagnostic
			if _, ok := h.warm(p, image, shape, digest, 9200); !ok {
				skipLines = append(skipLines, "PHASEBENCH SKIP image="+image+" shape="+shape+" side=warm")
				skipped++
				continue
			}
			var warmRows []phaseRow
			for i := 0; i < phaseBenchRuns; i++ {
				var r phaseRow
				var ok bool
				r, ok = h.warm(p, image, shape, digest, 9201+i)
				if !ok { break }
				warmRows = append(warmRows, r)
			}
			if len(warmRows) == 0 { skipped++; continue }
			printPhaseTable(image+"."+shape+".ON", warmRows, withCopy)
			rowLines = append(rowLines, medianLine(image+"."+shape+".ON", warmRows, withCopy))
			measured++
		}
	}
	// End block: the harness keeps only the last 60 lines of hosttest output, so
	// the facts, every measured row's median and every SKIP are repeated here.
	for _, l := range facts { fmt.Printf("%s\n", l) }
	for _, l := range rowLines { fmt.Printf("%s\n", l) }
	for _, l := range skipLines { fmt.Printf("%s\n", l) }
	fmt.Printf("PHASEBENCH SUMMARY images=%d rows_measured=%d rows_skipped=%d runs_per_row=%d\n",
		len(images), measured, skipped, phaseBenchRuns)
}
