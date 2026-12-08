package selfupdate

// The pin rule decides WHICH key the worker will ever trust, so it gets
// attacked the same way verify_test.go attacks the verifier: an unrelated
// key offered as if it were "the new release key", a rotation signature from
// the wrong key, garbage offered as a key, and the "no pin yet" bootstrap.
// cutKey/signLikeCosign from verify_test.go are reused (same package): the
// tests speak the release pipeline's language.

import (
    "crypto/ecdsa"
    "os"
    "strings"
    "testing"
)

// samePEM compares two PEM texts the way PinStore does: surrounding whitespace
// is not part of a key (the store trims on write and on read).
func samePEM(a, b []byte) bool {
    return strings.TrimSpace(string(a)) == strings.TrimSpace(string(b))
}

// signPEM is the rotation ceremony: the OLD key signs the NEW key's PEM
// BYTES exactly the way cosign signs an artefact (base64 DER over SHA-256
// of the bytes). The rotation signature is over the key material itself.
func signPEM(priv *ecdsa.PrivateKey, pubPEM []byte) []byte {
    return signLikeCosign(priv, pubPEM)
}

// keyPEMString is the PEM text form PinStore stores and compares.
func keyPEMString(pubPEM []byte) string {
    return string(pubPEM)
}

func TestPin_FirstOfferPinsTheKey(t *testing.T) {
    _, pubPEM := cutKey()
    store := PinStore{Dir: t.TempDir()}

    changed, err := store.Offer(keyPEMString(pubPEM), nil)
    if err != nil {
        t.Fatalf("first offer refused: %v", err)
    }
    if !changed {
        t.Fatal("first offer reported no change")
    }

    pinned, ok := store.Load()
    if !ok {
        t.Fatal("no pin after the first offer")
    }
    if !samePEM(pubPEM, []byte(pinned)) {
        t.Errorf("pinned key is not the offered key")
    }

    // The pin file must be owner-only: it is a signing key on a shared box.
    st, err := os.Stat(store.Path())
    if err != nil {
        t.Fatalf("stat pin file: %v", err)
    }
    if st.Mode()&0777 != 0600 {
        t.Errorf("pin file mode is %o, want 600", st.Mode()&0777)
    }
}

func TestPin_SameKeyOfferIsANoOp(t *testing.T) {
    _, pubPEM := cutKey()
    store := PinStore{Dir: t.TempDir()}
    if _, err := store.Offer(keyPEMString(pubPEM), nil); err != nil {
        t.Fatalf("first offer: %v", err)
    }

    changed, err := store.Offer(keyPEMString(pubPEM), nil)
    if err != nil {
        t.Fatalf("repeat offer of the same key refused: %v", err)
    }
    if changed {
        t.Fatal("repeat offer of the same key changed the store")
    }
}

// The heart of the design: a different key offered WITHOUT a rotation
// signature — or with one the pinned key did not make — is refused, and the
// old pin survives untouched. This is the hijacked-bucket shape: the channel
// serves "the new release key" and the worker must not blink.
func TestPin_DifferentKeyWithoutValidRotationRefused(t *testing.T) {
    _, oldPEM := cutKey()
    _, newPEM := cutKey()
    attacker, _ := cutKey() // someone else's private half, the forger
    store := PinStore{Dir: t.TempDir()}
    if _, err := store.Offer(keyPEMString(oldPEM), nil); err != nil {
        t.Fatalf("first offer: %v", err)
    }

    for _, sig := range [][]byte{nil, []byte(""), []byte("not base64!!!"),
        signPEM(attacker, newPEM)} {
        changed, err := store.Offer(keyPEMString(newPEM), sig)
        if err == nil {
            t.Fatalf("an unsigned/wrongly-signed rotation was accepted")
        }
        if err != ErrPinMismatch {
            t.Errorf("refusal was %v, want ErrPinMismatch", err)
        }
        if changed {
            t.Fatal("a refused rotation changed the store")
        }
    }

    pinned, ok := store.Load()
    if !ok || !samePEM(oldPEM, []byte(pinned)) {
        t.Fatal("the old pin did not survive a refused rotation")
    }
}

// A rotation the pinned key actually signed is accepted, and the NEW key
// becomes the pin — rotation is a ceremony, not a freeze.
func TestPin_ValidRotationAccepted(t *testing.T) {
    oldPriv, oldPEM := cutKey()
    _, newPEM := cutKey()
    store := PinStore{Dir: t.TempDir()}
    if _, err := store.Offer(keyPEMString(oldPEM), nil); err != nil {
        t.Fatalf("first offer: %v", err)
    }

    changed, err := store.Offer(keyPEMString(newPEM), signPEM(oldPriv, newPEM))
    if err != nil {
        t.Fatalf("a signed rotation was refused: %v", err)
    }
    if !changed {
        t.Fatal("a signed rotation did not change the store")
    }
    pinned, ok := store.Load()
    if !ok || !samePEM(newPEM, []byte(pinned)) {
        t.Fatal("the pin is not the rotated key")
    }

    // And the chain moves: the RETIRED key can no longer authorise a further
    // rotation — only the key pinned NOW can.
    _, thirdPEM := cutKey()
    if _, err := store.Offer(keyPEMString(thirdPEM), signPEM(oldPriv, thirdPEM)); err == nil {
        t.Fatal("the retired key still authorises rotations")
    }
}

// A malformed PEM, a placeholder, and a non-P-256 key must never become a
// pin: the store would then hold something VerifyArtifact refuses anyway,
// and a corrupt pin must not wedge the update path.
func TestPin_RejectsMalformedAndWrongCurveKeys(t *testing.T) {
    store := PinStore{Dir: t.TempDir()}

    for _, bad := range []string{"", "not a key at all",
        "-----BEGIN PUBLIC KEY-----\nGARBAGE\n-----END PUBLIC KEY-----"} {
        if _, err := store.Offer(bad, nil); err == nil {
            t.Fatalf("malformed key %q was pinned", bad)
        }
    }
    if _, ok := store.Load(); ok {
        t.Fatal("a refused offer left a pin behind")
    }

    // P-384: a real ECDSA public key on the WRONG curve (the PEM below is an
    // `openssl ecparam -name secp384r1` public half). parsePublicKey rejects
    // it (BitSize != 256), so it must never become a pin.
    wrongCurvePEM := P384PUBLICPEM
    if _, err := store.Offer(wrongCurvePEM, nil); err == nil {
        t.Fatal("a P-384 key was pinned")
    }
    if _, ok := store.Load(); ok {
        t.Fatal("the wrong-curve offer left a pin behind")
    }
}

// P384PUBLICPEM is a real ECDSA public key on the wrong curve (secp384r1),
// generated with `openssl ecparam -name secp384r1 | openssl ec -pubout`. Go's
// x509 parser reads it as an ECDSA key on a 384-bit curve, so the ONLY thing
// that refuses it is the pin gate's P-256 check — exactly the release-pipeline
// mistake the check exists for.
const P384PUBLICPEM = "-----BEGIN PUBLIC KEY-----\n" +
    "MHYwEAYHKoZIzj0CAQYFK4EEACIDYgAE4ptaCs7QlmGfi35m4o5feQh8ulI1ia5J\n" +
    "fRsTlCniMO/6MzCvTWqtj21yDy9nMQtUUQGmXb4HX/oO7ILkejUNcmY8Ba2LazMt\n" +
    "F0PTuIdd6rIRVUf+9Z7CtJD7fLOU287C\n" +
    "-----END PUBLIC KEY-----"

// Load on a store that was never written (or holds junk) reads as "no pin",
// not an error: an absent pin store is the normal state of a fresh install.
func TestPin_LoadOnMissingOrCorruptStoreIsNoPin(t *testing.T) {
    store := PinStore{Dir: t.TempDir()}
    if _, ok := store.Load(); ok {
        t.Fatal("an empty store reported a pin")
    }
    if err := os.WriteFile(store.Path(), []byte("junk not a pem"), 0600); err != nil {
        t.Fatalf("plant junk: %v", err)
    }
    if _, ok := store.Load(); ok {
        t.Fatal("a corrupt pin file reported a pin")
    }
    // And the corrupt file does not block pinning a real key over it.
    _, pubPEM := cutKey()
    if _, err := store.Offer(keyPEMString(pubPEM), nil); err != nil {
        t.Fatalf("offer over a corrupt pin refused: %v", err)
    }
}

// TestTrustedKeys_OrderAndEmptiness covers key.go's TrustedKeys: pinned key
// first, compiled key second, and an empty list when neither exists — the
// fail-closed shape the fetch path refuses on.
func TestTrustedKeys_PinnedThenCompiled(t *testing.T) {
    _, pubPEM := cutKey()
    store := PinStore{Dir: t.TempDir()}
    if _, err := store.Offer(keyPEMString(pubPEM), nil); err != nil {
        t.Fatalf("pin: %v", err)
    }

    committed := ReleasePubKeyPEM
    ReleasePubKeyPEM = string(pubPEM) // release-build shape (see fetch_test.go)
    t.Cleanup(func() { ReleasePubKeyPEM = committed })

    keys := TrustedKeys(store)
    if len(keys) != 2 {
        t.Fatalf("TrustedKeys returned %d keys, want 2", len(keys))
    }
    if !samePEM(pubPEM, keys[0]) {
        t.Error("first trusted key is not the pinned key")
    }
    if !HasReleaseKey() {
        t.Fatal("sanity: compiled key not reported after override")
    }

    // No pin, no compiled key: the empty list, which the fetch path refuses.
    ReleasePubKeyPEM = committed
    empty := TrustedKeys(PinStore{Dir: t.TempDir()})
    if len(empty) != 0 {
        t.Fatalf("TrustedKeys with no pin and the placeholder key = %d, want 0", len(empty))
    }
}
