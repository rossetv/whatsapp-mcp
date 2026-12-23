package main

import (
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
	"time"
)

// helper: create a temporary file inside dir and return its path.
func writeFile(t *testing.T, dir, name, content string) string {
	t.Helper()
	p := filepath.Join(dir, name)
	if err := os.WriteFile(p, []byte(content), 0o600); err != nil {
		t.Fatalf("write %s: %v", p, err)
	}
	return p
}

func TestPathHasPrefix(t *testing.T) {
	sep := string(os.PathSeparator)
	cases := []struct {
		child, parent string
		want          bool
	}{
		{"/a/b", "/a/b", true},
		{"/a/b" + sep + "c", "/a/b", true},
		{"/a/bbb", "/a/b", false}, // sibling-prefix attack
		{"/a", "/a/b", false},     // shorter
		{"", "/a", false},
	}
	for _, tc := range cases {
		t.Run(tc.child+"|"+tc.parent, func(t *testing.T) {
			if got := pathHasPrefix(tc.child, tc.parent); got != tc.want {
				t.Fatalf("pathHasPrefix(%q,%q) = %v, want %v", tc.child, tc.parent, got, tc.want)
			}
		})
	}
}

func TestValidateMediaPathAcceptsFileInsideRoot(t *testing.T) {
	root := t.TempDir()
	resolvedRoot, err := filepath.EvalSymlinks(root)
	if err != nil {
		t.Fatalf("eval root: %v", err)
	}
	f := writeFile(t, root, "ok.txt", "hello")

	got, err := validateMediaPath(f, []string{resolvedRoot})
	if err != nil {
		t.Fatalf("expected accept, got error: %v", err)
	}
	resolvedFile, _ := filepath.EvalSymlinks(f)
	if got != resolvedFile {
		t.Fatalf("expected resolved path %q, got %q", resolvedFile, got)
	}
}

func TestValidateMediaPathRejectsOutsideRoot(t *testing.T) {
	root := t.TempDir()
	resolvedRoot, _ := filepath.EvalSymlinks(root)
	other := t.TempDir()
	f := writeFile(t, other, "elsewhere.txt", "nope")

	if _, err := validateMediaPath(f, []string{resolvedRoot}); err == nil {
		t.Fatal("expected error for path outside root, got nil")
	}
}

func TestValidateMediaPathRejectsSymlinkEscape(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("symlink semantics differ on Windows; covered by Unix CI")
	}
	root := t.TempDir()
	resolvedRoot, _ := filepath.EvalSymlinks(root)
	secrets := t.TempDir()
	target := writeFile(t, secrets, "id_rsa", "PRETEND-PRIVATE-KEY")

	// Drop a symlink inside the allowed root that points at a file outside.
	link := filepath.Join(root, "stolen")
	if err := os.Symlink(target, link); err != nil {
		t.Fatalf("symlink: %v", err)
	}

	if _, err := validateMediaPath(link, []string{resolvedRoot}); err == nil {
		t.Fatal("expected symlink escape to be rejected, got nil error")
	} else if !strings.Contains(err.Error(), "outside the configured media roots") {
		t.Fatalf("expected confinement error, got: %v", err)
	}
}

func TestValidateMediaPathRejectsRelative(t *testing.T) {
	if _, err := validateMediaPath("not/absolute.txt", []string{"/tmp"}); err == nil {
		t.Fatal("expected error for relative path")
	}
}

func TestValidateMediaPathRejectsDirectory(t *testing.T) {
	root := t.TempDir()
	resolvedRoot, _ := filepath.EvalSymlinks(root)
	subdir := filepath.Join(root, "sub")
	if err := os.Mkdir(subdir, 0o700); err != nil {
		t.Fatalf("mkdir: %v", err)
	}
	if _, err := validateMediaPath(subdir, []string{resolvedRoot}); err == nil {
		t.Fatal("expected error for directory, got nil")
	}
}

func TestResolveMediaRootsRejectsRelativeEnv(t *testing.T) {
	t.Setenv("WHATSAPP_MEDIA_ROOTS", "relative/path")
	if _, err := resolveMediaRoots(); err == nil {
		t.Fatal("expected error for relative path in env, got nil")
	}
}

func TestResolveMediaRootsAcceptsEnvList(t *testing.T) {
	a := t.TempDir()
	b := t.TempDir()
	t.Setenv("WHATSAPP_MEDIA_ROOTS", a+string(os.PathListSeparator)+b)

	roots, err := resolveMediaRoots()
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(roots) != 2 {
		t.Fatalf("expected 2 roots, got %d", len(roots))
	}
}

func TestOutboundFileName(t *testing.T) {
	cases := []struct {
		name string
		in   string
		want string
	}{
		{
			name: "windows absolute path, the reported leak",
			in:   `C:\Users\someone\.local\share\whatsapp-mcp\outbox\brief.zip`,
			want: "brief.zip",
		},
		{
			name: "windows path with spaces and parentheses",
			in:   `C:\Users\someone\outbox\2026-08-24 pitch (v19).mp4`,
			want: "2026-08-24 pitch (v19).mp4",
		},
		{
			name: "posix absolute path",
			in:   "/home/someone/.local/share/whatsapp-mcp/outbox/brief.zip",
			want: "brief.zip",
		},
		{
			name: "posix filename preserves colon",
			in:   "/home/someone/outbox/draft:v2.pdf",
			want: "draft:v2.pdf",
		},
		{
			name: "posix filename resembling a drive prefix is preserved",
			in:   "/home/someone/outbox/C:notes.pdf",
			want: "C:notes.pdf",
		},
		{
			name: "posix filename preserves surrounding spaces",
			in:   "/home/someone/outbox/ draft v2.pdf ",
			want: " draft v2.pdf ",
		},
		{
			name: "mixed separators, as a hand-written path often is",
			in:   `C:/Users/someone\outbox/brief.zip`,
			want: "brief.zip",
		},
		{
			name: "bare name, already safe",
			in:   "brief.zip",
			want: "brief.zip",
		},
		{
			name: "bare posix filename preserves colon",
			in:   "draft:v2.pdf",
			want: "draft:v2.pdf",
		},
		{
			name: "drive-relative path with no separator at all",
			in:   `C:brief.zip`,
			want: "brief.zip",
		},
		{
			name: "trailing separator yields a neutral fallback, never empty",
			in:   `C:\Users\someone\outbox\`,
			want: "file",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := outboundFileName(tc.in)
			if got != tc.want {
				t.Fatalf("outboundFileName(%q) = %q, want %q", tc.in, got, tc.want)
			}
			// The real invariant: nothing that identifies the machine or the
			// user survives into the name, while valid filename characters stay intact.
			for _, leak := range []string{"Users", "home", "someone", `\`, "/"} {
				if strings.Contains(got, leak) {
					t.Fatalf("outboundFileName(%q) = %q, leaks %q", tc.in, got, leak)
				}
			}
		})
	}
}

func TestReadMediaFileRefusesDirectorySwappedForSymlink(t *testing.T) {
	root := resolvedTempDir(t)
	outside := resolvedTempDir(t)
	for _, dir := range []string{filepath.Join(root, "upload"), outside} {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, "a.jpg"), []byte(dir), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	roots := []string{root}
	resolved, err := validateMediaPath(filepath.Join(root, "upload", "a.jpg"), roots)
	if err != nil {
		t.Fatal(err)
	}
	if got, err := readMediaFile(resolved, roots); err != nil || string(got) != filepath.Join(root, "upload") {
		t.Fatalf("before the swap: %q, %v", got, err)
	}

	if err := os.RemoveAll(filepath.Join(root, "upload")); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, filepath.Join(root, "upload")); err != nil {
		t.Fatal(err)
	}
	if got, err := readMediaFile(resolved, roots); err == nil {
		t.Fatalf("read %q through a symlink that leaves the root", got)
	}
}

func TestReadMediaFileNeverLeavesTheRootWhileFilesAreSwapped(t *testing.T) {
	root, outside := resolvedTempDir(t), resolvedTempDir(t)
	secret := writeFile(t, outside, "secret", "secret")
	good := writeFile(t, root, "good", "good")
	target := filepath.Join(root, "a.jpg")
	stop, done := make(chan struct{}), make(chan struct{})
	go func() {
		defer close(done)
		next := filepath.Join(root, "next")
		for i := 0; ; i++ {
			select {
			case <-stop:
				return
			default:
			}
			if i%2 == 0 {
				_ = os.Link(good, next)
			} else {
				_ = os.Symlink(secret, next)
			}
			_ = os.Rename(next, target)
			_ = os.Remove(next)
		}
	}()
	reads := 0
	for deadline := time.Now().Add(2 * time.Second); time.Now().Before(deadline); {
		resolved, err := validateMediaPath(target, []string{root})
		if err != nil {
			continue
		}
		got, err := readMediaFile(resolved, []string{root})
		if string(got) == "secret" {
			t.Fatal("read a file outside the root")
		}
		if err == nil {
			reads++
		}
	}
	close(stop)
	<-done
	if reads == 0 {
		t.Fatal("the swapping never let a good read through, so this proved nothing")
	}
}

func TestReadMediaFileRefusesWhatIsNoLongerAnOrdinaryFile(t *testing.T) {
	root := resolvedTempDir(t)
	fifo, huge := filepath.Join(root, "fifo"), filepath.Join(root, "huge")
	if out, err := exec.Command("mkfifo", fifo).CombinedOutput(); err != nil {
		t.Skipf("mkfifo: %v %s", err, out)
	}
	if err := os.WriteFile(huge, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Truncate(huge, maxMediaBytes+1); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{fifo, huge} {
		if _, err := readMediaFile(path, []string{root}); err == nil {
			t.Errorf("%s was read", path)
		}
	}
}

func TestReadMediaFileSendsAFileOfExactly64MBAndRefusesALargerOne(t *testing.T) {
	root := resolvedTempDir(t)
	path := writeFile(t, root, "big", "")
	if err := os.Truncate(path, 64<<20); err != nil {
		t.Fatal(err)
	}
	if got, err := readMediaFile(path, []string{root}); err != nil || len(got) != 64<<20 {
		t.Fatalf("at the limit: %d bytes, %v", len(got), err)
	}
	if err := os.Truncate(path, 64<<20+1); err != nil {
		t.Fatal(err)
	}
	if _, err := readMediaFile(path, []string{root}); err == nil || !strings.Contains(err.Error(), "64 MB") {
		t.Fatalf("over the limit: %v", err)
	}
}

// A file can grow after its size was checked, so the bytes read are limited too.
func TestReadMediaRefusesWhatGrowsPastTheLimitInsteadOfCuttingItShort(t *testing.T) {
	grown := io.LimitReader(zeros{}, 64<<20+1)
	if got, err := readWithinLimit(grown); err == nil {
		t.Fatalf("accepted %d bytes", len(got))
	}
}

type zeros struct{}

func (zeros) Read(p []byte) (int, error) {
	clear(p)
	return len(p), nil
}

func resolvedTempDir(t *testing.T) string {
	t.Helper()
	dir, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	return dir
}

func FuzzAnalyzeOggOpus(f *testing.F) {
	page := func(segments []byte, body string) []byte {
		header := append([]byte("OggS"), make([]byte, 22)...)
		header = append(header, byte(len(segments)))
		return append(append(header, segments...), body...)
	}
	f.Add(page([]byte{255}, "short"))
	f.Add(page([]byte{24}, "OpusHead0123456789abcdef"))
	f.Add(page([]byte{20}, "OpusHead0123456789ab"))
	f.Fuzz(func(t *testing.T, data []byte) {
		duration, _, err := analyzeOggOpus(slices.Clip(data))
		if err == nil && (duration < 1 || duration > 300) {
			t.Fatalf("duration %d", duration)
		}
	})
}
