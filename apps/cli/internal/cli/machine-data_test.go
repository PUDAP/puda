package cli

import (
	"strings"
	"testing"

	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
)

func TestMachineDataEntries(t *testing.T) {
	xy, stream := "xy", "ch{channel}"
	catalog := []pudanats.MachineCommand{
		{Name: "home"},
		{Name: "scan", Data: &pudanats.MachineCommandData{Summary: "Powder XRD pattern.", Format: &xy, Uses: []string{"Phase identification"}, Stream: &stream}},
		{Name: "capture", Data: &pudanats.MachineCommandData{Summary: "Deck image."}},
	}

	all, err := machineDataEntries("xrd.1", catalog, "")
	if err != nil {
		t.Fatal(err)
	}
	if len(all) != 2 || all[0].Command != "scan" || all[1].Command != "capture" {
		t.Fatalf("entries=%+v, want scan and capture only", all)
	}
	if all[1].Uses == nil || all[1].Format != nil {
		t.Fatalf("capture=%+v, want empty uses and null format", all[1])
	}
	if all[0].Stream == nil || *all[0].Stream != "puda.xrd-1.tlm.stream.ch{channel}" || all[1].Stream != nil {
		t.Fatalf("entries=%+v, want the stream's subject for scan only", all)
	}
	if text := formatMachineData(all); strings.Count(text, "stream: puda.xrd-1.tlm.stream.ch{channel}") != 1 {
		t.Fatalf("text=%s", text)
	}

	one, err := machineDataEntries("xrd.1", catalog, "scan,home")
	if err != nil {
		t.Fatal(err)
	}
	if len(one) != 1 || one[0].Command != "scan" {
		t.Fatalf("entries=%+v, want scan only", one)
	}

	if _, err := machineDataEntries("xrd.1", catalog, "missing"); err == nil || !strings.Contains(err.Error(), "missing") {
		t.Fatalf("err=%v, want unknown command error", err)
	}

}
