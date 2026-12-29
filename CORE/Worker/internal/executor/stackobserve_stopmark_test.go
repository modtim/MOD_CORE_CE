package executor

// 12-08.WORKER-SELFHEAL-UNDOES-STOP: a platform stop must not be undone by the
// stack sidecar self-heal. `compose stop` stops containers one after another,
// so a heal tick in that window used to see Running > 0 plus exited containers
// and `docker start` them again; once one was up the project read healthy
// forever and the stop was silently undone. A project that an explicit stop,
// teardown or fence ordered down carries a stop mark until the next
// deploy/start/migrate/restore.

import (
	"context"
	"testing"

	"github.com/docker/docker/api/types"
)

func resetStopMarks() {
	stackStopMarks.Clear()
}

func healStarts(t *testing.T, containers []types.Container, byProject map[string]*StackObservation) []string {
	t.Helper()
	resetSidecarHeal()
	orig := dockerCLI
	defer func() { dockerCLI = orig }()
	var started []string
	dockerCLI = fakeHealCLI(&started, "1|unless-stopped")
	e := &Executor{log: testSidecarHealLog}
	e.healExitedStackSidecars(context.Background(), containers, byProject)
	return started
}

// A half-stopped project (strata still up, sidecars already exited) with a stop
// mark must not have anything restarted.
func TestHealSkipsProjectWithStopMark(t *testing.T) {
	resetStopMarks()
	defer resetStopMarks()
	noteStackOpForHeal("stop", "modstack42g0")
	containers := []types.Container{
		fakeExitedContainer("c-ts", "modstack42g0", "ts-strata", "exited"),
		fakeExitedContainer("c-net", "modstack42g0", "net", "exited"),
	}
	byProject := map[string]*StackObservation{
		"modstack42g0": {Project: "modstack42g0", Running: 1, Total: 3},
	}
	if got := healStarts(t, containers, byProject); len(got) != 0 {
		t.Fatalf("stop-marked project must not be healed, got docker start on %v", got)
	}
}

// The legitimate case is unchanged: an exited sidecar of a RUNNING stack that
// was never stopped is still brought back.
func TestHealStillHealsRunningStackWithoutMark(t *testing.T) {
	resetStopMarks()
	defer resetStopMarks()
	containers := []types.Container{fakeExitedContainer("c-egress", "modstack22g0", "tsegress", "exited")}
	byProject := map[string]*StackObservation{
		"modstack22g0": {Project: "modstack22g0", Running: 2, Total: 3},
	}
	if got := healStarts(t, containers, byProject); len(got) != 1 || got[0] != "c-egress" {
		t.Fatalf("unmarked running stack must still be healed, got %v", got)
	}
}

// A mark is per project: stopping one stack does not stop the heal for another.
func TestStopMarkIsPerProject(t *testing.T) {
	resetStopMarks()
	defer resetStopMarks()
	noteStackOpForHeal("stop", "modstack42g0")
	containers := []types.Container{fakeExitedContainer("c-other", "modstack30g0", "holder", "exited")}
	byProject := map[string]*StackObservation{
		"modstack30g0": {Project: "modstack30g0", Running: 1, Total: 2},
	}
	if got := healStarts(t, containers, byProject); len(got) != 1 {
		t.Fatalf("another project must still be healed, got %v", got)
	}
}

// Lifecycle ops set or clear the mark: stop/teardown set it; deploy, start,
// migrate, restore and boot_restore clear it, so a deliberately restarted
// stack is healed again.
func TestNoteStackOpForHealSetsAndClears(t *testing.T) {
	resetStopMarks()
	defer resetStopMarks()
	const p = "modstack77g0"
	for _, op := range []string{"stop", "teardown"} {
		resetStopMarks()
		noteStackOpForHeal(op, p)
		if !stackStopMarked(p) {
			t.Fatalf("op %q must mark %s stopped", op, p)
		}
	}
	for _, op := range []string{"deploy", "start", "migrate", "restore", "boot_restore"} {
		resetStopMarks()
		noteStackOpForHeal("stop", p)
		noteStackOpForHeal(op, p)
		if stackStopMarked(p) {
			t.Fatalf("op %q must clear the stop mark on %s", op, p)
		}
	}
	// Ops that neither stop nor start a stack leave the mark alone.
	resetStopMarks()
	noteStackOpForHeal("stop", p)
	noteStackOpForHeal("logs", p)
	if !stackStopMarked(p) {
		t.Fatalf("a read-only op must not clear the stop mark")
	}
	// A blank project is ignored.
	noteStackOpForHeal("stop", "")
	if stackStopMarked("") {
		t.Fatalf("blank project must never be marked")
	}
}
