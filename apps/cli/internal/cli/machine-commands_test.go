package cli

import (
	"strings"
	"testing"
)

const sampleMachineCommands = `get_position(self) -> dict[str, float]
    Current simulated cartesian position (telemetry only).

home(self) -> dict
    Home the machine. Used by puda machine run fake home.

    Returns:
        dict: Homed flag and origin position

move(self, x: float) -> dict
    Move along X.

move_to(self, x: float, y: float, z: float) -> dict
    Move to an absolute simulated position.
    safety:
        Confirm the workspace is clear before moving.
        hazards: collision
        requires: Machine must just have been homed and the workspace clear.
        forbidden_when: Do not move if the workspace is occupied, human movement is detected
        confirm: true

    Args:
        x: Target X
        y: Target Y
        z: Target Z

    Returns:
        dict: New position

echo(self, message: str = '') -> dict
    Echo a string back. Useful for round-trip command tests.
`

// Names select whole catalog blocks: exact names only, comma lists in the
// requested order, duplicates once, and every missing name reported.
func TestExtractMachineCommandText(t *testing.T) {
	echoHome := "echo(self, message: str = '') -> dict\n    Echo a string back. Useful for round-trip command tests.\n\n" +
		"home(self) -> dict\n    Home the machine. Used by puda machine run fake home.\n\n    Returns:\n        dict: Homed flag and origin position"
	for _, tc := range []struct {
		catalog, names, want, err string
	}{
		{sampleMachineCommands, "move_to", `move_to(self, x: float, y: float, z: float) -> dict
    Move to an absolute simulated position.
    safety:
        Confirm the workspace is clear before moving.
        hazards: collision
        requires: Machine must just have been homed and the workspace clear.
        forbidden_when: Do not move if the workspace is occupied, human movement is detected
        confirm: true

    Args:
        x: Target X
        y: Target Y
        z: Target Z

    Returns:
        dict: New position`, ""},
		{sampleMachineCommands, "move", "move(self, x: float) -> dict\n    Move along X.", ""},
		{sampleMachineCommands, " echo, home,echo ,home", echoHome, ""},
		{sampleMachineCommands, "missing", "", `command "missing" not found; available: get_position, home, move, move_to, echo`},
		{sampleMachineCommands, "missing,home,also_missing", "", `commands "missing", "also_missing" not found`},
		{sampleMachineCommands, " , ", "", "at least one command name is required"},
		{"", "home", "", `command "home" not found`},
	} {
		got, err := extractMachineCommandText(tc.catalog, tc.names)
		if tc.err != "" {
			if err == nil || !strings.HasPrefix(err.Error(), tc.err) {
				t.Errorf("%q: error %v, want %q", tc.names, err, tc.err)
			}
			continue
		}
		if err != nil || got != tc.want {
			t.Errorf("%q: got (%v)\n%s\nwant\n%s", tc.names, err, got, tc.want)
		}
	}
}
