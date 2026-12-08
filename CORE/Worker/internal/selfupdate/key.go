package selfupdate

// The release signing key is compiled into the worker, not fetched.
//
// WHY EMBEDDED. The worker asks the API for the next binary and for the bytes
// that claim to be its signature. Anything the worker learns over that same
// channel can be forged by whoever owns the channel — a stolen MinIO bucket, a
// rogue proxy, a replayed manifest — so a key downloaded at update time proves
// nothing. The only trust anchor that survives is one that existed before the
// download: the public key baked into the very binary that is doing the
// downloading. It cannot be talked into believing a key it was not built with.
//
// The key pairs the private key the release pipeline signs with
// (`cosign sign-blob --key`), so verification here and signing there are two
// halves of one ceremony, and the worker never needs the private half.

import (
    "crypto/x509"
    "fmt"
    _ "embed"
)

// ReleasePubKeyPEM is the release public key compiled into this build, read
// from release_pub.pem at build time. The release pipeline overwrites that
// file with the real `-----BEGIN PUBLIC KEY-----` ECDSA P-256 PEM before
// cutting a release (see README.md in this directory).
//
// One-off builds can override this symbol without touching the file, using the
// same ldflags mechanism the Makefile already uses for main.Version:
//   go build -ldflags "-X github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/selfupdate.ReleasePubKeyPEM=$PEM" ...
//
// The committed file is a placeholder comment, so a build that skips the
// pipeline step compiles a key that HasReleaseKey() rejects and every
// self-update is refused. Fail closed, never "nothing to verify".
//go:embed release_pub.pem
var ReleasePubKeyPEM string

// HasReleaseKey reports whether this build carries a usable release public key.
// It is deliberately a cheap shape check (does the embedded text contain a
// PUBLIC KEY PEM block), not a parse: the point is only to keep the "no key at
// all" case loud and explicit at the top of the update path. Anything that is
// present but malformed is caught properly by VerifyArtifact.
func HasReleaseKey() bool {
    return containsPEMBlock(ReleasePubKeyPEM)
}

// TrustedKeys lists, in order, every key this build will accept an artefact
// signature against: the locally pinned key (pin.go's PinStore, if one is
// pinned) and then the key compiled into this binary (if HasReleaseKey()).
//
// WHY BOTH, AND WHY THE PIN COMES FIRST. The compiled key is the anchor the
// binary was built with and can never be talked out of; the pin is the one
// rotation the worker itself authorised, signed by the key that was pinned
// before it (pin.go's Offer). A key that arrived over the download channel
// WITHOUT that ceremony is not in this list, so it proves nothing no matter
// what the channel says. An empty list is the fail-closed case: the caller
// (fetch.VerifyDownloadedArtifactAny) refuses rather than "nothing to verify".
// HasReleaseKey() itself is unchanged: it stays a cheap shape check on the
// compiled key only, which is what its existing callers rely on.
func TrustedKeys(pin PinStore) [][]byte {
    keys := [][]byte{}
    pinned, ok := pin.Load()
    if ok {
        keys = append(keys, []byte(pinned))
    }
    if HasReleaseKey() {
        keys = append(keys, []byte(ReleasePubKeyPEM))
    }
    return keys
}

func containsPEMBlock(s string) bool {
    return containsSub(s, "-----BEGIN PUBLIC KEY-----")
}

func containsSub(s, sub string) bool {
    if len(sub) > len(s) {
        return false
    }
    for i := 0; i <= len(s)-len(sub); i++ {
        if s[i:i+len(sub)] == sub {
            return true
        }
    }
    return false
}

// parsePKIX validates that der is a valid PKIX SubjectPublicKeyInfo and
// returns it unchanged. It accepts any public key type (ECDSA, RSA, Ed25519);
// the caller decides whether to enforce a specific type.
func parsePKIX(der []byte) ([]byte, error) {
	_, err := x509.ParsePKIXPublicKey(der)
	if err != nil {
		return nil, fmt.Errorf("not a valid PKIX: %w", err)
	}
	return der, nil
}
