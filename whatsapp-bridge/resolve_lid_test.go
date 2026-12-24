package main

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types"
	waLog "go.mau.fi/whatsmeow/util/log"
)

func TestResolveLIDChat_NilClientFallsBackToLID(t *testing.T) {
	lid := types.JID{User: "184125298348272", Server: types.HiddenUserServer}

	// No alt hint and no client: must not panic, must return the LID unchanged.
	got := resolveLIDChat(nil, lid, types.EmptyJID, types.EmptyJID, false)
	if got != lid {
		t.Fatalf("expected unresolved LID %s, got %s", lid, got)
	}

	// A client whose store has no LID map behaves the same way.
	got = resolveLIDChat(&whatsmeow.Client{}, lid, types.EmptyJID, types.EmptyJID, false)
	if got != lid {
		t.Fatalf("expected unresolved LID %s with empty client, got %s", lid, got)
	}
}

// printedBy returns what run writes to stdout.
func printedBy(t *testing.T, run func()) string {
	t.Helper()
	readPipe, writePipe, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	oldStdout := os.Stdout
	os.Stdout = writePipe
	t.Cleanup(func() { os.Stdout = oldStdout })
	run()
	os.Stdout = oldStdout
	_ = writePipe.Close()
	printed, err := io.ReadAll(readPipe)
	if err != nil {
		t.Fatal(err)
	}
	return string(printed)
}

func TestResolvingARecipientLogsNeitherNumberNorLID(t *testing.T) {
	pn := types.NewJID("15550100123", types.DefaultUserServer)
	lid := types.NewJID("184125298348272", types.HiddenUserServer)
	client := newTestClient(&mockLIDStore{lidByPN: map[types.JID]types.JID{pn: lid}})

	printed := printedBy(t, func() {
		if got, err := resolveRecipientJID(context.Background(), client, pn.User); err != nil || got != lid {
			t.Errorf("resolved to %s: %v", got, err)
		}
	})

	if printed == "" || strings.Contains(printed, pn.User) || strings.Contains(printed, lid.User) {
		t.Fatalf("the log should say it resolved, and name nobody: %q", printed)
	}
}

func TestSendingLogsNoRecipient(t *testing.T) {
	const token = "supersecrettoken1234567890abcdef"
	original := sendOutbound
	sendOutbound = func(_ *whatsmeow.Client, _ *MessageStore, recipient, _, _, _, _, _, _ string, _, _ []string) (bool, string, string) {
		return true, "Message sent to " + recipient, "ID1"
	}
	t.Cleanup(func() { sendOutbound = original })
	handler := newRESTMux(newTestClient(&mockLIDStore{}), newTestMessageStore(t), 8080, token, nil)
	req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:8080/api/send",
		strings.NewReader(`{"recipient":"15550100123","message":"hi"}`))
	req.Header.Set("Authorization", "Bearer "+token)
	group := types.NewJID("120000000000000001", types.GroupServer)

	unreachable := newGroupMemberCache()
	unreachable.fetch = func(context.Context, *whatsmeow.Client, types.JID) ([]types.JID, error) {
		return nil, errors.New("not connected")
	}

	printed := printedBy(t, func() {
		handler.ServeHTTP(httptest.NewRecorder(), req)
		recordGroupSnapshot(newTestClient(&mockLIDStore{}), newTestMessageStore(t), unreachable, "ID1", group,
			waLog.Stdout("Receipts", "WARN", false))
	})

	if !strings.Contains(printed, "← /api/send success=true") || !strings.Contains(printed, "group's members") {
		t.Fatalf("both should be logged: %q", printed)
	}
	if strings.Contains(printed, "15550100123") || strings.Contains(printed, group.User) {
		t.Fatalf("the log names a recipient: %q", printed)
	}
}
