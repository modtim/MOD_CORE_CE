package localui

import (
	"os"
	"path/filepath"
	"testing"
)

func TestStateDirFallsBackWhenNoHomeNoCache(t *testing.T) {
	t.Setenv(stateDirEnv, "")
	t.Setenv("HOME", "")
	t.Setenv("XDG_CACHE_HOME", "")
	tmp := t.TempDir()
	old := stateDirFallbacks
	defer func() { stateDirFallbacks = old }()
	want := filepath.Join(tmp, "lib", "mod-worker")
	stateDirFallbacks = []string{want}
	got := StateDir()
	if got != want {
		t.Fatalf("StateDir() = %q, want fallback %q (empty dir made the pin store fail with mkdir '')", got, want)
	}
	fi, err := os.Stat(want)
	if err != nil || fi.Mode().Perm() != 0700 {
		t.Fatalf("fallback dir not created 0700: %v %v", err, fi)
	}
}

func TestStateDirSecondFallbackWhenFirstUnwritable(t *testing.T) {
	t.Setenv(stateDirEnv, "")
	t.Setenv("HOME", "")
	t.Setenv("XDG_CACHE_HOME", "")
	tmp := t.TempDir()
	blocker := filepath.Join(tmp, "file")
	if err := os.WriteFile(blocker, []byte("x"), 0600); err != nil {
		t.Fatal(err)
	}
	old := stateDirFallbacks
	defer func() { stateDirFallbacks = old }()
	second := filepath.Join(tmp, "var-tmp", "mod-worker")
	stateDirFallbacks = []string{filepath.Join(blocker, "sub"), second}
	if got := StateDir(); got != second {
		t.Fatalf("StateDir() = %q, want %q", got, second)
	}
}

func TestStateDirEnvWins(t *testing.T) {
	t.Setenv(stateDirEnv, "/x/y")
	if got := StateDir(); got != "/x/y" {
		t.Fatalf("got %q", got)
	}
}
