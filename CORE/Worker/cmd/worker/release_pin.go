package main

import (
	"log/slog"

	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/localui"
	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/selfupdate"
)

// releasePinStore is where the worker persists the release public key it
// pinned from a manager heartbeat: <worker state dir>/release_key.pin, the
// same state dir the local UI and NOAH history use. A var so tests can point
// it at a temp dir.
var releasePinStore = func() selfupdate.PinStore {
	return selfupdate.PinStore{Dir: localui.StateDir()}
}

// onReleaseKeyOffer is the heartbeat's release-key callback. The heartbeat
// has already checked the offered fingerprint against the PEM. The pin store
// applies the pin rule: first key wins; a different key is accepted only
// with a rotation signature from the pinned key. The heartbeat carries no
// rotation signature, so a changed key is refused (ErrPinMismatch) and the
// old pin stays. Only the fingerprint is logged.
func onReleaseKeyOffer(log *slog.Logger, pemPEM, fp string) {
	changed, err := releasePinStore().Offer(pemPEM, nil)
	switch {
	case err == selfupdate.ErrPinMismatch:
		log.Warn("release key offer refused: differs from pinned key and carries no rotation signature", "fp", fp)
	case err != nil:
		log.Error("release key pin failed", "error", err)
	case changed:
		log.Info("release key pinned", "fp", fp)
	}
}
