package main

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/pem"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"

	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/selfupdate"
)

// SIGN-A6: verifyDownloadSignature trusts the pinned key (from a manager
// heartbeat) plus the compiled key, and fails closed when neither exists.

func a6Key(t *testing.T) (*ecdsa.PrivateKey, string) {
	t.Helper()
	priv, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	der, err := x509.MarshalPKIXPublicKey(priv.Public())
	if err != nil {
		t.Fatal(err)
	}
	return priv, string(pem.EncodeToMemory(&pem.Block{Type: "PUBLIC KEY", Bytes: der}))
}

func a6Sign(t *testing.T, priv *ecdsa.PrivateKey, b []byte) string {
	t.Helper()
	d := sha256.Sum256(b)
	sig, err := ecdsa.SignASN1(rand.Reader, priv, d[:])
	if err != nil {
		t.Fatal(err)
	}
	return base64.StdEncoding.EncodeToString(sig)
}

// a6Setup points the pin store at a temp dir, blanks the compiled key, and
// serves the artefact's .sig (sig == "" -> 404, i.e. unsigned).
func a6Setup(t *testing.T, artifact []byte, sig string) (url, path string) {
	t.Helper()
	dir := t.TempDir()
	old := releasePinStore
	releasePinStore = func() selfupdate.PinStore { return selfupdate.PinStore{Dir: dir} }
	oldKey := selfupdate.ReleasePubKeyPEM
	selfupdate.ReleasePubKeyPEM = ""
	t.Cleanup(func() { releasePinStore = old; selfupdate.ReleasePubKeyPEM = oldKey })

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasSuffix(r.URL.Path, ".sig") && sig != "" {
			_, _ = w.Write([]byte(sig))
			return
		}
		http.NotFound(w, r)
	}))
	t.Cleanup(srv.Close)
	path = t.TempDir() + "/mod-worker-update"
	if err := os.WriteFile(path, artifact, 0755); err != nil {
		t.Fatal(err)
	}
	return srv.URL + "/mod-worker", path
}

func a6Log() *slog.Logger { return slog.New(slog.NewTextHandler(io.Discard, nil)) }

func TestVerifyDownloadSignature_PinnedKeyAcceptsSignedBinary(t *testing.T) {
	priv, pubPEM := a6Key(t)
	bin := []byte("signed worker binary")
	url, path := a6Setup(t, bin, a6Sign(t, priv, bin))
	if changed, err := releasePinStore().Offer(pubPEM, nil); err != nil || !changed {
		t.Fatalf("pin: changed=%v err=%v", changed, err)
	}
	if err := verifyDownloadSignature(url, path, http.DefaultClient, "tok", a6Log()); err != nil {
		t.Fatalf("pinned-key-signed binary refused: %v", err)
	}
}

func TestVerifyDownloadSignature_UnsignedRefused(t *testing.T) {
	_, pubPEM := a6Key(t)
	bin := []byte("unsigned worker binary")
	url, path := a6Setup(t, bin, "")
	if _, err := releasePinStore().Offer(pubPEM, nil); err != nil {
		t.Fatal(err)
	}
	if err := verifyDownloadSignature(url, path, http.DefaultClient, "tok", a6Log()); err == nil {
		t.Fatal("unsigned binary accepted")
	}
}

func TestVerifyDownloadSignature_BadSignatureRefused(t *testing.T) {
	_, pubPEM := a6Key(t)
	other, _ := a6Key(t)
	bin := []byte("worker binary signed by the wrong key")
	url, path := a6Setup(t, bin, a6Sign(t, other, bin))
	if _, err := releasePinStore().Offer(pubPEM, nil); err != nil {
		t.Fatal(err)
	}
	if err := verifyDownloadSignature(url, path, http.DefaultClient, "tok", a6Log()); err == nil {
		t.Fatal("binary signed by a non-pinned key accepted")
	}
}

func TestVerifyDownloadSignature_NoKeysRefused(t *testing.T) {
	priv, _ := a6Key(t)
	bin := []byte("signed but nothing to verify against")
	url, path := a6Setup(t, bin, a6Sign(t, priv, bin))
	if err := verifyDownloadSignature(url, path, http.DefaultClient, "tok", a6Log()); err == nil {
		t.Fatal("accepted with no pinned and no compiled key")
	}
}

func TestOnReleaseKeyOffer_FirstKeyPinnedDifferentKeyRefused(t *testing.T) {
	dir := t.TempDir()
	old := releasePinStore
	releasePinStore = func() selfupdate.PinStore { return selfupdate.PinStore{Dir: dir} }
	t.Cleanup(func() { releasePinStore = old })
	_, a := a6Key(t)
	_, b := a6Key(t)
	onReleaseKeyOffer(a6Log(), a, "fp-a")
	onReleaseKeyOffer(a6Log(), b, "fp-b") // no rotation signature: refused
	got, ok := releasePinStore().Load()
	if !ok || strings.TrimSpace(got) != strings.TrimSpace(a) {
		t.Fatal("pin must stay on the first key when a different key arrives without a rotation signature")
	}
}
