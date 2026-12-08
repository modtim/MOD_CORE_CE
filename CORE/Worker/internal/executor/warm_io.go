package executor

// KEEPWARM-ANY-NODE-113 (owner Tim 12-03: "keep warm should be an option for ANY
// node", including nodes with input files and per-run different input files).
//
// The warm container owns its OWN pool volume mounted at /data (Docker cannot
// attach a new volume to a running container), but everything else in Run()
// (input staging, output scan, upload, cleanup) works on the per-task volume.
// This file is the bridge, in two streamed archive copies per call:
//
//	stage in : task volume /data/input  -> warm container /data/input
//	           (after the pre-call wipe + verify, before the node exec)
//	collect  : warm container /data/output -> task volume /data/output
//	           (after a successful exec; Run()'s scan + upload then read the
//	            task volume exactly as on the cold path)
//
// Isolation: the warm container is keyed per tenant + node + image digest +
// config fingerprint (warmKeyParts), the pool volume is wiped and verified empty
// before AND after every call (warmWipeVerify), so call N+1 never sees call N's
// inputs or outputs. The copies are streamed (no whole-file buffering).

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/docker/docker/api/types/container"
	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/transport"
)

// warmIOTimingFunc is the MEASURE-KEEPWARM-REAL-IMAGE-114-1203 measurement hook:
// when Executor.warmIOTimingHook is set, each bridge leg calls it once with its
// own elapsed wall time ("copy_in" for warmStageInputs, "copy_out" for
// warmCollectOutputs). nil in production, so the legs run exactly as before:
// measurement only, no behaviour change, no new env var (tunables stay in the
// platform-settings registry; this is not a tunable).
type warmIOTimingFunc func(leg string, elapsed time.Duration)

// warmCallIO tells warmRunExec which task volume this call's files live in.
// nil = the pre-1.1.3 behaviour (no file bridging; used by unit tests that only
// exercise the pool mechanics).
type warmCallIO struct {
	taskVolume  string
	helperImage string
	stageIn     bool // the task has staged input files to copy in
}

// errWarmStageIn marks a failure BEFORE the node exec started: nothing ran, so
// Run() falls back to the cold path inside the same task attempt.
var errWarmStageIn = errors.New("warm input staging failed")

const (
	warmInputArchiveSrc  = "/data/input/."
	warmInputArchiveDst  = "/data/input"
	warmOutputArchiveSrc = "/data/output/."
	warmOutputArchiveDst = "/data/output"
)

// warmVolumeHelper creates a never-started helper container with the task
// volume mounted (read-only for reads, read-write for writes), network none,
// cap drop ALL (the shared never-started posture). done removes it.
func (e *Executor) warmVolumeHelper(ctx context.Context, volName, image string, rw bool) (string, func(), error) {
	if image == "" {
		image = "alpine:3.20"
	}
	hc := e.archiveReadHostConfig(volName)
	if rw {
		hc = e.prepHostConfig(volName)
	}
	resp, err := e.docker.ContainerCreate(ctx,
		&container.Config{
			Image:           image,
			Entrypoint:      []string{"/bin/true"},
			Labels:          e.sidecarLabels(),
			NetworkDisabled: true,
		}, hc, nil, nil, "")
	if err != nil {
		return "", nil, fmt.Errorf("warm io helper create: %w", err)
	}
	id := resp.ID
	done := func() {
		rmCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		e.docker.ContainerRemove(rmCtx, id, container.RemoveOptions{Force: true})
	}
	return id, done, nil
}

// warmStageInputs streams the task volume's /data/input into the (already
// wiped) warm container. Each call gets exactly the files its own task staged.
func (e *Executor) warmStageInputs(ctx context.Context, ent *warmEntry, io *warmCallIO) error {
	// MEASURE-KEEPWARM-REAL-IMAGE-114-1203: the copy-in leg is timed as ONE
	// wall-clock span (helper create + archive read + archive write) and reported
	// through the bench hook. The body is unchanged; a nil hook costs one
	// time.Now() and one nil check.
	legStart := time.Now()
	err := warmStageInputsLeg(e, ctx, ent, io)
	e.reportWarmIOTiming("copy_in", time.Since(legStart))
	return err
}

func warmStageInputsLeg(e *Executor, ctx context.Context, ent *warmEntry, io *warmCallIO) error {
	id, done, err := e.warmVolumeHelper(ctx, io.taskVolume, io.helperImage, false)
	if err != nil {
		return err
	}
	defer done()
	rc, _, err := e.docker.CopyFromContainer(ctx, id, warmInputArchiveSrc)
	if err != nil {
		return fmt.Errorf("read staged inputs: %w", err)
	}
	defer rc.Close()
	if err := e.docker.CopyToContainer(ctx, ent.containerID, warmInputArchiveDst, rc,
		container.CopyToContainerOptions{}); err != nil {
		return fmt.Errorf("copy inputs into warm container: %w", err)
	}
	return nil
}

// warmCollectOutputs streams the warm container's /data/output into the task
// volume so Run()'s result-JSON read, output scan and upload see the same bytes
// a cold container would have left there.
func (e *Executor) warmCollectOutputs(ctx context.Context, ent *warmEntry, io *warmCallIO) error {
	// MEASURE-KEEPWARM-REAL-IMAGE-114-1203: same one-span timing for the copy-out
	// leg; body unchanged.
	legStart := time.Now()
	err := warmCollectOutputsLeg(e, ctx, ent, io)
	e.reportWarmIOTiming("copy_out", time.Since(legStart))
	return err
}

func warmCollectOutputsLeg(e *Executor, ctx context.Context, ent *warmEntry, io *warmCallIO) error {
	rc, _, err := e.docker.CopyFromContainer(ctx, ent.containerID, warmOutputArchiveSrc)
	if err != nil {
		return fmt.Errorf("read warm outputs: %w", err)
	}
	defer rc.Close()
	id, done, err := e.warmVolumeHelper(ctx, io.taskVolume, io.helperImage, true)
	if err != nil {
		return err
	}
	defer done()
	if err := e.docker.CopyToContainer(ctx, id, warmOutputArchiveDst, rc,
		container.CopyToContainerOptions{}); err != nil {
		return fmt.Errorf("write warm outputs to task volume: %w", err)
	}
	return nil
}

// reportWarmIOTiming hands one leg's elapsed time to the bench hook. nil hook =
// production: nothing happens.
func (e *Executor) reportWarmIOTiming(leg string, elapsed time.Duration) {
	if e.warmIOTimingHook == nil { return }
	e.warmIOTimingHook(leg, elapsed)
}

// warmTaskEligible is Run()'s ONE warm gate: tunable on, a warm_policy, a keyed
// image identity and the fail-closed payload checks. Staged input files are NOT
// a reason to stay cold any more (they are bridged by warmStageInputs); the
// digest is the registry digest or, for a locally built/loaded image, the local
// image id (imageDigestForInspect), so it is empty only when the image inspect
// itself failed (no identity to key on: stay cold).
func (e *Executor) warmTaskEligible(payload transport.TaskPayload, digest string) bool {
	return e.warmEnabled() && payload.WarmPolicy != nil && digest != "" &&
		warmEligibility(payload, payload.WarmPolicy) == ""
}
