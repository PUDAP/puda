package update

import "testing"

// Version rules: an exact release match (with or without "v") is already
// installed, dev builds are older than any release, and a "-" suffix before
// build metadata marks a prerelease.
func TestVersionRules(t *testing.T) {
	for _, tc := range []struct {
		current, target string
		want            bool
	}{
		{"v0.1.0-rc1", "v0.1.0-rc1", true},
		{"v0.0.36", "v0.0.36", true},
		{"0.0.36", "v0.0.36", true},
		{"dev", "v0.1.0-rc1", false},
		{"dev-feadf8f", "v0.1.0-rc1", false},
		{"dev-feadf8f-dirty", "v0.1.0-rc1", false},
		{"v0.0.36", "v0.1.0-rc1", false},
		{"v0.1.0", "v0.1.0-rc1", false},
		{"v0.1.0-rc1", "v0.1.0", false},
		{"dev-feadf8f-dirty", "dev-feadf8f-dirty", true},
	} {
		if got := alreadyOnRelease(tc.current, tc.target); got != tc.want {
			t.Errorf("alreadyOnRelease(%q, %q)=%v want %v", tc.current, tc.target, got, tc.want)
		}
	}
	for _, pair := range [][2]string{{"dev-feadf8f-dirty", "v0.1.0-rc1"}, {"dev", "v0.0.36"}} {
		if got := compareSemver(pair[0], pair[1]); got != -1 {
			t.Errorf("compareSemver(%q, %q)=%d want -1", pair[0], pair[1], got)
		}
	}
	for version, want := range map[string]bool{
		"v1.0.0-rc1": true, "v1.0.0-rc.1": true, "1.0.0-rc1": true, "v1.0.0-alpha": true, "v1.0.0-beta.2": true, "v1.0.0-rc1+build": true,
		"v1.0.0": false, "1.0.0": false, "v1.0.0+build": false, "dev": false, "": false,
	} {
		if got := isPrerelease(version); got != want {
			t.Errorf("isPrerelease(%q)=%v want %v", version, got, want)
		}
	}
}
