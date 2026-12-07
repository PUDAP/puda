package nats

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"

	"github.com/PUDAP/puda/apps/cli/internal/db"
	natsio "github.com/nats-io/nats.go"
)

// Loopback broker helpers for outbox_test.go and runwatch_test.go. The CLI's
// run-event contracts against a real edge are covered by tests/e2e.

// testBroker starts a private loopback nats-server with JetStream.
// Set PUDA_NATS_SERVER (or PUDA_TEST_NATS_SERVER) to the binary to run it.
func testBroker(t *testing.T) *natsio.Conn {
	t.Helper()
	binary := os.Getenv("PUDA_NATS_SERVER")
	if binary == "" {
		binary = os.Getenv("PUDA_TEST_NATS_SERVER")
	}
	if binary == "" {
		t.Skip("set PUDA_NATS_SERVER to run loopback request/reply tests")
	}
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	port := listener.Addr().(*net.TCPAddr).Port
	listener.Close()
	server := exec.Command(binary, "-a", "127.0.0.1", "-p", fmt.Sprint(port), "-js", "-sd", t.TempDir())
	if err := server.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = server.Process.Kill(); _ = server.Wait() })
	url := fmt.Sprintf("nats://127.0.0.1:%d", port)
	for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(10 * time.Millisecond) {
		if nc, err := Connect(url, natsio.Timeout(100*time.Millisecond), natsio.NoReconnect()); err == nil {
			t.Cleanup(nc.Close)
			return nc
		}
	}
	t.Fatal("loopback broker did not become ready")
	return nil
}

// runEventsBroker starts a loopback broker with the queue and response
// streams (and RUN_EVENTS when withRunEvents), writes a project and an E2E
// profile for it in a temp directory, and returns a connection.
func runEventsBroker(t *testing.T, withRunEvents bool) *natsio.Conn {
	t.Helper()
	nc := testBroker(t)
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	streams := []string{"COMMAND_QUEUE", "RESPONSE_QUEUE"}
	if withRunEvents {
		streams = append(streams, RunEventsStream)
	}
	for _, name := range streams {
		addStream(t, js, name)
	}

	dir := t.TempDir()
	t.Chdir(dir)
	t.Setenv("HOME", dir)
	t.Setenv("XDG_CONFIG_HOME", dir)
	t.Cleanup(ResetSession)
	key := bytes.Repeat([]byte{0x42}, 32)
	keyFile := filepath.Join(dir, "lab.key")
	if err := os.WriteFile(keyFile, []byte("encrypt="+base64.StdEncoding.EncodeToString(key)+"\n"), 0600); err != nil {
		t.Fatal(err)
	}
	global := fmt.Sprintf(`{"user":{"user_id":"u1","username":"zhao"},"active_profile":"test","profiles":{"test":{"nats_servers":%q,"e2e":true,"key_file":%q}}}`, nc.ConnectedUrl(), keyFile)
	if err := os.MkdirAll(filepath.Join(dir, "puda"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "puda", "config.json"), []byte(global), 0600); err != nil {
		t.Fatal(err)
	}
	project := `{"user":{"user_id":"u1","username":"zhao"},"database":{"path":"puda.db"},"project_id":"proj-1"}`
	if err := os.WriteFile("puda.config", []byte(project), 0600); err != nil {
		t.Fatal(err)
	}
	store, err := db.Connect()
	if err != nil {
		t.Fatal(err)
	}
	defer store.Disconnect()
	if _, err := store.ExecSQL(`INSERT INTO project(project_id,name,description) VALUES ('proj-1','Screening','CV screening')`); err != nil {
		t.Fatal(err)
	}
	// The test's own connection uses the same lab key as the CLI.
	SetRing(&Ring{Encrypt: key})
	return nc
}

// streamsDir is the provisioned stream configs, resolved before tests change
// directory.
var streamsDir, _ = filepath.Abs(filepath.Join("..", "..", "..", "..", "infra", "nats", "jetstream", "streams"))

// addStream creates a stream from its provisioned config.
func addStream(t *testing.T, js natsio.JetStreamContext, name string) {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join(streamsDir, name+".json"))
	if err != nil {
		t.Fatal(err)
	}
	var cfg natsio.StreamConfig
	if err := json.Unmarshal(raw, &cfg); err != nil {
		t.Fatal(err)
	}
	if _, err := js.AddStream(&cfg); err != nil {
		t.Fatal(err)
	}
}
