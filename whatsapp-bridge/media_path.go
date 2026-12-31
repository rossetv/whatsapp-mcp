package main

// Outbound media-path confinement.
//
// Today /api/send accepts any absolute path in media_path and the bridge
// happily reads it via os.ReadFile. That makes the bridge a generic
// arbitrary-file-read primitive for any local caller (after auth) — and
// for prompt-injection attacks that reach an MCP-driven agent — because
// the file is then sent out as a WhatsApp document to an attacker-chosen
// recipient.
//
// We confine media_path to a configurable allow-list of root directories.
// Default: ~/.local/share/whatsapp-mcp/outbox (created on first use).
// Override: colon-separated absolute paths in WHATSAPP_MEDIA_ROOTS.
//
// Symlinks are resolved before the prefix check, so dropping a symlink
// inside outbox/ that points at /etc/passwd does not bypass the guard.

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"syscall"
)

// defaultOutboxSubpath is appended to the user's home directory when no
// override is configured. ~/.local/share is the XDG default for
// user-specific data files; using a project subdirectory keeps the bridge
// out of the way of unrelated tools.
const defaultOutboxSubpath = ".local/share/whatsapp-mcp/outbox"

// maxMediaBytes bounds what one send holds in memory; a sparse file can claim any size.
const maxMediaBytes = 64 << 20

var errMediaTooLarge = fmt.Errorf("media file is larger than the %d MB limit for sending", maxMediaBytes>>20)

// mediaNowhere is the one answer for every refusal that depends on the disk, so it cannot tell which paths exist.
const mediaNowhere = "media_path is missing or outside the configured media roots"

const mediaNotTheUpload = "The file is not the one that was uploaded: its SHA-256 is different. Nothing was sent. Do not send it without its sha256: make a new link and upload it again."

// readOutboundMedia returns the bytes to send for the path that was asked for, or why nothing is sent.
func readOutboundMedia(mediaPath string, allowedRoots []string, wantSHA256 string) ([]byte, string) {
	var data []byte
	resolved, err := validateMediaPath(mediaPath, allowedRoots)
	if err == nil {
		data, err = readMediaFile(resolved, allowedRoots)
	}
	if errors.Is(err, errMediaTooLarge) {
		return nil, fmt.Sprintf("Error reading media file: %v", err)
	}
	if err != nil {
		logMediaRefusal(err)
		return nil, mediaNowhere
	}
	if sum := sha256.Sum256(data); wantSHA256 != "" && !strings.EqualFold(hex.EncodeToString(sum[:]), wantSHA256) {
		return nil, mediaNotTheUpload
	}
	return data, ""
}

func logMediaRefusal(err error) {
	fmt.Printf("media_path refused: %q\n", withoutPath(err).Error())
}

func validSHA256(s string) bool {
	sum, err := hex.DecodeString(s)
	return err == nil && len(sum) == sha256.Size
}

// withoutURL drops the address from a failed request to WhatsApp's media servers: it is signed.
func withoutURL(err error) error {
	var urlErr *url.Error
	if errors.As(err, &urlErr) {
		return urlErr.Err
	}
	return err
}

// withoutPath takes a file's path out of a file error: it can hold a number or a file's name.
func withoutPath(err error) error {
	var pathErr *os.PathError
	if errors.As(err, &pathErr) {
		return fmt.Errorf("%s: %w", pathErr.Op, pathErr.Err)
	}
	var linkErr *os.LinkError
	if errors.As(err, &linkErr) {
		return fmt.Errorf("%s: %w", linkErr.Op, linkErr.Err)
	}
	return err
}

// resolveMediaRoots returns the list of allowed absolute root directories
// for outbound media. Roots are resolved via filepath.EvalSymlinks where
// possible so a later prefix check is meaningful even if the user pointed
// the env var at a symlinked location.
func resolveMediaRoots() ([]string, error) {
	if env := strings.TrimSpace(os.Getenv("WHATSAPP_MEDIA_ROOTS")); env != "" {
		var roots []string
		for _, raw := range strings.Split(env, string(os.PathListSeparator)) {
			raw = strings.TrimSpace(raw)
			if raw == "" {
				continue
			}
			if !filepath.IsAbs(raw) {
				return nil, fmt.Errorf("WHATSAPP_MEDIA_ROOTS entries must be absolute paths, got %q", raw)
			}
			resolved, err := canonicalizePath(raw)
			if err != nil {
				return nil, fmt.Errorf("resolve %q: %w", raw, err)
			}
			roots = append(roots, resolved)
		}
		if len(roots) == 0 {
			return nil, errors.New("WHATSAPP_MEDIA_ROOTS is set but contains no valid entries")
		}
		return roots, nil
	}

	home, err := os.UserHomeDir()
	if err != nil {
		return nil, fmt.Errorf("determine home directory: %w", err)
	}
	def := filepath.Join(home, defaultOutboxSubpath)
	if mkErr := os.MkdirAll(def, 0o700); mkErr != nil {
		return nil, fmt.Errorf("create default outbox %q: %w", def, mkErr)
	}
	resolved, err := canonicalizePath(def)
	if err != nil {
		return nil, fmt.Errorf("resolve default outbox: %w", err)
	}
	return []string{resolved}, nil
}

// canonicalizePath returns an absolute, symlink-resolved path. EvalSymlinks
// requires the path to exist; for newly-created paths the caller must
// ensure existence first (see resolveMediaRoots).
func canonicalizePath(p string) (string, error) {
	abs, err := filepath.Abs(p)
	if err != nil {
		return "", err
	}
	resolved, err := filepath.EvalSymlinks(abs)
	if err != nil {
		// Path doesn't exist yet (or is unreadable). Fall back to Abs;
		// validateMediaPath will run EvalSymlinks again at request time
		// when the file is expected to exist.
		return abs, nil
	}
	return resolved, nil
}

// validateMediaPath checks whether mediaPath points at a regular file
// inside one of the allowed roots. Returns the canonical path on success
// so callers read from the resolved file (defends against TOCTOU between
// validation and ReadFile in degenerate cases).
func validateMediaPath(mediaPath string, allowedRoots []string) (string, error) {
	if mediaPath == "" {
		return "", errors.New("media_path is empty")
	}
	if !filepath.IsAbs(mediaPath) {
		return "", errors.New("media_path must be absolute")
	}

	resolved, err := filepath.EvalSymlinks(mediaPath)
	if err != nil {
		return "", fmt.Errorf("resolve media_path: %w", err)
	}

	info, err := os.Stat(resolved)
	if err != nil {
		return "", fmt.Errorf("stat media_path: %w", err)
	}
	if !info.Mode().IsRegular() {
		return "", errors.New("media_path is not a regular file")
	}
	waiting, err := inSendFiles(resolved)
	if err != nil {
		return "", fmt.Errorf("check media_path against WHATSAPP_SEND_FILES: %w", err)
	}
	if waiting {
		return "", errors.New("media_path is in the folder of files waiting for a yes")
	}

	for _, root := range allowedRoots {
		if pathHasPrefix(resolved, root) {
			return resolved, nil
		}
	}
	return "", errors.New("media_path is outside the configured media roots; " +
		"set WHATSAPP_MEDIA_ROOTS to allow additional directories")
}

// readMediaFile reads a path that validateMediaPath returned. Whoever may write
// inside a root could swap the file or a directory after that check, so it is
// opened through its root, which refuses any step that leaves it, and what was
// opened is checked again. O_NONBLOCK: opening a FIFO would otherwise hang.
func readMediaFile(resolved string, allowedRoots []string) ([]byte, error) {
	for _, root := range allowedRoots {
		if !pathHasPrefix(resolved, root) {
			continue
		}
		rel, err := filepath.Rel(root, resolved)
		if err != nil {
			return nil, err
		}
		dir, err := os.OpenRoot(root)
		if err != nil {
			return nil, err
		}
		defer func() { _ = dir.Close() }()
		var file *os.File
		if sendFilesDir == "" {
			file, err = dir.OpenFile(rel, os.O_RDONLY|syscall.O_NONBLOCK, 0)
		} else {
			file, err = openOutsideSendFiles(dir, rel)
		}
		if err != nil {
			return nil, err
		}
		defer func() { _ = file.Close() }()
		return readOpened(file)
	}
	return nil, errors.New("media file is outside the configured media roots")
}

func readOpened(file *os.File) ([]byte, error) {
	info, err := file.Stat()
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() {
		return nil, errors.New("media file is not a regular file")
	}
	if info.Size() > maxMediaBytes {
		return nil, errMediaTooLarge
	}
	return readWithinLimit(file)
}

// readWithinLimit reads one byte past the limit, so a file that grew is refused, not cut short.
func readWithinLimit(r io.Reader) ([]byte, error) {
	data, err := io.ReadAll(io.LimitReader(r, maxMediaBytes+1))
	if err != nil {
		return nil, err
	}
	if len(data) > maxMediaBytes {
		return nil, errMediaTooLarge
	}
	return data, nil
}

// pathHasPrefix returns true when child is the same path as parent, or a
// strict descendant. Plain string-prefix matching is unsafe ("/foo/bar"
// would match "/foo/barbaz"), so we require either exact match or an
// explicit separator after parent.
func pathHasPrefix(child, parent string) bool {
	if child == parent {
		return true
	}
	if !strings.HasPrefix(child, parent) {
		return false
	}
	rest := child[len(parent):]
	return strings.HasPrefix(rest, string(os.PathSeparator))
}

// outboundFileName returns the name a RECIPIENT should see for an outbound
// document, given a local media path.
//
// This is not cosmetic. The document filename travels to the recipient inside
// the message, so every character of the path we put here is published. The
// previous code took everything after the last forward slash:
//
//	mediaPath[strings.LastIndex(mediaPath, "/")+1:]
//
// On Windows that leaks the entire absolute path: with backslash separators
// LastIndex for "/" returns -1, the slice starts at 0, and the recipient sees
// something like
// C:\Users\<name>\.local\share\whatsapp-mcp\outbox\file.zip -- username and
// home layout included.
//
// filepath.Base alone is not enough either: it only honours the separator of
// the platform it runs on, so a Windows-style path handled by a Linux or macOS
// build would still come through whole. We split on BOTH separators regardless
// of GOOS, which is what a filename crossing machines requires.
//
// If the path ends in a separator, or is otherwise nameless, we fall back to a
// neutral constant rather than sending an empty filename.
func outboundFileName(mediaPath string) string {
	name := mediaPath
	if i := strings.LastIndexAny(name, `/\`); i >= 0 {
		name = name[i+1:]
	}
	// Drop a Windows drive prefix such as "C:" left behind by a bare
	// "C:file.zip" style path, which has no separator at all. Do not strip
	// arbitrary colons: names such as "draft:v2.pdf" are valid on POSIX.
	if len(mediaPath) >= 2 && mediaPath[1] == ':' &&
		((mediaPath[0] >= 'A' && mediaPath[0] <= 'Z') || (mediaPath[0] >= 'a' && mediaPath[0] <= 'z')) &&
		len(name) >= 2 && name[1] == ':' &&
		((name[0] >= 'A' && name[0] <= 'Z') || (name[0] >= 'a' && name[0] <= 'z')) {
		name = name[2:]
	}
	if name == "" {
		return "file"
	}
	return name
}
