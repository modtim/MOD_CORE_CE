//go:build windows

package executor

import "os"

// ownerUID: Windows has no uid; the foreign-owner adoption is a no-op there.
func ownerUID(fi os.FileInfo) (uint32, bool) { return 0, false }
