package executor

// Stack -> manager API DNS (CE's dead `http://api:80`).
//
// Every stack service is handed MOD_API_URL = http://api:80 (CORE/API/services/
// stack_identity.py internal_api_url(), the same default the node builder and
// node authoring use). `api` is a compose NETWORK ALIAS, not a container name:
// compose stamps it on the API container only for the networks that container
// already joined. A stack's own networks (stack-local, created by
// ensureExternalNetworks / pinned by stacksubnet.go) never carried it, so on a
// default Community Edition install the bare name resolves nowhere — the
// resolver suffixes it with the host's `search` domain (cpu4: api.storage.com
// -> a Cloudflare 1003) or dies with NXDOMAIN. Every stack->MOD call (the OBO
// run route, the git broker, the service-call routes) is silently inert.
//
// On PAID the posture layer (CORE/API/services/stack_egress_enforcement.py,
// manifest-denied in CE) lands `api`-posture services on mod_stack-api-net,
// which the API is already attached to with that alias — so this helper must
// stay a no-op there and must NEVER widen a posture that forbids API reach.
//
// The repair is worker-side because the API container has no docker socket in
// CE while the worker does: connect the API container to the stack's networks
// with alias `api`, best-effort and idempotent, and re-check it in the
// network self-heal so the alias survives a restart AND an API recreate.

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"sort"
	"strings"

	"gopkg.in/yaml.v3"
)

// apiNetworkAlias is the DNS name a stack service dials the manager API by —
// the host half of the injected MOD_API_URL=http://api:80.
const apiNetworkAlias = "api"

// apiContainerEnvVar is the worker setting that names the manager API
// container; apiContainerDefault is the compose `container_name` of the API
// service on both editions (open-core/overlay/docker-compose.yml, CORE/
// startup/docker-compose.yml). A distro that renames it sets the env var.
const apiContainerEnvVar = "MOD_API_CONTAINER"
const apiContainerDefault = "my_fastapi_app"

// apiPostureMode is the one egress posture that ALLOWS reaching the API
// (CORE/API/services/stack_egress_enforcement.py: none / hosts / api, plus
// stack-mesh-fabric's mesh-only). Anything else is "no posture declared",
// which is CE's default: the layer records, never enforces.
const apiPostureMode = "api"

// apiContainerName is the container this host's worker should treat as the
// manager API — only a NAME is read, nothing secret.
func apiContainerName() string {
	if v := strings.TrimSpace(os.Getenv(apiContainerEnvVar)); v != "" {
		return v
	}
	return apiContainerDefault
}

// egressModeOf reads the authored `x-mod.egress.mode` off a service mapping.
// x-mod is an extension key yaml.v3 cannot bind to a struct field, so the
// block is read off the raw mapping — same route stack_egress_enforcement.py
// takes for 'mesh-only'. "" means "no posture declared".
func egressModeOf(svc map[string]interface{}) string {
	m, ok := svc["x-mod"].(map[string]interface{})
		if !ok {
			return ""
		}
		eb, ok := m["egress"].(map[string]interface{})
		if !ok {
			return ""
		}
	s, ok := eb["mode"].(string)
		if !ok {
			return ""
		}
	return strings.TrimSpace(s)
}

// apiNetDecl is one top-level network declaration the spec makes.
type apiNetDecl struct {
	NetworkName string      `yaml:"name"`
	External    interface{} `yaml:"external"`
}

// stackAPINetworks returns the daemon-side networks of THIS stack that the
// API container may be attached to, per the compose spec:
//
// * a service with no `x-mod.egress.mode` declares nothing about API reach,
//   so its networks are included — that is CE's default (the posture layer is
//   manifest-denied there, and the injected http://api:80 is exactly what the
//   stack is expected to be able to dial).
// * a service whose posture is `api` is explicitly allowed to reach the API,
//   so its networks are included (on paid that is mod_stack-api-net, where the
//   API already lives: the attach below is then a no-op).
// * a service whose posture is `hosts`, `none` or `mesh-only` says the OPPOSITE
//   — the paid layer put it on a network the API is not on, so adding the API
//   container would widen a posture the author forbade. Its networks are left
//   out unless another service of the same stack allows reach (networks are
//   shared inside a stack, so the widest claim wins).
//
// Services with `network_mode` (host, service:ts-x, none) have no attachments
// of their own and are skipped, same as expectedStackNetworks.
func stackAPINetworks(composeYAML, project string) []string {
	var doc struct {
		Networks map[string]apiNetDecl  `yaml:"networks"`
		// x-mod is an extension key yaml.v3 cannot bind to a struct field, so
		// services carry their raw mapping and the block is read off it.
		// (see egressModeOf)
		Services map[string]interface{} `yaml:"services"`
	}
	if err := yaml.Unmarshal([]byte(composeYAML), &doc); err != nil {
		return nil
	}
	proj := composeProjectName(project)
	// resolve mirrors expectedStackNetworks: a top-level `name:` verbatim, an
	// `external` network by its key, anything else as `<project>_<key>`.
	 resolve := func(key string) string {
		if n, ok := doc.Networks[key]; ok {
			if name := strings.TrimSpace(n.NetworkName); name != "" {
				return name
			}
			// `external` is a bool in modern compose and was a mapping in older
			// schemas ({external: {name: x}}).
			 switch v := n.External.(type) {
			case nil:
			 case bool:
			 if v {
			 return key
			}
		}
		}
		return proj + "_" + key
	}

	 allow := map[string]bool{}
	 for _, svcIf := range doc.Services {
	 svc, ok := svcIf.(map[string]interface{})
	 if !ok {
	 continue
	}
	 if nm, ok := svc["network_mode"].(string); ok && strings.TrimSpace(nm) != "" {
	 continue // network_mode services have no attachments of their own
	}
	 mode := egressModeOf(svc)
	 if mode != "" && mode != apiPostureMode {
	 continue // a posture that forbids API reach contributes nothing
	}
	 var keys []string
	 if it := svc["networks"]; it != nil {
	 keys = serviceNetworkKeys(it)
	 } else {
	 keys = []string{"default"} // compose's implicit default network
	}
	 for _, k := range keys {
	 allow[resolve(k)] = true
	}
	}
	 out := make([]string, 0, len(allow))
	 for n := range allow {
	 out = append(out, n)
	}
	 sort.Strings(out)
	 return out
}

// apiContainerAttach inspects the API container ONCE and returns its exact
// container name plus its live per-network attachments.
//
// The single `docker inspect` doubles as the existence check: a REMOTE worker
// has no API container on its host, so the call fails and the caller skips.
// The name is checked because `docker inspect api` SUCCEEDS on the manager —
// `api` is a network alias there, not a container — and treating that as the
// API container would connect whatever container answered the alias.
func apiContainerAttach(ctx context.Context, container string) (name string, attached map[string]ctrNetAttach) {
	// docker inspect -f '{{.Name}}|{{json .NetworkSettings.Networks}}' <container>
	// parse "<name>|<networks json>"
	 raw, err := dockerCLI(ctx, "inspect", "-f", "{{.Name}}|{{json .NetworkSettings.Networks}}", container)
	 if err != nil {
	 return "", nil
	}
	 parts := strings.SplitN(strings.TrimSpace(raw), "|", 2)
	 if len(parts) != 2 {
	 return "", nil
	}
	 if err := json.Unmarshal([]byte(parts[1]), &attached); err != nil {
	 return "", nil
	}
	 return strings.TrimPrefix(parts[0], "/"), attached
}

// attachAPIContainer connects the manager API container to the stack's
// networks with alias `api`, right after the deploy path ensured those
// networks exist. Returns the log lines it produced (also streamed through
// cb.OnLogBatch).
//
// Strictly best-effort, exactly like ensureExternalNetworks: nothing here is
// ever returned as an error. A deploy must not fail because of DNS for a name
// the stack may never use, and a REMOTE worker legitimately has no API
// container on its host (cross-host reach belongs to the mesh work).
func (e *Executor) attachAPIContainer(ctx context.Context, cb Callbacks, project, composeYAML string) []string {
	var lines []string
	 logf := func(format string, a ...interface{}) {
	 lines = append(lines, fmt.Sprintf(format, a...))
	}
	 defer func() {
	 if cb.OnLogBatch != nil && len(lines) > 0 {
	 cb.OnLogBatch(lines)
	}
	}()

	 ctr := apiContainerName()
	 name, attached := apiContainerAttach(ctx, ctr)
	 if name == "" {
	 logf("stack->API DNS: no API container %s on this host — skipped", ctr)
	 return lines
	}
	 if name != ctr {
	 logf("stack->API DNS: %s is an alias of container %s, not the API container — skipped", ctr, name)
	 return lines
	}
	 nets := stackAPINetworks(composeYAML, project)
	 if len(nets) == 0 {
	 logf("stack->API DNS: no API-reachable network in this spec — skipped")
	 return lines
	}
	 var already []string
	 for _, net := range nets {
	 if attached[net].hasAlias(apiNetworkAlias) {
	 already = append(already, net)
	 continue
	}
	 // docker network connect --alias api <net> <ctr>
	 if out, err := dockerCLI(ctx, "network", "connect", "--alias", apiNetworkAlias, net, ctr); err != nil {
	 logf("stack->API DNS: connect of %s to %s FAILED: %v %s", ctr, net, err, strings.TrimSpace(out))
	 } else {
	 logf("stack->API DNS: attached API container %s to %s with alias %s", ctr, net, apiNetworkAlias)
	}
	}
	 if len(already) > 0 {
	 logf("stack->API DNS: API container %s already on %s (alias %s) — no change", ctr, strings.Join(already, ", "), apiNetworkAlias)
	}
	 return lines
}

// healAPIContainerAlias is the second leg: the deploy attach above is gone if
// the API container was RECREATED (a restart keeps network membership, a
// recreate does not) or if one of the stack's networks was deleted and
// recreated (stacksubnet.go's redeploy fix re-pins subnets that way) — the
// endpoint keeps the network NAME but points at a dead network ID, and Docker's
// embedded DNS on it never heard of the API container. Same symptom stacknetheal.go
// already fixes for the stack's OWN containers, so this reuses its comparison:
// staleOrMissing over the API container's live attachments, disconnect-then-
// reconnect with alias `api`. Runs after every compose up, next to
// healStackNetworks, and is best-effort like it — a heal failure is logged,
// never returned.
func (e *Executor) healAPIContainerAlias(ctx context.Context, cb Callbacks, project, composeYAML string) []string {
	var lines []string
	 logf := func(format string, a ...interface{}) {
	 lines = append(lines, fmt.Sprintf(format, a...))
	}
	 defer func() {
	 if cb.OnLogBatch != nil && len(lines) > 0 {
	 cb.OnLogBatch(lines)
	}
	}()

	 ctr := apiContainerName()
	 name, attached := apiContainerAttach(ctx, ctr)
	 if name == "" {
	 return lines // no API container on this host — nothing to heal (the deploy leg already logged it)
	}
	 if name != ctr {
	 logf("stack->API DNS: %s is an alias of container %s, not the API container — skipped", ctr, name)
	 return lines
	}
	 nets := stackAPINetworks(composeYAML, project)
	 if len(nets) == 0 {
	 return lines
	}
	 expected := []expectedAttach{}
	 for _, net := range nets {
	 expected = append(expected, expectedAttach{Network: net, Aliases: []string{apiNetworkAlias}})
	}
	 liveIDs := dockerNetworkIDs(ctx, nets)
	 stale := staleOrMissing(expected, attached, liveIDs)
	 if len(stale) == 0 {
	 return lines
	}
	 for _, m := range stale {
	 if m.WasConnected {
	 // Reconnecting without disconnecting first errors "already exists" and
	 // neither refreshes the endpoint's network ID nor adds the missing alias.
	 if out, derr := dockerCLI(ctx, "network", "disconnect", "-f", m.Network, ctr); derr != nil {
	 logf("stack->API DNS: disconnect of %s from %s FAILED: %v %s", ctr, m.Network, derr, strings.TrimSpace(out))
	 continue
	}
	}
	 if out, err := dockerCLI(ctx, "network", "connect", "--alias", apiNetworkAlias, m.Network, ctr); err != nil {
	 logf("stack->API DNS: reconnect of %s to %s FAILED: %v %s", ctr, m.Network, err, strings.TrimSpace(out))
	 } else {
	 logf("stack->API DNS: API container %s was %s on %s; repaired (reconnected with alias %s)",
	 ctr, m.Reason, m.Network, apiNetworkAlias)
	}
	}
	 return lines
}
