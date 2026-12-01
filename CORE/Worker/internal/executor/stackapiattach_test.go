package executor

import (
	"context"
	"fmt"
	"reflect"
	"strings"
	"testing"
)

// A default CE stack: no x-mod.egress block anywhere, one service publishing
// ports on the stack-local network the worker creates.
const ceSpec = `
services:
  gateway:
    image: vllm
    ports: ["8000:8000"]
    networks: [mod-stack-egress]
networks:
  mod-stack-egress: {driver: bridge}
`

// The PAID posture shape: an `api`-posture service (allowed to reach the API)
// and a `none`-posture service (must not).
const postureSpec = `
services:
  gateway:
    image: vllm
    networks:
      mod-stack-api:
        aliases: [gateway]
    x-mod: {egress: {mode: api}}
  worker:
    image: helper
    networks: [mod-stack-isolated]
    x-mod: {egress: {mode: none}}
networks:
  mod-stack-api: {name: mod_stack-api-net, external: true}
  mod-stack-isolated: {driver: bridge, internal: true}
`

func TestStackAPINetworks_CEDefault(t *testing.T) {
	got := stackAPINetworks(ceSpec, "modstack7g0")
	want := []string{"modstack7g0_mod-stack-egress"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %v want %v", got, want)
	}
}

func TestStackAPINetworks_PostureExclusion(t *testing.T) {
	// Only the `api`-posture service's network is returned: the `none`-posture
	// service's isolated net must NOT gain the API container, or the paid
	// posture ("this container cannot reach the API") would be widened.
	got := stackAPINetworks(postureSpec, "modstack25g0")
	want := []string{"mod_stack-api-net"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %v want %v", got, want)
	}
}

func TestStackAPINetworks_MixedPostureSharesNet(t *testing.T) {
	// Networks are shared inside a stack: an api-posture service on a net a
	// none-posture service also joined is allowed (the widest claim wins).
	const spec = `
services:
  a: {networks: [shared], x-mod: {egress: {mode: api}}}
  b: {networks: [shared], x-mod: {egress: {mode: none}}}
networks:
  shared: {driver: bridge}
`
	got := stackAPINetworks(spec, "p")
	want := []string{"p_shared"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %v want %v", got, want)
	}
}

func TestStackAPINetworks_NetworkModeSkipped(t *testing.T) {
	// A mesh sidecar carrier (network_mode: service:ts-x) has no attachments of
	// its own — same skip expectedStackNetworks makes.
	const spec = `
services:
  ts-gateway: {network_mode: "service:gateway"}
networks: {}
`
	 if got := stackAPINetworks(spec, "p"); len(got) != 0 {
	 t.Fatalf("got %v", got)
	}
}

func TestStackAPINetworks_UnknownPostureForbids(t *testing.T) {
	// An unrecognised posture string is NOT treated as "no posture": only the
	// documented `api` mode grants reach.
	const spec = `
services:
  a: {networks: [n], x-mod: {egress: {mode: mesh-only}}}
networks:
  n: {driver: bridge}
`
	 if got := stackAPINetworks(spec, "p"); len(got) != 0 {
	 t.Fatalf("got %v", got)
	}
}

func TestStackAPINetworks_InvalidYAML(t *testing.T) {
	 if got := stackAPINetworks("services: [", "p"); got != nil {
	 t.Fatalf("got %v", got)
	}
}

// The fake daemon: the API container exists on the manager and is on the
// platform net only — never on the stack's own network, which is exactly the
// CE bug.
func TestAttachAPIContainer_ConnectsWithAlias(t *testing.T) {
	var calls []string
	orig := dockerCLI
	 defer func() { dockerCLI = orig }()
	 dockerCLI = func(_ context.Context, args ...string) (string, error) {
	 calls = append(calls, strings.Join(args, " "))
	 switch args[0] {
	 case "inspect":
	 return `/my_fastapi_app|{"mod_modtex-network":{"Aliases":["api"]}}`, nil
	 case "network":
	 return "", nil
	 }
	 return "", nil
	}
	 lines := (&Executor{}).attachAPIContainer(context.Background(),
	 Callbacks{OnLogBatch: func(l []string) {}}, "modstack7g0", ceSpec)

	 var mutating []string
	 for _, c := range calls {
	 if strings.HasPrefix(c, "network connect") {
	 mutating = append(mutating, c)
	}
	}
	 want := []string{"network connect --alias api modstack7g0_mod-stack-egress my_fastapi_app"}
	 if !reflect.DeepEqual(mutating, want) {
	 t.Fatalf("connect calls %v want %v", mutating, want)
	}
	 if len(lines) != 1 || !strings.Contains(lines[0], "attached API container my_fastapi_app to modstack7g0_mod-stack-egress with alias api") {
	 t.Fatalf("lines %v", lines)
	}
}

// Idempotence: a second deploy of the same stack must not re-connect (and must
// not fail) — the API container is already on the stack's network with the
// alias.
func TestAttachAPIContainer_IdempotentOnSecondDeploy(t *testing.T) {
	var calls []string
	orig := dockerCLI
	 defer func() { dockerCLI = orig }()
	 dockerCLI = func(_ context.Context, args ...string) (string, error) {
	 calls = append(calls, strings.Join(args, " "))
	 switch args[0] {
	 case "inspect":
	 return `/my_fastapi_app|{"modstack7g0_mod-stack-egress":{"Aliases":["api"]}}`, nil
	 case "network":
	 return "", nil
	 }
	 return "", nil
	}
	 lines := (&Executor{}).attachAPIContainer(context.Background(), Callbacks{}, "modstack7g0", ceSpec)

	 for _, c := range calls {
	 if strings.HasPrefix(c, "network connect") {
	 t.Fatalf("second deploy re-connected: %v", calls)
	}
	}
	 if len(lines) != 1 || !strings.Contains(lines[0], "already on modstack7g0_mod-stack-egress") {
	 t.Fatalf("lines %v", lines)
	}
}

// A REMOTE worker: no API container on its host. The deploy must still run —
// one log line, no connect, no error.
func TestAttachAPIContainer_MissingAPICContainerLogsAndContinues(t *testing.T) {
	var calls []string
	orig := dockerCLI
	 defer func() { dockerCLI = orig }()
	 dockerCLI = func(_ context.Context, args ...string) (string, error) {
	 calls = append(calls, strings.Join(args, " "))
	 if args[0] == "inspect" {
	 return "container not found", fmt.Errorf("docker: error: container %s not found", args[len(args)-1])
	}
	 return "", nil
	}
	 lines := (&Executor{}).attachAPIContainer(context.Background(), Callbacks{}, "modstack7g0", ceSpec)
	 if len(lines) != 1 || !strings.Contains(lines[0], "no API container my_fastapi_app on this host") {
	 t.Fatalf("lines %v", lines)
	}
	 for _, c := range calls {
	 if strings.HasPrefix(c, "network connect") {
	 t.Fatalf("remote worker tried to connect: %v", calls)
	}
	}
}

// The manager trap: `docker inspect api` succeeds because `api` is a network
// ALIAS there — the container that answered is not the API container, so it
// must not be re-attached.
func TestAttachAPIContainer_AliasIsNotTheAPIContainer(t *testing.T) {
	orig := dockerCLI
	 defer func() { dockerCLI = orig }()
	 dockerCLI = func(_ context.Context, args ...string) (string, error) {
	 if args[0] == "inspect" {
	 return `/modstack7g0-gateway-1|{"modstack7g0_mod-stack-egress":{"Aliases":["api"]}}`, nil
	}
	 return "", nil
	}
	 lines := (&Executor{}).attachAPIContainer(context.Background(), Callbacks{}, "modstack7g0", ceSpec)
	 if len(lines) != 1 || !strings.Contains(lines[0], "is an alias of container modstack7g0-gateway-1") {
	 t.Fatalf("lines %v", lines)
	}
}

// The posture exclusion end-to-end: an api-posture stack gets the attach on its
// api-net, and the none-posture isolated net never does.
func TestAttachAPIContainer_PaidPostureExclusion(t *testing.T) {
	var calls []string
	orig := dockerCLI
	 defer func() { dockerCLI = orig }()
	 dockerCLI = func(_ context.Context, args ...string) (string, error) {
	 calls = append(calls, strings.Join(args, " "))
	 if args[0] == "inspect" {
	 // The API already lives on the platform api-net with the alias (paid's
	 // topology) — so the attach there is a no-op and nothing else is touched.
	 return `/my_fastapi_app|{"mod_stack-api-net":{"Aliases":["api"]}}`, nil
	}
	 return "", nil
	}
	 lines := (&Executor{}).attachAPIContainer(context.Background(), Callbacks{}, "modstack25g0", postureSpec)
	 for _, c := range calls {
	 if strings.HasPrefix(c, "network connect") {
	 t.Fatalf("unexpected connect: %v", calls)
	}
	 if strings.Contains(c, "mod-stack-isolated") {
	 t.Fatalf("posture-forbidden net touched: %v", calls)
	}
	}
	 if len(lines) != 1 || !strings.Contains(lines[0], "already on mod_stack-api-net") {
	 t.Fatalf("lines %v", lines)
	}
}

// The heal leg: the API container was RECREATED, so its endpoint on the stack's
// network carries a dead network ID (and no alias). Disconnect + reconnect with
// alias api, exactly like healStackNetworks repairs the stack's own containers.
func TestHealAPIContainerAlias_ReconnectsAfterNetworkRecreate(t *testing.T) {
	var calls []string
	orig := dockerCLI
	 defer func() { dockerCLI = orig }()
	 dockerCLI = func(_ context.Context, args ...string) (string, error) {
	 calls = append(calls, strings.Join(args, " "))
	 switch args[0] {
	 case "inspect":
	 // Recreated API container: still named my_fastapi_app, but its endpoint on
	 // the stack's network points at the network that was deleted.
	 return `/my_fastapi_app|{"modstack7g0_mod-stack-egress":{"NetworkID":"OLD-GONE-NET"}}`, nil
	 case "network":
	 if args[1] == "inspect" {
	 return "modstack7g0_mod-stack-egress|live-egress\n", nil
	}
	 return "", nil
	 }
	 return "", nil
	}
	 lines := (&Executor{}).healAPIContainerAlias(context.Background(), Callbacks{}, "modstack7g0", ceSpec)

	 var mutating []string
	 for _, c := range calls {
	 if strings.HasPrefix(c, "network disconnect") || strings.HasPrefix(c, "network connect") {
	 mutating = append(mutating, c)
	}
	}
	 want := []string{
	 "network disconnect -f modstack7g0_mod-stack-egress my_fastapi_app",
	 "network connect --alias api modstack7g0_mod-stack-egress my_fastapi_app",
	}
	 if !reflect.DeepEqual(mutating, want) {
	 t.Fatalf("mutating calls %v want %v", mutating, want)
	}
	 if len(lines) != 1 || !strings.Contains(lines[0], "was stale network id on modstack7g0_mod-stack-egress; repaired") {
	 t.Fatalf("lines %v", lines)
	}
}

// A healthy API container (already aliased on the stack's live network) makes
// the heal a no-op: no mutating call at all.
func TestHealAPIContainerAlias_HealthyIsSilent(t *testing.T) {
	var calls []string
	orig := dockerCLI
	 defer func() { dockerCLI = orig }()
	 dockerCLI = func(_ context.Context, args ...string) (string, error) {
	 calls = append(calls, strings.Join(args, " "))
	 switch args[0] {
	 case "inspect":
	 return `/my_fastapi_app|{"modstack7g0_mod-stack-egress":{"NetworkID":"live-egress","Aliases":["api"]}}`, nil
	 case "network":
	 return "modstack7g0_mod-stack-egress|live-egress\n", nil
	 }
	 return "", nil
	}
	 lines := (&Executor{}).healAPIContainerAlias(context.Background(), Callbacks{}, "modstack7g0", ceSpec)
	 if len(lines) != 0 {
	 t.Fatalf("lines %v", lines)
	}
	 for _, c := range calls {
	 if strings.HasPrefix(c, "network disconnect") || strings.HasPrefix(c, "network connect") {
	 t.Fatalf("healthy API container was mutated: %v", calls)
	}
	}
}

// The heal leg on a remote worker is silent (no API container): the deploy leg
// already logged it once, the heal runs after EVERY compose up and must not
// spam.
func TestHealAPIContainerAlias_RemoteWorkerSilent(t *testing.T) {
	orig := dockerCLI
	 defer func() { dockerCLI = orig }()
	 dockerCLI = func(_ context.Context, args ...string) (string, error) {
	 if args[0] == "inspect" {
	 return "", fmt.Errorf("not found")
	}
	 return "", nil
	}
	 if lines := (&Executor{}).healAPIContainerAlias(context.Background(), Callbacks{}, "modstack7g0", ceSpec); len(lines) != 0 {
	 t.Fatalf("lines %v", lines)
	}
}

// The heal leg must not widen a forbidden posture either.
func TestHealAPIContainerAlias_PostureExclusion(t *testing.T) {
	var calls []string
	orig := dockerCLI
	 defer func() { dockerCLI = orig }()
	 dockerCLI = func(_ context.Context, args ...string) (string, error) {
	 calls = append(calls, strings.Join(args, " "))
	 if args[0] == "inspect" {
	 return `/my_fastapi_app|{}`, nil
	}
	 return "", nil
	}
	 lines := (&Executor{}).healAPIContainerAlias(context.Background(), Callbacks{}, "modstack25g0", postureSpec)
	 for _, c := range calls {
	 if strings.Contains(c, "mod-stack-isolated") {
	 t.Fatalf("posture-forbidden net touched: %v", calls)
	}
	}
	 want := []string{"network connect --alias api mod_stack-api-net my_fastapi_app"}
	 var mutating []string
	 for _, c := range calls {
	 if strings.HasPrefix(c, "network connect") {
	 mutating = append(mutating, c)
	}
	}
	 if !reflect.DeepEqual(mutating, want) {
	 t.Fatalf("connect calls %v want %v", mutating, want)
	}
	 if len(lines) != 1 || !strings.Contains(lines[0], "was missing on mod_stack-api-net; repaired") {
	 t.Fatalf("lines %v", lines)
	}
}
