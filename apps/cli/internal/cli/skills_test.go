package cli

import (
	"bytes"
	"io"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/spf13/cobra"
)

// Exercise the real subprocess boundary without network or agent-profile writes.
func captureSkillsNpx(t *testing.T) func() []string {
	t.Helper()
	dir := t.TempDir()
	log := filepath.Join(dir, "calls")
	if err := os.WriteFile(filepath.Join(dir, "npx"), []byte("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$SKILLS_TEST_LOG\"\n"), 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir)
	t.Setenv("SKILLS_TEST_LOG", log)
	old := Version
	Version = "0.1.6"
	t.Cleanup(func() { Version = old })
	return func() []string {
		b, err := os.ReadFile(log)
		if os.IsNotExist(err) {
			return nil
		}
		if err != nil {
			t.Fatal(err)
		}
		return strings.Split(strings.TrimSpace(string(b)), "\n")
	}
}

func writeSkill(t *testing.T, dir, name string) string {
	t.Helper()
	skill := filepath.Join(dir, name)
	if err := os.MkdirAll(skill, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(skill, "SKILL.md"), []byte("---\nname: "+name+"\ndescription: test\n---\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	return skill
}

// skillsLinkEnv isolates HOME and HERMES_HOME so tests never touch real agents.
func skillsLinkEnv(t *testing.T) (home, hermes string) {
	t.Helper()
	home = t.TempDir()
	hermes = filepath.Join(home, "hermes-home")
	if err := os.MkdirAll(hermes, 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("HOME", home)
	t.Setenv("HERMES_HOME", hermes)
	return home, hermes
}

func runInstallCapture(t *testing.T, args []string) (string, error) {
	t.Helper()
	var out bytes.Buffer
	skillsInstallCmd.SetOut(&out)
	t.Cleanup(func() { skillsInstallCmd.SetOut(nil) })
	err := runSkillsInstall(skillsInstallCmd, args)
	return out.String(), err
}

func assertLink(t *testing.T, target, want string) {
	t.Helper()
	got, err := os.Readlink(target)
	if err != nil {
		t.Fatalf("%s is not a symlink: %v", target, err)
	}
	if got != want {
		t.Fatalf("%s -> %s; want %s", target, got, want)
	}
}

// An explicit --ref wins over the build version, including on development
// builds, and extra sources follow the official skills.
func TestSkillsExplicitRefsAndCustomStreamlit(t *testing.T) {
	for _, command := range []*cobra.Command{skillsInstallCmd, skillsUpdateCmd} {
		for _, ref := range []string{"main", "v0.1.6-rc1"} {
			t.Run(command.Name()+"/"+ref, func(t *testing.T) {
				calls := captureSkillsNpx(t)
				Version = "dev"
				if err := command.Flags().Set("ref", ref); err != nil {
					t.Fatal(err)
				}
				t.Cleanup(func() { _ = command.Flags().Set("ref", ""); command.Flags().Lookup("ref").Changed = false })
				if err := command.RunE(command, []string{"streamlit/agent-skills"}); err != nil {
					t.Fatal(err)
				}
				want := []string{"skills add https://github.com/PUDAP/puda/tree/" + ref + "/skills -y -g", "skills add streamlit/agent-skills -y -g"}
				if got := calls(); !reflect.DeepEqual(got, want) {
					t.Fatalf("calls = %q; want %q", got, want)
				}
			})
		}
	}
}

// Invalid refs and local paths fail before anything reaches npx.
func TestSkillsInvalidRefsNeverInvokeNpx(t *testing.T) {
	for _, command := range []*cobra.Command{skillsInstallCmd, skillsUpdateCmd} {
		for _, ref := range []string{"", "../main", "feature/name", " main", "main ", "main\n", "main?x", "main#x", "main%2Fother", "-main", ".main", "main..other", "main.", "main.lock", "main@{1}", "main\\other"} {
			t.Run(command.Name()+"/"+ref, func(t *testing.T) {
				calls := captureSkillsNpx(t)
				if err := command.ParseFlags([]string{"--ref=" + ref}); err != nil {
					t.Fatal(err)
				}
				t.Cleanup(func() { _ = command.Flags().Set("ref", ""); command.Flags().Lookup("ref").Changed = false })
				if err := command.RunE(command, nil); err == nil || !strings.Contains(err.Error(), "ref") {
					t.Fatalf("expected invalid ref error, got %v", err)
				}
				if got := calls(); len(got) != 0 {
					t.Fatalf("invalid ref invoked npx: %q", got)
				}
			})
		}
	}
	for _, arg := range []string{"./does-not-exist", "/does/not/exist", "~/does-not-exist", "empty"} {
		t.Run("local/"+arg, func(t *testing.T) {
			calls := captureSkillsNpx(t)
			skillsLinkEnv(t)
			if arg == "empty" {
				arg = t.TempDir()
			}
			if _, err := runInstallCapture(t, []string{arg}); err == nil {
				t.Fatalf("%s: expected error", arg)
			}
			if got := calls(); len(got) != 0 {
				t.Fatalf("bad local path invoked npx: %q", got)
			}
		})
	}
}

func TestSkillsDevelopmentRequiresExplicitRef(t *testing.T) {
	for _, version := range []string{"dev", "dev-abcdef-dirty", "", "(devel)", "0.1.6-SNAPSHOT-abc", "0.1.6-0.20261116000000-abcdef123456"} {
		t.Run(version, func(t *testing.T) {
			calls := captureSkillsNpx(t)
			Version = version
			err := runSkillsInstall(skillsInstallCmd, nil)
			if err == nil || !strings.Contains(err.Error(), "--ref main") {
				t.Fatalf("expected explicit --ref main guidance, got %v", err)
			}
			if got := calls(); len(got) != 0 {
				t.Fatalf("development install ran npx: %q", got)
			}
		})
	}
}

// Without --ref a release build installs its own tag; a development build
// needs an explicit ref.
func TestSkillsDefaultRef(t *testing.T) {
	custom := "https://github.com/example/custom/tree/stable/skills"
	for _, tc := range []struct {
		command *cobra.Command
		version string
		ref     string
		args    []string
		want    []string
	}{
		{skillsInstallCmd, "v0.1.6", "", []string{custom}, []string{"skills add https://github.com/PUDAP/puda/tree/v0.1.6/skills -y -g", "skills add " + custom + " -y -g"}},
		{skillsInstallCmd, "0.1.6", "", []string{custom}, []string{"skills add https://github.com/PUDAP/puda/tree/v0.1.6/skills -y -g", "skills add " + custom + " -y -g"}},
		{skillsInstallCmd, "v0.1.6-rc1", "", []string{custom}, []string{"skills add https://github.com/PUDAP/puda/tree/v0.1.6-rc1/skills -y -g", "skills add " + custom + " -y -g"}},
		{skillsUpdateCmd, "dev", "", nil, nil},
		{skillsUpdateCmd, "dev", "main", nil, []string{"skills add https://github.com/PUDAP/puda/tree/main/skills -y -g"}},
	} {
		t.Run(tc.command.Name()+"/"+tc.version+"/"+tc.ref, func(t *testing.T) {
			calls := captureSkillsNpx(t)
			Version = tc.version
			if tc.ref != "" {
				if err := tc.command.Flags().Set("ref", tc.ref); err != nil {
					t.Fatal(err)
				}
				t.Cleanup(func() { _ = tc.command.Flags().Set("ref", ""); tc.command.Flags().Lookup("ref").Changed = false })
			}
			err := tc.command.RunE(tc.command, tc.args)
			if (err != nil) != (tc.want == nil) {
				t.Fatalf("err = %v", err)
			}
			if got := calls(); !reflect.DeepEqual(got, tc.want) {
				t.Fatalf("calls = %q; want %q", got, tc.want)
			}
		})
	}
}

func TestSkillsUpdateReaddsReleaseToMigrateLegacyLock(t *testing.T) {
	calls := captureSkillsNpx(t)
	// A legacy global lock must not cause a broad update against PUDAP/skills.
	home := t.TempDir()
	t.Setenv("HOME", home)
	if err := os.MkdirAll(filepath.Join(home, ".agents"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(home, ".agents", ".skill-lock.json"), []byte(`{"version":3,"skills":{"puda":{"source":"PUDAP/skills"}}}`), 0600); err != nil {
		t.Fatal(err)
	}
	if err := runSkillsUpdate(skillsUpdateCmd, []string{"owner/custom#stable"}); err != nil {
		t.Fatal(err)
	}
	want := []string{"skills add https://github.com/PUDAP/puda/tree/v0.1.6/skills -y -g", "skills add owner/custom#stable -y -g"}
	if got := calls(); !reflect.DeepEqual(got, want) {
		t.Fatalf("migration calls = %q; want %q", got, want)
	}
}

func TestSkillsFailedPinnedAddStopsWithoutFallback(t *testing.T) {
	calls := captureSkillsNpx(t)
	npx := filepath.Join(os.Getenv("PATH"), "npx")
	if err := os.WriteFile(npx, []byte("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$SKILLS_TEST_LOG\"\nexit 1\n"), 0700); err != nil {
		t.Fatal(err)
	}
	err := runSkillsInstall(skillsInstallCmd, nil)
	if err == nil || !strings.Contains(err.Error(), "v0.1.6/skills") {
		t.Fatalf("error = %v", err)
	}
	if got := calls(); len(got) != 1 {
		t.Fatalf("failure ran extra commands: %q", got)
	}
}

func TestSkillsInstallPinsReleaseWithoutBroadUpdate(t *testing.T) {
	calls := captureSkillsNpx(t)
	skillsInstallCmd.SetOut(io.Discard)
	if err := runSkillsInstall(skillsInstallCmd, nil); err != nil {
		t.Fatal(err)
	}
	want := []string{
		"skills add https://github.com/PUDAP/puda/tree/v0.1.6/skills -y -g",
	}
	if got := calls(); !reflect.DeepEqual(got, want) {
		t.Fatalf("npx calls = %q; want %q", got, want)
	}
}

// Local monorepos, skills/ folders and single skill folders are symlinked
// into every installed agent, never copied, and never passed to npx.
func TestSkillsInstallSymlinksMonorepoSkills(t *testing.T) {
	calls := captureSkillsNpx(t)
	home, hermes := skillsLinkEnv(t)
	repo := t.TempDir()
	alpha := writeSkill(t, filepath.Join(repo, "skills"), "alpha")
	beta := writeSkill(t, filepath.Join(repo, "skills"), "beta")
	if err := os.MkdirAll(filepath.Join(repo, "edges", "robot"), 0o755); err != nil {
		t.Fatal(err)
	}

	for _, source := range []string{repo, filepath.Join(repo, "skills")} {
		out, err := runInstallCapture(t, []string{source})
		if err != nil {
			t.Fatalf("%s: %v", source, err)
		}
		shared := filepath.Join(home, ".agents", "skills")
		assertLink(t, filepath.Join(shared, "alpha"), alpha)
		assertLink(t, filepath.Join(shared, "beta"), beta)
		assertLink(t, filepath.Join(hermes, "skills", "alpha"), filepath.Join(shared, "alpha"))
		if _, err := os.Lstat(filepath.Join(home, ".claude", "skills")); !os.IsNotExist(err) {
			t.Fatalf("linked into an agent that is not installed: %v", err)
		}
		if !strings.Contains(out, "symlinked "+filepath.Join(shared, "alpha")+" -> "+alpha) || !strings.Contains(out, "Symlinked 2 local skill(s)") {
			t.Fatalf("output = %q", out)
		}
	}
	// Local sources never reach npx; only the official default does.
	want := []string{
		"skills add https://github.com/PUDAP/puda/tree/v0.1.6/skills -y -g",
		"skills add https://github.com/PUDAP/puda/tree/v0.1.6/skills -y -g",
	}
	if got := calls(); !reflect.DeepEqual(got, want) {
		t.Fatalf("npx calls = %q; want %q", got, want)
	}

	// Edits through the agent path land in the repository.
	if err := os.WriteFile(filepath.Join(hermes, "skills", "alpha", "SKILL.md"), []byte("edited"), 0o644); err != nil {
		t.Fatal(err)
	}
	if b, _ := os.ReadFile(filepath.Join(alpha, "SKILL.md")); string(b) != "edited" {
		t.Fatalf("repo skill = %q", b)
	}

	// A single skill folder is linked by its own name.
	solo := writeSkill(t, t.TempDir(), "solo")
	if _, err := runInstallCapture(t, []string{solo}); err != nil {
		t.Fatal(err)
	}
	assertLink(t, filepath.Join(home, ".agents", "skills", "solo"), solo)
}

func TestSkillsInstallKeepsCopiedFolders(t *testing.T) {
	captureSkillsNpx(t)
	home, _ := skillsLinkEnv(t)
	repo := t.TempDir()
	writeSkill(t, filepath.Join(repo, "skills"), "alpha")
	beta := writeSkill(t, filepath.Join(repo, "skills"), "beta")
	copied := writeSkill(t, filepath.Join(home, ".agents", "skills"), "alpha")

	out, err := runInstallCapture(t, []string{repo})
	if err == nil || !strings.Contains(err.Error(), copied) || !strings.Contains(err.Error(), "not a symlink") {
		t.Fatalf("expected conflict error, got %v", err)
	}
	if info, err := os.Lstat(copied); err != nil || info.Mode()&os.ModeSymlink != 0 {
		t.Fatalf("copied folder was replaced: %v", err)
	}
	assertLink(t, filepath.Join(home, ".agents", "skills", "beta"), beta)
	if !strings.Contains(out, "Symlinked 1 local skill(s)") {
		t.Fatalf("output = %q", out)
	}
}
