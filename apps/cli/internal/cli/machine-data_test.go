package cli

import (
	"strings"
	"testing"

	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
)

func TestMachineDataEntries(t *testing.T) {
	xy := "xy"
	catalog := []pudanats.MachineCommand{
		{Name: "home"},
		{Name: "scan", Data: &pudanats.MachineCommandData{Summary: "Powder XRD pattern.", Format: &xy, Uses: []string{"Phase identification"}}},
		{Name: "capture", Data: &pudanats.MachineCommandData{Summary: "Deck image."}},
	}

	all, err := machineDataEntries(catalog, "")
	if err != nil {
		t.Fatal(err)
	}
	if len(all) != 2 || all[0].Command != "scan" || all[1].Command != "capture" {
		t.Fatalf("entries=%+v, want scan and capture only", all)
	}
	if all[1].Uses == nil || all[1].Format != nil {
		t.Fatalf("capture=%+v, want empty uses and null format", all[1])
	}

	one, err := machineDataEntries(catalog, "scan,home")
	if err != nil {
		t.Fatal(err)
	}
	if len(one) != 1 || one[0].Command != "scan" {
		t.Fatalf("entries=%+v, want scan only", one)
	}

	if _, err := machineDataEntries(catalog, "missing"); err == nil || !strings.Contains(err.Error(), "missing") {
		t.Fatalf("err=%v, want unknown command error", err)
	}

	text := formatMachineData(all)
	for _, want := range []string{"scan\n    Powder XRD pattern.", "format: xy", "uses: Phase identification", "capture\n    Deck image."} {
		if !strings.Contains(text, want) {
			t.Fatalf("human output missing %q:\n%s", want, text)
		}
	}
}
