package heartbeat

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/config"
)

// TestHeartbeatReleaseKeyPinsPinnedKey exercises the new heartbeat -> release
// key pin path: a test server returns the new fields and the worker calls
// onReleaseKey.
func TestHeartbeatReleaseKeyPinsPinnedKey(t *testing.T) {
	// Generate a test key.
	_, pubPEM := cutKey()
	block, _ := pem.Decode(pubPEM)
	digest := sha256.Sum256(block.Bytes)
	fp := hex.EncodeToString(digest[:])

	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// The server sends the new release key fields alongside the normal ones.
		resp := map[string]interface{}{
			"docker_registry":        "",
			"server_updating":        false,
			"drain":                  false,
			"update_available":       false,
			"latest_version":         "",
			"images_to_prepull":      []string{},
			"mesh_managers":          []string{},
			"mesh_rehome":            map[string]interface{}{},
			"mesh_site":              nil,
			"max_concurrent_tasks":   5,
			"noah":                   nil,
			"noah_mode":              "",
			"tunables":               map[string]interface{}{},
			"vault":                  nil,
			"stack_fence_lease_s":    0,
			"stack_fence_jitter_pct": 0,
			"stack_resume_projects":  []string{},
			"worker_id":              0,
			"release_pubkey_pem":     string(pubPEM),
			"release_pubkey_fp":      fp,
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(resp)
	}))
	defer ts.Close()

	var pinned bool
	var pinnedPem string
	var pinnedFP string
	h := &Heartbeat{
		cfg:    &config.Config{WorkerName: "test-worker"},
		curURL: ts.URL,
		log:    slog.New(slog.NewTextHandler(io.Discard, nil)),
	}
	h.OnReleaseKey(func(pemPEM, fpExpected string) {
		pinned = true
		pinnedPem = pemPEM
		pinnedFP = fpExpected
	})

	// Feed one heartbeat through sendAPI (the test's server URL is the API base).
	roster, _, err := h.sendAPI(context.Background(), map[string]interface{}{
		"worker_name": "test-worker",
	})
	if err != nil {
		t.Fatalf("heartbeat failed: %v", err)
	}
	_ = roster

	if !pinned {
		t.Fatal("onReleaseKey was not called")
	}
	if pinnedPem != string(pubPEM) {
		t.Fatal("onReleaseKey received wrong PEM")
	}
	if pinnedFP != fp {
		t.Fatalf("onReleaseKey received wrong fp: got %s want %s", pinnedFP, fp)
	}
}

// TestHeartbeatReleaseKeyIgnoresWrongFp ensures the worker logs and ignores
// an offer whose fp does not match the actual DER SPKI digest.
func TestHeartbeatReleaseKeyIgnoresWrongFp(t *testing.T) {
	_, pubPEM := cutKey()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		resp := map[string]interface{}{
			"max_concurrent_tasks":   5,
			"release_pubkey_pem":     string(pubPEM),
			"release_pubkey_fp":      "deadbeef", // wrong fp
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(resp)
	}))
	defer ts.Close()

	var called bool
	h := &Heartbeat{
		cfg:    &config.Config{WorkerName: "test-worker"},
		curURL: ts.URL,
		log:    slog.New(slog.NewTextHandler(io.Discard, nil)),
	}
	h.OnReleaseKey(func(_, _ string) { called = true })

	_, _, err := h.sendAPI(context.Background(), map[string]interface{}{
		"worker_name": "test-worker",
	})
	if err != nil {
		t.Fatalf("heartbeat failed: %v", err)
	}
	if called {
		t.Fatal("onReleaseKey was called for an offer whose fp does not match (must be ignored)")
	}
}

// TestHeartbeatReleaseKeyAbsentFieldsNoop verifies that absent fields
// (older manager) does not call the callback.
func TestHeartbeatReleaseKeyAbsentFieldsNoop(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		resp := map[string]interface{}{
			"max_concurrent_tasks": 5,
			// No release_pubkey_pem or release_pubkey_fp
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(resp)
	}))
	defer ts.Close()

	var called bool
	h := &Heartbeat{
		cfg:    &config.Config{WorkerName: "test-worker"},
		curURL: ts.URL,
		log:    slog.New(slog.NewTextHandler(io.Discard, nil)),
	}
	h.OnReleaseKey(func(_, _ string) { called = true })

	_, _, err := h.sendAPI(context.Background(), map[string]interface{}{
		"worker_name": "test-worker",
	})
	if err != nil {
		t.Fatalf("heartbeat failed: %v", err)
	}
	if called {
		t.Fatal("onReleaseKey called when fields absent")
	}
}

// --- helpers ---

func cutKey() (*ecdsa.PrivateKey, []byte) {
	priv, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		panic(fmt.Sprintf("genkey: %v", err))
	}
	der, err := x509.MarshalPKIXPublicKey(priv.Public())
	if err != nil {
		panic(fmt.Sprintf("marshal key: %v", err))
	}
	block := pem.EncodeToMemory(&pem.Block{Type: "PUBLIC KEY", Bytes: der})
	return priv, []byte(block)
}
