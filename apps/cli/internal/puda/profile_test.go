package puda

import "testing"

// A plaintext profile uses nats:// only and no encryption material; an
// encrypted one uses tls:// with both a CA and a lab key. Schemes never mix.
func TestValidateProfile(t *testing.T) {
	for _, tc := range []struct {
		name    string
		profile Profile
		ok      bool
	}{
		{"plain", Profile{NATSServers: "nats://bears:4222, nats://bears:4223"}, true},
		{"plain with tls://", Profile{NATSServers: "tls://bears:4222"}, false},
		{"plain with a CA", Profile{NATSServers: "nats://bears:4222", CA: "ca.pem"}, false},
		{"plain with a key", Profile{NATSServers: "nats://bears:4222", KeyFile: "e2e.key"}, false},
		{"encrypted", Profile{NATSServers: "tls://imre:4222", GatewayServers: "tls://other:4222", E2E: true, CA: "ca.pem", KeyFile: "e2e.key"}, true},
		{"encrypted with nats://", Profile{NATSServers: "nats://imre:4222", E2E: true, CA: "ca.pem", KeyFile: "e2e.key"}, false},
		{"mixed schemes", Profile{NATSServers: "tls://a:4222, nats://b:4222", E2E: true, CA: "ca.pem", KeyFile: "e2e.key"}, false},
		{"gateway scheme differs", Profile{NATSServers: "tls://imre:4222", GatewayServers: "nats://other:4222", E2E: true, CA: "ca.pem", KeyFile: "e2e.key"}, false},
		{"encrypted without material", Profile{NATSServers: "tls://imre:4222", E2E: true}, false},
		{"encrypted without a key", Profile{NATSServers: "tls://imre:4222", E2E: true, CA: "ca.pem"}, false},
	} {
		if err := tc.profile.Validate(); (err == nil) != tc.ok {
			t.Errorf("%s: err=%v, want ok=%t", tc.name, err, tc.ok)
		}
	}
}

func TestResolveConnectionUsesActiveProfile(t *testing.T) {
	if _, err := ResolveConnection(&GlobalConfig{}); err == nil {
		t.Fatal("expected missing profile to be rejected")
	}
	cfg := &GlobalConfig{
		ActiveProfile: "imre",
		Profiles: map[string]Profile{
			"bears": {NATSServers: "nats://bears:4222"},
			"imre":  {NATSServers: "tls://imre:4222", E2E: true, CA: "ca.pem", KeyFile: "e2e.key"},
		},
	}
	conn, err := ResolveConnection(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if conn.Servers != "tls://imre:4222" || !conn.ExplicitE2E || !conn.E2E || conn.CA != "ca.pem" || conn.KeyFile != "e2e.key" {
		t.Fatalf("conn=%+v", conn)
	}
}

func TestValidProfileName(t *testing.T) {
	for _, name := range []string{"bears", "imre", "ntu", "lab_1", "A1"} {
		if !ValidProfileName(name) {
			t.Fatalf("%q should be valid", name)
		}
	}
	for _, name := range []string{"", "has space", "../x", "-bad"} {
		if ValidProfileName(name) {
			t.Fatalf("%q should be invalid", name)
		}
	}
}
