package cli

import (
	"bytes"
	"encoding/json"
	"testing"

	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
)

// The list is grouped by host, then name, with a total count.
func TestWriteLivestreamListJSON(t *testing.T) {
	streams := []pudanats.Livestream{
		{Name: "deck", Host: "first", Description: "Deck view", MachineIDs: []string{"first", "biologic"}, URLs: pudanats.DeriveLivestreamURLs("first", "deck")},
		{Name: "livestream", Host: "first", Description: "Cam 1", MachineIDs: []string{"first"}, URLs: pudanats.DeriveLivestreamURLs("first", "livestream")},
		{Name: "room", Host: "lab", Description: "Lab overview", MachineIDs: []string{}, URLs: pudanats.DeriveLivestreamURLs("lab", "room")},
	}
	var jsonBuf bytes.Buffer
	if err := writeLivestreamList(&jsonBuf, streams, false); err != nil {
		t.Fatal(err)
	}
	var payload struct {
		Livestreams map[string]map[string]livestreamListItem `json:"livestreams"`
		Count       int                                      `json:"count"`
	}
	if err := json.Unmarshal(jsonBuf.Bytes(), &payload); err != nil {
		t.Fatal(err)
	}
	if payload.Count != 3 || len(payload.Livestreams) != 2 {
		t.Fatalf("got %+v", payload)
	}
	if payload.Livestreams["first"]["deck"].Description != "Deck view" || payload.Livestreams["first"]["livestream"].Description != "Cam 1" {
		t.Fatalf("first=%+v", payload.Livestreams["first"])
	}
	if payload.Livestreams["first"]["deck"].URLs.HLS != "http://first:8888/deck/" {
		t.Fatalf("urls=%+v", payload.Livestreams["first"]["deck"].URLs)
	}
	if payload.Livestreams["lab"]["room"].Description != "Lab overview" {
		t.Fatalf("lab=%+v", payload.Livestreams["lab"])
	}

}
