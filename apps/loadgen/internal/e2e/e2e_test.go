package e2e

import (
	"bytes"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"runtime"
	"testing"
)

// This package duplicates the CLI frame; the shared spec vectors keep it in step.
func TestSpecE2EVectors(t *testing.T) {
	_, file, _, _ := runtime.Caller(0)
	data, err := os.ReadFile(filepath.Join(filepath.Dir(file), "..", "..", "..", "..", "docs", "edge-protocol", "v1.0", "vectors", "e2e-vectors.json"))
	if err != nil {
		t.Fatalf("spec vectors: %v", err)
	}
	type vector struct {
		Name          string   `json:"name"`
		Aad           string   `json:"aad"`
		KeyB64        string   `json:"key_b64"`
		KeysB64       []string `json:"keys_b64"`
		FrameHex      string   `json:"frame_hex"`
		PlaintextUTF8 string   `json:"plaintext_utf8"`
		Expect        string   `json:"expect"`
	}
	var doc struct{ Positive, Negative []vector }
	if err := json.Unmarshal(data, &doc); err != nil || len(doc.Positive) == 0 || len(doc.Negative) == 0 {
		t.Fatalf("spec vectors: %v", err)
	}
	t.Cleanup(func() { setKeys() })
	for _, v := range doc.Positive {
		key, _ := base64.StdEncoding.DecodeString(v.KeyB64)
		frame, _ := hex.DecodeString(v.FrameHex)
		setKeys(key)
		if plain, err := Open(v.Aad, frame); err != nil || string(plain) != v.PlaintextUTF8 {
			t.Errorf("%s: cannot open the spec frame (err %v)", v.Name, err)
		}
		// Seal draws a random nonce: compare the header and length, then reopen.
		sealed, err := Seal(v.Aad, []byte(v.PlaintextUTF8))
		if plain, openErr := Open(v.Aad, sealed); err != nil || openErr != nil || string(plain) != v.PlaintextUTF8 ||
			len(sealed) != len(frame) || !bytes.Equal(sealed[:6], frame[:6]) {
			t.Errorf("%s: sealed frame does not match the spec layout (err %v, %v)", v.Name, err, openErr)
		}
	}
	for _, v := range doc.Negative {
		var keys [][]byte
		for _, k := range v.KeysB64 {
			key, _ := base64.StdEncoding.DecodeString(k)
			keys = append(keys, key)
		}
		setKeys(keys...)
		data, _ := hex.DecodeString(v.FrameHex)
		outcome := "accept"
		if plain, err := Open(v.Aad, data); err != nil {
			outcome = "reject"
		} else if len(keys) == 0 && bytes.Equal(plain, data) {
			outcome = "accept_as_plaintext"
		}
		if outcome != v.Expect {
			t.Errorf("negative %s: outcome %s, spec expects %s", v.Name, outcome, v.Expect)
		}
	}
}

// setKeys installs the encrypt key and optional previous key; none disables encryption.
func setKeys(keys ...[]byte) {
	mu.Lock()
	defer mu.Unlock()
	loaded, current = true, nil
	if len(keys) > 0 {
		current = &ring{encrypt: keys[0]}
		if len(keys) > 1 {
			current.previous = keys[1]
		}
	}
}
