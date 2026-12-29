package localui

import (
	"os"
	"path/filepath"
	"strconv"
	"strings"
)

// PortEnv is the environment variable that selects the local UI's listen
// port. Unset falls back to DefaultPort; "0" disables the UI entirely (the
// caller — cmd/worker's hook — must check for 0 itself and skip starting
// the server; this package does not treat 0 specially, so tests can still
// ask for an OS-assigned ephemeral port via Config.Port = 0 directly).
const PortEnv = "MOD_WORKER_LOCAL_UI_PORT"

// DefaultPort is used when PortEnv is unset.
const DefaultPort = 47821

// PortFromEnv resolves the configured local UI port: PortEnv unset ->
// DefaultPort; "0" -> 0 (disabled, caller's responsibility to skip Start);
// anything else parsed as a non-negative int, falling back to DefaultPort on
// a malformed value.
func PortFromEnv() int {
	raw := strings.TrimSpace(os.Getenv(PortEnv))
	if raw == "" {
		return DefaultPort
	}
	n, err := strconv.Atoi(raw)
	if err != nil || n < 0 {
		return DefaultPort
	}
	return n
}

// stateDirEnv mirrors internal/executor's imageGC stateDirEnv and
// internal/availability/history.go's historyStateDirEnv — duplicated here
// (rather than imported) to keep this package dependency-free of those
// implementation details, matching the existing convention in this repo.
const stateDirEnv = "MOD_WORKER_STATE_DIR"

// StateDir resolves the worker's local state directory, the same way the
// image-GC LRU cache and NOAH availability history do: stateDirEnv if set,
// else os.UserCacheDir()/mod-worker. Returns "" if neither is available
// (token persistence is then skipped — see Server.New).
func StateDir() string {
	dir := os.Getenv(stateDirEnv)
	if dir != "" {
		return dir
	}
	// Candidate order: the per-user cache dir, then the system fallbacks.
	// EVERY candidate must actually be writable: a containerized worker runs
	// as a non-root user whose HOME (/var/lib/mod-worker) is root-owned, so
	// os.UserCacheDir() succeeds (HOME/.cache) but mkdir of it fails with
	// permission denied, and the release-key pin then failed every 15 s
	// heartbeat (12-08.WORKER-CONTAINER-PIN-STORE-PERMISSION). Returning the
	// first candidate that merely EXISTS as a string is not enough; take the
	// first one a file can be created in.
	var cands []string
	if home, err := os.UserCacheDir(); err == nil && home != "" {
		cands = append(cands, filepath.Join(home, "mod-worker"))
	}
	// A systemd-installed worker often has no HOME and no XDG_CACHE_HOME, so
	// UserCacheDir fails; fall back to a system location that exists for
	// services: /var/lib/mod-worker, else /var/tmp/mod-worker (survives
	// reboot on most hosts).
	cands = append(cands, stateDirFallbacks...)
	for _, d := range cands {
		if writableDir(d) {
			return d
		}
	}
	return ""
}

// writableDir creates d (0700) if needed and proves a file can be created in
// it. MkdirAll alone is not proof: an existing root-owned directory makes
// MkdirAll succeed while every later write fails.
func writableDir(d string) bool {
	if err := os.MkdirAll(d, 0700); err != nil {
		return false
	}
	f, err := os.CreateTemp(d, ".writable-*")
	if err != nil {
		return false
	}
	name := f.Name()
	f.Close()
	os.Remove(name)
	return true
}

// stateDirFallbacks is the ordered last-resort list; a var so tests can
// point it at temp dirs.
var stateDirFallbacks = []string{"/var/lib/mod-worker", "/var/tmp/mod-worker"}
