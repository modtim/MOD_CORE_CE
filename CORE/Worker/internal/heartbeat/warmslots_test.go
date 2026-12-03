package heartbeat

// KEEP-WARM-1.1.3 - the heartbeat's warm_slots transport contract.
//
// Idle keep-warm slot keys ("tenant|digest|node") ride every beat. A provider
// that answers with an EMPTY (or nil) list is sent as [] so the manager drops
// slots that were retired; no provider means the field is omitted entirely.

import (
	"context"
	"encoding/json"
	"testing"
)

func TestSend_WarmSlotsReported(t *testing.T) {
	srv, got := captureHeartbeatBody(t)
	defer srv.Close()
	h := newSendTestHeartbeat(srv)
	h.OnWarmSlots(func() []string { return []string{"7|sha256:abc|node_a"} })
	h.send(context.Background())
	v, ok := (*got)["warm_slots"]
	if !ok {
		t.Fatalf("warm_slots missing from payload (keys %#v)", *got)
	}
	b, _ := json.Marshal(v)
	if string(b) != `["7|sha256:abc|node_a"]` {
		t.Fatalf("warm_slots = %s", b)
	}
}

func TestSend_WarmSlotsEmptyAndNilSentAsEmptyList(t *testing.T) {
	for name, fn := range map[string]WarmSlotsProvider{
		"empty": func() []string { return []string{} },
		"nil":   func() []string { return nil },
	} {
		srv, got := captureHeartbeatBody(t)
		h := newSendTestHeartbeat(srv)
		h.OnWarmSlots(fn)
		h.send(context.Background())
		v, ok := (*got)["warm_slots"]
		if !ok {
			t.Fatalf("%s: warm_slots must be sent as [] so retired slots clear", name)
		}
		if b, _ := json.Marshal(v); string(b) != "[]" {
			t.Fatalf("%s: warm_slots = %s, want []", name, b)
		}
		srv.Close()
	}
}

func TestSend_WarmSlotsOmittedWithoutProvider(t *testing.T) {
	srv, got := captureHeartbeatBody(t)
	defer srv.Close()
	h := newSendTestHeartbeat(srv)
	h.send(context.Background())
	if _, ok := (*got)["warm_slots"]; ok {
		t.Fatalf("warm_slots must be omitted when no provider is registered")
	}
}
