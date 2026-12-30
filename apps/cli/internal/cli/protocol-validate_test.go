package cli

import (
	"encoding/json"
	"fmt"
	"reflect"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
	"github.com/PUDAP/puda/apps/cli/internal/puda"
)

func boolPointer(value bool) *bool { return &value }

func testCatalog(entries ...pudanats.MachineCommand) pudanats.MachineCommands {
	return pudanats.MachineCommands{Commands: "human text must not be parsed", Catalog: entries}
}

func testCommand(name, signature, doc string, safety *pudanats.MachineCommandSafety) pudanats.MachineCommand {
	return pudanats.MachineCommand{Name: name, Signature: signature, Doc: &doc, DocPresent: true, Safety: safety, SafetyPresent: true}
}

func moveCatalog() pudanats.MachineCommands {
	return testCatalog(testCommand(
		"move_to",
		"(x: float, y: float, z: float) -> dict",
		"Move to an absolute simulated position.",
		&pudanats.MachineCommandSafety{
			Summary:       "Confirm the workspace is clear before moving.",
			Hazards:       []string{"collision"},
			Requires:      stringPointer("Machine must just have been homed and the workspace clear."),
			ForbiddenWhen: stringPointer("Do not move if the workspace is occupied, human movement is detected"),
			Confirm:       boolPointer(true),
		},
	))
}

func stringPointer(value string) *string { return &value }

func validProtocol(commands ...puda.CommandRequest) *puda.ProtocolFile {
	return &puda.ProtocolFile{Commands: commands}
}

func TestValidateAndEnrichProtocolUsesStructuredCatalogAndSafety(t *testing.T) {
	protocol := validProtocol(puda.CommandRequest{
		StepNumber: 1,
		MachineID:  "machine-001",
		Name:       "move_to",
		Params: map[string]interface{}{
			"x": float64(1), "y": float64(1), "z": float64(1),
		},
	})

	got, validationErrors := validateAndEnrichProtocol(protocol, func(machineID string) (pudanats.MachineCommands, error) {
		if machineID != "machine-001" {
			t.Fatalf("unexpected machine ID %q", machineID)
		}
		return moveCatalog(), nil
	})

	if len(validationErrors) != 0 || got == nil {
		t.Fatalf("got = %+v, validation errors = %v", got, validationErrors)
	}
	command := got.Commands[0]
	if command.Description != "Move to an absolute simulated position." || command.Safety == nil {
		t.Fatalf("structured metadata was not preserved: %+v", command)
	}
	if command.Safety.Summary != "Confirm the workspace is clear before moving." || !command.Safety.Confirm {
		t.Fatalf("safety = %+v", command.Safety)
	}
	if command.Safety.Requires != "Machine must just have been homed and the workspace clear." {
		t.Fatalf("requires = %q", command.Safety.Requires)
	}
	if command.Safety.ForbiddenWhen != "Do not move if the workspace is occupied, human movement is detected" {
		t.Fatalf("forbidden_when = %q", command.Safety.ForbiddenWhen)
	}
}

func TestValidateAndEnrichProtocolRejectsMalformedStructuredCatalog(t *testing.T) {
	tests := []struct {
		name    string
		catalog pudanats.MachineCommands
		field   string
		message string
	}{
		{name: "missing catalog", catalog: pudanats.MachineCommands{}, field: "machine_id", message: "catalog"},
		{name: "missing name", catalog: testCatalog(testCommand("", "(x: int)", "doc", nil)), field: "name", message: "not found"},
		{name: "missing signature", catalog: testCatalog(testCommand("run", "", "doc", nil)), field: "name", message: "catalog"},
		{name: "missing doc field", catalog: testCatalog(pudanats.MachineCommand{Name: "run", Signature: "(x: int)", SafetyPresent: true}), field: "name", message: "catalog"},
		{name: "missing safety field", catalog: testCatalog(pudanats.MachineCommand{Name: "run", Signature: "(x: int)", Doc: stringPointer("doc")}), field: "name", message: "catalog"},
		{name: "malformed safety", catalog: testCatalog(testCommand("run", "(x: int)", "doc", &pudanats.MachineCommandSafety{Summary: "safe", Confirm: nil})), field: "name", message: "catalog"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			protocol := validProtocol(puda.CommandRequest{StepNumber: 1, MachineID: "machine", Name: "run", Params: map[string]interface{}{"x": float64(1)}})
			got, validationErrors := validateAndEnrichProtocol(protocol, func(string) (pudanats.MachineCommands, error) { return test.catalog, nil })
			if got != nil || len(validationErrors) == 0 {
				t.Fatalf("got = %+v, errors = %v", got, validationErrors)
			}
			if validationErrors[0].Field != test.field || !strings.Contains(validationErrors[0].Message, test.message) {
				t.Fatalf("error = %+v", validationErrors[0])
			}
		})
	}
}

func TestValidateAndEnrichProtocolIgnoresUnusedUnparseableCatalogCommands(t *testing.T) {
	catalog := testCatalog(
		testCommand("CA", "(self, callback: Callable[[int], str], **kwargs)", "Unused and unparseable.", nil),
		testCommand("CV", "(self, params: dict[str, Any] | None = None, **kwargs)", "Cyclic voltammetry.", nil),
	)
	protocol := validProtocol(puda.CommandRequest{
		StepNumber: 1,
		MachineID:  "biologic",
		Name:       "CV",
		Params: map[string]interface{}{
			"start":         float64(-0.025),
			"end":           float64(-0.5),
			"E2":            float64(-0.025),
			"channels":      []interface{}{float64(0)},
			"retrieve_data": true,
		},
	})
	got, validationErrors := validateAndEnrichProtocol(protocol, func(machineID string) (pudanats.MachineCommands, error) {
		if machineID != "biologic" {
			t.Fatalf("unexpected machine ID %q", machineID)
		}
		return catalog, nil
	})
	if len(validationErrors) != 0 || got == nil {
		t.Fatalf("got = %+v, validation errors = %v", got, validationErrors)
	}
	if got.Commands[0].Name != "CV" {
		t.Fatalf("commands = %+v", got.Commands)
	}
}

func TestValidateAndEnrichProtocolRejectsLifecycleSteps(t *testing.T) {
	for name, want := range map[string]string{
		"end":   "puda protocol run starts and ends every machine itself",
		"Start": "puda protocol run starts and ends every machine itself",
		"pause": "is a lifecycle hook, not a protocol step",
		"abort": "is a lifecycle hook, not a protocol step",
	} {
		protocol := validProtocol(puda.CommandRequest{StepNumber: 1, MachineID: "machine-001", Name: name})
		got, validationErrors := validateAndEnrichProtocol(protocol, func(string) (pudanats.MachineCommands, error) {
			return moveCatalog(), nil
		})
		if got != nil || len(validationErrors) != 1 || !strings.Contains(validationErrors[0].Message, want) {
			t.Fatalf("%s: got = %+v, errors = %+v", name, got, validationErrors)
		}
	}
}

func TestValidateAndEnrichProtocolReturnsErrorsInProtocolOrderDespiteFetchCompletionOrder(t *testing.T) {
	protocol := validProtocol(
		puda.CommandRequest{StepNumber: 1, MachineID: "slow", Name: "missing"},
		puda.CommandRequest{StepNumber: 2, MachineID: "fast", Name: "missing"},
	)
	_, errors := validateAndEnrichProtocol(protocol, func(machineID string) (pudanats.MachineCommands, error) {
		if machineID == "slow" {
			time.Sleep(time.Millisecond)
		}
		return testCatalog(testCommand("home", "()", "Home.", nil)), nil
	})
	if len(errors) != 2 || errors[0].CommandIndex != 0 || errors[1].CommandIndex != 1 {
		t.Fatalf("errors are not in protocol order: %+v", errors)
	}
}

func TestValidateAndEnrichProtocolBoundsCatalogFetchConcurrency(t *testing.T) {
	var mutex sync.Mutex
	active, maximum := 0, 0
	commands := make([]puda.CommandRequest, 12)
	for index := range commands {
		commands[index] = puda.CommandRequest{StepNumber: index + 1, MachineID: fmt.Sprintf("machine-%02d", index), Name: "home"}
	}

	_, validationErrors := validateAndEnrichProtocol(validProtocol(commands...), func(string) (pudanats.MachineCommands, error) {
		mutex.Lock()
		active++
		if active > maximum {
			maximum = active
		}
		mutex.Unlock()
		time.Sleep(time.Millisecond)
		mutex.Lock()
		active--
		mutex.Unlock()
		return testCatalog(testCommand("home", "() -> None", "Home.", nil)), nil
	})

	if len(validationErrors) != 0 {
		t.Fatalf("validation errors = %v", validationErrors)
	}
	if maximum > machineCatalogWorkerLimit {
		t.Fatalf("maximum concurrent fetches = %d, limit = %d", maximum, machineCatalogWorkerLimit)
	}
}

func TestValidateAndEnrichProtocolAcceptsFirstLoadDeckLayout(t *testing.T) {
	catalog := testCatalog(
		testCommand("home", "(self) -> None", "Home the machine.", nil),
		testCommand(
			"load_deck",
			"(self, layout: Dict[str, str]) -> Dict[str, Dict[str, str | None]]",
			"Load multiple labware into the deck at once.",
			nil,
		),
	)
	protocol := validProtocol(puda.CommandRequest{
		StepNumber: 1,
		MachineID:  "first",
		Name:       "load_deck",
		Params: map[string]interface{}{
			"layout": map[string]interface{}{
				"A2": "MEA_cell_MTP",
				"C1": "trash_bin_create",
				"C2": "polyelectric_8_wellplate_30000ul",
				"C3": "opentrons_96_tiprack_300ul",
			},
		},
	})
	got, validationErrors := validateAndEnrichProtocol(protocol, func(machineID string) (pudanats.MachineCommands, error) {
		if machineID != "first" {
			t.Fatalf("unexpected machine ID %q", machineID)
		}
		return catalog, nil
	})
	if len(validationErrors) != 0 || got == nil {
		t.Fatalf("got = %+v, validation errors = %v", got, validationErrors)
	}
	if got.Commands[0].Name != "load_deck" {
		t.Fatalf("commands = %+v", got.Commands)
	}

	homeProtocol := validProtocol(puda.CommandRequest{StepNumber: 1, MachineID: "first", Name: "home"})
	got, validationErrors = validateAndEnrichProtocol(homeProtocol, func(string) (pudanats.MachineCommands, error) { return catalog, nil })
	if len(validationErrors) != 0 || got == nil {
		t.Fatalf("unrelated home command failed because load_deck is in the catalog: %v", validationErrors)
	}
}

// Every structural and catalog error is reported at once, in protocol order;
// invalid machine IDs are never resolved.
func TestValidateAndEnrichProtocolAggregatesErrors(t *testing.T) {
	protocol := validProtocol(
		puda.CommandRequest{StepNumber: 0, MachineID: "machine", Name: "missing"},
		puda.CommandRequest{StepNumber: 1, MachineID: "", Name: "also_missing"},
		puda.CommandRequest{StepNumber: 1, MachineID: "broken", Name: ""},
	)
	got, validationErrors := validateAndEnrichProtocol(protocol, func(machineID string) (pudanats.MachineCommands, error) {
		switch machineID {
		case "machine":
			return testCatalog(testCommand("home", "()", "Home.", nil)), nil
		case "broken":
			return pudanats.MachineCommands{}, fmt.Errorf("catalog unavailable")
		}
		t.Fatalf("attempted to resolve invalid machine ID %q", machineID)
		return pudanats.MachineCommands{}, nil
	})
	if got != nil {
		t.Fatalf("got partially enriched protocol: %+v", got)
	}
	var fields []string
	for _, e := range validationErrors {
		fields = append(fields, fmt.Sprintf("%d:%s", e.CommandIndex, e.Field))
	}
	if want := "0:step_number,0:name,1:machine_id,2:name,2:machine_id"; strings.Join(fields, ",") != want {
		t.Fatalf("errors = %s, want %s: %+v", strings.Join(fields, ","), want, validationErrors)
	}
}

// wait is resolved locally: no catalog fetch, and it does not count as a machine.
func TestValidateAndEnrichProtocolSkipsCatalogFetchForWait(t *testing.T) {
	wait := puda.CommandRequest{StepNumber: 1, Name: "wait", Params: map[string]interface{}{"seconds": float64(2)}}
	move := puda.CommandRequest{StepNumber: 2, MachineID: "machine-001", Name: "move_to", Params: map[string]interface{}{
		"x": float64(1), "y": float64(1), "z": float64(1),
	}}
	for _, tc := range []struct {
		commands []puda.CommandRequest
		fetched  string
		machines int
	}{
		{[]puda.CommandRequest{wait, move}, "machine-001", 1},
		{[]puda.CommandRequest{wait}, "", 0},
	} {
		var fetched []string
		got, validationErrors := validateAndEnrichProtocol(validProtocol(tc.commands...), func(machineID string) (pudanats.MachineCommands, error) {
			fetched = append(fetched, machineID)
			return moveCatalog(), nil
		})
		if len(validationErrors) != 0 || got == nil {
			t.Fatalf("got = %+v, validation errors = %v", got, validationErrors)
		}
		if strings.Join(fetched, ",") != tc.fetched || got.Summary.Machines != tc.machines || len(got.Commands) != len(tc.commands) || got.Commands[0].Name != "wait" {
			t.Fatalf("fetched %v, got %+v", fetched, got)
		}
	}
}

func TestValidateCommandParamsRejectsDuplicateNamesAcrossParamsAndKwargs(t *testing.T) {
	command := puda.CommandRequest{Name: "run", Params: map[string]interface{}{"x": float64(1)}, Kwargs: map[string]interface{}{"x": float64(2)}}
	parsed := parsedMachineCommand{Params: map[string]parsedMachineParam{"x": {Required: true, Type: parameterType{Kind: parameterFloat}}}}

	errors := validateCommandParams(0, command, parsed)
	if len(errors) != 1 || errors[0].Field != "kwargs.x" || !strings.Contains(errors[0].Message, "both params and kwargs") {
		t.Fatalf("errors = %+v", errors)
	}
}

func TestParseMachineCommandPrefersCatalogParameterSchemas(t *testing.T) {
	command := testCommand("run", "(user_id: UserId)", "Run.", nil)
	command.Parameters = map[string]pudanats.CatalogParameter{
		"user_id": {Required: true, Schema: json.RawMessage(`{"kind":"str"}`)},
	}
	parsed, err := parseMachineCommand(command)
	if err != nil {
		t.Fatal(err)
	}
	if parsed.Params["user_id"].Type.Kind != parameterString {
		t.Fatalf("schema = %+v", parsed.Params["user_id"].Type)
	}
	errors := validateCommandParams(0, puda.CommandRequest{Name: "run", Params: map[string]interface{}{"user_id": "abc"}}, parsed)
	if len(errors) != 0 {
		t.Fatalf("valid NewType value rejected: %+v", errors)
	}
}

// The SDK<->CLI annotation contract: accepted spellings, equivalent forms
// and the Python-only forms that are rejected with an actionable message.
func TestParseParameterType(t *testing.T) {
	stringType := parameterType{Kind: parameterString}
	intType := parameterType{Kind: parameterInt}
	for annotation, want := range map[string]parameterType{
		"str":                   stringType,
		"string":                stringType,
		"int":                   intType,
		"integer":               intType,
		"float":                 {Kind: parameterFloat},
		"number":                {Kind: parameterFloat},
		"bool":                  {Kind: parameterBool},
		"boolean":               {Kind: parameterBool},
		"bytes":                 {Kind: parameterBytes},
		"None":                  {Kind: parameterNull},
		"null":                  {Kind: parameterNull},
		"dict":                  {Kind: parameterDict},
		"Dict":                  {Kind: parameterDict},
		"object":                {Kind: parameterDict},
		"dict[str, str]":        {Kind: parameterDict, Values: &stringType},
		"dict[str, int]":        {Kind: parameterDict, Values: &intType},
		"Dict[str, str]":        {Kind: parameterDict, Values: &stringType},
		"Dict[str, int]":        {Kind: parameterDict, Values: &intType},
		"object[str, str]":      {Kind: parameterDict, Values: &stringType},
		"typing.Dict[str, str]": {Kind: parameterDict, Values: &stringType},
		"list":                  {Kind: parameterList},
		"List":                  {Kind: parameterList},
		"array":                 {Kind: parameterList},
		"list[str]":             {Kind: parameterList, Items: &stringType},
		"List[str]":             {Kind: parameterList, Items: &stringType},
		"array[str]":            {Kind: parameterList, Items: &stringType},
		"Optional[str]":         {Kind: parameterString, Nullable: true},
		"Union[str, None]":      {Kind: parameterString, Nullable: true},
		"str | None":            {Kind: parameterString, Nullable: true},
		"string | null":         {Kind: parameterString, Nullable: true},
		"Any":                   {Kind: parameterAny},
	} {
		if got, err := parseParameterType(annotation); err != nil || !reflect.DeepEqual(got, want) {
			t.Errorf("%s: got %+v (%v), want %+v", annotation, got, err, want)
		}
	}

	for _, pair := range [][2]string{
		{"List[int]", "list[int]"},
		{"list[int]", "array[int]"},
		{"Union[int, float]", "int | float"},
		{"int | float", "Union[float, int]"},
	} {
		left, errLeft := parseParameterType(pair[0])
		right, errRight := parseParameterType(pair[1])
		if errLeft != nil || errRight != nil || !reflect.DeepEqual(left, right) {
			t.Errorf("%s = %+v (%v), %s = %+v (%v)", pair[0], left, errLeft, pair[1], right, errRight)
		}
	}
	if union, _ := parseParameterType("int | float"); union.Kind != parameterUnion || len(union.Members) != 2 {
		t.Errorf("union schema = %+v", union)
	}

	for annotation, fragments := range map[string][]string{
		"Literal['a', 'b']":      nil,
		"Annotated[str, 'meta']": nil,
		`NewType("UserId", str)`: nil,
		"Mapping[str, str]":      nil,
		"tuple[str, int]":        nil,
		"set[str]":               nil,
		"Dict[int, str]":         {"object keys must be str", "origin=Dict", "args=[int, str]"},
		"Callable[[int], str]":   {"origin=Callable", "JSON-compatible primitive"},
	} {
		_, err := parseParameterType(annotation)
		for _, want := range append(fragments, "unsupported annotation") {
			if err == nil || !strings.Contains(err.Error(), want) {
				t.Errorf("%s: error %v, want %q", annotation, err, want)
			}
		}
	}
}

// Values are checked against parsed annotations, including container items,
// nullability, Any and bytes.
func TestValidateParamValue(t *testing.T) {
	basic := "(count: 'int', ratio: 'float', label: 'str', enabled: 'bool', options: 'dict', values: 'list', note: 'str | None' = None)"
	containers := "(layout: Dict[str, str], values: list[int])"
	anyBytes := "(payload: Any, blob: bytes, note: str | null = null)"
	for _, tc := range []struct {
		name, signature string
		params          map[string]interface{}
		errors          int
		message         string
	}{
		{"basic types", basic, map[string]interface{}{
			"count": float64(2), "ratio": float64(2.5), "label": "ok", "enabled": true,
			"options": map[string]interface{}{}, "values": []interface{}{}, "note": nil,
		}, 0, ""},
		{"wrong basic types", basic, map[string]interface{}{
			"count": float64(2.5), "ratio": "2.5", "label": true, "enabled": float64(1),
			"options": []interface{}{}, "values": map[string]interface{}{}, "note": float64(1),
		}, 7, ""},
		{"null for a non-nullable type", "(x: int)", map[string]interface{}{"x": nil}, 1, "does not allow null"},
		{"container items", containers, map[string]interface{}{
			"layout": map[string]interface{}{"A2": "MEA_cell_MTP"}, "values": []interface{}{float64(1), float64(2)},
		}, 0, ""},
		{"wrong container items", containers, map[string]interface{}{
			"layout": map[string]interface{}{"A2": float64(1)}, "values": []interface{}{"a"},
		}, 2, ""},
		{"any and bytes", anyBytes, map[string]interface{}{
			"payload": map[string]interface{}{"ok": true}, "blob": "abc", "note": "hello",
		}, 0, ""},
		{"any accepts null, bytes needs a string", anyBytes, map[string]interface{}{"payload": nil, "blob": float64(1)}, 1, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			parsed, err := parseMachineCommand(testCommand("run", tc.signature, "Run.", nil))
			if err != nil {
				t.Fatal(err)
			}
			errors := validateCommandParams(0, puda.CommandRequest{Name: "run", Params: tc.params}, parsed)
			if len(errors) != tc.errors || tc.message != "" && !strings.Contains(errors[0].Message, tc.message) {
				t.Fatalf("errors = %+v, want %d", errors, tc.errors)
			}
		})
	}
}

// Signatures: positional-only and unbalanced ones are rejected, parentheses
// inside annotations and defaults are matched, and unannotated parameters,
// *args and **kwargs accept anything.
func TestParseMachineCommandSignature(t *testing.T) {
	for signature, want := range map[string]string{
		"(x: int, /, y: int)": "positional-only",
		"(callback: Callable[[int], str] = factory(1)) -> None": "unsupported annotation",
		"(x: int": "unbalanced",
	} {
		if _, err := parseMachineCommand(testCommand("run", signature, "Run.", nil)); err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("%s: error %v, want %q", signature, err, want)
		}
	}

	parsed, err := parseMachineCommand(testCommand("CV", "(self, params: dict[str, Any] | None = None, message, *args, **kwargs)", "Cyclic voltammetry.", nil))
	if err != nil {
		t.Fatal(err)
	}
	if parsed.ExtraKwargs == nil || parsed.ExtraKwargs.Kind != parameterAny || parsed.Params["message"].Type.Kind != parameterAny {
		t.Fatalf("kwargs = %+v, message = %+v", parsed.ExtraKwargs, parsed.Params["message"])
	}
	if _, ok := parsed.Params["args"]; ok {
		t.Fatalf("variadic args should be ignored: %+v", parsed.Params)
	}
	errors := validateCommandParams(0, puda.CommandRequest{Name: "CV", Params: map[string]interface{}{
		"message": "x", "start": float64(-0.025), "channels": []interface{}{float64(0)},
	}}, parsed)
	if len(errors) != 0 {
		t.Fatalf("unannotated kwargs rejected extra params: %+v", errors)
	}
}

func TestSameMachineTwiceInAStepNeedsConcurrentCommands(t *testing.T) {
	record, home := testCommand("record", "(channel: int)", "doc", nil), testCommand("home", "()", "doc", nil)
	record.Concurrent = true
	on := func(step int, machineID, name string) puda.CommandRequest {
		command := puda.CommandRequest{StepNumber: step, MachineID: machineID, Name: name}
		if name == "record" {
			command.Params = map[string]interface{}{"channel": float64(1)}
		}
		return command
	}
	for name, tc := range map[string]struct {
		commands []puda.CommandRequest
		wrong    []int
	}{
		"all concurrent":     {[]puda.CommandRequest{on(1, "m", "record"), on(1, "m", "record")}, nil},
		"one is not":         {[]puda.CommandRequest{on(1, "m", "record"), on(1, "m", "home")}, []int{1}},
		"none is":            {[]puda.CommandRequest{on(1, "m", "home"), on(1, "m", "home")}, []int{0, 1}},
		"different machines": {[]puda.CommandRequest{on(1, "m", "home"), on(1, "n", "home")}, nil},
		"different steps":    {[]puda.CommandRequest{on(1, "m", "home"), on(2, "m", "home")}, nil},
	} {
		_, validationErrors := validateAndEnrichProtocol(validProtocol(tc.commands...), func(string) (pudanats.MachineCommands, error) {
			return testCatalog(record, home), nil
		})
		var wrong []int
		for _, err := range validationErrors {
			if err.Field == "step_number" {
				wrong = append(wrong, err.CommandIndex)
			}
		}
		if !slices.Equal(wrong, tc.wrong) || len(validationErrors) != len(wrong) {
			t.Errorf("%s: errors %v, want them on commands %v", name, validationErrors, tc.wrong)
		}
	}
}
