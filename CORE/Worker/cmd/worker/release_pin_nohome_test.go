package main

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/localui"
	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/selfupdate"
)

// Regression: with no HOME/XDG/state env (systemd service), the real
// releasePinStore must still resolve a writable dir (was "" -> mkdir '').
func TestReleasePinStoreHasDirWithoutHome(t *testing.T) {
	t.Setenv("MOD_WORKER_STATE_DIR", "")
	t.Setenv("HOME", "")
	t.Setenv("XDG_CACHE_HOME", "")
	d := localui.StateDir()
	if d == "" {
		t.Skip("no writable fallback on this host")
	}
	if got := releasePinStore().Dir; got != d || got == "" {
		t.Fatalf("pin dir %q", got)
	}
	_ = filepath.Join
	_ = os.Getenv
	_ = selfupdate.PinFileName
}
