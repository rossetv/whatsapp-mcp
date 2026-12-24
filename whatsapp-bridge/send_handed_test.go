package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"go.mau.fi/whatsmeow/store"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types"
)

func useSendFiles(t *testing.T, dir string) {
	t.Helper()
	original := sendFilesDir
	sendFilesDir = dir
	t.Cleanup(func() { sendFilesDir = original })
}

func fakeDeliver(t *testing.T, status string) *[]*outboundFile {
	t.Helper()
	var delivered []*outboundFile
	original := deliverHanded
	deliverHanded = func(_ *whatsmeow.Client, _ *MessageStore, _, _ string, file *outboundFile, _, _, _ string, _ []string) (string, string, string) {
		delivered = append(delivered, file)
		return status, "answer", "id"
	}
	t.Cleanup(func() { deliverHanded = original })
	return &delivered
}

func postJSON(t *testing.T, client *whatsmeow.Client, path, token string, body, answer any) int {
	t.Helper()
	encoded, err := json.Marshal(body)
	if err != nil {
		t.Fatal(err)
	}
	handler := newRESTMux(client, newTestMessageStore(t), 8080, sendToken, nil)
	req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:8080"+path, strings.NewReader(string(encoded)))
	req.Header.Set("Authorization", "Bearer "+token)
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	_ = json.Unmarshal(rec.Body.Bytes(), answer)
	return rec.Code
}

func hashOf(s string) string {
	sum := sha256.Sum256([]byte(s))
	return hex.EncodeToString(sum[:])
}

// waitingFile returns a request for a file that waits in a folder of its own.
func waitingFile(t *testing.T, name string) SendHandedRequest {
	t.Helper()
	dir := resolvedTempDir(t)
	useSendFiles(t, dir)
	writeFile(t, dir, "stored", "content")
	return SendHandedRequest{Recipient: "15550100@s.whatsapp.net", Path: "stored", FileName: name, SHA256: hashOf("content")}
}

func TestOrdinarySendRefusesTheWaitingFolder(t *testing.T) {
	root := resolvedTempDir(t)
	waiting := filepath.Join(root, "waiting")
	if err := os.Mkdir(waiting, 0o700); err != nil {
		t.Fatal(err)
	}
	file := writeFile(t, waiting, "a.pdf", "x")
	link := filepath.Join(root, "link.pdf")
	if err := os.Symlink(file, link); err != nil {
		t.Fatal(err)
	}
	useSendFiles(t, waiting)
	sent := fakeSend(t, 0)
	for _, path := range []string{file, link} {
		status, resp := postSend(t, []string{root}, SendMessageRequest{Recipient: "1", MediaPath: path})
		if status != http.StatusForbidden || resp.Success {
			t.Errorf("%s: %d %q", path, status, resp.Message)
		}
	}
	// A root inside the folder opens nothing either.
	if status, _ := postSend(t, []string{waiting}, SendMessageRequest{Recipient: "1", MediaPath: file}); status != http.StatusForbidden {
		t.Errorf("root in the folder: %d", status)
	}
	other := writeFile(t, root, "b.pdf", "y")
	if status, resp := postSend(t, []string{root}, SendMessageRequest{Recipient: "1", MediaPath: other}); status != http.StatusOK {
		t.Errorf("a file beside the folder: %d %q", status, resp.Message)
	}
	if len(*sent) != 1 {
		t.Errorf("sent %v", *sent)
	}
}

func TestALinkSwappedInAfterTheCheckDoesNotReachTheWaitingFolder(t *testing.T) {
	root := resolvedTempDir(t)
	waiting := filepath.Join(root, "waiting")
	if err := os.Mkdir(waiting, 0o700); err != nil {
		t.Fatal(err)
	}
	writeFile(t, waiting, "a.pdf", "x")
	useSendFiles(t, waiting)
	// What a checked path looks like once a step of it has become a link.
	for link, path := range map[string]string{"dir": "dir/a.pdf", "a.pdf": "a.pdf"} {
		target := "waiting"
		if link == "a.pdf" {
			target = "waiting/a.pdf"
		}
		if err := os.Symlink(target, filepath.Join(root, link)); err != nil {
			t.Fatal(err)
		}
		if data, err := readMediaFile(filepath.Join(root, path), []string{root}); err == nil {
			t.Errorf("%s: read %q", path, data)
		}
	}
}

func TestSendHandedSendsTheAgreedBytesUnderTheAgreedName(t *testing.T) {
	req := waitingFile(t, "Warranty.pdf")
	delivered := fakeDeliver(t, statusSent)
	var resp SendHandedResponse
	code := postJSON(t, newTestClient(&mockLIDStore{}), "/api/send-handed", sendToken, req, &resp)
	if code != http.StatusOK || resp.Status != statusSent || resp.MessageID != "id" {
		t.Fatalf("%d %+v", code, resp)
	}
	if got := (*delivered)[0]; got.name != "Warranty.pdf" || string(got.data) != "content" {
		t.Errorf("delivered %q %q", got.name, got.data)
	}
}

func TestSendHandedPassesOnAnUnclearSend(t *testing.T) {
	req := waitingFile(t, "a.pdf")
	fakeDeliver(t, statusUnclear)
	var resp SendHandedResponse
	postJSON(t, newTestClient(&mockLIDStore{}), "/api/send-handed", sendToken, req, &resp)
	if resp.Status != statusUnclear {
		t.Errorf("%+v", resp)
	}
}

func TestSendHandedKeepsTheCaptionOfAVoiceNote(t *testing.T) {
	for caption, want := range map[string]string{"": "audio", "hello": "document"} {
		req := waitingFile(t, "note.ogg")
		req.Caption = caption
		delivered := fakeDeliver(t, statusSent)
		var resp SendHandedResponse
		postJSON(t, newTestClient(&mockLIDStore{}), "/api/send-handed", sendToken, req, &resp)
		if _, _, got := (*delivered)[0].kind(); got != want {
			t.Errorf("caption %q: sent as %s", caption, got)
		}
	}
}

func TestSendHandedRefuses(t *testing.T) {
	outside := writeFile(t, resolvedTempDir(t), "outside", "content")
	good := waitingFile(t, "a.pdf")
	if err := os.Symlink(outside, filepath.Join(sendFilesDir, "leaving")); err != nil {
		t.Fatal(err)
	}
	delivered := fakeDeliver(t, statusSent)
	for name, change := range map[string]func(*SendHandedRequest){
		"wrong sha256":   func(r *SendHandedRequest) { r.SHA256 = hashOf("other") },
		"no sha256":      func(r *SendHandedRequest) { r.SHA256 = "" },
		"outside":        func(r *SendHandedRequest) { r.Path = outside },
		"leaving link":   func(r *SendHandedRequest) { r.Path = "leaving" },
		"dots":           func(r *SendHandedRequest) { r.Path = "../" + filepath.Base(filepath.Dir(outside)) + "/outside" },
		"a path as name": func(r *SendHandedRequest) { r.FileName = "../a.pdf" },
		"status":         func(r *SendHandedRequest) { r.Recipient = "status@broadcast" },
		"broadcast list": func(r *SendHandedRequest) { r.Recipient = "123@broadcast" },
		"newsletter":     func(r *SendHandedRequest) { r.Recipient = "123@newsletter" },
		"bare number":    func(r *SendHandedRequest) { r.Recipient = "15550100" },
		"one device":     func(r *SendHandedRequest) { r.Recipient = "15550100:3@s.whatsapp.net" },
		"a plus":         func(r *SendHandedRequest) { r.Recipient = "+15550100@s.whatsapp.net" },
	} {
		req := good
		change(&req)
		var resp SendHandedResponse
		code := postJSON(t, newTestClient(&mockLIDStore{}), "/api/send-handed", sendToken, req, &resp)
		if code == http.StatusOK || resp.Status != statusNotSent {
			t.Errorf("%s: %d %+v", name, code, resp)
		}
	}
	var resp SendHandedResponse
	if code := postJSON(t, newTestClient(&mockLIDStore{}), "/api/send-handed", "wrong", good, &resp); code != http.StatusUnauthorized {
		t.Errorf("wrong token: %d", code)
	}
	useSendFiles(t, "")
	postJSON(t, newTestClient(&mockLIDStore{}), "/api/send-handed", sendToken, good, &resp)
	if resp.Status != statusNotSent {
		t.Errorf("feature off: %+v", resp)
	}
	if len(*delivered) != 0 {
		t.Errorf("delivered %d", len(*delivered))
	}
}

func TestSendHandedCallsOnlyAKnownRefusalNotSent(t *testing.T) {
	for err, want := range map[error]string{
		whatsmeow.ErrMessageTimedOut:     statusUnclear,
		context.DeadlineExceeded:         statusUnclear,
		whatsmeow.ErrServerReturnedError: statusNotSent,
	} {
		if got := sendErrorStatus(err); got != want {
			t.Errorf("%v: %s", err, got)
		}
	}
}

func TestRecipientDescribesGroupsAndPeople(t *testing.T) {
	originalGroup, originalOn := groupInfoOf, isOnWhatsApp
	t.Cleanup(func() { groupInfoOf, isOnWhatsApp = originalGroup, originalOn })
	groupInfoOf = func(context.Context, *whatsmeow.Client, types.JID) (*types.GroupInfo, error) {
		return &types.GroupInfo{GroupName: types.GroupName{Name: "X"}}, nil
	}
	isOnWhatsApp = func(_ context.Context, _ *whatsmeow.Client, phones []string) ([]types.IsOnWhatsAppResponse, error) {
		return []types.IsOnWhatsAppResponse{{IsIn: phones[0] == "+15550100"}}, nil
	}
	client := newTestClient(&mockLIDStore{pnByLID: map[types.JID]types.JID{
		types.NewJID("900", types.HiddenUserServer): types.NewJID("15550100", types.DefaultUserServer),
	}})
	for jid, want := range map[string]string{
		"15550100@s.whatsapp.net": `{"success":true,"kind":"person","phone_jid":"15550100@s.whatsapp.net","on_whatsapp":true}`,
		"15550199@s.whatsapp.net": `{"success":true,"kind":"person","phone_jid":"15550199@s.whatsapp.net","on_whatsapp":false}`,
		"900@lid":                 `{"success":true,"kind":"person","phone_jid":"15550100@s.whatsapp.net"}`,
		"901@lid":                 `{"success":true,"kind":"person"}`,
	} {
		var resp RecipientResponse
		postJSON(t, client, "/api/recipient", sendToken, RecipientRequest{JID: jid}, &resp)
		if got, _ := json.Marshal(resp); string(got) != want {
			t.Errorf("%s: %s", jid, got)
		}
	}
}

type savedContacts struct {
	store.NoopStore
	names map[types.JID]types.ContactInfo
}

func (s *savedContacts) GetContact(_ context.Context, id types.JID) (types.ContactInfo, error) {
	return s.names[id], s.Error
}

func TestRecipientCountsWhoInAGroupIsNotInTheAddressBook(t *testing.T) {
	original := groupInfoOf
	t.Cleanup(func() { groupInfoOf = original })
	phone := func(n string) types.JID { return types.NewJID(n, types.DefaultUserServer) }
	lid := func(n string) types.JID { return types.NewJID(n, types.HiddenUserServer) }
	self := types.GroupParticipant{JID: lid("1"), PhoneNumber: phone("15550001")}
	people := []types.GroupParticipant{
		{JID: phone("15550002")},                        // saved under the number
		{JID: lid("3")},                                 // hidden, number known to the store, saved under the number
		{JID: lid("4"), PhoneNumber: phone("15550004")}, // saved under the lid
		{JID: phone("15550005")},                        // only names chosen by others
		{JID: lid("6")},                                 // number not known, though saved under the lid
	}
	contacts := &savedContacts{names: map[types.JID]types.ContactInfo{
		phone("15550002"): {FullName: "A"},
		phone("15550003"): {FullName: "B"},
		lid("4"):          {FullName: "C"},
		phone("15550005"): {PushName: "Mum", BusinessName: "Mum", FirstName: "Mum"},
		lid("6"):          {FullName: "D"},
	}}
	client := newTestClientWithSelf(&mockLIDStore{pnByLID: map[types.JID]types.JID{lid("3"): phone("15550003")}}, phone("15550001"))
	client.Store.Contacts = contacts
	ask := func(members []types.GroupParticipant) RecipientResponse {
		groupInfoOf = func(context.Context, *whatsmeow.Client, types.JID) (*types.GroupInfo, error) {
			return &types.GroupInfo{Participants: members}, nil
		}
		var resp RecipientResponse
		postJSON(t, client, "/api/recipient", sendToken, RecipientRequest{JID: "123-456@g.us"}, &resp)
		return resp
	}

	listed := ask(append([]types.GroupParticipant{self}, people...))
	if listed.Participants != 6 || listed.NotInContacts == nil || *listed.NotInContacts != 2 {
		t.Fatalf("with the user listed: %+v", listed)
	}
	if left := ask(people); left.Participants != 6 || *left.NotInContacts != 2 {
		t.Errorf("with the user left out: %+v", left)
	}
	reversed := slices.Clone(append([]types.GroupParticipant{self}, people...))
	slices.Reverse(reversed)
	if again := ask(reversed); again.PeopleDigest == "" || again.PeopleDigest != listed.PeopleDigest {
		t.Errorf("the order changed the digest")
	}
	swapped := append([]types.GroupParticipant{self, {JID: phone("15550009")}}, people[1:]...)
	if ask(swapped).PeopleDigest == listed.PeopleDigest {
		t.Errorf("somebody swapped left the digest the same")
	}
	contacts.Error = errors.New("locked")
	if broken := ask(people); broken.NotInContacts != nil || broken.PeopleDigest == "" {
		t.Errorf("with contacts unreadable: %+v", broken)
	}
}
