package nats

import (
	"bytes"
	"encoding/base64"
	"os"
	"path/filepath"
	"testing"

	"github.com/PUDAP/puda/apps/cli/internal/puda"
)

// Frames sealed with the previous key still open during rotation, and only
// then. No spec vector passes two keys.
func TestPreviousKey(t *testing.T) {
	ResetRing()
	t.Cleanup(ResetRing)
	old := bytes.Repeat([]byte{0x33}, 32)
	SetRing(&Ring{Encrypt: old})
	frame, err := seal("puda.test.cmd.ping", []byte("ping"), bytes.Repeat([]byte{0x22}, 12))
	if err != nil {
		t.Fatal(err)
	}
	SetRing(&Ring{Encrypt: bytes.Repeat([]byte{0x11}, 32), Previous: old})
	if _, err := Open("puda.test.cmd.ping", frame); err != nil {
		t.Fatal(err)
	}
	SetRing(&Ring{Encrypt: bytes.Repeat([]byte{0x11}, 32)})
	if _, err := Open("puda.test.cmd.ping", frame); err == nil {
		t.Fatal("expected old key to be rejected")
	}
}

// A profile decides the connection: tls:// needs a CA, a plaintext profile
// never encrypts even with a default key on disk, and an encrypted profile
// seals with its own key rather than PUDA_E2E_KEY_FILE.
func TestProfileConnectionOptions(t *testing.T) {
	dir := t.TempDir()
	envKey, profileKey, ca := filepath.Join(dir, "env.key"), filepath.Join(dir, "profile.key"), filepath.Join(dir, "ca.pem")
	profileKeyBytes := bytes.Repeat([]byte{0x22}, 32)
	writeTestKey(t, envKey, bytes.Repeat([]byte{0x11}, 32))
	writeTestKey(t, filepath.Join(dir, "puda", "e2e.key"), bytes.Repeat([]byte{0x11}, 32)) // the default key
	writeTestKey(t, profileKey, profileKeyBytes)
	if err := os.WriteFile(ca, []byte("ca"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("XDG_CONFIG_HOME", dir)
	t.Setenv("PUDA_NATS_CA", "")

	for _, tc := range []struct {
		name       string
		connection *puda.Connection // nil: no profile applied
		envKey     string
		servers    string
		optionsErr bool
		kid        []byte // nil: payloads stay plaintext
	}{
		{name: "tls without a CA", servers: "tls://127.0.0.1:4222", optionsErr: true},
		{name: "nats without a CA", servers: "nats://127.0.0.1:4222"},
		{name: "plaintext profile ignores the default key", connection: &puda.Connection{ExplicitE2E: true, Servers: "nats://127.0.0.1:4222"},
			servers: "nats://127.0.0.1:4222"},
		{name: "encrypted profile uses its key and CA", connection: &puda.Connection{ExplicitE2E: true, E2E: true, CA: ca, KeyFile: profileKey, Servers: "tls://127.0.0.1:4222"},
			envKey: envKey, servers: "tls://127.0.0.1:4222", kid: kidFor(profileKeyBytes)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ResetSession()
			t.Cleanup(ResetSession)
			t.Setenv("PUDA_E2E_KEY_FILE", tc.envKey)
			if tc.connection != nil {
				if err := ApplyConnection(*tc.connection); err != nil {
					t.Fatal(err)
				}
			}
			if _, err := OptionsForServers(tc.servers); (err != nil) != tc.optionsErr {
				t.Fatalf("OptionsForServers err=%v, want error=%t", err, tc.optionsErr)
			}
			if tc.connection == nil {
				return
			}
			frame, err := Seal("puda.test.cmd.ping", []byte("ping"))
			if err != nil {
				t.Fatal(err)
			}
			if tc.kid == nil {
				if Enabled() || string(frame) != "ping" {
					t.Fatalf("plaintext profile sealed the payload: %x", frame)
				}
			} else if !bytes.Equal(frame[2:6], tc.kid) {
				t.Fatal("profile sealed with another key")
			}
		})
	}
}

func writeTestKey(t *testing.T, path string, key []byte) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		t.Fatal(err)
	}
	body := "encrypt=" + base64.StdEncoding.EncodeToString(key) + "\n"
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
}
