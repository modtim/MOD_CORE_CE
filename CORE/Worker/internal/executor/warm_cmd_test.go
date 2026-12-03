package executor

import (
	"context"
	"errors"
	"strings"
	"testing"

	"github.com/docker/docker/api/types"
	"github.com/docker/docker/api/types/container"

	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/transport"
)

// KWCMD-113: a REAL user node carries NO payload.Cmd and no max_memory_mb.

func kwcmdPayload() transport.TaskPayload {
	return transport.TaskPayload{NodeKind: "user.node", ProcessingImage: "img:latest",
		ContainerEnv: map[string]string{"INPUT_DIR": "/data/input"},
		WarmPolicy:   &transport.WarmPolicy{IdleSeconds: 300, MaxCalls: 3, Protocol: "exec"}}
}

func kwcmdInspect(cfg *container.Config, err error) imageInspectFunc {
	return func(ctx context.Context, image string) (types.ImageInspect, error) {
		return types.ImageInspect{ID: "sha256:abc", Config: cfg}, err
	}
}

func TestKwcmdEmptyCmdEligibleAndReused(t *testing.T) {
	var f = newWarmFake()
	var e, _ = newWarmExec(t, f, true)
	e.imageInspectHook = kwcmdInspect(&container.Config{
		Entrypoint: []string{"/entry.sh"}, Cmd: []string{"--fast"}}, nil)
	var raw = kwcmdPayload()
	var p = e.warmPreparePayload(context.Background(), raw, "img:latest")
	if got := p.Cmd; len(got) != 2 || got[0] != "/entry.sh" || got[1] != "--fast" {
		t.Fatalf("warm cmd must be ENTRYPOINT+CMD, got %v", got)
	}
	if len(raw.Cmd) != 0 || raw.WarmPolicy.MaxMemoryMB != 0 {
		t.Fatalf("the cold payload must stay untouched: %+v", raw)
	}
	if p.WarmPolicy.MaxMemoryMB <= 0 {
		t.Fatalf("max_memory_mb must be defaulted, got %d", p.WarmPolicy.MaxMemoryMB)
	}
	if !e.warmTaskEligible(p, "sha256:abc") {
		t.Fatalf("empty-Cmd node must be warm eligible: %q", warmEligibility(p, p.WarmPolicy))
	}
	var a, err = warmAcq(e, 1, "sha256:abc", p)
	if err != nil || a == nil { t.Fatalf("first acquire: %v", err) }
	e.warmFinishCall(a)
	var b, err2 = warmAcq(e, 1, "sha256:abc", p)
	if err2 != nil || b == nil { t.Fatalf("second acquire: %v", err2) }
	if a.containerID != b.containerID || len(f.creates) != 1 {
		t.Fatalf("second call must reuse the container: %s vs %s creates=%d",
			a.containerID, b.containerID, len(f.creates))
	}
}

func TestKwcmdImageWithoutCommandRunsCold(t *testing.T) {
	for name, hook := range map[string]imageInspectFunc{
		"no-config":   kwcmdInspect(nil, nil),
		"empty":       kwcmdInspect(&container.Config{}, nil),
		"inspect-err": kwcmdInspect(nil, errors.New("boom")),
	} {
		var f = newWarmFake()
		var e, logs = newWarmExec(t, f, true)
		e.imageInspectHook = hook
		var p = e.warmPreparePayload(context.Background(), kwcmdPayload(), "img:latest")
		if e.warmTaskEligible(p, "sha256:abc") {
			t.Fatalf("%s: an image with no command must run cold", name)
		}
		if name != "inspect-err" && !strings.Contains(logs.String(), "neither ENTRYPOINT nor CMD") {
			t.Fatalf("%s: the cold reason must be logged: %s", name, logs.String())
		}
	}
}

func TestKwcmdExplicitCmdAndExplicitMemoryWin(t *testing.T) {
	var f = newWarmFake()
	var e, _ = newWarmExec(t, f, true)
	e.imageInspectHook = func(context.Context, string) (types.ImageInspect, error) {
		t.Fatal("an explicit Cmd must not trigger an image inspect")
		return types.ImageInspect{}, nil
	}
	var raw = kwcmdPayload()
	raw.Cmd = []string{"python", "n.py"}
	raw.WarmPolicy.MaxMemoryMB = 777
	var p = e.warmPreparePayload(context.Background(), raw, "img:latest")
	if p.Cmd[0] != "python" || p.WarmPolicy.MaxMemoryMB != 777 {
		t.Fatalf("explicit values must win: %+v", p)
	}
	var q = kwcmdPayload()
	q.MemoryLimitMB = 1500
	if got := e.warmDefaultMemoryMB(q); got != 1500 {
		t.Fatalf("default must follow the declared memory limit, got %d", got)
	}
}
