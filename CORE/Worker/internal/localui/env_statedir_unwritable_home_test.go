package localui

import (
	"os"
	"path/filepath"
	"testing"
)

// 12-08.WORKER-CONTAINER-PIN-STORE-PERMISSION: the containerized worker's
// HOME (/var/lib/mod-worker) is not writable by the non-root worker user, so
// UserCacheDir() = HOME/.cache succeeded but mkdir of it failed and the
// release-key pin failed every heartbeat. StateDir must skip a candidate it
// cannot write to and use the next one. Real directories, real permissions
// (a read-only dir is the stand-in for the root-owned HOME; ENOTDIR for the
// case where the process is root and permission bits do not apply).
func TestStateDirSkipsUnwritableCacheDir(t *testing.T) {
	tmp := t.TempDir()
	// HOME whose cache dir cannot be created: HOME/.cache is a regular file.
	home := filepath.Join(tmp, "home")
	if err := os.MkdirAll(home, 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(home, ".cache"), []byte("x"), 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv(stateDirEnv, "")
	t.Setenv("HOME", home)
	t.Setenv("XDG_CACHE_HOME", "")
	old := stateDirFallbacks
	defer func() { stateDirFallbacks = old }()
	good := filepath.Join(tmp, "var-lib", "mod-worker")
	stateDirFallbacks = []string{good}
	got := StateDir()
	if got != good {
		t.Fatalf("StateDir() = %q, want the writable fallback %q (cache dir under an unwritable HOME must be skipped)", got, good)
	}
	// The directory must really accept a pin file.
	if err := os.WriteFile(filepath.Join(got, "release_key.pin"), []byte("pin"), 0600); err != nil {
		t.Fatalf("returned dir is not writable: %v", err)
	}
}

// A fallback that exists but is read-only (root-owned dir for a non-root
// user) must also be skipped; skipped when the test runs as root because
// permission bits do not bind root.
func TestStateDirSkipsExistingReadOnlyFallback(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("permission bits do not apply to root")
	}
	tmp := t.TempDir()
	ro := filepath.Join(tmp, "ro")
	if err := os.MkdirAll(ro, 0500); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(ro, 0700)
	t.Setenv(stateDirEnv, "")
	t.Setenv("HOME", "")
	t.Setenv("XDG_CACHE_HOME", "")
	old := stateDirFallbacks
	defer func() { stateDirFallbacks = old }()
	next := filepath.Join(tmp, "var-tmp", "mod-worker")
	stateDirFallbacks = []string{ro, next}
	if got := StateDir(); got != next {
		t.Fatalf("StateDir() = %q, want %q (an existing read-only dir is not usable)", got, next)
	}
}

// Nothing writable anywhere -> "" (callers already treat "" as skip).
func TestStateDirEmptyWhenNothingWritable(t *testing.T) {
	tmp := t.TempDir()
	blocker := filepath.Join(tmp, "f")
	if err := os.WriteFile(blocker, []byte("x"), 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv(stateDirEnv, "")
	t.Setenv("HOME", "")
	t.Setenv("XDG_CACHE_HOME", "")
	old := stateDirFallbacks
	defer func() { stateDirFallbacks = old }()
	stateDirFallbacks = []string{filepath.Join(blocker, "a")}
	if got := StateDir(); got != "" {
		t.Fatalf("StateDir() = %q, want empty", got)
	}
}
