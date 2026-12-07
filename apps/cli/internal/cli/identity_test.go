package cli

import (
	"bytes"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/PUDAP/puda/apps/cli/internal/puda"
	"github.com/spf13/cobra"
)

// isolatedConfigPath points every OS config-directory variable at a temp dir
// and returns the global config path there. No file is created.
func isolatedConfigPath(t *testing.T) string {
	t.Helper()
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("XDG_CONFIG_HOME", filepath.Join(home, ".config"))
	t.Setenv("AppData", home)
	path, err := puda.GlobalConfigPath()
	if err != nil {
		t.Fatal(err)
	}
	return path
}

func writeRawConfig(t *testing.T, path, raw string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(raw), 0o600); err != nil {
		t.Fatal(err)
	}
}

func readConfigFile(t *testing.T, path string) puda.GlobalConfig {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var cfg puda.GlobalConfig
	if err := json.Unmarshal(data, &cfg); err != nil {
		t.Fatalf("parse %s: %v", data, err)
	}
	return cfg
}

func runWithOutput(t *testing.T, run func(*cobra.Command, []string) error) (string, error) {
	t.Helper()
	cmd := &cobra.Command{Use: "test"}
	var out bytes.Buffer
	cmd.SetOut(&out)
	err := run(cmd, nil)
	return out.String(), err
}

func runLoginAs(t *testing.T, username string) (string, error) {
	t.Helper()
	previous := loginUsername
	loginUsername = username
	t.Cleanup(func() { loginUsername = previous })
	return runWithOutput(t, runLogin)
}

const profileConfig = `"active_profile":"lab","profiles":{"lab":{"nats_servers":"tls://lab:4222","e2e":true,"ca":"/k/ca.pem","key_file":"/k/e2e.key"}}`

func assertLabProfile(t *testing.T, cfg puda.GlobalConfig) {
	t.Helper()
	lab, ok := cfg.Profiles["lab"]
	if cfg.ActiveProfile != "lab" || !ok || lab.NATSServers != "tls://lab:4222" || !lab.E2E || lab.CA != "/k/ca.pem" || lab.KeyFile != "/k/e2e.key" {
		t.Fatalf("profile settings lost: %+v", cfg)
	}
}

func newConfigSetCommand() *cobra.Command {
	cmd := &cobra.Command{Use: "set"}
	cmd.SetOut(&bytes.Buffer{})
	return cmd
}

func setupGlobalConfig(t *testing.T, cfg puda.GlobalConfig) puda.GlobalConfig {
	t.Helper()
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("XDG_CONFIG_HOME", filepath.Join(home, ".config"))
	t.Setenv("AppData", home)

	if err := puda.SaveGlobalConfig(&cfg); err != nil {
		t.Fatalf("SaveGlobalConfig: %v", err)
	}
	return cfg
}

// Login names an existing (default or new) identity and never touches profiles;
// an explicit login is left unchanged.
func TestLogin(t *testing.T) {
	t.Run("over default identity keeps user_id", func(t *testing.T) {
		path := isolatedConfigPath(t)
		writeRawConfig(t, path, `{"user":{"username":"osuser","user_id":"default-id","default":true},`+profileConfig+`}`)
		out, err := runLoginAs(t, " zhao ")
		if err != nil {
			t.Fatalf("login: %v", err)
		}
		// Login is local: no simulated authentication steps.
		if strings.Contains(out, "Contacting") || strings.Contains(out, "Authenticating") || strings.Contains(out, "Fetching") {
			t.Fatalf("login printed simulated auth messages: %q", out)
		}
		cfg := readConfigFile(t, path)
		if cfg.User != (puda.ConfigUser{Username: "zhao", UserID: "default-id"}) {
			t.Fatalf("user=%+v", cfg.User)
		}
		assertLabProfile(t, cfg)
	})
	t.Run("without config creates an explicit identity", func(t *testing.T) {
		path := isolatedConfigPath(t)
		if _, err := runLoginAs(t, "zhao"); err != nil {
			t.Fatalf("login: %v", err)
		}
		if cfg := readConfigFile(t, path); cfg.User.Username != "zhao" || cfg.User.UserID == "" || cfg.User.Default {
			t.Fatalf("user=%+v", cfg.User)
		}
	})
	t.Run("when explicitly logged in is unchanged", func(t *testing.T) {
		path := isolatedConfigPath(t)
		raw := `{"user":{"username":"zhao","user_id":"id-1"},` + profileConfig + `}`
		writeRawConfig(t, path, raw)
		if _, err := runLoginAs(t, "other"); err != nil {
			t.Fatalf("login: %v", err)
		}
		if data, _ := os.ReadFile(path); string(data) != raw {
			t.Fatalf("config changed: %s", data)
		}
	})
}

// Logout clears only an explicit identity; the next load creates a fresh
// default one. Without an explicit login it changes nothing.
func TestLogout(t *testing.T) {
	t.Run("clears only identity", func(t *testing.T) {
		path := isolatedConfigPath(t)
		writeRawConfig(t, path, `{"user":{"username":"zhao","user_id":"id-1"},`+profileConfig+`}`)
		if _, err := runWithOutput(t, runLogout); err != nil {
			t.Fatalf("logout: %v", err)
		}
		cfg := readConfigFile(t, path)
		if cfg.User != (puda.ConfigUser{}) {
			t.Fatalf("identity not cleared: %+v", cfg.User)
		}
		assertLabProfile(t, cfg)
		next, err := puda.LoadGlobalConfig()
		if err != nil {
			t.Fatal(err)
		}
		if !next.User.Default || next.User.UserID == "" || next.User.UserID == "id-1" {
			t.Fatalf("expected a fresh default identity after logout: %+v", next.User)
		}
	})
	t.Run("without explicit login is a no-op", func(t *testing.T) {
		path := isolatedConfigPath(t)
		if _, err := runWithOutput(t, runLogout); err != nil {
			t.Fatal(err)
		}
		if _, err := os.Stat(path); !os.IsNotExist(err) {
			t.Fatalf("logout created a config file: %v", err)
		}
		raw := `{"user":{"username":"osuser","user_id":"default-id","default":true},` + profileConfig + `}`
		writeRawConfig(t, path, raw)
		if _, err := runWithOutput(t, runLogout); err != nil {
			t.Fatal(err)
		}
		if data, _ := os.ReadFile(path); string(data) != raw {
			t.Fatalf("config changed: %s", data)
		}
	})
}

func TestLoginLogoutParseErrorLeaveConfigIntact(t *testing.T) {
	for name, run := range map[string]func(t *testing.T) error{
		"login":  func(t *testing.T) error { _, err := runLoginAs(t, "zhao"); return err },
		"logout": func(t *testing.T) error { _, err := runWithOutput(t, runLogout); return err },
	} {
		t.Run(name, func(t *testing.T) {
			path := isolatedConfigPath(t)
			writeRawConfig(t, path, "{bad json")
			if err := run(t); err == nil {
				t.Fatal("expected parse error")
			}
			if data, err := os.ReadFile(path); err != nil || string(data) != "{bad json" {
				t.Fatalf("config deleted or modified: %q err=%v", data, err)
			}
		})
	}
}

// config set changes one identity key and leaves the other alone; naming the
// user makes a default identity explicit. Empty values are rejected.
func TestConfigSetIdentity(t *testing.T) {
	for _, tc := range []struct {
		key, value string
		want       puda.ConfigUser
		err        string
	}{
		{configKeyUserID, "custom-user-id", puda.ConfigUser{Username: "osuser", UserID: "custom-user-id", Default: true}, ""},
		{configKeyUsername, "zhao", puda.ConfigUser{Username: "zhao", UserID: "default-id"}, ""},
		{configKeyUserID, "   ", puda.ConfigUser{}, "cannot be empty"},
		{configKeyUsername, "   ", puda.ConfigUser{}, "cannot be empty"},
	} {
		t.Run(tc.key+"="+tc.value, func(t *testing.T) {
			path := isolatedConfigPath(t)
			writeRawConfig(t, path, `{"user":{"username":"osuser","user_id":"default-id","default":true}}`)
			err := runConfigSet(newConfigSetCommand(), []string{tc.key, tc.value})
			if tc.err != "" {
				if err == nil || !strings.Contains(err.Error(), tc.err) {
					t.Fatalf("error=%v, want %q", err, tc.err)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if cfg := readConfigFile(t, path); cfg.User != tc.want {
				t.Fatalf("user=%+v, want %+v", cfg.User, tc.want)
			}
		})
	}
}

// A global config set never touches the project config; a project set changes
// only its own key there.
func TestConfigSetProjectIdentity(t *testing.T) {
	for _, tc := range []struct{ global, project, value string }{
		{configKeyUserID, projectConfigKeyUserID, "project-user-id"},
		{configKeyUsername, projectConfigKeyUsername, "bearspuda"},
	} {
		t.Run(tc.project, func(t *testing.T) {
			original := puda.ConfigUser{Username: "zhao", UserID: "generated-id"}
			setupGlobalConfig(t, puda.GlobalConfig{User: original})
			projectDir := t.TempDir()
			t.Chdir(projectDir)
			data, err := json.Marshal(puda.ProjectConfig{User: original, Database: puda.ConfigDatabase{Path: "puda.db"}, ProjectRoot: projectDir})
			if err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(puda.ProjectConfigPathForDir(projectDir), data, 0o644); err != nil {
				t.Fatal(err)
			}
			projectUser := func() puda.ConfigUser {
				t.Helper()
				cfg, err := puda.LoadProjectConfig()
				if err != nil {
					t.Fatal(err)
				}
				return cfg.User
			}

			if err := runConfigSet(newConfigSetCommand(), []string{tc.global, tc.value}); err != nil {
				t.Fatal(err)
			}
			if got := projectUser(); got != original {
				t.Fatalf("global set changed the project user: %+v", got)
			}
			if err := runProjectConfigSet(newConfigSetCommand(), []string{tc.project, tc.value}); err != nil {
				t.Fatal(err)
			}
			want := original
			if tc.global == configKeyUserID {
				want.UserID = tc.value
			} else {
				want.Username = tc.value
			}
			if got := projectUser(); got != want {
				t.Fatalf("project user=%+v, want %+v", got, want)
			}
		})
	}
}

func TestInitUsesDefaultIdentityWithoutLogin(t *testing.T) {
	path := isolatedConfigPath(t)
	target := t.TempDir()
	cfg, err := loadOrCreateProjectConfig(puda.ProjectConfigPathForDir(target), target)
	if err != nil {
		t.Fatalf("init without login: %v", err)
	}
	global := readConfigFile(t, path)
	if !global.User.Default || cfg.User.Username != global.User.Username || cfg.User.UserID != global.User.UserID {
		t.Fatalf("project user=%+v global user=%+v", cfg.User, global.User)
	}
}

func TestMachineCommandsDoNotRequireLogin(t *testing.T) {
	cases := map[string]func() error{
		"run": func() error {
			cmd := &cobra.Command{Use: "run"}
			cmd.SetOut(io.Discard)
			return runSingleMachineCommand(cmd, "m1", "noop", nil, nil, "")
		},
		"immediate": func() error {
			_, err := sendImmediateCommandToMachines([]string{"m1"}, "Start", "", nil)
			return err
		},
		"update": func() error { return runMachineUpdate(io.Discard, "m1") },
		"home":   func() error { return homeMachines(io.Discard, []string{"m1"}) },
	}
	for name, run := range cases {
		t.Run(name, func(t *testing.T) {
			path := isolatedConfigPath(t)
			err := run()
			// No profile is configured, so the command stops at the connection
			// (home: at the project check, outside a project).
			if err == nil {
				t.Fatal("expected missing-profile error")
			}
			if strings.Contains(err.Error(), "login") {
				t.Fatalf("command still requires login: %v", err)
			}
			if cfg := readConfigFile(t, path); !cfg.User.Default || cfg.User.UserID == "" {
				t.Fatalf("default identity not persisted: %+v", cfg.User)
			}
		})
	}
}
