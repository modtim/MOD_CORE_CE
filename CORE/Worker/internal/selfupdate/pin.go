package selfupdate

// PinStore is the worker's local memory of WHICH release key it has trusted
// so far, and the rule that decides whether a new key may ever be trusted at
// all.
//
// WHY A PIN AT ALL. The compiled-in key (key.go) is the trust anchor for the
// build that carries it, but a key cannot be rotated inside a binary that has
// already shipped: when the release pipeline moves to a new signing key, an
// old worker either refuses every update forever or, if it just "downloads the
// new key", it is trusting a key that arrived over the same channel it is
// meant to authenticate. The pin fixes that: the FIRST key the worker ever
// sees is pinned, and after that a different key is accepted ONLY when the
// key already pinned signs the change. A hijacked channel can serve any key
// it likes; it cannot produce a signature the pinned key made, because it
// does not hold the pinned key's private half. Rotation is therefore a
// ceremony between the release pipeline and this worker, not a property of
// the download channel.
//
// Fail closed in every direction: a malformed or non-P-256 candidate never
// touches the store; a rotation the pinned key did not sign is refused and
// the old pin is kept exactly as it was. Nothing here panics, and nothing
// here ever deletes a pin.

import (
    "errors"
    "fmt"
    "os"
    "path/filepath"
    "strings"
)

// PinFileName is the file inside PinStore.Dir that holds the pinned public
// key PEM. One file, one key: the store is deliberately not a list. A trust
// anchor you can grow without limit is not an anchor.
const PinFileName = "release_key.pin"

// ErrPinMismatch is returned when a candidate key differs from the pinned
// key and the rotation signature offered for it was not made by the pinned
// key. Callers may compare with == (it is a value, not a type) and must
// treat it as "refuse, keep the old pin", never as "retry with the new key".
var ErrPinMismatch = errors.New(
    "pinned key mismatch: refusing a key the pinned release key did not sign")

// PinStore is a directory-backed store of the single pinned release public
// key. Dir is supplied by the caller (the worker's state directory); the
// store never picks a location for itself, so tests and callers stay in
// control of where trust is persisted.
type PinStore struct{ Dir string }

// Path is where the pin lives.
func (p PinStore) Path() string {
    return filepath.Join(p.Dir, PinFileName)
}

// Load returns the pinned key PEM, or ("", false) when there is no usable
// pin. A missing file, an empty file and a file with no PUBLIC KEY block all
// read as "no pin" rather than as an error: the store is allowed to be
// absent, and a corrupt pin must not become a way to wedge updates open.
// The caller decides what an unpinned store means (TrustedKeys falls back to
// the compiled key; Offer pins the first key it is given).
func (p PinStore) Load() (string, bool) {
    raw, err := os.ReadFile(p.Path())
    if err != nil {
        return "", false
    }
    pem := strings.TrimSpace(string(raw))
    if pem == "" || !containsPEMBlock(pem) {
        return "", false
    }
    return pem, true
}

// Offer applies the pin rule:
//   no pin yet      -> a valid P-256 key is pinned (first value wins);
//   same key        -> no-op;
//   different key   -> accepted ONLY if rotationSig is a signature the
//                       currently pinned key made over the new PEM bytes.
// Returns whether the store changed. Every refusal leaves the store exactly
// as it was, and a malformed candidate never creates a pin.
func (p PinStore) Offer(pubPEM string, rotationSig []byte) (bool, error) {
    // Reject anything that is not a parseable ECDSA P-256 public key BEFORE
    // touching the store: a wrong-curve or garbage candidate is a mistake
    // by whoever offered it, not a rotation to consider. parsePublicKey
    // (verify.go) is the same gate VerifyArtifact uses, so the pin and the
    // verifier cannot disagree about what a key is.
    if _, err := parsePublicKey([]byte(pubPEM)); err != nil {
        return false, err
    }

    current, have := p.Load()
    if !have {
        // First value wins: nothing was pinned, so there is no prior key
        // whose signature could be demanded. This is the bootstrap of a
        // fresh install, and it is pinned from the bytes the caller already
        // has (in practice the compiled key), not from anything fetched.
        if err := p.write(pubPEM); err != nil {
            return false, err
        }
        return true, nil
    }

    if strings.TrimSpace(current) == strings.TrimSpace(pubPEM) {
        // Same key: idempotent, no rewrite, no rotation signature needed.
        return false, nil
    }

    // A different key. The ONLY way it becomes trusted is a rotation signed
    // by the key that is pinned right now. VerifyArtifact is reused verbatim
    // so the rotation ceremony is checked with exactly the same maths as an
    // artefact signature: base64 DER ECDSA over SHA-256(new PEM bytes).
    if err := VerifyArtifact([]byte(pubPEM), rotationSig, []byte(current)); err != nil {
        return false, ErrPinMismatch
    }
    if err := p.write(pubPEM); err != nil {
        return false, err
    }
    return true, nil
}

// write persists the pin atomically at mode 0600: temp file in the same
// directory, then rename. A crash mid-write can never leave a half-written
// trust anchor, and the file is owner-only because it is a signing key.
func (p PinStore) write(pem string) error {
    if err := os.MkdirAll(p.Dir, 0700); err != nil {
        return fmt.Errorf("pin store dir: %w", err)
    }
    final := p.Path()
    tmp := final + ".tmp"
    if err := os.WriteFile(tmp, []byte(strings.TrimSpace(pem)+"\n"), 0600); err != nil {
        return fmt.Errorf("write pinned key: %w", err)
    }
    // WriteFile keeps 0600 only for a file it creates; an existing temp from
    // an older run could carry other bits, so set them explicitly.
    if err := os.Chmod(tmp, 0600); err != nil {
        return fmt.Errorf("pin key mode: %w", err)
    }
    if err := os.Rename(tmp, final); err != nil {
        return fmt.Errorf("publish pinned key: %w", err)
    }
    return nil
}
