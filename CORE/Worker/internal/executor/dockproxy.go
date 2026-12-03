package executor

import (
	"os"
	"path/filepath"
	"sync"

	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/transport"
	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/sockproxy"
)

// dockerProxyModeTunableKey is the platform_settings registry key for
// the Docker socket proxy mode (owner decision Q20: our own Go Docker
// socket proxy that inspects request bodies). Must match
// CORE/API/services/platform_settings.py's register() call and
// worker_management.py's _WORKER_TUNABLE_KEYS mapping.
const dockerProxyModeTunableKey = "worker.docker_proxy_mode"

// dockerSocketBind resolves the bind string a task container gets for
// its Docker socket:
//
//   - tunable off (default) -> the raw daemon socket, exactly as before,
//     wherever this box keeps it (Linux /var/run/docker.sock, macOS
//     ~/.docker/run/docker.sock, OrbStack/Colima paths — see
//     sockproxy.ResolveDockerSocket);
//   - report/enforce        -> the proxy socket, started once per
//     process and reused by every subsequent task;
//   - report/enforce but the proxy failed to start -> ok=false, no
//     bind at all. Failing closed (no socket) rather than silently
//     falling back to the raw one: an operator who explicitly armed
//     the proxy must not get raw-socket escalation behind their back.
//
// Whatever socket is mounted always lands on
// sockproxy.DockerSocketDefault inside the task container, so the
// docker CLI needs no --socket-url flag.
// APP-HANDOFF-RUNTIME-113 [V:1.1.3] — the app-authored node's socket.
//
// An APP-AUTHORED node (the API stamped MOD_APP_AUTHORED_NODE into container_env
// — a platform-reserved key a tenant cannot forge) NEVER gets the raw daemon
// socket, whatever worker.docker_proxy_mode says: its bind is the policy proxy
// in ENFORCE mode, so privileged=true / host-network / host-bind / cap-add
// requests from customer-authored code answer 403 instead of reaching the
// daemon. That is the "socket proxy enforce" half of the app hand-off profile;
// the fleet default stays off (policy.go) so platform and ordinary tenant
// nodes are byte-identical to today.
//
// The app proxy is a SEPARATE instance from the fleet's e.dockProxy on purpose:
// reusing one instance would let an app node's enforce proxy silently change
// what socket a LATER platform node is mounted with (or let a fleet "report"
// proxy under-mount an app node). Two instances, two verdicts, neither leaks
// into the other. Fail-closed as always: if the app proxy cannot start, an
// app node gets NO socket at all — never a raw-socket fallback.
var (
	appProxyMu     sync.Mutex
	appProxyServer *sockproxy.Server
)

// sockProxyModeFor is the pure socket-proxy decision: which proxy mode THIS
// task's container gets, given the fleet-wide tunable value. An app-authored
// node is ALWAYS "enforce" (never "off", never "report"); every other node
// takes the fleet value verbatim. Split out so the branch is unit-testable
// without a docker daemon, and read by the fleet path below so the log line
// and the mount can never disagree.
func sockProxyModeFor(payload transport.TaskPayload, fleet sockproxy.Mode) sockproxy.Mode {
	if appAuthored(payload) {
		return sockproxy.ModeEnforce
	}
	return fleet
}

// dockerSocketBindFor is the payload-aware socket decision the executor calls.
func (e *Executor) dockerSocketBindFor(payload transport.TaskPayload) (bind string, ok bool) {
	if appAuthored(payload) {
		return e.appNodeSocketBind()
	}
	return e.dockerSocketBind()
}

// appNodeSocketBind mounts the ENFORCE-mode policy proxy for an app-authored
// node, even while worker.docker_proxy_mode is off.
func (e *Executor) appNodeSocketBind() (bind string, ok bool) {
	appProxyMu.Lock()
	defer appProxyMu.Unlock()
	if appProxyServer != nil {
		return appProxyServer.ListenPath() + ":" + sockproxy.DockerSocketDefault, true
	}
	daemon := sockproxy.DockerSocket(e.log)
	if daemon == "" {
		// No daemon socket on this box at all — same as off.
		return "", false
	}
	dir, err := os.MkdirTemp("", "mod-appsockproxy-")
	if err != nil {
		e.log.Warn("app-node docker socket proxy: temp dir failed", "err", err)
		return "", false
	}
	lp := filepath.Join(dir, "docker.sock")
	s := sockproxy.New(lp, daemon, sockproxy.ModeEnforce, sockproxy.DefaultPolicy(),
		e.log.With("component", "docker_socket_proxy", "app_node", "enforce"))
	if err := s.Start(); err != nil {
		os.RemoveAll(dir)
		e.log.Error("app-node docker socket proxy failed to start; mounting no docker socket",
			"err", err)
		return "", false
	}
	appProxyServer = s
	e.log.Info("app-node docker socket proxy started",
		"mode", string(sockproxy.ModeEnforce), "socket", lp)
	return lp + ":" + sockproxy.DockerSocketDefault, true
}

// dockerSocketBind is the FLEET decision: the raw daemon socket while
// worker.docker_proxy_mode is off (today's default, byte-identical), the
// policy proxy in the tunable's mode otherwise, and NO socket at all if the
// proxy fails to start (fail closed, never a raw-socket fallback).
func (e *Executor) dockerSocketBind() (bind string, ok bool) {
	daemon := sockproxy.DockerSocket(e.log)
	if daemon == "" {
		// No daemon socket on this box at all — same as off.
		return "", false
	}
	mode := sockproxy.Mode(sockproxy.ModeOff)
	if e.tunables != nil {
		mode = sockproxy.Mode(e.tunables.String(
			dockerProxyModeTunableKey, "",
			string(sockproxy.ModeOff),
			string(sockproxy.ModeOff), string(sockproxy.ModeReport), string(sockproxy.ModeEnforce)))
	}
	if mode == sockproxy.ModeOff {
		return daemon + ":" + sockproxy.DockerSocketDefault, true
	}
	e.dockProxyMu.Lock()
	defer e.dockProxyMu.Unlock()
	if e.dockProxy != nil {
		return e.dockProxy.ListenPath() + ":" + sockproxy.DockerSocketDefault, true
	}
	dir, err := os.MkdirTemp("", "mod-sockproxy-")
	if err != nil {
		e.log.Warn("docker socket proxy: temp dir failed", "err", err)
		return "", false
	}
	// The proxy's own listen socket must sit on a path the sockproxy
	// policy will not deny as a tenant bind; the temp dir is fine.
	// The policy's denied-prefix list still names the Linux default,
	// which is where every mount lands, so tenant binds stay blocked
	// regardless of where the host daemon socket lives.
	lp := filepath.Join(dir, "docker.sock")
	s := sockproxy.New(lp, daemon, mode, sockproxy.DefaultPolicy(),
		e.log.With("component", "docker_socket_proxy"))
	if err := s.Start(); err != nil {
		os.RemoveAll(dir)
		e.log.Error("docker socket proxy failed to start; mounting no docker socket",
			"mode", string(mode), "err", err)
		return "", false
	}
	e.dockProxy = s
	e.log.Info("docker socket proxy started", "mode", string(mode), "socket", lp)
	return lp + ":" + sockproxy.DockerSocketDefault, true
}
