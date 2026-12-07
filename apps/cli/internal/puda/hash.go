package puda

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"strings"
)

// GetProjectHash returns the SHA-256 hex digest of the file at path.
func GetProjectHash(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", fmt.Errorf("failed to open %s: %w", path, err)
	}
	defer f.Close()

	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", fmt.Errorf("failed to hash %s: %w", path, err)
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

// CommandsJSON encodes a protocol's command list once, as the compact JSON
// text the CLI stores in protocol.commands and publishes as commands_json in
// puda.run.start (Edge Protocol §12.2), and returns it with the lowercase hex
// SHA-256 of its UTF-8 bytes. HTML escaping is off, so <, > and & stay as
// written. Identical command lists give identical text and hash.
func CommandsJSON(commands []CommandRequest) (commandsJSON, sha string, err error) {
	if commands == nil {
		commands = []CommandRequest{}
	}
	var buf bytes.Buffer
	encoder := json.NewEncoder(&buf)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(commands); err != nil {
		return "", "", fmt.Errorf("failed to encode protocol commands: %w", err)
	}
	commandsJSON = strings.TrimSuffix(buf.String(), "\n")
	return commandsJSON, CommandsSHA256(commandsJSON), nil
}

// CommandsSHA256 is the lowercase hex SHA-256 of the UTF-8 bytes of commandsJSON.
func CommandsSHA256(commandsJSON string) string {
	sum := sha256.Sum256([]byte(commandsJSON))
	return hex.EncodeToString(sum[:])
}
