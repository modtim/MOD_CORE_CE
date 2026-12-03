package executor

// KEEPWARM-ANY-NODE-113: tasks WITH staged input files are warm eligible, each
// call gets only its own files, two tenant accounts never share a container, and a staging
// failure falls back to cold. Uses the warmFake engine with a tiny in-memory
// file model behind the /archive endpoints.

import (
	"archive/tar"
	"bytes"
	"context"
	"io"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/modtim/MOD_CORE_CE/CORE/Worker/internal/transport"
)

// warmFS models: task volumes (vol -> dir -> name -> content) and warm
// containers (ctr -> dir -> name -> content). dir is "input" or "output".
type warmFS struct {
	mu      sync.Mutex
	f       *warmFake
	vols    map[string]map[string]map[string]string
	ctrs    map[string]map[string]map[string]string
	seen    [][]string // per node exec: the input file names the node saw
	failGet bool       // fail the input read (staging failure)
}

func newWarmFS(f *warmFake) *warmFS {
	w := &warmFS{f: f, vols: map[string]map[string]map[string]string{},
		ctrs: map[string]map[string]map[string]string{}}
	f.onArchive = w.archive
	f.onExec = w.exec
	return w
}

func warmDir(m map[string]map[string]map[string]string, k, dir string) map[string]string {
	if m[k] == nil { m[k] = map[string]map[string]string{} }
	if m[k][dir] == nil { m[k][dir] = map[string]string{} }
	return m[k][dir]
}

func warmTarOf(files map[string]string) []byte {
	var b bytes.Buffer
	tw := tar.NewWriter(&b)
	names := []string{}
	for n := range files { names = append(names, n) }
	sort.Strings(names)
	for _, n := range names {
		tw.WriteHeader(&tar.Header{Name: n, Mode: 0o644, Size: int64(len(files[n])), Typeflag: tar.TypeReg})
		tw.Write([]byte(files[n]))
	}
	tw.Close()
	return b.Bytes()
}

func warmFilesOf(raw []byte) map[string]string {
	out := map[string]string{}
	tr := tar.NewReader(bytes.NewReader(raw))
	for {
		h, err := tr.Next()
		if err != nil { return out }
		if h.Typeflag != tar.TypeReg { continue }
		c, _ := io.ReadAll(tr)
		out[strings.TrimPrefix(h.Name, "./")] = string(c)
	}
}

func (w *warmFS) volOf(ctr string) string {
	w.f.mu.Lock()
	defer w.f.mu.Unlock()
	return w.f.ctrVol[ctr]
}

func (w *warmFS) archive(method, path, ctr string, body []byte) (int, []byte) {
	vol := w.volOf(ctr)
	w.mu.Lock()
	defer w.mu.Unlock()
	switch {
	case method == "GET" && path == warmInputArchiveSrc:
		if w.failGet { return 500, []byte(`{"message":"read refused"}`) }
		return 200, warmTarOf(warmDir(w.vols, vol, "input"))
	case method == "PUT" && path == warmInputArchiveDst:
		d := warmDir(w.ctrs, ctr, "input")
		for n, c := range warmFilesOf(body) { d[n] = c }
		return 200, nil
	case method == "GET" && path == warmOutputArchiveSrc:
		return 200, warmTarOf(warmDir(w.ctrs, ctr, "output"))
	case method == "PUT" && path == warmOutputArchiveDst:
		d := warmDir(w.vols, vol, "output")
		for n, c := range warmFilesOf(body) { d[n] = c }
		return 200, nil
	}
	return 404, []byte(`{"message":"unhandled archive"}`)
}

func (w *warmFS) exec(ctr string, cmds []string) {
	j := strings.Join(cmds, " ")
	w.mu.Lock()
	defer w.mu.Unlock()
	if strings.Contains(j, "rm -rf /data/input") {
		delete(w.ctrs, ctr)
		return
	}
	if j == "python node.py" {
		in := warmDir(w.ctrs, ctr, "input")
		names := []string{}
		for n := range in { names = append(names, n) }
		sort.Strings(names)
		w.seen = append(w.seen, names)
		warmDir(w.ctrs, ctr, "output")["result.txt"] = "saw:" + strings.Join(names, ",")
	}
}

// stagedPayload is basePayload plus staged input files (the shape a workflow
// node fed by an input node has).
func stagedPayload() transport.TaskPayload {
	p := basePayload()
	p.SourceFileLocation = "abc123"
	p.InputFiles = []transport.InputFile{{}}
	return p
}

// runWarmCall drives one full warm call the way Run() does: acquire, name the
// task volume, run, finish. Returns the error of warmRunExec.
func runWarmCall(t *testing.T, e *Executor, tenant int, vol string, p transport.TaskPayload) (*warmEntry, error) {
	t.Helper()
	env := e.warmExecEnv(p, warmCreds(), "sha256:aaa")
	ent, err := e.warmAcquire(context.Background(), 11, tenant, "sha256:aaa", p, warmPol(), "net1", env)
	if err != nil || ent == nil { t.Fatalf("acquire: %v", err) }
	ent.io = &warmCallIO{taskVolume: vol, helperImage: "alpine:3.20", stageIn: hasInputStaging(p)}
	_, code, _, rerr := e.warmRunExec(context.Background(), ent, p, env, 5*time.Second, Callbacks{})
	if rerr == nil && code != 0 { t.Fatalf("node exit %d", code) }
	e.warmFinishCall(ent)
	return ent, rerr
}

// ---- 1. a task WITH staged input files is warm-eligible (red before: the gate
// ----    in Run() carried `&& !hasInputStaging(payload)`) ----------------------
func TestWarmTaskWithInputFilesIsEligible(t *testing.T) {
	var f = newWarmFake()
	var e, _ = newWarmExec(t, f, true)
	p := stagedPayload()
	p.WarmPolicy = warmPol()
	if !hasInputStaging(p) { t.Fatal("fixture must have staged inputs") }
	if !e.warmTaskEligible(p, "sha256:aaa") {
		t.Fatal("a node with staged input files must be warm eligible")
	}
	if e.warmTaskEligible(p, "") {
		t.Fatal("no image identity at all (inspect failed) must stay cold")
	}
}

// ---- 2. second run with DIFFERENT input files sees only its own files ------
func TestWarmSecondRunSeesOnlyItsOwnInputFiles(t *testing.T) {
	var f = newWarmFake()
	var e, _ = newWarmExec(t, f, true)
	fs := newWarmFS(f)
	p := stagedPayload()
	warmDir(fs.vols, "taskvolA", "input")["a1.csv"] = "one"
	warmDir(fs.vols, "taskvolA", "input")["a2.csv"] = "two"
	warmDir(fs.vols, "taskvolB", "input")["b1.csv"] = "three"
	e1, err := runWarmCall(t, e, 1, "taskvolA", p)
	if err != nil { t.Fatalf("call 1: %v", err) }
	e2, err := runWarmCall(t, e, 1, "taskvolB", p)
	if err != nil { t.Fatalf("call 2: %v", err) }
	if e1.containerID != e2.containerID { t.Fatalf("call 2 must reuse the warm container") }
	if len(fs.seen) != 2 { t.Fatalf("want 2 node execs, got %d", len(fs.seen)) }
	if strings.Join(fs.seen[0], ",") != "a1.csv,a2.csv" { t.Fatalf("call 1 saw %v", fs.seen[0]) }
	if strings.Join(fs.seen[1], ",") != "b1.csv" {
		t.Fatalf("call 2 must see ONLY its own file, saw %v", fs.seen[1])
	}
	// outputs came back to the task volume of THEIR call, nowhere else
	if got := fs.vols["taskvolA"]["output"]["result.txt"]; got != "saw:a1.csv,a2.csv" { t.Fatalf("A output %q", got) }
	if got := fs.vols["taskvolB"]["output"]["result.txt"]; got != "saw:b1.csv" { t.Fatalf("B output %q", got) }
	// and after the call the warm container holds nothing
	if len(fs.ctrs[e1.containerID]["input"])+len(fs.ctrs[e1.containerID]["output"]) != 0 {
		t.Fatalf("warm container must be wiped after the call: %v", fs.ctrs[e1.containerID])
	}
}

// ---- 3. per-run extra variables / creds never fork or retire the container ---
func TestWarmDifferentExtraVariablesReuseContainer(t *testing.T) {
	var f = newWarmFake()
	var e, _ = newWarmExec(t, f, true)
	newWarmFS(f)
	p1 := stagedPayload()
	p2 := stagedPayload()
	p2.ContainerEnv = map[string]string{"INPUT_DIR": "/data/input", "OUTPUT_DIR": "/data/output",
		"MY_RUN_PARAM": "7", "ANOTHER": "x"}
	e1, err := runWarmCall(t, e, 1, "tv1", p1)
	if err != nil { t.Fatal(err) }
	e2, err := runWarmCall(t, e, 1, "tv2", p2)
	if err != nil { t.Fatal(err) }
	if e1.containerID != e2.containerID {
		t.Fatal("extra per-run variables must not create a new warm container (exec mode)")
	}
}

// ---- 4. tenant A never reuses tenant B's warm container (inputs path) -------
func TestWarmInputsNeverCrossTenant(t *testing.T) {
	var f = newWarmFake()
	var e, _ = newWarmExec(t, f, true)
	fs := newWarmFS(f)
	p := stagedPayload()
	warmDir(fs.vols, "tvA", "input")["secretA.txt"] = "A"
	warmDir(fs.vols, "tvB", "input")["b.txt"] = "B"
	ea, err := runWarmCall(t, e, 1, "tvA", p)
	if err != nil { t.Fatal(err) }
	eb, err := runWarmCall(t, e, 2, "tvB", p)
	if err != nil { t.Fatal(err) }
	if ea.containerID == eb.containerID { t.Fatal("tenant 2 reused tenant 1's warm container") }
	if strings.Join(fs.seen[1], ",") != "b.txt" { t.Fatalf("tenant 2 saw %v", fs.seen[1]) }
}

// ---- 5. staging failure -> typed error, entry retired, nothing ran ----------
func TestWarmStagingFailureIsColdFallbackError(t *testing.T) {
	var f = newWarmFake()
	var e, _ = newWarmExec(t, f, true)
	fs := newWarmFS(f)
	fs.failGet = true
	p := stagedPayload()
	warmDir(fs.vols, "tvF", "input")["x.txt"] = "x"
	ent, err := runWarmCall(t, e, 1, "tvF", p)
	if err == nil || !strings.Contains(err.Error(), errWarmStageIn.Error()) {
		t.Fatalf("staging failure must surface errWarmStageIn, got %v", err)
	}
	if len(fs.seen) != 0 { t.Fatal("the node must NOT run when staging failed") }
	pool := e.warmPool()
	pool.mu.Lock()
	live := pool.entries[ent.key] == ent
	pool.mu.Unlock()
	if live { t.Fatal("the entry must be retired after a staging failure") }
}
