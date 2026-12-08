package releases

// F2 (12-04) tests: the publisher never leaves a release unsigned when a key
// appears later. Same fake object store as publish_test.go; the Vault key
// read is replaced through signingKeyLoader (no real Vault, no real creds).

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"errors"
	"os"
	"testing"
	"time"

	"log/slog"
)

const testFileBytes = "fake worker bytes" // what oneBinary writes

func newKey(t *testing.T) *ecdsa.PrivateKey {
	t.Helper()
	k, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	return k
}

func sigFor(t *testing.T, k *ecdsa.PrivateKey, data string) []byte {
	t.Helper()
	d := sha256.Sum256([]byte(data))
	der, err := ecdsa.SignASN1(rand.Reader, k, d[:])
	if err != nil {
		t.Fatal(err)
	}
	return []byte(base64.StdEncoding.EncodeToString(der))
}

// useKeys makes signingKeyLoader return, call by call, the given states
// (the last one repeats). key==nil means pending.
func useKeys(t *testing.T, keys ...*ecdsa.PrivateKey) *int {
	t.Helper()
	old := signingKeyLoader
	calls := 0
	signingKeyLoader = func(_ *slog.Logger, _ bool) (*ecdsa.PrivateKey, bool) {
		i := calls
		if i >= len(keys) {
			i = len(keys) - 1
		}
		calls++
		return keys[i], keys[i] == nil
	}
	t.Cleanup(func() { signingKeyLoader = old })
	return &calls
}

func sigName() string { return releaseObjectName("linux", "amd64") + ".sig" }

func verifies(t *testing.T, store *fakeStore, k *ecdsa.PrivateKey) bool {
	t.Helper()
	raw, ok := store.lookup(sigName())
	if !ok {
		return false
	}
	der, err := base64.StdEncoding.DecodeString(string(raw))
	if err != nil {
		return false
	}
	d := sha256.Sum256([]byte(testFileBytes))
	return ecdsa.VerifyASN1(&k.PublicKey, d[:], der)
}

func TestF2_KeyAbsent_NothingPublished(t *testing.T) {
	store, host := startFakeStore(t, map[string][]byte{manifestObjectName: manifestBytes("1.2.3")})
	pointAtFakeStore(t, host)
	useKeys(t, nil)
	_, published, err := PublishIfNewer(context.Background(), oneBinary(t), "1.2.4", newTestLogger())
	if !errors.Is(err, ErrSigningKeyPending) || published {
		t.Fatalf("want ErrSigningKeyPending and no publish, got published=%v err=%v", published, err)
	}
	if store.putCount() != 0 {
		t.Fatalf("nothing may be uploaded while the key is pending; hits=%s", store.hitsText())
	}
	if m, _ := store.lookup(manifestObjectName); string(m) != string(manifestBytes("1.2.3")) {
		t.Fatalf("manifest changed: %s", m)
	}
}

func TestF2_KeyAppears_RetryPublishesWithSigs(t *testing.T) {
	store, host := startFakeStore(t, nil) // fresh install: no manifest at all
	pointAtFakeStore(t, host)
	key := newKey(t)
	// call 1 (first publish) pending, call 2 (retry) has the key
	useKeys(t, nil, key)
	bins := oneBinary(t)
	if _, _, err := PublishIfNewer(context.Background(), bins, "1.1.4", newTestLogger()); !errors.Is(err, ErrSigningKeyPending) {
		t.Fatalf("first attempt: %v", err)
	}
	oldWait := retryWait
	waits := 0
	retryWait = func(_ context.Context, _ time.Duration) bool { waits++; return true }
	t.Cleanup(func() { retryWait = oldWait })
	v, published, err := RetryPublishUntilSigned(context.Background(), bins, "1.1.4", newTestLogger())
	if err != nil || !published || v != "1.1.4" {
		t.Fatalf("retry: v=%s published=%v err=%v", v, published, err)
	}
	if !verifies(t, store, key) {
		t.Fatal("published release has no valid .sig for the new key")
	}
	if m, ok := store.lookup(manifestObjectName); !ok || len(m) == 0 {
		t.Fatal("manifest missing after retry publish")
	}
	if waits != 1 {
		t.Fatalf("expected one wait before the retry, got %d", waits)
	}
}

func TestF2_RetryKeepsWaitingWhilePending_ThenCtxEnds(t *testing.T) {
	_, host := startFakeStore(t, nil)
	pointAtFakeStore(t, host)
	calls := useKeys(t, nil)
	ctx, cancel := context.WithCancel(context.Background())
	oldWait := retryWait
	n := 0
	retryWait = func(c context.Context, _ time.Duration) bool {
		n++
		if n > 3 {
			cancel()
			return false
		}
		return true
	}
	t.Cleanup(func() { retryWait = oldWait })
	_, published, err := RetryPublishUntilSigned(ctx, oneBinary(t), "1.1.4", newTestLogger())
	if published || !errors.Is(err, context.Canceled) {
		t.Fatalf("want context.Canceled, got published=%v err=%v", published, err)
	}
	if *calls != 3 {
		t.Fatalf("expected 3 attempts before cancel, got %d", *calls)
	}
}

func TestF2_RetryScheduleIsBounded(t *testing.T) {
	if retryDelay(0) != 30*time.Second || retryDelay(19) != 30*time.Second {
		t.Fatal("first 10 minutes must retry every 30 s")
	}
	if retryDelay(20) != 5*time.Minute || retryDelay(500) != 5*time.Minute {
		t.Fatal("after 10 minutes retry every 5 minutes")
	}
}

func TestF2_CurrentManifest_SigMissing_IsResigned(t *testing.T) {
	store, host := startFakeStore(t, map[string][]byte{manifestObjectName: manifestBytes("1.1.4")})
	pointAtFakeStore(t, host)
	key := newKey(t)
	useKeys(t, key)
	_, published, err := PublishIfNewer(context.Background(), oneBinary(t), "1.1.4", newTestLogger())
	if err != nil || !published {
		t.Fatalf("current-but-unsigned must re-sign: published=%v err=%v", published, err)
	}
	if !verifies(t, store, key) {
		t.Fatal(".sig not written / not valid after re-sign")
	}
}

func TestF2_CurrentManifest_SigValid_IsSkipped(t *testing.T) {
	key := newKey(t)
	store, host := startFakeStore(t, map[string][]byte{
		manifestObjectName: manifestBytes("1.1.4"),
		sigName():          sigFor(t, key, testFileBytes),
	})
	pointAtFakeStore(t, host)
	useKeys(t, key)
	_, published, err := PublishIfNewer(context.Background(), oneBinary(t), "1.1.4", newTestLogger())
	if err != nil || published {
		t.Fatalf("valid sigs must skip: published=%v err=%v", published, err)
	}
	if store.putCount() != 0 {
		t.Fatalf("skip wrote objects: %s", store.hitsText())
	}
}

func TestF2_CurrentManifest_SigFromOldKey_IsResigned(t *testing.T) {
	oldKey, newK := newKey(t), newKey(t)
	store, host := startFakeStore(t, map[string][]byte{
		manifestObjectName: manifestBytes("1.1.4"),
		sigName():          sigFor(t, oldKey, testFileBytes),
	})
	pointAtFakeStore(t, host)
	useKeys(t, newK)
	_, published, err := PublishIfNewer(context.Background(), oneBinary(t), "1.1.4", newTestLogger())
	if err != nil || !published {
		t.Fatalf("stale sig must re-sign: published=%v err=%v", published, err)
	}
	if !verifies(t, store, newK) {
		t.Fatal("sig does not verify against the current key after re-sign")
	}
}

func TestF2_CurrentManifest_SigMissing_KeyPending_Retries(t *testing.T) {
	store, host := startFakeStore(t, map[string][]byte{manifestObjectName: manifestBytes("1.1.4")})
	pointAtFakeStore(t, host)
	useKeys(t, nil)
	_, published, err := PublishIfNewer(context.Background(), oneBinary(t), "1.1.4", newTestLogger())
	if !errors.Is(err, ErrSigningKeyPending) || published {
		t.Fatalf("want pending, got published=%v err=%v", published, err)
	}
	if store.putCount() != 0 {
		t.Fatal("must not write while pending")
	}
}

func TestF2_CurrentManifest_SigPresent_KeyPending_Skips(t *testing.T) {
	_, host := startFakeStore(t, map[string][]byte{
		manifestObjectName: manifestBytes("1.1.4"),
		sigName():          []byte("c2ln"),
	})
	pointAtFakeStore(t, host)
	useKeys(t, nil)
	_, published, err := PublishIfNewer(context.Background(), oneBinary(t), "1.1.4", newTestLogger())
	if err != nil || published {
		t.Fatalf("sig present + no key to verify with: skip; published=%v err=%v", published, err)
	}
}

func TestF2_VaultNotConfigured_KeepsUnsignedBehaviour(t *testing.T) {
	t.Setenv("VAULT_ADDR", "")
	if k, pending := loadSigningKey(newTestLogger(), false); k != nil || pending {
		t.Fatalf("VAULT_ADDR unset: want (nil,false), got (%v,%v)", k, pending)
	}
	_ = os.Getenv // keep import used if edited
}
