package heartbeat

import (
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/pem"
	"strings"
)

// releaseKeyFingerprint returns the lowercase hex SHA-256 of the DER SPKI of
// the first PUBLIC KEY block in pemPEM, or "" when there is none.
func releaseKeyFingerprint(pemPEM string) string {
	block, _ := pem.Decode([]byte(pemPEM))
	if block == nil || block.Type != "PUBLIC KEY" {
		return ""
	}
	sum := sha256.Sum256(block.Bytes)
	return hex.EncodeToString(sum[:])
}

// offerReleaseKey hands a manager-offered release public key to the
// onReleaseKey callback, but only when the offered fingerprint equals the
// SHA-256 of the PEM's DER SPKI. A missing or wrong fingerprint is logged at
// Warn and the offer is ignored. Nil-safe (no callback: nothing happens) and
// never blocks: it only calls the callback the worker installed.
func (h *Heartbeat) offerReleaseKey(pemPEM, fp string) {
	if h.onReleaseKey == nil || pemPEM == "" {
		return
	}
	got := releaseKeyFingerprint(pemPEM)
	want := strings.ToLower(strings.TrimSpace(fp))
	if got == "" || want == "" || subtle.ConstantTimeCompare([]byte(got), []byte(want)) != 1 {
		if h.log != nil {
			h.log.Warn("release key offer ignored: fingerprint mismatch or missing")
		}
		return
	}
	h.onReleaseKey(pemPEM, got)
}
