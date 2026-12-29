package executor

import (
	"strings"
	"sync"
)

// stackStopMarks remembers the compose projects an operator (stop, teardown)
// or this host's own fence ordered DOWN. The stack sidecar self-heal
// (healExitedStackSidecars) must never touch them.
//
// 12-08.WORKER-SELFHEAL-UNDOES-STOP: `compose stop` stops the containers of a
// project one after another, so a heal tick inside that window saw
// Running > 0 plus exited containers and `docker start`ed the stopped ones.
// Once one container was up again the project read healthy for good, and every
// later tick brought the rest back: a platform stop was silently undone (the
// Dell's stack 42, 12-08). The container states alone cannot tell "being
// stopped on purpose" from "a sidecar that died", so the stop path says so
// here, before it runs `compose stop`.
//
// In memory on purpose: after a worker restart a stopped project has no running
// container (Running == 0), which the heal already leaves alone. The mark is
// cleared by the next deploy, start, migrate or restore of the project.
var stackStopMarks sync.Map // compose project name -> struct{}

func markStackStopped(project string) {
	if p := strings.TrimSpace(project); p != "" {
		stackStopMarks.Store(p, struct{}{})
	}
}

func clearStackStopMark(project string) {
	if p := strings.TrimSpace(project); p != "" {
		stackStopMarks.Delete(p)
	}
}

func stackStopMarked(project string) bool {
	_, ok := stackStopMarks.Load(strings.TrimSpace(project))
	return ok
}

// noteStackOpForHeal applies a stack lifecycle op to the stop marks: stop and
// teardown set the mark (BEFORE the compose command runs); deploy, start,
// migrate, restore and boot_restore clear it. Every other op (logs, refresh,
// snapshot...) leaves it alone.
func noteStackOpForHeal(op, project string) {
	switch op {
	case "stop", "teardown":
		markStackStopped(project)
	case "deploy", "start", "migrate", "restore", "boot_restore":
		clearStackStopMark(project)
	}
}
