package executor

// 12-09.IDENTITY-TOKEN-LOST-ON-REBOOT (worker half): after a reboot docker
// re-creates a stack's secrets bind source as a dir owned by ANOTHER uid
// (root), and the unprivileged worker could not chmod it, so every redeploy of
// the stack failed. The worker now moves a foreign-owned dir aside (a rename
// inside its own parent) and creates a fresh one it owns. Pure filesystem: no
// docker daemon. The only seam is the effective-uid function, so the foreign
// branch can be exercised without being root.

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/transport"
)

func withForeignEuid(t *testing.T) {
	t.Helper()
	orig := euidForOwnerCheck
	euidForOwnerCheck = func() int { return os.Geteuid() + 4242 }
	t.Cleanup(func() { euidForOwnerCheck = orig })
}

func TestForeignOwnedSecretsDirIsMovedAsideAndRecreated(t *testing.T) {
	parent := t.TempDir()
	dir := filepath.Join(parent, "modstack49g0")
	// What docker leaves after a reboot: the stack dir with an empty identity/.
	if err := os.MkdirAll(filepath.Join(dir, "identity"), 0o755); err != nil {
		t.Fatal(err)
	}
	withForeignEuid(t)

	got, _, err := writeStackSecrets(dir, []transport.StackSecretFile{
		{Name: "identity/mod_identity_token", ContentB64: b64Of("tok-new"), Mode: "0444"},
	})
	if err != nil {
		t.Fatalf("writeStackSecrets on a foreign-owned dir must succeed: %v", err)
	}
	if got != dir {
		t.Fatalf("dir = %q, want %q", got, dir)
	}
	data, err := os.ReadFile(filepath.Join(dir, "identity", "mod_identity_token"))
	if err != nil || string(data) != "tok-new" {
		t.Fatalf("token not written into the fresh dir: %v %q", err, data)
	}
	entries, _ := os.ReadDir(parent)
	aside := 0
	for _, e := range entries {
		if strings.HasPrefix(e.Name(), "modstack49g0.foreign-") {
			aside++
		}
	}
	if aside != 1 {
		t.Fatalf("expected exactly one moved-aside foreign dir, found %d", aside)
	}
}

func TestOwnSecretsDirIsLeftUntouched(t *testing.T) {
	parent := t.TempDir()
	dir := filepath.Join(parent, "modstack7g0")
	if err := os.MkdirAll(filepath.Join(dir, "identity"), 0o755); err != nil {
		t.Fatal(err)
	}
	marker := filepath.Join(dir, "keep.txt")
	if err := os.WriteFile(marker, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	// real euid: the dir is ours, so nothing is moved.
	if err := adoptForeignOwnedDir(dir); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(marker); err != nil {
		t.Fatalf("own dir was disturbed: %v", err)
	}
	entries, _ := os.ReadDir(parent)
	if len(entries) != 1 {
		t.Fatalf("no sibling should be created for an own dir, got %d entries", len(entries))
	}
}

func TestMissingSecretsDirIsANoop(t *testing.T) {
	withForeignEuid(t)
	if err := adoptForeignOwnedDir(filepath.Join(t.TempDir(), "never-created")); err != nil {
		t.Fatalf("a missing dir must be a no-op: %v", err)
	}
}
