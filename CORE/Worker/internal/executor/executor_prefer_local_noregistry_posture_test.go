package executor

// GPU-WORKER-PREFER-LOCAL-DIGEST (11-30) - unit proof, no daemon.
//
// The prefer-local guard added for F-2 (PIN8 gpu3) fires only when the local
// image carries NO RepoDigests. The real ship path keeps them: `docker save |
// ssh docker load` onto a box that ALREADY carries the tag re-tags the
// existing image and KEEPS its old RepoDigests (V111-GPU-WORKER-S1-JOB-
// COMPLETES-1129 finding F-2: gpu3's ghcr.io/modtim/3d-thumbnail-gen:latest
// kept RepoDigests ...@sha256:6f6e0dee... after the load). The per-task
// expectedDigest (NodeDefinition.image_digest, stamped from the registry the
// node was REGISTERED against) mismatches that stale manifest digest, the
// guard does not fire, the worker pulls a registry_kind=none tag and dies
// `unauthorized` -> job red. The GPU-worker proof could never complete.
//
// The fix: under the CE no-registry posture (the API ships an EMPTY harbor
// block - no registry host AND no creds, 1665q Gap W, already the shape
// noRegistryPosture detects on the pull-auth side) there is NO registry to
// pull a fresh image from, so a digest mismatch can never be resolved by
// pulling: with prefer-local ON the local copy is used as-is. A task that
// DOES carry registry creds (paid/Harbor) keeps the mismatch-pull verdict
// verbatim - a real stale local copy still pulls the fresh image. Shared
// Go: this posture also ships to paid, where it is inert (paid tasks
// always carry harbor creds, so noRegistryPosture is false and the
// mismatch-pull path is unchanged).

import (
	"context"
	"log/slog"
	"os"
	"testing"

	"github.com/docker/docker/api/types"
	"github.com/docker/docker/client"
	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/tunables"
	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/transport"
)

const shippedImage = "ghcr.io/modtim/3d-thumbnail-gen:latest"
const staleRepoDigest = "sha256:6f6e0deeeeeeeeeeee"
const expectedDigest = "sha256:2712ec15aaaaaaaa"

// loadedInspect reports the image as cached WITH a RepoDigest - exactly what
// docker load leaves on a box that already carried the tag (the old digest,
// not comparable to the per-task expectedDigest). calls counts inspects: a
// skipped pull leaves exactly one.
func loadedInspect(calls *int) imageInspectFunc {
	return func(_ context.Context, image string) (types.ImageInspect, error) {
		*calls = *calls + 1
		return types.ImageInspect{
			ID:          "sha256:configdigest",
			RepoDigests: []string{image + "@" + staleRepoDigest},
		}, nil
	}
}

// unreachableClient can never serve a pull, so a pull ATTEMPT is observable
// as an error while a skipped pull returns nil.
func postureClient(t *testing.T) *client.Client {
	cli, err := client.NewClientWithOpts(client.WithHost(noDaemonHost), client.WithAPIVersionNegotiation())
	if err != nil {
		t.Fatalf("client construction failed: %v", err)
	}
	return cli
}

// preferLocal is a bare Executor with the prefer-local tunable ON and the
// inspect seam installed.
func postureWorker(t *testing.T, calls *int) *Executor {
	store := tunables.New()
	store.Apply(map[string]interface{}{preferLocalImagesTunableKey: true})
	return &Executor{
		docker:             postureClient(t),
		log:              slog.New(slog.NewTextHandler(os.Stderr, nil)),
		tunables:         store,
		// no localRegistry: the tag is not a local-registry image, so the
		// pull path really does try the registry (and fails on the
		// unreachable client).
		imageInspectHook: loadedInspect(calls),
	}
}

// The bug: the shipped image carries a stale RepoDigest and the task is the
// CE no-registry posture (empty harbor block). Pre-fix: the mismatch forces
// a pull -> `unauthorized` on a registry_kind=none tag -> err != nil -> job
// RED. After the fix: nothing to pull from, the local copy is used.
func TestPreferLocalNoRegistryPostureUsesLocalCopy(t *testing.T) {
	calls := 0
	e := postureWorker(t, &calls)
	if err := e.pullImage(context.Background(), shippedImage, transport.HarborCredentials{}, expectedDigest); err != nil {
		t.Errorf("no-registry posture with prefer-local ON must use the local copy, got: %v", err)
	}
	if calls != 1 {
		t.Errorf("expected exactly one local inspect (no pull), got %d", calls)
	}
}

// Paid posture stays verbatim: the task carries registry creds, so a local
// image whose RepoDigest differs from expectedDigest is a real stale copy
// and must still pull (the fresh image wins over a stale local).
func TestPreferLocalRegistryCredsMismatchStillPulls(t *testing.T) {
	calls := 0
	e := postureWorker(t, &calls)
	harbor := transport.HarborCredentials{Registry: "ghcr.io", Username: "u", Password: "p"}
	if err := e.pullImage(context.Background(), shippedImage, harbor, expectedDigest); err == nil {
		t.Fatal("with registry creds a digest mismatch must still pull")
	}
}

// Regression guard: prefer-local OFF is unchanged even under the no-registry
// posture - the worker always attempts the pull.
func TestPreferLocalOffNoRegistryStillAttemptsPull(t *testing.T) {
	calls := 0
	e := postureWorker(t, &calls)
	off := tunables.New()
	off.Apply(map[string]interface{}{preferLocalImagesTunableKey: false})
	e.tunables = off
	if err := e.pullImage(context.Background(), shippedImage, transport.HarborCredentials{}, expectedDigest); err == nil {
		t.Fatal("prefer-local off must still attempt the pull")
	}
}
