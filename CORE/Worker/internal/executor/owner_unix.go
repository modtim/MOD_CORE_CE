//go:build !windows

package executor

import (
	"os"
	"syscall"
)

// ownerUID returns the owning uid of a file; ok is false when the platform
// does not expose it.
func ownerUID(fi os.FileInfo) (uint32, bool) {
	st, ok := fi.Sys().(*syscall.Stat_t)
	if !ok {
		return 0, false
	}
	return st.Uid, true
}
