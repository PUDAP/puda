package cli

import (
	"bytes"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"math/big"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	pudanats "github.com/PUDAP/puda/apps/cli/internal/nats"
	natsio "github.com/nats-io/nats.go"
)

// Tests in this file run a loopback nats-server and/or the real command entry
// point in a fresh process. Set PUDA_TEST_NATS_SERVER or install nats-server
// on PATH to enable the broker tests.

// testBroker starts a disposable loopback broker; with jetstream it is
// provisioned with the PUDA resources.
func testBroker(t *testing.T, jetstream bool, extraArgs ...string) (string, *natsio.Conn, func()) {
	t.Helper()
	binary := os.Getenv("PUDA_TEST_NATS_SERVER")
	if binary == "" {
		var err error
		binary, err = exec.LookPath("nats-server")
		if err != nil {
			t.Skip("set PUDA_TEST_NATS_SERVER to run loopback broker tests")
		}
	}
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	port := listener.Addr().(*net.TCPAddr).Port
	listener.Close()
	args := []string{"-a", "127.0.0.1", "-p", fmt.Sprint(port)}
	if jetstream {
		args = append(args, "-js", "-sd", t.TempDir())
	}
	server := exec.Command(binary, append(args, extraArgs...)...)
	var log bytes.Buffer
	server.Stdout, server.Stderr = &log, &log
	if err := server.Start(); err != nil {
		t.Fatal(err)
	}
	var once sync.Once
	stop := func() { once.Do(func() { _ = server.Process.Kill(); _ = server.Wait() }) }
	t.Cleanup(stop)
	url := fmt.Sprintf("nats://127.0.0.1:%d", port)
	for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(10 * time.Millisecond) {
		nc, err := natsio.Connect(url, natsio.Timeout(50*time.Millisecond), natsio.NoReconnect())
		if err == nil {
			t.Cleanup(nc.Close)
			if jetstream {
				provisionPUDAResources(t, nc)
			}
			return url, nc, stop
		}
	}
	stop()
	t.Fatalf("loopback broker did not become ready: %s", log.String())
	return "", nil, nil
}

// provisionPUDAResources creates the required PUDA streams and KV buckets with
// one replica, as setup_streams.sh does on a single-node deployment. A broker
// whose account cannot create them is left as is.
func provisionPUDAResources(t *testing.T, nc *natsio.Conn) {
	t.Helper()
	js, err := nc.JetStream()
	if err != nil {
		return
	}
	for _, name := range []string{"COMMAND_QUEUE", "RESPONSE_QUEUE", "RESPONSE_IMMEDIATE"} {
		subject := "puda.*.cmd." + strings.ToLower(strings.TrimPrefix(strings.TrimPrefix(name, "COMMAND_"), "RESPONSE_"))
		if strings.HasPrefix(name, "RESPONSE_") {
			subject = "puda.*.cmd.response." + strings.ToLower(strings.TrimPrefix(name, "RESPONSE_"))
		}
		if _, err := js.AddStream(&natsio.StreamConfig{Name: name, Subjects: []string{subject}, Storage: natsio.MemoryStorage}); err != nil {
			return
		}
	}
	for name, subjects := range map[string][]string{
		"ENTITY_EVENTS": {"puda.entity.link", "puda.entity.add"},
		"RUN_EVENTS":    {"puda.run.start", "puda.run.note", "puda.run.end"},
	} {
		if _, err := js.AddStream(&natsio.StreamConfig{Name: name, Subjects: subjects, Storage: natsio.MemoryStorage}); err != nil {
			return
		}
	}
	for _, bucket := range []string{"MACHINE_STATE", "MACHINE_COMMANDS"} {
		if _, err := js.CreateKeyValue(&natsio.KeyValueConfig{Bucket: bucket, Storage: natsio.MemoryStorage}); err != nil {
			return
		}
	}
}

// healthcheckRestrictedBroker starts a broker whose only user is denied one subject.
func healthcheckRestrictedBroker(t *testing.T, operation, subject string) string {
	t.Helper()
	config := fmt.Sprintf(`no_auth_user: probe
authorization {
  users: [{user: probe, permissions: {%s: {deny: [%q]}}}]
}`, operation, subject)
	path := filepath.Join(t.TempDir(), "restricted.conf")
	if err := os.WriteFile(path, []byte(config), 0600); err != nil {
		t.Fatal(err)
	}
	url, _, _ := testBroker(t, true, "-c", path)
	return url
}

// healthcheckTestConfig isolates HOME and writes a single active profile.
func healthcheckTestConfig(t *testing.T, servers, gateways string) {
	t.Helper()
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("XDG_CONFIG_HOME", home)
	t.Setenv("AppData", home)
	t.Setenv("PUDA_NATS_CA", "")
	t.Setenv("PUDA_E2E_KEY_FILE", "")
	t.Setenv("PUDA_NO_UPDATE_NOTIFIER", "1")
	config := map[string]any{
		"user":           map[string]string{"username": "test", "user_id": "test"},
		"active_profile": "isolated",
		"profiles":       map[string]any{"isolated": map[string]any{"nats_servers": servers, "gateway_servers": gateways, "e2e": false}},
	}
	data, err := json.Marshal(config)
	if err != nil {
		t.Fatal(err)
	}
	dir := filepath.Join(home, "puda")
	if err := os.MkdirAll(dir, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "config.json"), data, 0600); err != nil {
		t.Fatal(err)
	}
}

// TestCLIProcess is the re-exec entry point: it runs the real command in a
// fresh process so no Cobra or package state is shared with the test.
func TestCLIProcess(t *testing.T) {
	if os.Getenv("PUDA_CLI_TEST_PROCESS") != "1" {
		return
	}
	Version = "0.1.6"
	for i, arg := range os.Args {
		if arg == "--" {
			rootCmd.SetArgs(os.Args[i+1:])
			break
		}
	}
	if err := Execute(); err != nil {
		os.Exit(1)
	}
	os.Exit(0)
}

func cliProcess(t *testing.T, args ...string) *exec.Cmd {
	t.Helper()
	binary, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(binary, append([]string{"-test.run=^TestCLIProcess$", "--"}, args...)...)
	cmd.Env = append(os.Environ(), "PUDA_CLI_TEST_PROCESS=1")
	cmd.Dir = t.TempDir()
	return cmd
}

// runProcess runs cmd, capturing stdout unless it is already set, and returns
// stdout, stderr and the exit code.
func runProcess(t *testing.T, cmd *exec.Cmd) (string, string, int) {
	t.Helper()
	var stdout, stderr bytes.Buffer
	if cmd.Stdout == nil {
		cmd.Stdout = &stdout
	}
	cmd.Stderr = &stderr
	err := cmd.Run()
	exit := 0
	if exitErr, ok := err.(*exec.ExitError); ok {
		exit = exitErr.ExitCode()
	} else if err != nil {
		t.Fatal(err)
	}
	return stdout.String(), stderr.String(), exit
}

// runHealthcheckProcess runs `puda healthcheck` and requires exactly one JSON
// report on stdout, empty stderr and the given exit code. Later args override
// the default --timeout.
func runHealthcheckProcess(t *testing.T, wantExit int, args ...string) (pudanats.HealthReport, string) {
	t.Helper()
	stdout, stderr, exit := runProcess(t, cliProcess(t, append([]string{"healthcheck", "--timeout=200ms"}, args...)...))
	if exit != wantExit {
		t.Fatalf("exit=%d want=%d stdout=%s stderr=%s", exit, wantExit, stdout, stderr)
	}
	if stderr != "" {
		t.Fatalf("report must be complete without stderr: %s", stderr)
	}
	var report pudanats.HealthReport
	decoder := json.NewDecoder(strings.NewReader(stdout))
	if err := decoder.Decode(&report); err != nil {
		t.Fatal(err)
	}
	var extra any
	if err := decoder.Decode(&extra); err != io.EOF {
		t.Fatalf("not exactly one JSON report: %v", err)
	}
	return report, stdout
}

// respondToPing answers fleet discovery on the broker with handler.
func respondToPing(t *testing.T, nc *natsio.Conn, handler natsio.MsgHandler) {
	t.Helper()
	if _, err := nc.Subscribe("puda.cmd.ping", handler); err != nil {
		t.Fatal(err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
}

// A NATS INFO followed by TLS with an untrusted certificate reproduces unknown-CA.
func healthcheckUnknownCA(t *testing.T) string {
	t.Helper()
	certServer := httptest.NewTLSServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	cert := certServer.TLS.Certificates[0]
	certServer.Close()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { listener.Close() })
	go func() {
		for {
			conn, err := listener.Accept()
			if err != nil {
				return
			}
			go func() {
				defer conn.Close()
				conn.SetDeadline(time.Now().Add(time.Second))
				io.WriteString(conn, "INFO {\"server_id\":\"fixture\",\"tls_required\":true}\r\n")
				tls.Server(conn, &tls.Config{Certificates: []tls.Certificate{cert}, MinVersion: tls.VersionTLS12}).Handshake()
			}()
		}
	}()
	return "tls://" + listener.Addr().String()
}

// healthcheckTrustUnrelatedCA configures a valid CA that did not sign the server certificate.
func healthcheckTrustUnrelatedCA(t *testing.T) {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	ca := &x509.Certificate{SerialNumber: big.NewInt(1), IsCA: true, BasicConstraintsValid: true, KeyUsage: x509.KeyUsageCertSign, NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(time.Hour)}
	der, err := x509.CreateCertificate(rand.Reader, ca, ca, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	caPath := filepath.Join(os.Getenv("HOME"), "unrelated-ca.pem")
	if err := os.WriteFile(caPath, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}), 0600); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(os.Getenv("XDG_CONFIG_HOME"), "puda", "config.json")
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var cfg map[string]any
	if err := json.Unmarshal(data, &cfg); err != nil {
		t.Fatal(err)
	}
	cfg["profiles"].(map[string]any)["isolated"].(map[string]any)["ca"] = caPath
	if data, err = json.Marshal(cfg); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
}

func TestHealthcheckProcessUnreachableIsOneJSONWithoutStderr(t *testing.T) {
	for _, transport := range []string{"refused", "unknown-ca"} {
		t.Run(transport, func(t *testing.T) {
			listener, err := net.Listen("tcp", "127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			url := "nats://" + listener.Addr().String()
			listener.Close()
			if transport == "unknown-ca" {
				url = healthcheckUnknownCA(t)
			}
			healthcheckTestConfig(t, url, "")
			if transport == "unknown-ca" {
				healthcheckTrustUnrelatedCA(t)
			}
			// A fresh cached update notice must not contaminate this machine report.
			state, _ := json.Marshal(map[string]any{"checked_for_update_at": time.Now(), "latest_version": "99.0.0"})
			if err := os.WriteFile(filepath.Join(os.Getenv("XDG_CONFIG_HOME"), "puda", "state.json"), state, 0600); err != nil {
				t.Fatal(err)
			}
			t.Setenv("PUDA_NO_UPDATE_NOTIFIER", "")
			report, _ := runHealthcheckProcess(t, 1)
			if report.Status != "unhealthy" || report.Cluster.Reachable != 0 || report.Compatibility == nil || report.Compatibility.Status != "not_checked" || report.Compatibility.Reason != "nats_unreachable" {
				t.Fatalf("report=%+v", report)
			}
			if report.JetStream.Status != "not_checked" || report.JetStream.Reason != "nats_unreachable" || report.JetStream.Error != "" {
				t.Fatalf("dependent=%+v", report.JetStream)
			}
			if transport == "unknown-ca" && !strings.Contains(report.Servers[0].Error, "unknown authority") {
				t.Fatalf("lost TLS root cause: %+v", report.Servers)
			}
			data, _ := json.Marshal(report)
			root, _ := json.Marshal(report.Servers[0].Error)
			if report.Servers[0].Error == "" || bytes.Count(data, root) != 1 {
				t.Fatalf("root error must occur exactly once: %s", data)
			}
		})
	}
}

// Discovery failures are advisory: NATS stays healthy, exit 0, and the cause
// is structured in compatibility.
func TestHealthcheckProcessDiscoveryFailuresAreAdvisory(t *testing.T) {
	denied := func(operation, subject string) func(*testing.T) string {
		return func(t *testing.T) string { return healthcheckRestrictedBroker(t, operation, subject) }
	}
	for _, tc := range []struct {
		name, diagnostic string
		broker           func(*testing.T) string
	}{
		{"publish-denied", `Publish to "puda.cmd.ping"`, denied("publish", "puda.cmd.ping")},
		// JetStream's request mux uses _INBOX.<id>.*, while fleet discovery
		// subscribes to an exact _INBOX.<id>. Deny only the latter.
		{"subscribe-denied", `Subscription to "_INBOX.`, denied("subscribe", "_INBOX.*")},
		{"disconnect", "", func(t *testing.T) string {
			url, nc, stop := testBroker(t, true)
			respondToPing(t, nc, func(*natsio.Msg) { stop() })
			return url
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			healthcheckTestConfig(t, tc.broker(t), "")
			report, _ := runHealthcheckProcess(t, 0)
			if report.Status != pudanats.HealthOK || !report.JetStream.OK {
				t.Fatalf("discovery failure changed NATS health: %+v", report)
			}
			result := report.Compatibility
			if result == nil || result.Status != "not_checked" || result.Reason != "discovery_error" || !strings.Contains(result.Error, tc.diagnostic) {
				t.Fatalf("lost discovery cause: %+v", result)
			}
		})
	}
}

// Denied JetStream API access is reported in jetstream.error, not leaked to stderr.
func TestHealthcheckProcessJetStreamPermissionDenied(t *testing.T) {
	for _, tc := range []struct{ name, operation, subject, diagnostic string }{
		{"publish-api", "publish", "$JS.API.INFO", `Publish to "$JS.API.INFO"`},
		// The JetStream request mux subscribes _INBOX.<id>.*; discovery's
		// exact _INBOX.<id> remains allowed.
		{"subscribe-reply", "subscribe", "_INBOX.*.*", `Subscription to "_INBOX.`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			healthcheckTestConfig(t, healthcheckRestrictedBroker(t, tc.operation, tc.subject), "")
			report, _ := runHealthcheckProcess(t, 1)
			js := report.JetStream
			if report.Status != "unhealthy" || js.Status != "failed" || js.Reason != "jetstream_error" || !strings.Contains(js.Error, tc.diagnostic) {
				t.Fatalf("lost JetStream permission cause: %+v", report)
			}
		})
	}
}

// Errors that are not a health result go to stderr with an empty stdout.
func TestHealthcheckProcessOperationalErrorsStillVisible(t *testing.T) {
	for _, scenario := range []string{"unrelated-command", "output-failure", "config-failure"} {
		t.Run(scenario, func(t *testing.T) {
			healthcheckTestConfig(t, "nats://127.0.0.1:1", "")
			args := []string{"healthcheck", "--timeout=50ms"}
			if scenario == "unrelated-command" {
				args = []string{"not-a-command"}
			}
			if scenario == "config-failure" {
				if err := os.WriteFile(filepath.Join(os.Getenv("XDG_CONFIG_HOME"), "puda", "config.json"), []byte("bad json"), 0600); err != nil {
					t.Fatal(err)
				}
			}
			cmd := cliProcess(t, args...)
			if scenario == "output-failure" {
				full, err := os.OpenFile("/dev/full", os.O_WRONLY, 0)
				if err != nil {
					t.Fatal(err)
				}
				defer full.Close()
				cmd.Stdout = full
			}
			stdout, stderr, exit := runProcess(t, cmd)
			if exit == 0 || !strings.Contains(stderr, "Error:") || strings.Contains(stderr, "Error: NATS healthcheck") || stdout != "" {
				t.Fatalf("exit=%d stdout=%q stderr=%s", exit, stdout, stderr)
			}
		})
	}
}

// A subscriber that never replies must not be mistaken for a responding edge.
func TestHealthcheckProcessSilentSubscriberIsNoResponders(t *testing.T) {
	url, nc, _ := testBroker(t, true)
	healthcheckTestConfig(t, url, "")
	respondToPing(t, nc, func(*natsio.Msg) {})
	report, _ := runHealthcheckProcess(t, 0)
	if report.Status != pudanats.HealthOK || report.Compatibility.Status != "not_checked" || report.Compatibility.Reason != "no_responders" {
		t.Fatalf("report=%+v compatibility=%+v", report, report.Compatibility)
	}
}

func TestHealthcheckProcessOfflineTimeoutIsBounded(t *testing.T) {
	// Accept TCP handshakes but never send NATS INFO, forcing the dial deadline.
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	healthcheckTestConfig(t, "nats://"+listener.Addr().String(), "")
	started := time.Now()
	report, _ := runHealthcheckProcess(t, 1)
	if elapsed := time.Since(started); elapsed > 2*time.Second {
		t.Fatalf("unbounded offline check: %s", elapsed)
	}
	if report.Status != pudanats.HealthUnhealthy || report.Compatibility.Reason != "nats_unreachable" {
		t.Fatalf("report=%+v", report)
	}
}

// Discovery collects every responder once and evaluates each; an unsupported
// SDK is advisory and never changes the NATS status or the exit code.
func TestHealthcheckProcessFleetAllResponders(t *testing.T) {
	url, nc, _ := testBroker(t, true)
	healthcheckTestConfig(t, url, "")
	results := []pudanats.PingResult{
		{MachineID: "current", Status: "pong", SDKVersion: "0.1.0", ProtocolVersion: "1.0"},
		{MachineID: "newer-minor", Status: "pong", SDKVersion: "0.3.0", ProtocolVersion: "1.7"},
		{MachineID: "legacy", Status: "pong", SDKVersion: "0.0.23"},
		{MachineID: "next-major", Status: "pong", ProtocolVersion: "2.0"},
	}
	want := map[string]string{"current": "supported", "newer-minor": "supported", "legacy": "unsupported", "next-major": "unsupported"}
	// Multiple independent subscriptions prove discovery does not stop at the first pong;
	// each replies twice to prove responders are deduplicated.
	for _, result := range results {
		payload, err := json.Marshal(result)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := nc.Subscribe("puda.cmd.ping", func(msg *natsio.Msg) { _ = msg.Respond(payload); _ = msg.Respond(payload) }); err != nil {
			t.Fatal(err)
		}
	}
	// Stored state must neither add a stale edge nor constrain live discovery.
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	kv, err := js.KeyValue("MACHINE_STATE")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := kv.Put("stale-offline", []byte(`{"sdk_version":"99.0.0","state":"idle"}`)); err != nil {
		t.Fatal(err)
	}
	if err := nc.Flush(); err != nil {
		t.Fatal(err)
	}
	report, out := runHealthcheckProcess(t, 0)
	result := report.Compatibility
	if report.Status != pudanats.HealthOK || len(result.Machines) != len(results) || result.SupportedProtocol != "1.x" || result.Status != "unsupported" {
		t.Fatalf("missing structured fleet evaluation: %s", out)
	}
	for _, edge := range result.Machines {
		if edge.Status != want[edge.MachineID] {
			t.Errorf("%s: got=%s want=%s", edge.MachineID, edge.Status, want[edge.MachineID])
		}
	}
	issues := 0
	for _, issue := range report.Issues {
		if issue.Code == "sdk_unsupported" {
			issues++
			if issue.Target == "legacy" && (issue.Detail != "edge protocol none is not supported by this CLI (supports 1.x)" || issue.NextStep != "Update the PUDA SDK on legacy") {
				t.Errorf("legacy issue: %+v", issue)
			}
		}
	}
	if issues != 2 {
		t.Errorf("want 2 sdk_unsupported issues: %s", out)
	}
	if strings.Contains(out, "stale-offline") {
		t.Fatal("consulted stale stored state")
	}
}

// A broker with JetStream but without the PUDA resources answers every NATS
// probe, yet no command can be queued: the report must be unhealthy and the
// issue must carry the provisioning command.
func TestHealthcheckProcessMissingPUDAResourceIsUnhealthy(t *testing.T) {
	url, nc, _ := testBroker(t, true)
	js, err := nc.JetStream()
	if err != nil {
		t.Fatal(err)
	}
	if err := js.DeleteStream("COMMAND_QUEUE"); err != nil {
		t.Fatal(err)
	}
	healthcheckTestConfig(t, url, "")
	report, _ := runHealthcheckProcess(t, 1)
	if report.Status != "unhealthy" || !report.JetStream.OK || report.PUDA.Status != "failed" {
		t.Fatalf("status=%s jetstream=%+v puda=%+v", report.Status, report.JetStream, report.PUDA)
	}
	if len(report.Issues) != 1 || report.Issues[0].Code != "puda_resources_missing" || report.Issues[0].Target != "COMMAND_QUEUE" || !strings.Contains(report.Issues[0].NextStep, "NATS_URL="+url+" REPLICAS=1") {
		t.Fatalf("issues=%+v", report.Issues)
	}
	if len(report.Cluster.Brokers) != 1 || report.Cluster.Brokers[0].Endpoints[0] != url {
		t.Fatalf("brokers=%+v", report.Cluster.Brokers)
	}
}

// A healthy provisioned standalone broker leads with status and has an empty,
// non-null issue list; the advisory follows the NATS checks.
func TestHealthcheckProcessHealthyHasEmptyIssues(t *testing.T) {
	url, _, _ := testBroker(t, true)
	healthcheckTestConfig(t, url, "")
	report, stdout := runHealthcheckProcess(t, 0, "--timeout=2s")
	if report.Status != pudanats.HealthOK || !strings.HasPrefix(stdout, "{\n  \"status\": \"ok\"") || !strings.Contains(stdout, `"issues": []`) {
		t.Fatalf("stdout=%s", stdout)
	}
	if strings.Index(stdout, `"compatibility":`) < strings.Index(stdout, `"gateways":`) {
		t.Fatalf("compatibility must follow gateways: %s", stdout)
	}
}
