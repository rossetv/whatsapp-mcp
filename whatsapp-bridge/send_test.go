package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
)

const sendToken = "test-token"

type sentFile struct{ mediaPath, sha256 string }

// fakeSend stands in for the connected client and records what the handler asked it to send.
func fakeSend(t *testing.T, delay time.Duration) *[]sentFile {
	t.Helper()
	var sent []sentFile
	original := sendOutbound
	sendOutbound = func(_ *whatsmeow.Client, _ *MessageStore, _, _, mediaPath, sum, _, _, _ string, _, _ []string) (bool, string, string) {
		time.Sleep(delay)
		sent = append(sent, sentFile{mediaPath, sum})
		return true, "sent", "id"
	}
	t.Cleanup(func() { sendOutbound = original })
	return &sent
}

func sendRequest(t *testing.T, url string, body SendMessageRequest) *http.Request {
	t.Helper()
	encoded, err := json.Marshal(body)
	if err != nil {
		t.Fatal(err)
	}
	req, err := http.NewRequest(http.MethodPost, url, strings.NewReader(string(encoded)))
	if err != nil {
		t.Fatal(err)
	}
	req.Host = "127.0.0.1:8080"
	req.Header.Set("Authorization", "Bearer "+sendToken)
	return req
}

func postSend(t *testing.T, roots []string, body SendMessageRequest) (int, SendMessageResponse) {
	t.Helper()
	handler := newRESTMux(newTestClient(&mockLIDStore{}), newTestMessageStore(t), 8080, sendToken, roots)
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, sendRequest(t, "http://127.0.0.1:8080/api/send", body))
	var resp SendMessageResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatalf("status %d, body %q: %v", rec.Code, rec.Body.String(), err)
	}
	return rec.Code, resp
}

func TestSendRefusalSaysNothingAboutTheDisk(t *testing.T) {
	root, outside := resolvedTempDir(t), resolvedTempDir(t)
	elsewhere := writeFile(t, outside, "elsewhere.pdf", "x")
	link := filepath.Join(root, "link.pdf")
	if err := os.Symlink(elsewhere, link); err != nil {
		t.Fatal(err)
	}
	sent := fakeSend(t, 0)
	for name, path := range map[string]string{
		"missing":      filepath.Join(root, "missing.pdf"),
		"outside":      elsewhere,
		"leaving link": link,
		"a folder":     root,
		"under a file": filepath.Join(elsewhere, "below"),
	} {
		status, resp := postSend(t, []string{root}, SendMessageRequest{Recipient: "1", MediaPath: path})
		if status != http.StatusForbidden || resp.Success || resp.Message != mediaNowhere {
			t.Errorf("%s: %d %q", name, status, resp.Message)
		}
	}
	if len(*sent) != 0 {
		t.Errorf("sent %v", *sent)
	}
}

func TestSendKeepsTheNameThatWasAskedFor(t *testing.T) {
	root := resolvedTempDir(t)
	target := writeFile(t, root, "other.bin", "x")
	link := filepath.Join(root, "report.pdf")
	if err := os.Symlink(target, link); err != nil {
		t.Fatal(err)
	}
	sent := fakeSend(t, 0)
	postSend(t, []string{root}, SendMessageRequest{Recipient: "1", MediaPath: link, SHA256: strings.Repeat("aB", 32)})
	if want := (sentFile{link, strings.Repeat("aB", 32)}); len(*sent) != 1 || (*sent)[0] != want {
		t.Fatalf("sent %v, want %v", *sent, want)
	}
}

func TestSendRefusesASHA256ItCannotCheck(t *testing.T) {
	root := resolvedTempDir(t)
	file := writeFile(t, root, "a.pdf", "x")
	sent := fakeSend(t, 0)
	for name, req := range map[string]SendMessageRequest{
		"no file":   {Recipient: "1", Message: "hi", SHA256: strings.Repeat("a", 64)},
		"too short": {Recipient: "1", MediaPath: file, SHA256: "abcd"},
		"not hex":   {Recipient: "1", MediaPath: file, SHA256: strings.Repeat("g", 64)},
	} {
		if status, resp := postSend(t, []string{root}, req); status != http.StatusBadRequest || resp.Success {
			t.Errorf("%s: %d %q", name, status, resp.Message)
		}
	}
	if len(*sent) != 0 {
		t.Errorf("sent %v", *sent)
	}
}

func TestSendAnswersAfterTheServersWriteTimeout(t *testing.T) {
	fakeSend(t, 300*time.Millisecond)
	server := httptest.NewUnstartedServer(newRESTMux(newTestClient(&mockLIDStore{}), newTestMessageStore(t), 8080, sendToken, nil))
	server.Config.WriteTimeout = 100 * time.Millisecond
	server.Start()
	defer server.Close()

	resp, err := server.Client().Do(sendRequest(t, server.URL+"/api/send", SendMessageRequest{Recipient: "1", Message: "hi"}))
	if err != nil {
		t.Fatalf("no answer to a slow send: %v", err)
	}
	_ = resp.Body.Close()
}

func TestSendThatNeverStartedSaysNothingWasSent(t *testing.T) {
	ok, message, _ := sendWhatsAppMessage(newTestClient(&mockLIDStore{}), nil, "1", "hi", "", "", "", "", "", nil, nil)
	if ok || !strings.HasSuffix(message, "Nothing was sent.") {
		t.Fatalf("%v %q", ok, message)
	}
}

func TestSendErrorSaysWhetherTheMessageMayHaveGone(t *testing.T) {
	maybe := "It may have been sent. Do not send it again. Look in list_messages, and ask the user if it is not there."
	for _, err := range []error{whatsmeow.ErrMessageTimedOut, errors.New("connection lost")} {
		if got := sendErrorMessage(err); !strings.Contains(got, err.Error()) || !strings.HasSuffix(got, maybe) {
			t.Errorf("%v: %q", err, got)
		}
	}
	for _, err := range []error{
		fmt.Errorf("%w %d", whatsmeow.ErrServerReturnedError, 479),
		fmt.Errorf("%w: no LID found", whatsmeow.ErrRecipientNotOnWhatsApp),
		whatsmeow.ErrNotLoggedIn,
		whatsmeow.ErrRecipientADJID,
		fmt.Errorf("%w example", whatsmeow.ErrUnknownServer),
	} {
		if got := sendErrorMessage(err); strings.Contains(got, maybe) || !strings.HasSuffix(got, "Nothing was sent.") {
			t.Errorf("%v: %q", err, got)
		}
	}
}

func TestReadOutboundMedia(t *testing.T) {
	root := resolvedTempDir(t)
	file := writeFile(t, root, "a.pdf", "content")
	sum := sha256.Sum256([]byte("content"))
	right := hex.EncodeToString(sum[:])
	for _, want := range []string{"", right, strings.ToUpper(right)} {
		if data, refusal := readOutboundMedia(file, []string{root}, want); refusal != "" || string(data) != "content" {
			t.Errorf("sha256 %q: %q %q", want, data, refusal)
		}
	}
	mismatch := "The file is not the one that was uploaded: its SHA-256 is different. Nothing was sent. Do not send it without its sha256: make a new link and upload it again."
	if data, refusal := readOutboundMedia(file, []string{root}, strings.Repeat("0", 64)); data != nil || refusal != mismatch {
		t.Errorf("another file: %q %q", data, refusal)
	}

	huge := writeFile(t, root, "huge", "")
	if err := os.Truncate(huge, maxMediaBytes+1); err != nil {
		t.Fatal(err)
	}
	if _, refusal := readOutboundMedia(huge, []string{root}, ""); !strings.Contains(refusal, "64 MB") {
		t.Errorf("too large: %q", refusal)
	}

	if os.Geteuid() != 0 {
		if err := os.Chmod(file, 0); err != nil {
			t.Fatal(err)
		}
		if _, refusal := readOutboundMedia(file, []string{root}, ""); refusal != mediaNowhere {
			t.Errorf("unreadable: %q", refusal)
		}
	}
}

func mediaServerError() error {
	return fmt.Errorf("failed to execute request: %w", &url.Error{
		Op: "Post", URL: "https://media.example.invalid/x?auth=stand-in", Err: errors.New("connection reset"),
	})
}

func TestMediaServerErrorKeepsItsAddressToItself(t *testing.T) {
	if got := withoutURL(mediaServerError()).Error(); got != "connection reset" {
		t.Errorf("got %q", got)
	}
	other := errors.New("upload failed with status code 500")
	if got := withoutURL(other); got != other {
		t.Errorf("got %v", got)
	}
}

func TestSendRefusesACaptionOnAnAudioFile(t *testing.T) {
	const refusal = "An audio file cannot carry a caption: send the text on its own. Nothing was sent."
	send := func(text, path string) (bool, string) {
		ok, message, _ := sendWhatsAppMessage(newTestClient(&mockLIDStore{}), nil, "1", text, path, "", "", "", "", nil, nil)
		return ok, message
	}
	for _, path := range []string{"/a.ogg", "/a.OGG"} {
		if ok, message := send("hi", path); ok || message != refusal {
			t.Errorf("%s: %v %q", path, ok, message)
		}
	}
	for name, request := range map[string][2]string{"audio alone": {"", "/a.ogg"}, "captioned picture": {"hi", "/a.jpg"}} {
		if _, message := send(request[0], request[1]); message == refusal {
			t.Errorf("%s was refused", name)
		}
	}
}
