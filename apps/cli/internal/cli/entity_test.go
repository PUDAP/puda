package cli

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	"github.com/santhosh-tekuri/jsonschema/v6"
	"github.com/spf13/cobra"
	"github.com/spf13/pflag"
)

// entityProject creates a temp project with runs r1 and r2, logs in as zhao
// and captures published events instead of connecting to NATS.
func entityProject(t *testing.T) (*db.Store, *[]entityEvent) {
	t.Helper()
	dir := t.TempDir()
	t.Chdir(dir)
	t.Setenv("HOME", dir)
	t.Setenv("XDG_CONFIG_HOME", filepath.Join(dir, ".config"))
	if err := os.MkdirAll(filepath.Join(dir, ".config", "puda"), 0700); err != nil {
		t.Fatal(err)
	}
	global := testGlobalConfigWithProfile
	if err := os.WriteFile(filepath.Join(dir, ".config", "puda", "config.json"), []byte(global), 0600); err != nil {
		t.Fatal(err)
	}
	config := `{"user":{"user_id":"u1","username":"zhao"},"database":{"path":"puda.db"}}`
	if err := os.WriteFile(filepath.Join(dir, "puda.config"), []byte(config), 0600); err != nil {
		t.Fatal(err)
	}
	store, err := db.Connect()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.Disconnect() })
	if _, err := store.ExecSQL(`INSERT INTO run(run_id, protocol_id) VALUES ('r1', 'p'), ('r2', 'p');`); err != nil {
		t.Fatal(err)
	}
	var published []entityEvent
	previous := publishEntityEvents
	publishEntityEvents = func(store *db.Store, events []entityEvent) error {
		published = append(published, events...)
		return nil
	}
	t.Cleanup(func() { publishEntityEvents = previous })
	return store, &published
}

// runEntity runs "puda entity <args>" with stdin and returns the decoded JSON
// result. It fails the test if stdout is not exactly one JSON object.
func runEntity(t *testing.T, stdin string, args ...string) (map[string]any, error) {
	t.Helper()
	for _, sub := range entityCmd.Commands() {
		sub.Flags().VisitAll(func(f *pflag.Flag) {
			f.Value.Set(f.DefValue)
			f.Changed = false
		})
	}
	root := &cobra.Command{Use: "test", SilenceErrors: true, SilenceUsage: true}
	rootCmd.RemoveCommand(entityCmd)
	root.AddCommand(entityCmd)
	defer func() {
		root.RemoveCommand(entityCmd)
		rootCmd.AddCommand(entityCmd)
	}()
	var out, errOut bytes.Buffer
	root.SetOut(&out)
	root.SetErr(&errOut)
	root.SetIn(strings.NewReader(stdin))
	root.SetArgs(append([]string{"entity"}, args...))
	err := root.Execute()
	if errOut.Len() > 0 {
		t.Fatalf("stderr output: %s", errOut.String())
	}
	var result map[string]any
	decoder := json.NewDecoder(&out)
	decoder.UseNumber()
	if decodeErr := decoder.Decode(&result); decodeErr != nil || decoder.More() {
		t.Fatalf("stdout is not one JSON object (%v): %s", decodeErr, out.String())
	}
	if ok := result["ok"] == true; ok != (err == nil) {
		t.Fatalf("ok=%v but err=%v", result["ok"], err)
	}
	var reported *reportedError
	if err != nil && !errors.As(err, &reported) {
		t.Fatalf("error is not a reported JSON result: %v", err)
	}
	return result, err
}

func results(t *testing.T, result map[string]any) []map[string]any {
	t.Helper()
	var items []map[string]any
	for _, item := range result["results"].([]any) {
		items = append(items, item.(map[string]any))
	}
	return items
}

func summary(result map[string]any) string {
	s := result["summary"].(map[string]any)
	text := fmt.Sprintf("created=%v unchanged=%v skipped=%v failed=%v", s["created"], s["unchanged"], s["skipped"], s["failed"])
	if updated, ok := s["updated"]; ok {
		text += fmt.Sprintf(" updated=%v", updated)
	}
	return text
}

func count(t *testing.T, store *db.Store, query string) int {
	t.Helper()
	rows, err := store.Query(query)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	rows.Next()
	var n int
	if err := rows.Scan(&n); err != nil {
		t.Fatal(err)
	}
	return n
}

func errorCode(item map[string]any) string {
	if e, ok := item["error"].(map[string]any); ok {
		return e["code"].(string)
	}
	return ""
}

// entitySchemaDir is resolved before tests change directory.
var entitySchemaDir, _ = filepath.Abs(filepath.Join("..", "..", "..", "..", "docs", "edge-protocol", "v1.0", "schemas"))

// validateEntitySchema checks a published payload against the spec schema.
func validateEntitySchema(t *testing.T, name string, payload any) {
	t.Helper()
	schema, err := jsonschema.NewCompiler().Compile(filepath.Join(entitySchemaDir, name+".schema.json"))
	if err != nil {
		t.Fatal(err)
	}
	data, err := json.Marshal(payload)
	if err != nil {
		t.Fatal(err)
	}
	instance, err := jsonschema.UnmarshalJSON(bytes.NewReader(data))
	if err != nil {
		t.Fatal(err)
	}
	if err := schema.Validate(instance); err != nil {
		t.Fatalf("%s payload does not match the schema: %v\n%s", name, err, data)
	}
}

func TestEntityIDValidation(t *testing.T) {
	valid := []string{"puda:S-0412", "lims:S-1", "a:b", "mes:SN-88231", "x_y-z9:" + strings.Repeat("~", 128), strings.Repeat("a", 32) + ":v", "erp:a:b"}
	invalid := []string{"S-0412", "Puda:x", "puda:", "puda:has space", "9ab:x", strings.Repeat("a", 33) + ":v", "lims:" + strings.Repeat("x", 129), "lims:é", ""}
	for _, id := range valid {
		if err := validateEntityID(id); err != nil {
			t.Errorf("rejected %q: %v", id, err)
		}
	}
	for _, id := range invalid {
		if err := validateEntityID(id); err == nil || err.Code != entityInvalidID {
			t.Errorf("accepted %q", id)
		}
	}
}

func TestEntityAddIdempotencyConflictAndUpdate(t *testing.T) {
	store, published := entityProject(t)
	item := `{"id":"puda:S-1","kind":"sample","label":"S 1","attributes":{"a":1,"b":[1,2]}}`
	result, err := runEntity(t, "", "add", "--json", item)
	if err != nil || summary(result) != "created=1 unchanged=0 skipped=0 failed=0 updated=0" || result["published"] != true {
		t.Fatalf("create: %v %v", err, result)
	}
	// Same values in another key order and number spelling are unchanged.
	result, err = runEntity(t, "", "add", "--json", `{"id":"puda:S-1","kind":"sample","label":"S 1","attributes":{"b":[1,2.0],"a":1.0}}`)
	if err != nil || summary(result) != "created=0 unchanged=1 skipped=0 failed=0 updated=0" || result["published"] != false {
		t.Fatalf("unchanged: %v %v", err, result)
	}
	changed := `{"id":"puda:S-1","kind":"sample","label":"S 1","attributes":{"a":2}}`
	result, err = runEntity(t, "", "add", "--json", changed)
	if err == nil || errorCode(results(t, result)[0]) != "CONFLICT" || results(t, result)[0]["status"] != "failed" {
		t.Fatalf("conflict: %v %v", err, result)
	}
	// A removed label is a change too.
	result, err = runEntity(t, "", "add", "--json", `{"id":"puda:S-1","kind":"sample","attributes":{"a":1,"b":[1,2]}}`)
	if err == nil || errorCode(results(t, result)[0]) != "CONFLICT" {
		t.Fatalf("label conflict: %v %v", err, result)
	}
	result, err = runEntity(t, "", "add", "--update", "--json", changed)
	if err != nil || summary(result) != "created=0 unchanged=0 skipped=0 failed=0 updated=1" || results(t, result)[0]["version"] != json.Number("2") {
		t.Fatalf("update: %v %v", err, result)
	}
	if n := count(t, store, "SELECT COUNT(*) FROM entity WHERE entity_id = 'puda:S-1'"); n != 2 {
		t.Fatalf("%d versions, want 2", n)
	}
	if len(*published) != 2 {
		t.Fatalf("published %d events, want 2", len(*published))
	}
	for i, event := range *published {
		if event.Subject != "puda.entity.add" || event.MsgID != fmt.Sprintf("puda:S-1@%d", i+1) {
			t.Fatalf("event %d: %s %s", i, event.Subject, event.MsgID)
		}
		validateEntitySchema(t, "entity", event.Payload)
	}
	payload := (*published)[1].Payload.(db.Entity)
	if payload.Username == nil || *payload.Username != "zhao" || string(payload.Attributes) != `{"a":2}` {
		t.Fatalf("payload: %+v", payload)
	}
}

func TestEntityAddFlagFormAndGeneratedID(t *testing.T) {
	_, published := entityProject(t)
	result, err := runEntity(t, "", "add", "--kind", "lot", "--attr", `{"n": 3}`)
	if err != nil {
		t.Fatalf("%v %v", err, result)
	}
	id := results(t, result)[0]["entity_id"].(string)
	if !strings.HasPrefix(id, "puda:") || validateEntityID(id) != nil || len(id) != len("puda:")+36 || id[len("puda:")+14] != '7' {
		t.Fatalf("generated ID %q is not puda:<UUIDv7>", id)
	}
	payload := (*published)[0].Payload.(db.Entity)
	if payload.Label != nil || string(payload.Attributes) != `{"n":3}` {
		t.Fatalf("payload: %+v", payload)
	}
	validateEntitySchema(t, "entity", payload)
	for _, args := range [][]string{
		{"add"},
		{"add", "--kind", "x", "--json", `{"kind":"x"}`},
		{"add", "--kind", "x", "--attr", "[1]"},
		{"add", "--kind", "x", "--id", "lims:S-1"},
		{"add", "--json", `{"kind":"x","username":"eve"}`},
		{"add", "--json", `{"kind":""}`},
		{"add", "--json", `not json`},
		{"add", "--json", `[]`},
		{"add", "--json", `[1]`},
	} {
		if result, err := runEntity(t, "", args...); err == nil {
			t.Errorf("accepted %q: %v", args, result)
		}
	}
	result, _ = runEntity(t, "", "add", "--kind", "x", "--id", "lims:S-1")
	if errorCode(results(t, result)[0]) != "INVALID_ID" {
		t.Fatalf("non-puda registry ID: %v", result)
	}
}

func TestEntityAddBatchIsAllOrNothing(t *testing.T) {
	store, published := entityProject(t)
	batch := `[{"id":"puda:A","kind":"sample"},{"id":"bad","kind":"sample"},{"id":"puda:B","kind":"sample"}]`
	result, err := runEntity(t, "", "add", "--json", batch)
	if err == nil || summary(result) != "created=0 unchanged=0 skipped=2 failed=1 updated=0" {
		t.Fatalf("%v %v", err, result)
	}
	items := results(t, result)
	if errorCode(items[1]) != "INVALID_ID" || items[0]["status"] != "skipped" || items[2]["index"] != json.Number("2") {
		t.Fatalf("results: %v", items)
	}
	if n := count(t, store, "SELECT COUNT(*) FROM entity"); n != 0 || len(*published) != 0 {
		t.Fatalf("failed batch wrote %d rows, published %d", n, len(*published))
	}
	// Within one batch the second identical item is unchanged and a second
	// different one conflicts, which aborts the whole batch.
	result, err = runEntity(t, "", "add", "--json", `[{"id":"puda:A","kind":"s"},{"id":"puda:A","kind":"s"}]`)
	if err != nil || summary(result) != "created=1 unchanged=1 skipped=0 failed=0 updated=0" || len(*published) != 1 {
		t.Fatalf("duplicate: %v %v", err, result)
	}
	result, err = runEntity(t, "", "add", "--json", `[{"id":"puda:C","kind":"s"},{"id":"puda:C","kind":"t"}]`)
	if err == nil || errorCode(results(t, result)[1]) != "CONFLICT" || count(t, store, "SELECT COUNT(*) FROM entity WHERE entity_id = 'puda:C'") != 0 {
		t.Fatalf("in-batch conflict: %v %v", err, result)
	}
	// stdin and the batch cap.
	result, err = runEntity(t, `[{"id":"puda:D","kind":"s"}]`, "add", "--json", "-", "--dry-run")
	if err != nil || result["dry_run"] != true || summary(result) != "created=1 unchanged=0 skipped=0 failed=0 updated=0" ||
		count(t, store, "SELECT COUNT(*) FROM entity WHERE entity_id = 'puda:D'") != 0 || len(*published) != 1 {
		t.Fatalf("dry run: %v %v", err, result)
	}
	big := "[" + strings.TrimSuffix(strings.Repeat(`{"kind":"s"},`, entityBatchLimit+1), ",") + "]"
	result, err = runEntity(t, big, "add", "--json", "-")
	if err == nil || result["error"].(map[string]any)["code"] != "BATCH_TOO_LARGE" {
		t.Fatalf("batch cap: %v", err)
	}
}

func TestEntityLink(t *testing.T) {
	store, published := entityProject(t)
	batch := `[{"entity_id":"lims:S-1","role":"input"},{"entity_id":"lims:S-1","role":"input"},{"entity_id":"puda:P-1","role":"output","machine_id":"other","command_id":"c-9"}]`
	result, err := runEntity(t, "", "link", "--run", "r1", "--machine", "first", "--json", batch)
	if err != nil || summary(result) != "created=2 unchanged=1 skipped=0 failed=0" || result["published"] != true {
		t.Fatalf("%v %v", err, result)
	}
	items := results(t, result)
	if items[0]["link_id"] != items[1]["link_id"] || items[1]["status"] != "unchanged" || items[0]["link_id"] == items[2]["link_id"] {
		t.Fatalf("in-batch duplicate: %v", items)
	}
	if len(*published) != 2 {
		t.Fatalf("published %d, want 2", len(*published))
	}
	for _, event := range *published {
		if event.Subject != "puda.entity.link" || event.MsgID != event.Payload.(db.EntityLink).LinkID {
			t.Fatalf("event: %+v", event)
		}
		validateEntitySchema(t, "entity-link", event.Payload)
	}
	first := (*published)[0].Payload.(db.EntityLink)
	second := (*published)[1].Payload.(db.EntityLink)
	if *first.MachineID != "first" || first.CommandID != nil || first.Source != "cli" || *first.Username != "zhao" || first.Retracts != nil {
		t.Fatalf("flag defaults: %+v", first)
	}
	if *second.MachineID != "other" || *second.CommandID != "c-9" {
		t.Fatalf("item overrides: %+v", second)
	}
	// Rerun: identical active link is unchanged and not republished. A link
	// without machine_id is a different scope.
	result, err = runEntity(t, "", "link", "--run", "r1", "--machine", "first", "--json", `{"entity_id":"lims:S-1","role":"input"}`)
	if err != nil || results(t, result)[0]["link_id"] != items[0]["link_id"] || len(*published) != 2 {
		t.Fatalf("rerun: %v %v", err, result)
	}
	for _, args := range [][]string{{"--run", "r1"}, {"--run", "r1", "--machine", "first", "--command", "c-1"}, {"--run", "r2", "--machine", "first"}} {
		result, err = runEntity(t, "", append([]string{"link", "--json", `{"entity_id":"lims:S-1","role":"input"}`}, args...)...)
		if err != nil || summary(result) != "created=1 unchanged=0 skipped=0 failed=0" {
			t.Fatalf("other scope %q: %v %v", args, err, result)
		}
	}
	result, err = runEntity(t, "", "link", "--run", "r1", "--machine", "first", "--json", `{"entity_id":"lims:S-1","role":"output"}`)
	if err != nil || summary(result) != "created=1 unchanged=0 skipped=0 failed=0" {
		t.Fatalf("other role: %v %v", err, result)
	}

	before := count(t, store, "SELECT COUNT(*) FROM entity_link")
	result, err = runEntity(t, "", "link", "--run", "missing", "--json", `[{"entity_id":"lims:S-1","role":"input"},{"entity_id":"lims:S-2","role":"output"}]`)
	if err == nil || errorCode(results(t, result)[0]) != "RUN_NOT_FOUND" || summary(result) != "created=0 unchanged=0 skipped=0 failed=2" {
		t.Fatalf("missing run: %v %v", err, result)
	}
	result, err = runEntity(t, "", "link", "--run", "r1", "--json", `[{"entity_id":"lims:S-5","role":"input"},{"entity_id":"lims:S-6","role":"eaten"},{"entity_id":"S-7","role":"input"},{"entity_id":"lims:S-8","role":"input","username":"eve"},{"entity_id":"lims:S-9","role":"input","machine_id":"a b"}]`)
	if err == nil || summary(result) != "created=0 unchanged=0 skipped=1 failed=4" {
		t.Fatalf("invalid items: %v %v", err, result)
	}
	codes := []string{}
	for _, item := range results(t, result) {
		codes = append(codes, errorCode(item))
	}
	if strings.Join(codes, ",") != ",INVALID_ROLE,INVALID_ID,INVALID_INPUT,INVALID_INPUT" {
		t.Fatalf("codes: %v", codes)
	}
	result, err = runEntity(t, "", "link", "--run", "r2", "--dry-run", "--json", `{"entity_id":"lims:S-1","role":"context"}`)
	if err != nil || results(t, result)[0]["status"] != "created" || results(t, result)[0]["link_id"] != nil || result["published"] != false {
		t.Fatalf("dry run: %v %v", err, result)
	}
	if after := count(t, store, "SELECT COUNT(*) FROM entity_link"); after != before || len(*published) != 6 {
		t.Fatalf("failed or dry-run batches wrote %d rows / published %d", after-before, len(*published)-6)
	}
	for _, args := range [][]string{{"link", "--json", `{"entity_id":"a:b","role":"input"}`}, {"link", "--run", "r1"}} {
		if result, err := runEntity(t, "", args...); err == nil || result["error"].(map[string]any)["code"] != "INVALID_INPUT" {
			t.Fatalf("accepted %q: %v", args, result)
		}
	}
}

func TestEntityPublishFailureKeepsWrite(t *testing.T) {
	store, _ := entityProject(t)
	publishEntityEvents = func(*db.Store, []entityEvent) error { return errors.New("nats: no responders available for request") }
	result, err := runEntity(t, "", "link", "--run", "r1", "--json", `{"entity_id":"lims:S-1","role":"input"}`)
	if err != nil || result["published"] != false || !strings.Contains(result["publish_error"].(string), "no responders") || result["queued"] != true {
		t.Fatalf("%v %v", err, result)
	}
	if n := count(t, store, "SELECT COUNT(*) FROM entity_link"); n != 1 {
		t.Fatalf("%d rows, want 1", n)
	}
	if n := count(t, store, "SELECT COUNT(*) FROM outbox o JOIN entity_link l ON o.msg_id = l.link_id WHERE o.subject = 'puda.entity.link'"); n != 1 {
		t.Fatalf("%d queued links, want 1", n)
	}
}

func TestEntityCommandsWithoutNATSProfileFailBeforeWriting(t *testing.T) {
	store, published := entityProject(t)
	link, _ := runEntity(t, "", "link", "--run", "r1", "--json", `{"entity_id":"lims:S-1","role":"input"}`)
	linkID := link["results"].([]any)[0].(map[string]any)["link_id"].(string)
	*published = nil
	removeNATSProfile(t)
	for _, args := range [][]string{
		{"add", "--kind", "sample", "--id", "puda:S-1"},
		{"link", "--run", "r1", "--json", `{"entity_id":"lims:S-2","role":"input"}`},
		{"unlink", "--link", linkID},
	} {
		result, err := runEntity(t, "", args...)
		if err == nil || result["ok"] != false || result["error"].(map[string]any)["code"] != "NATS_NOT_CONFIGURED" ||
			!strings.Contains(result["error"].(map[string]any)["message"].(string), "puda profile add") {
			t.Fatalf("%q: %v %v", args, err, result)
		}
	}
	if n := count(t, store, "SELECT COUNT(*) FROM entity") + count(t, store, "SELECT COUNT(*) FROM entity_link") + count(t, store, "SELECT COUNT(*) FROM outbox"); n != 1 || len(*published) != 0 {
		t.Fatalf("%d rows (want the first link only), published %v", n, *published)
	}
	if result, err := runEntity(t, "", "add", "--dry-run", "--kind", "sample"); err != nil || result["ok"] != true {
		t.Fatalf("--dry-run needs no profile: %v %v", err, result)
	}
}

func TestEntityUnlink(t *testing.T) {
	store, published := entityProject(t)
	result, _ := runEntity(t, "", "link", "--run", "r1", "--machine", "first", "--command", "c-1", "--json", `{"entity_id":"lims:S-1","role":"subject"}`)
	linkID := results(t, result)[0]["link_id"].(string)

	result, err := runEntity(t, "", "unlink", "--link", "nope")
	if err == nil || errorCode(results(t, result)[0]) != "NOT_FOUND" {
		t.Fatalf("unknown: %v %v", err, result)
	}
	result, err = runEntity(t, "", "unlink", "--link", linkID)
	item := results(t, result)[0]
	if err != nil || item["status"] != "created" || item["retracts"] != linkID || item["link_id"] == linkID {
		t.Fatalf("retract: %v %v", err, result)
	}
	retraction := (*published)[1].Payload.(db.EntityLink)
	if retraction.LinkID != item["link_id"] || *retraction.Retracts != linkID || retraction.EntityID != "lims:S-1" || retraction.Role != "subject" ||
		retraction.RunID != "r1" || *retraction.MachineID != "first" || *retraction.CommandID != "c-1" || *retraction.Username != "zhao" {
		t.Fatalf("retraction payload: %+v", retraction)
	}
	validateEntitySchema(t, "entity-link", retraction)

	result, err = runEntity(t, "", "unlink", "--link", linkID)
	if err != nil || results(t, result)[0]["status"] != "unchanged" || results(t, result)[0]["link_id"] != item["link_id"] || len(*published) != 2 {
		t.Fatalf("repeat: %v %v", err, result)
	}
	result, err = runEntity(t, "", "unlink", "--link", item["link_id"].(string))
	if err == nil || errorCode(results(t, result)[0]) != "INVALID_TARGET" {
		t.Fatalf("retract retraction: %v %v", err, result)
	}
	if n := count(t, store, "SELECT COUNT(*) FROM entity_link"); n != 2 {
		t.Fatalf("%d rows, want 2", n)
	}
	// The link is no longer active, so linking again creates a new one.
	result, err = runEntity(t, "", "link", "--run", "r1", "--machine", "first", "--command", "c-1", "--json", `{"entity_id":"lims:S-1","role":"subject"}`)
	if err != nil || results(t, result)[0]["status"] != "created" || results(t, result)[0]["link_id"] == linkID {
		t.Fatalf("relink: %v %v", err, result)
	}
}

func TestEntityShow(t *testing.T) {
	_, _ = entityProject(t)
	if _, err := runEntity(t, "", "add", "--json", `{"id":"puda:P-1","kind":"product","attributes":{"lot":7}}`); err != nil {
		t.Fatal(err)
	}
	// r1: S-1 + S-2 (+ fixture as context) -> P-1, which is also its own
	// subject there. r2: P-1 -> Q-1 (Q-2 retracted).
	if _, err := runEntity(t, "", "link", "--run", "r1", "--json", `[{"entity_id":"lims:S-1","role":"input"},{"entity_id":"lims:S-2","role":"subject"},{"entity_id":"mes:FX-1","role":"context"},{"entity_id":"puda:P-1","role":"output"},{"entity_id":"puda:P-1","role":"subject"}]`); err != nil {
		t.Fatal(err)
	}
	result, err := runEntity(t, "", "link", "--run", "r2", "--json", `[{"entity_id":"puda:P-1","role":"input"},{"entity_id":"lims:Q-1","role":"output"},{"entity_id":"lims:Q-2","role":"output"}]`)
	if err != nil {
		t.Fatal(err)
	}
	retracted := results(t, result)[2]["link_id"].(string)
	if _, err := runEntity(t, "", "unlink", "--link", retracted); err != nil {
		t.Fatal(err)
	}

	result, err = runEntity(t, "", "show", "puda:P-1")
	if err != nil {
		t.Fatal(err)
	}
	keys := []string{}
	for key := range result {
		keys = append(keys, key)
	}
	if len(keys) != 7 {
		t.Fatalf("keys: %v", keys)
	}
	entity := result["entity"].(map[string]any)
	if entity["kind"] != "product" || entity["version"] != json.Number("1") || entity["username"] != "zhao" || entity["label"] != nil ||
		entity["attributes"].(map[string]any)["lot"] != json.Number("7") {
		t.Fatalf("entity: %v", entity)
	}
	links := result["links"].([]any)
	if len(links) != 3 {
		t.Fatalf("links: %v", links)
	}
	for _, field := range []string{"link_id", "run_id", "role", "machine_id", "command_id", "source", "username", "linked_at"} {
		if _, ok := links[0].(map[string]any)[field]; !ok {
			t.Fatalf("link lacks %s: %v", field, links[0])
		}
	}
	runs := result["runs"].([]any)
	if len(runs) != 2 || runs[0].(map[string]any)["protocol_id"] != "p" || runs[0].(map[string]any)["created_at"] == nil {
		t.Fatalf("runs: %v", runs)
	}
	hops := func(key string) string {
		var parts []string
		for _, hop := range result[key].([]any) {
			parts = append(parts, fmt.Sprintf("%s@%s", hop.(map[string]any)["entity_id"], hop.(map[string]any)["via_run"]))
		}
		return strings.Join(parts, ",")
	}
	if got := hops("derived_from"); got != "lims:S-1@r1,lims:S-2@r1" {
		t.Fatalf("derived_from: %s", got)
	}
	if got := hops("used_in"); got != "lims:Q-1@r2" {
		t.Fatalf("used_in (retracted Q-2 must be excluded): %s", got)
	}

	// An unregistered external entity has links but no registry entry.
	result, err = runEntity(t, "", "show", "lims:S-1")
	if err != nil || result["entity"] != nil || hops("used_in") != "puda:P-1@r1" || hops("derived_from") != "" {
		t.Fatalf("external: %v %v", err, result)
	}
	result, err = runEntity(t, "", "show", "not-an-id")
	if err == nil || result["error"].(map[string]any)["code"] != "INVALID_ID" {
		t.Fatalf("invalid: %v %v", err, result)
	}
}
