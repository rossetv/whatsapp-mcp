package main

import (
	"context"
	"io"
	"os"
	"strings"
	"testing"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types"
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

func TestResolvingARecipientLogsNeitherNumberNorLID(t *testing.T) {
	pn := types.NewJID("15550100123", types.DefaultUserServer)
	lid := types.NewJID("184125298348272", types.HiddenUserServer)
	readPipe, writePipe, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	oldStdout := os.Stdout
	os.Stdout = writePipe
	t.Cleanup(func() { os.Stdout = oldStdout })

	got, err := resolveRecipientJID(context.Background(), newTestClient(&mockLIDStore{lidByPN: map[types.JID]types.JID{pn: lid}}), pn.User)

	os.Stdout = oldStdout
	_ = writePipe.Close()
	printed, readErr := io.ReadAll(readPipe)
	if err != nil || readErr != nil || got != lid {
		t.Fatalf("resolved to %s: %v, %v", got, err, readErr)
	}
	if len(printed) == 0 || strings.Contains(string(printed), pn.User) || strings.Contains(string(printed), lid.User) {
		t.Fatalf("the log should say it resolved, and name nobody: %q", printed)
	}
}
