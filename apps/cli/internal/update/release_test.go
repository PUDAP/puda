package update

import (
	"strings"
	"testing"
)

// Release notes cover the releases after the current version up to the
// target, newest last when upgrading and oldest last when downgrading, skip
// unparseable tags, and include prereleases only for a prerelease target.
func TestFilterReleaseNotesBetween(t *testing.T) {
	stable := []githubRelease{{TagName: "v1.3.0"}, {TagName: "v1.2.0"}, {TagName: "v1.1.0"}, {TagName: "v1.0.0"}}
	for _, tc := range []struct {
		name            string
		releases        []githubRelease
		current, target string
		direction       int
		want            string
	}{
		{"upgrade", stable, "v1.0.0", "v1.3.0", -1, "v1.1.0,v1.2.0,v1.3.0"},
		{"downgrade", stable, "v1.3.0", "v1.1.0", 1, "v1.2.0,v1.1.0"},
		{"unparseable tags", []githubRelease{{TagName: "latest"}, {TagName: "v1.2.0"}, {TagName: "nightly"}, {TagName: "v1.1.0"}},
			"v1.0.0", "v1.2.0", -1, "v1.1.0,v1.2.0"},
		{"stable target skips prereleases", []githubRelease{
			{TagName: "v1.3.0"}, {TagName: "v1.3.0-rc2"}, {TagName: "v1.3.0-rc1"}, {TagName: "v1.2.0"},
			{TagName: "v1.2.0-rc1", Prerelease: true}, {TagName: "v1.1.1", Prerelease: true}, {TagName: "v1.1.0"},
		}, "v1.1.0", "v1.3.0", -1, "v1.2.0,v1.3.0"},
		{"rc target includes prereleases", []githubRelease{{TagName: "v1.3.0-rc2"}, {TagName: "v1.3.0-rc1"}, {TagName: "v1.2.0"}, {TagName: "v1.1.0"}},
			"v1.1.0", "v1.3.0-rc2", -1, "v1.2.0,v1.3.0-rc1,v1.3.0-rc2"},
		{"downgrade to stable skips prereleases", []githubRelease{{TagName: "v1.3.0"}, {TagName: "v1.3.0-rc1"}, {TagName: "v1.2.0"}, {TagName: "v1.1.0"}},
			"v1.3.0", "v1.1.0", 1, "v1.2.0,v1.1.0"},
	} {
		var tags []string
		for _, rel := range filterReleaseNotesBetween(tc.releases, tc.current, tc.target, tc.direction) {
			tags = append(tags, rel.TagName)
		}
		if got := strings.Join(tags, ","); got != tc.want {
			t.Errorf("%s: got %s, want %s", tc.name, got, tc.want)
		}
	}
}
