package executor

import (
	"context"

	"github.com/docker/docker/api/types"

	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/transport"
)

// KWCMD-113: ordinary user nodes never carry payload.Cmd (the cold path lets
// the image's own ENTRYPOINT+CMD run), and `docker exec` does not honour the
// image's entrypoint, so before this file every real node ran cold. The warm
// exec command is now the image's configured ENTRYPOINT followed by CMD, the
// exact argv a cold create would have run.

// warmImageCmd returns the image's configured ENTRYPOINT+CMD argv (empty when
// the image has neither).
func warmImageCmd(img types.ImageInspect) []string {
	if img.Config == nil {
		return nil
	}
	var out []string
	out = append(out, img.Config.Entrypoint...)
	out = append(out, img.Config.Cmd...)
	return out
}

// warmDefaultMemoryMB is the default for a missing warm_policy.max_memory_mb:
// the create-time memory ceiling the warm container really gets (the payload's
// explicit limit, else the worker's per-container default). Only the worker
// knows that number (the API never populates payload.MemoryLimitMB), so the
// default lives here and a missing field never refuses warm.
func (e *Executor) warmDefaultMemoryMB(p transport.TaskPayload) int {
	if p.MemoryLimitMB > 0 {
		return p.MemoryLimitMB
	}
	if mb := int(defaultMemoryLimitBytes(e.log) / (1024 * 1024)); mb > 0 {
		return mb
	}
	return 4096
}

// warmPreparePayload returns a copy of payload for the warm gate: policy
// copied with max_memory_mb defaulted, and (empty Cmd only) the image's
// ENTRYPOINT+CMD as Cmd. It never mutates payload. If the image has no
// command, or inspect fails, Cmd stays empty and warmEligibility refuses with
// its documented reason (the task then runs cold; the reason is logged).
func (e *Executor) warmPreparePayload(ctx context.Context, payload transport.TaskPayload, image string) transport.TaskPayload {
	if payload.WarmPolicy == nil || !e.warmEnabled() {
		return payload
	}
	pol := *payload.WarmPolicy
	if pol.MaxMemoryMB <= 0 {
		pol.MaxMemoryMB = e.warmDefaultMemoryMB(payload)
	}
	payload.WarmPolicy = &pol
	if len(payload.Cmd) > 0 {
		return payload
	}
	img, err := e.imageInspect(ctx, image)
	if err != nil {
		e.log.Info("warm: cannot read image command; running cold",
			"node_kind", payload.NodeKind, "reason", err)
		return payload
	}
	cmd := warmImageCmd(img)
	if len(cmd) == 0 {
		e.log.Info("warm: image has neither ENTRYPOINT nor CMD; running cold",
			"node_kind", payload.NodeKind)
		return payload
	}
	payload.Cmd = cmd
	return payload
}
