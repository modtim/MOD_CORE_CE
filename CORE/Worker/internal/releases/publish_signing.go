package releases

// F2 (12-04): never leave an installed release unsigned when a signing key
// appears later. Found by the live proof on a fresh CE install: the embedded
// worker published v1.1.4 BEFORE the API had provisioned the key, wrote no
// .sig, and the next start skipped with "release manifest already current".
//
// Rules implemented here (the on-the-wire layout is unchanged: same object
// names, same <object>.sig = base64(ASN.1 DER ECDSA over sha256(bytes))):
//   - no readable key at publish time -> PublishIfNewer uploads NOTHING and
//     returns ErrSigningKeyPending; RetryPublishUntilSigned retries on a
//     bounded schedule (30 s for 10 min, then every 5 min), logging once per
//     state change.
//   - "already current" also requires every .sig of the release to exist and
//     (when a key is readable) to verify against the current public key; a
//     missing or stale .sig re-signs and re-uploads.

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/sha256"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"strings"
	"time"

	"github.com/minio/minio-go/v7"

	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/selfupdate"
)

// ErrSigningKeyPending: the release signing key is not readable yet (Vault not
// ready or not provisioned). Nothing was published; the caller should retry.
var ErrSigningKeyPending = errors.New("release signing key not available yet; release not published")

// signingKeyLoader is a package var so tests can supply a fake Vault.
var signingKeyLoader = loadSigningKey

// retryDelay is the bounded schedule: attempts 0-19 wait 30 s (10 minutes),
// every later attempt 5 minutes. Package vars so tests can shrink them.
var (
	retryFastEvery = 30 * time.Second
	retryFastCount = 20
	retrySlowEvery = 5 * time.Minute
	// retryWait sleeps d or returns false when ctx is done.
	retryWait = func(ctx context.Context, d time.Duration) bool {
		t := time.NewTimer(d)
		defer t.Stop()
		select {
		case <-ctx.Done():
			return false
		case <-t.C:
			return true
		}
	}
)

func retryDelay(attempt int) time.Duration {
	if attempt < retryFastCount {
		return retryFastEvery
	}
	return retrySlowEvery
}

// RetryPublishUntilSigned is called after PublishIfNewer returned
// ErrSigningKeyPending. It waits, retries (quietly) and returns the first
// result that is not ErrSigningKeyPending, or ctx.Err() when ctx ends.
// Intended to run in its own goroutine with a long-lived context.
func RetryPublishUntilSigned(ctx context.Context, binaries []ReleaseBinary, version string, log *slog.Logger, opts ...PublishOption) (string, bool, error) {
	log.Warn("release not published yet: signing key not available; retrying in the background",
		"version", version, "fast_every", retryFastEvery.String(),
		"fast_for", (time.Duration(retryFastCount) * retryFastEvery).String(),
		"then_every", retrySlowEvery.String())
	quiet := append(append([]PublishOption{}, opts...), func(o *PublishOptions) { o.quietKey = true })
	for attempt := 0; ; attempt++ {
		if !retryWait(ctx, retryDelay(attempt)) {
			return version, false, ctx.Err()
		}
		v, published, err := PublishIfNewer(ctx, binaries, version, log, quiet...)
		if errors.Is(err, ErrSigningKeyPending) {
			continue
		}
		if err == nil {
			log.Info("signing key is now available", "version", v, "published", published, "attempts", attempt+1)
		}
		return v, published, err
	}
}

// binaryObjectName is the bucket object a ReleaseBinary is uploaded to.
func binaryObjectName(b ReleaseBinary, version string) (string, error) {
	if b.Artifact != "" {
		return artifactObjectName(b.Artifact, version)
	}
	return releaseObjectName(b.OS, b.Arch), nil
}

// currentNeedsSigning decides whether a manifest at the SAME version may be
// skipped. (needs=false, nil) -> skip. (true, nil) -> fall through and
// re-sign + re-upload. (_, ErrSigningKeyPending) -> a .sig is missing and no
// key is readable yet: retry later. With Vault not configured at all there is
// nothing to check and the release is left as it is (unsigned by design).
func currentNeedsSigning(ctx context.Context, client *minio.Client, binaries []ReleaseBinary, version string, getKey func() (*ecdsa.PrivateKey, bool), log *slog.Logger) (bool, error) {
	key, pending := getKey()
	if key == nil && !pending {
		return false, nil
	}
	for _, b := range binaries {
		obj, err := binaryObjectName(b, version)
		if err != nil {
			return false, err
		}
		sigName := selfupdate.SignatureURL(obj)
		if key == nil {
			// No key to verify with: only insist the .sig exists.
			if raw, serr := readSmallObject(ctx, client, sigName); serr != nil || len(bytes.TrimSpace(raw)) == 0 {
				log.Warn("current release has no signature and no signing key is readable yet", "object", sigName)
				return false, ErrSigningKeyPending
			}
			continue
		}
		ok, verr := sigValid(ctx, client, key, b.Path, sigName)
		if verr != nil {
			return false, verr
		}
		if !ok {
			log.Info("release signature missing or invalid for the current key", "object", sigName)
			return true, nil
		}
	}
	return false, nil
}

// sigValid reports whether <sigName> exists and verifies against the local
// bytes of the release file with key's public half. A missing object, bad
// base64 or a failed verification are (false, nil); an unreadable local file
// is an error.
func sigValid(ctx context.Context, client *minio.Client, key *ecdsa.PrivateKey, path, sigName string) (bool, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return false, fmt.Errorf("read %s: %w", path, err)
	}
	raw, err := readSmallObject(ctx, client, sigName)
	if err != nil {
		return false, nil // missing (NoSuchKey surfaces on the lazy read)
	}
	der, err := base64.StdEncoding.DecodeString(strings.TrimSpace(string(bytes.TrimSpace(raw))))
	if err != nil {
		return false, nil
	}
	digest := sha256.Sum256(data)
	return ecdsa.VerifyASN1(&key.PublicKey, digest[:], der), nil
}

// readSmallObject reads a capped (4 KiB) object; a missing key is an error.
func readSmallObject(ctx context.Context, client *minio.Client, name string) ([]byte, error) {
	obj, err := client.GetObject(ctx, bucket, name, minio.GetObjectOptions{})
	if err != nil {
		return nil, err
	}
	defer obj.Close()
	return io.ReadAll(io.LimitReader(obj, 4096))
}
