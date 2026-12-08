package cleanup

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"
)

// anonRT wraps fakeRuntime so a test can fail removal of named volumes and
// change what the right-before-removal re-check sees.
type anonRT struct {
	*fakeRuntime
	failNames map[string]bool
	relist    []Volume // when non-nil, every ListVolumes call AFTER the first
	relistErr bool
	calls     int
}

func (a *anonRT) ListVolumes(ctx context.Context) ([]Volume, error) {
	a.calls++
	if a.calls > 1 {
		if a.relistErr {
			return nil, errors.New("daemon busy")
		}
		if a.relist != nil {
			return a.relist, nil
		}
	}
	return a.fakeRuntime.volumes, nil
}

func (a *anonRT) RemoveVolume(ctx context.Context, name string) error {
	if a.failNames[name] {
		return errors.New("refused")
	}
	return a.fakeRuntime.RemoveVolume(ctx, name)
}

// ago is relative to the real clock: Run() computes the report against time.Now().
func ago(h int) time.Time { return time.Now().Add(-time.Duration(h) * time.Hour) }

func hexName(c string) string { return strings.Repeat(c, 64) }

func anonVol(c string, ageH int) Volume {
	return Volume{Name: hexName(c), CreatedAt: ago(ageH),
		Labels: map[string]string{"com.docker.volume.anonymous": ""}}
}

func runAnon(t *testing.T, rt *anonRT, mutate func(*Config)) *Report {
	t.Helper()
	cfg := reclaimCfg()
	if mutate != nil {
		mutate(&cfg)
	}
	x := New(rt, &fakeFS{}, nil)
	return x.Run(context.Background(), cfg, Input{ActiveTaskIDs: map[string]bool{}})
}

func newAnonRT(vols ...Volume) *anonRT {
	return &anonRT{fakeRuntime: &fakeRuntime{volumes: vols}, failNames: map[string]bool{}}
}

func TestAnonVolumeTable(t *testing.T) {
	cases := []struct {
		name string
		vol  Volume
		want bool // removed
	}{
		{"anonymous old removed", anonVol("a", 48), true},
		{"anonymous young kept", anonVol("b", 2), false},
		{"anonymous zero creation time kept", Volume{Name: hexName("c")}, false},
		{"named volume kept", Volume{Name: "my-data", CreatedAt: ago(500)}, false},
		{"named with hex-like short name kept", Volume{Name: "abc123", CreatedAt: ago(500)}, false},
		{"uppercase hex kept", Volume{Name: strings.ToUpper(hexName("d")), CreatedAt: ago(500)}, false},
		{"strata-data kept", Volume{Name: "strata-data-1", CreatedAt: ago(500)}, false},
		{"Strata-data kept", Volume{Name: "Strata-data", CreatedAt: ago(500)}, false},
		{"compose modstack label kept", Volume{Name: hexName("e"), CreatedAt: ago(500),
			Labels: map[string]string{composeProjectLabel: "modstack-7"}}, false},
		{"stack label kept", Volume{Name: hexName("f"), CreatedAt: ago(500),
			Labels: map[string]string{stackLabel: "7"}}, false},
		{"keep label kept", Volume{Name: hexName("1"), CreatedAt: ago(500),
			Labels: map[string]string{keepLabel: "1"}}, false},
		{"checkpoint label kept", Volume{Name: hexName("2"), CreatedAt: ago(500),
			Labels: map[string]string{checkpointLabel: "1"}}, false},
		{"referenced by exited container kept", Volume{Name: hexName("3"), CreatedAt: ago(500),
			UsedBy: []string{"exited-ctr"}}, false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			rt := newAnonRT(tc.vol)
			rep := runAnon(t, rt, nil)
			got := len(rt.fakeRuntime.removedVolumes) == 1
			if got != tc.want {
				t.Fatalf("removed=%v want %v (removed=%v report=%v)", got, tc.want,
					rt.fakeRuntime.removedVolumes, rep.Counts()["volumes"])
			}
		})
	}
}

func TestAnonVolumeReportModeRemovesNothingButCounts(t *testing.T) {
	a, b := anonVol("a", 48), anonVol("b", 72)
	a.Size, b.Size = 3<<30, 2<<30
	rt := newAnonRT(a, b, anonVol("c", 1))
	rep := runAnon(t, rt, func(c *Config) { c.Reclaim = false })
	if len(rt.fakeRuntime.removedVolumes) != 0 {
		t.Fatalf("report mode removed %v", rt.fakeRuntime.removedVolumes)
	}
	if rep.Counts()["volumes"] != 2 {
		t.Fatalf("report volumes=%d want 2 (young one excluded)", rep.Counts()["volumes"])
	}
	if got := VolumeBytes(rep.VolumeOrphans); got != 5<<30 {
		t.Fatalf("volume bytes=%d want 5GiB", got)
	}
	if rep.ReclaimableBytes() < 5<<30 {
		t.Fatalf("ReclaimableBytes=%d does not include volumes", rep.ReclaimableBytes())
	}
}

func TestAnonVolumePerRunCapAndReportCountsAll(t *testing.T) {
	var vols []Volume
	for i := 0; i < 25; i++ {
		vols = append(vols, Volume{Name: fmt.Sprintf("%064x", i+1), CreatedAt: ago(48)})
	}
	rt := newAnonRT(vols...)
	rep := runAnon(t, rt, nil) // default cap 20
	if n := len(rt.fakeRuntime.removedVolumes); n != 20 {
		t.Fatalf("removed %d want default cap 20", n)
	}
	if rep.Counts()["volumes"] != 25 {
		t.Fatalf("report counts %d want all 25", rep.Counts()["volumes"])
	}
	rt2 := newAnonRT(vols...)
	runAnon(t, rt2, func(c *Config) { c.AnonVolumeMaxPerRun = 3 })
	if n := len(rt2.fakeRuntime.removedVolumes); n != 3 {
		t.Fatalf("removed %d want configured cap 3", n)
	}
}

func TestAnonVolumeOneErrorDoesNotStopRest(t *testing.T) {
	rt := newAnonRT(anonVol("a", 48), anonVol("b", 48), anonVol("c", 48))
	rt.failNames[hexName("b")] = true
	rep := runAnon(t, rt, nil)
	if got := rt.fakeRuntime.removedVolumes; len(got) != 2 {
		t.Fatalf("removed %v want 2 (a and c)", got)
	}
	if rep.ReclaimedCounts["volumes"] != 2 {
		t.Fatalf("reclaimed count %d want 2", rep.ReclaimedCounts["volumes"])
	}
	if rep.Res == nil || len(rep.Res.Failures) != 1 {
		t.Fatalf("expected exactly one recorded failure, res=%+v", rep.Res)
	}
}

func TestAnonVolumeRecheckSkipsAdoptedAndFailedRelist(t *testing.T) {
	a, b := anonVol("a", 48), anonVol("b", 48)
	// b gets adopted by a container between planning and removal.
	rt := newAnonRT(a, b)
	adopted := b
	adopted.UsedBy = []string{"new-ctr"}
	rt.relist = []Volume{a, adopted}
	runAnon(t, rt, nil)
	if got := rt.fakeRuntime.removedVolumes; len(got) != 1 || got[0] != a.Name {
		t.Fatalf("removed %v want only %s", got, a.Name)
	}
	// Volume vanished from the re-check list entirely: also skipped.
	rt2 := newAnonRT(a, b)
	rt2.relist = []Volume{a}
	runAnon(t, rt2, nil)
	if got := rt2.fakeRuntime.removedVolumes; len(got) != 1 || got[0] != a.Name {
		t.Fatalf("removed %v want only %s", got, a.Name)
	}
	// Re-check list failure: no anonymous volume is removed.
	rt3 := newAnonRT(a, b)
	rt3.relistErr = true
	runAnon(t, rt3, nil)
	if len(rt3.fakeRuntime.removedVolumes) != 0 {
		t.Fatalf("removed %v despite failed re-check", rt3.fakeRuntime.removedVolumes)
	}
}

func TestAnonVolumeMaxAgeConfigurable(t *testing.T) {
	rt := newAnonRT(anonVol("a", 30))
	runAnon(t, rt, func(c *Config) { c.AnonVolumeMaxAge = 48 * time.Hour })
	if len(rt.fakeRuntime.removedVolumes) != 0 {
		t.Fatal("30h-old volume removed under a 48h age setting")
	}
	rt2 := newAnonRT(anonVol("a", 30))
	runAnon(t, rt2, func(c *Config) { c.AnonVolumeMaxAge = 12 * time.Hour })
	if len(rt2.fakeRuntime.removedVolumes) != 1 {
		t.Fatal("30h-old volume kept under a 12h age setting")
	}
}

func TestDefaultConfigIsReportOnlyForAnonVolumes(t *testing.T) {
	d := DefaultConfig()
	if d.Reclaim {
		t.Fatal("default must stay report-only")
	}
	n := d.normalise()
	if n.AnonVolumeMaxAge != 24*time.Hour || n.AnonVolumeMaxPerRun != 20 {
		t.Fatalf("defaults age=%v cap=%d", n.AnonVolumeMaxAge, n.AnonVolumeMaxPerRun)
	}
}
