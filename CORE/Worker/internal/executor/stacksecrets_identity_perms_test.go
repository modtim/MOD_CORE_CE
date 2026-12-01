package executor

// FIX-WORKER-IDENTITY-DIR-PERMS-1129 — the identity sub-dir is the directory the
// API binds at /run/mod-identity, so a stack service running as any user OTHER
// than the worker's euid (root on CE, 10001 on dev/paid) has to traverse it and
// read the token inside it. Prove the widened modes for the identity token ONLY,
// and that every other stack secret keeps its private 0400 file / 0700 dir mode.
// No docker daemon and no network needed: this is pure filesystem + stat.

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/transport"
)

// P1 — the identity token dir + file are world-readable (stat mode): a service
// user that is neither the owner nor in the owner's group can open them.
func TestIdentityTokenIsWorldReadableByAnotherUid(t *testing.T) {
	dir := t.TempDir()
	_, _, err := writeStackSecrets(dir, []transport.StackSecretFile{
		{Name: "identity/mod_identity_token", ContentB64: b64Of("tok-p1"), Mode: "0444"},
	})
	if err != nil {
		t.Fatalf("writeStackSecrets: %v", err)
	}
	sub := filepath.Join(dir, identitySubdir)
	di, err := os.Stat(sub)
	if err != nil {
	 t.Fatalf("stat identity sub-dir: %v", err)
	}
	if got := di.Mode().Perm(); got != 0o755 {
		t.Fatalf("P1: identity sub-dir perm = %o, want 755", got)
	}
	if di.Mode().Perm()&0o022 != 0 {
		t.Fatalf("P1: identity sub-dir must not be writable by group/other (%o)", di.Mode().Perm())
	}
	f := filepath.Join(sub, "mod_identity_token")
	fi, err := os.Stat(f)
	if err != nil {
		t.Fatalf("stat identity token: %v", err)
	}
	if got := fi.Mode().Perm(); got != 0o444 {
		t.Fatalf("P1: identity token perm = %o, want 444", got)
	}
	if !fi.Mode().IsRegular() {
	 t.Fatalf("P1: identity token is not a regular file")
	}
	// The world-read bits are exactly what a non-owner service user needs.
	if fi.Mode()&0o004 == 0 || di.Mode()&0o001 == 0 {
		t.Fatalf("P1: identity path not readable by other (dir %o, file %o)",
		 di.Mode().Perm(), fi.Mode().Perm())
	}
}

// P2 — the widening is scoped to the identity token: the PARENT per-stack
// secrets dir stays 0700 (a stack therefore mounts only its own identity dir,
// read-only, and never reaches another stack's secrets), and a normal stack
// secret keeps 0400, including when the payload gives no mode at all.
func TestOtherStackSecretsKeepPrivateModes(t *testing.T) {
	dir := t.TempDir()
	_, _, err := writeStackSecrets(dir, []transport.StackSecretFile{
		{Name: "identity/mod_identity_token", ContentB64: b64Of("tok-p2"), Mode: "0444"},
		{Name: "mod_git_token", ContentB64: b64Of("git-p2"), Mode: "0400"},
		{Name: "no_mode_given", ContentB64: b64Of("def-p2")},
	})
	if err != nil {
		t.Fatalf("writeStackSecrets: %v", err)
	}
	if got := modeAt(dir, ""); got != 0o700 {
		t.Fatalf("P2: secrets dir perm = %o, want 700 (unchanged)", got)
	}
	if got := modeAt(dir, "mod_git_token"); got != 0o400 {
		t.Fatalf("P2: other secret perm = %o, want 400", got)
	}
	if got := modeAt(dir, "no_mode_given"); got != 0o400 {
		t.Fatalf("P2: default-mode secret perm = %o, want 400", got)
	}
	if got := modeAt(dir, filepath.Join(identitySubdir, "mod_identity_token")); got != 0o444 {
		t.Fatalf("P2: identity token perm = %o, want 444", got)
	}
}

// P3 — the clamp still rules: a payload cannot smuggle a write, exec or setuid
// bit into the identity token; an over-requested mode clamps to 0444 exactly.
func TestIdentityTokenModeStillClamped(t *testing.T) {
	asks := map[string]int{"0666": 0o444, "04755": 0o444, "07777": 0o444, "4755": 0o444}
	for _, ask := range []string{"0666", "04755", "07777", "4755"} {
		one := t.TempDir()
		_, _, err := writeStackSecrets(one, []transport.StackSecretFile{
			{Name: "identity/mod_identity_token", ContentB64: b64Of("tok"), Mode: transport.StackFileMode(ask)},
		})
		if err != nil {
		 t.Fatalf("clamp write (%s): %v", ask, err)
		}
		got := modeAt(one, filepath.Join(identitySubdir, "mod_identity_token"))
		if got != asks[ask] {
			t.Errorf("clamp %q: on-disk perm = %o, want %o", ask, got, asks[ask])
		}
		fi, err := os.Stat(filepath.Join(one, identitySubdir, "mod_identity_token"))
		if err != nil {
		 t.Fatalf("stat clamped token (%s): %v", ask, err)
		}
		if fi.Mode()&(os.ModeSetuid|os.ModeSetgid|os.ModeSticky) != 0 {
		 t.Errorf("clamp %q: setid/sticky bit on disk (%v)", ask, fi.Mode())
		}
	}
}
