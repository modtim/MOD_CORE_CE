package executor

// V112-EXPORT-NODE-API-REACH-1130 — the platform API on the default-deny net.
//
// The Return Assets Export node calls MOD_API_URL=http://api:80 from INSIDE its
// own container, and SelectNetworkMode parks it on the internal-only user
// network (mod-user-internal, Internal: true), which carried ZERO containers —
// so `api` resolved nowhere and the export exited 1 (xeon F-8, cpu4 candidate 8
// export_api_reach=no). These tests pin the worker-side repair:
//   1. a node on the internal-only user network gets the API container attached
//      to that network with alias `api` (one connect, nothing else touched);
//   2. the attach is idempotent (a second task pays no docker calls once
//      confirmed) and heals after an API recreate / recreated network
//      (disconnect+reconnect, same rule as stackapiattach.go's stack leg);
//   3. the egress user network and the main platform network are NEVER touched
//      (that would widen the AllowedEgress home);
//   4. a REMOTE worker (no API container on its host) logs and continues;
//   5. `docker inspect api` answering with a non-API container is refused;
//   6. a FAILED attach does NOT mark the process confirmed (the next task
//      retries), a confirmed one does.

import (
	"context"
	"fmt"
	"reflect"
	"strings"
	"testing"
	"bytes"
	"log/slog"
)

func newTestLog(w *bytes.Buffer) *slog.Logger {
	return slog.New(slog.NewTextHandler(w, &slog.HandlerOptions{Level: slog.LevelDebug}))
}

// The manager topology on a CE install: my_fastapi_app lives on the compose
// nets only — never on mod-user-internal (cpu4 candidate 8: mod_git-gate-net +
// mod_modtex-network; xeon: mod_modtex-network).
const apiOnPlatformOnly = `/my_fastapi_app|{"mod_modtex-network":{"Aliases":["api"],"NetworkID":"aaa"}}`

func TestAPINodeAttach_InternalOnlyNetworkGetsAPIAlias(t *testing.T) {
	var calls []string
	orig := dockerCLI
	 defer func() { dockerCLI = orig }()
	 dockerCLI = func(_ context.Context, args ...string) (string, error) {
	 calls = append(calls, strings.Join(args, " "))
	 switch args[0] {
	 case "inspect":
	 return apiOnPlatformOnly, nil
	 case "network":
	 return "", nil
	 }
	 return "", nil
	}
	 e := &Executor{log: newTestLog(nil), network: "platform", userNetwork: "mod-user-internal", egressNetwork: "mod-user-egress"}
	 lines, confirmed := e.attachAPIContainerToUserNetwork(context.Background())

	 var mutating []string
	 for _, c := range calls {
	 if strings.HasPrefix(c, "network connect") {
	 mutating = append(mutating, c)
	}
	 if strings.Contains(c, "mod-user-egress") {
	 t.Fatalf("egress home touched: %v", calls)
	}
	}
	 want := []string{"network connect --alias api mod-user-internal my_fastapi_app"}
	 if !reflect.DeepEqual(mutating, want) {
	 t.Fatalf("connect calls %v want %v", mutating, want)
	}
	 if !confirmed {
	 t.Fatalf("attach succeeded but not confirmed: %v", lines)
	}
	 if len(lines) != 1 || !strings.Contains(lines[0], "attached API container my_fastapi_app to mod-user-internal with alias api") {
	 t.Fatalf("lines %v", lines)
	}
}

func TestAPINodeAttach_IdempotentOnSecondTask(t *testing.T) {
	var calls []string
	orig := dockerCLI
	 defer func() { dockerCLI = orig }()
	 dockerCLI = func(_ context.Context, args ...string) (string, error) {
	 calls = append(calls, strings.Join(args, " "))
	 switch args[0] {
	 case "inspect":
	 return `/my_fastapi_app|{"mod-user-internal":{"Aliases":["api"],"NetworkID":"bbb"}}`, nil
	 case "network":
	 return "bbb\n", nil
	 }
	 return "", nil
	}
	 e := &Executor{log: newTestLog(nil), network: "platform", userNetwork: "mod-user-internal", egressNetwork: "mod-user-egress"}
	 lines, confirmed := e.attachAPIContainerToUserNetwork(context.Background())

	 for _, c := range calls {
	 if strings.HasPrefix(c, "network connect") || strings.HasPrefix(c, "network disconnect") {
	 t.Fatalf("already-attached caused a mutation: %v", calls)
	}
	}
	 if !confirmed {
	 t.Fatalf("already-attached must confirm: %v", lines)
	}
	 if len(lines) != 1 || !strings.Contains(lines[0], "already on mod-user-internal with alias api") {
	 t.Fatalf("lines %v", lines)
	}
}

func TestAPINodeAttach_HealsAfterAPIRecreate(t *testing.T) {
	// The API container was RECREATED: it is still listed on the network but
	// the endpoint's NetworkID is dead (the live net got a new ID) — exactly
	// what stackapiattach.go's heal leg fixes for stacks.
	var calls []string
	orig := dockerCLI
	 defer func() { dockerCLI = orig }()
	 dockerCLI = func(_ context.Context, args ...string) (string, error) {
	 calls = append(calls, strings.Join(args, " "))
	 switch args[0] {
	 case "inspect":
	 return `/my_fastapi_app|{"mod-user-internal":{"Aliases":["api"],"NetworkID":"OLD"}}`, nil
	 case "network":
	 return "mod-user-internal|NEW\n", nil
	 }
	 return "", nil
	}
	 e := &Executor{log: newTestLog(nil), network: "platform", userNetwork: "mod-user-internal", egressNetwork: "mod-user-egress"}
	 lines, confirmed := e.attachAPIContainerToUserNetwork(context.Background())

	 if !hasCallPrefix(calls, "network disconnect -f mod-user-internal my_fastapi_app") {
	 t.Fatalf("stale endpoint must disconnect first: %v", calls)
	}
	 if !hasCallPrefix(calls, "network connect --alias api mod-user-internal my_fastapi_app") {
	 t.Fatalf("stale endpoint must reconnect: %v", calls)
	}
	 if !confirmed {
	 t.Fatalf("repair succeeded but not confirmed: %v", lines)
	}
	 if len(lines) != 1 || !strings.Contains(lines[0], "attached API container my_fastapi_app to mod-user-internal with alias api") {
	 t.Fatalf("lines %v", lines)
	}
}

func hasCallPrefix(calls []string, want string) bool {
	 for _, c := range calls {
	 if c == want {
	 return true
	}
	}
	 return false
}

func TestAPINodeAttach_EgressAndMainNeverCandidates(t *testing.T) {
	// A worker whose user network IS the egress net (or the main net) must not
	// attach the API anywhere: that would widen the AllowedEgress home.
	var calls []string
	orig := dockerCLI
	 defer func() { dockerCLI = orig }()
	 dockerCLI = func(_ context.Context, args ...string) (string, error) {
	 calls = append(calls, strings.Join(args, " "))
	 if args[0] == "inspect" {
	 return apiOnPlatformOnly, nil
	}
	 return "", nil
	}
	 e := &Executor{log: newTestLog(nil), network: "platform", userNetwork: "mod-user-egress", egressNetwork: "mod-user-egress"}
	 lines, confirmed := e.attachAPIContainerToUserNetwork(context.Background())

	 for _, c := range calls {
	 if strings.HasPrefix(c, "network connect") {
	 t.Fatalf("non-candidate network attached: %v", calls)
	}
	}
	 if !confirmed || len(lines) != 1 || !strings.Contains(lines[0], "no internal-only user network to attach") {
	 t.Fatalf("lines %v confirmed=%v", lines, confirmed)
	}
}

func TestAPINodeAttach_RemoteWorkerLogsAndContinues(t *testing.T) {
	var calls []string
	orig := dockerCLI
	 defer func() { dockerCLI = orig }()
	 dockerCLI = func(_ context.Context, args ...string) (string, error) {
	 calls = append(calls, strings.Join(args, " "))
	 if args[0] == "inspect" {
	 return "container not found", fmt.Errorf("docker: error: container not found")
	}
	 return "", nil
	}
	 e := &Executor{log: newTestLog(nil), network: "platform", userNetwork: "mod-user-internal", egressNetwork: "mod-user-egress"}
	 lines, confirmed := e.attachAPIContainerToUserNetwork(context.Background())

	 for _, c := range calls {
	 if strings.HasPrefix(c, "network connect") {
	 t.Fatalf("remote worker tried to connect: %v", calls)
	}
	}
	 if !confirmed || len(lines) != 1 || !strings.Contains(lines[0], "no API container my_fastapi_app on this host") {
	 t.Fatalf("lines %v confirmed=%v", lines, confirmed)
	}
}

func TestAPINodeAttach_AliasIsNotTheAPIContainer(t *testing.T) {
	orig := dockerCLI
	 defer func() { dockerCLI = orig }()
	 dockerCLI = func(_ context.Context, args ...string) (string, error) {
	 if args[0] == "inspect" {
	 return `/some-node-container-1|{"mod-user-internal":{"Aliases":["api"]}}`, nil
	}
	 return "", nil
	}
	 e := &Executor{log: newTestLog(nil), network: "platform", userNetwork: "mod-user-internal", egressNetwork: "mod-user-egress"}
	 lines, confirmed := e.attachAPIContainerToUserNetwork(context.Background())

	 if len(lines) != 1 || !strings.Contains(lines[0], "is an alias of container some-node-container-1") {
	 t.Fatalf("lines %v", lines)
	}
	 if !confirmed {
	 t.Fatalf("alias trap must not loop forever: %v", lines)
	}
}

func TestAPINodeAttach_FailedAttachIsNotConfirmed(t *testing.T) {
	// The network exists but the connect fails (e.g. the daemon refused): the
	// task still runs (best-effort) but the process must NOT mark itself done,
	// so the next default-deny task retries the attach.
	var calls []string
	orig := dockerCLI
	 defer func() { dockerCLI = orig }()
	 dockerCLI = func(_ context.Context, args ...string) (string, error) {
	 calls = append(calls, strings.Join(args, " "))
	 switch args[0] {
	 case "inspect":
	 return apiOnPlatformOnly, nil
	 case "network":
	 return "boom", fmt.Errorf("docker: error: network connect failed")
	 }
	 return "", nil
	}
	 e := &Executor{log: newTestLog(nil), network: "platform", userNetwork: "mod-user-internal", egressNetwork: "mod-user-egress"}
	 lines, confirmed := e.attachAPIContainerToUserNetwork(context.Background())

	 if confirmed {
	 t.Fatalf("failed attach must not confirm")
	}
	 if len(lines) != 1 || !strings.Contains(lines[0], "attach of API container my_fastapi_app to mod-user-internal FAILED") {
	 t.Fatalf("lines %v", lines)
	}
}

func TestAPINodeAttach_NeededFlagIsMonotonicPerProcess(t *testing.T) {
	// A worker restart re-checks (the attach is gone after an API recreate),
	// and within one process only the FIRST default-deny task pays for it.
	 e := &Executor{log: newTestLog(nil), network: "platform", userNetwork: "mod-user-internal", egressNetwork: "mod-user-egress"}
	 if !e.apiUserNetworkAttachNeeded() {
	 t.Fatalf("fresh process must check once")
	}
	 e.apiUserNetworkAttachDone()
	 if e.apiUserNetworkAttachNeeded() {
	 t.Fatalf("confirmed process must not re-check every task")
	}
	 fresh := &Executor{log: newTestLog(nil), network: "platform", userNetwork: "mod-user-internal", egressNetwork: "mod-user-egress"}
	 if !fresh.apiUserNetworkAttachNeeded() {
	 t.Fatalf("a new process (worker restart) must re-check")
	}
}
