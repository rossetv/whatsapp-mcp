package main

import (
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	waBinary "go.mau.fi/whatsmeow/binary"
	"go.mau.fi/whatsmeow/types"
)

// The kinds of line that whatsmeow and the bridge write, with made-up numbers and names.
func TestLogLinesAreRedacted(t *testing.T) {
	node := &waBinary.Node{Tag: "notification", Attrs: waBinary.Attrs{"notify": "Zoë Q"}, Content: []waBinary.Node{
		{Tag: "subject", Content: []byte("Surprise party")},
		{Tag: "description", Content: []byte("Bring a cake > 2 kg")},
	}}
	jid := types.NewJID("15550100123", types.DefaultUserServer)
	for name, c := range map[string]struct {
		format string
		args   []any
		want   string
	}{
		"database migration": {
			"Migrated %d sessions from %s to %s", []any{2, "15550100123", "99887766554433"},
			"Migrated 2 sessions from ? to ?",
		},
		"signal address": {
			"no sender key for %s", []any{"15550100123_1:4"}, "no sender key for ?",
		},
		"message": {
			"Error decrypting message %s from %s", []any{"3EB01234567890AB", "15550100123:4@s.whatsapp.net in 120363000000000000@g.us"},
			"Error decrypting message 3EB01234567890AB from ?@s.whatsapp.net in ?@g.us",
		},
		"other servers": {
			"%s %s %s %s %s", []any{"15550100123@hosted", "15550100123@hosted.lid", "15550100123@bot", "15550100123@msgr", "15550100123@interop"},
			"?@hosted ?@hosted.lid ?@bot ?@msgr ?@interop",
		},
		"address value": {"Updated LID to %s", []any{jid}, "Updated LID to ?@s.whatsapp.net"},
		"slow node": {
			"Node handling took %s for %s", []any{7 * time.Second, node}, "Node handling took 7s for <notification>",
		},
		"nodes in a list": {"children: %v", []any{node.GetChildren()}, "children: [<subject>]"},
		"node in an error": {
			"Could not list the group's members for message %s: %v",
			[]any{"3EB0AB", fmt.Errorf("group info: %w", &whatsmeow.IQError{RawNode: node})},
			"Could not list the group's members for message 3EB0AB: group info: info query returned unexpected response: <notification>",
		},
		"size and time": {
			"%d bytes at %d, %.1f s, %q", []any{16777216, int64(1800000000), 2.5, "3EB0AB"},
			`16777216 bytes at 1800000000, 2.5 s, "3EB0AB"`,
		},
		"link to a file": {
			"Failed to download media: %v",
			[]any{errors.New(`Get "https://mmg.example.net/v/t62/15550100123.enc?oh=01_SECRET&oe=6A": EOF`)},
			`Failed to download media: Get "https://mmg.example.net/?": EOF`,
		},
		"version": {
			"WhatsApp refused version %s of %s", []any{"2.3000.1034567890", "15550100123"},
			"WhatsApp refused version 2.3000.1034567890 of ?",
		},
		"type": {"handling a %T: %v", []any{node, errors.New("15550100123 gone")}, "handling a *binary.Node: ? gone"},
	} {
		var entries []string
		logger := redacting(redacting(recordingLogger{&entries})).Sub("Recv")
		logger.Warnf(c.format, c.args...)
		if len(entries) != 1 || entries[0] != c.want {
			t.Errorf("%s: got %q, want %q", name, entries, c.want)
		}
	}
}

// What the bridge prints without a logger.
func TestPrintedErrorsAreRedacted(t *testing.T) {
	err := &whatsmeow.IQError{RawNode: &waBinary.Node{Tag: "iq", Attrs: waBinary.Attrs{
		"from": types.NewJID("15550100123", types.DefaultUserServer),
	}}}
	if got := redactText(err.Error()); strings.Contains(got, "15550100123") || !strings.HasSuffix(got, "<iq>") {
		t.Errorf("got %q", got)
	}
}
