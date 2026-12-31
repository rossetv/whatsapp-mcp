package main

import (
	"fmt"
	"io"
	"os"
	"strings"
	"testing"
	"time"

	waProto "go.mau.fi/whatsmeow/binary/proto"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/types"
	waLog "go.mau.fi/whatsmeow/util/log"
	"google.golang.org/protobuf/proto"
)

type recordingLogger struct{ entries *[]string }

func (l recordingLogger) record(format string, args ...interface{}) {
	*l.entries = append(*l.entries, fmt.Sprintf(format, args...))
}
func (l recordingLogger) Warnf(f string, a ...interface{})  { l.record(f, a...) }
func (l recordingLogger) Errorf(f string, a ...interface{}) { l.record(f, a...) }
func (l recordingLogger) Infof(f string, a ...interface{})  { l.record(f, a...) }
func (l recordingLogger) Debugf(f string, a ...interface{}) { l.record(f, a...) }
func (l recordingLogger) Sub(string) waLog.Logger           { return l }

// No log line holds a message's text, a name, a number or a file's name, and each is one line.
func TestLogsHoldNoMessage(t *testing.T) {
	const special = "\nsecond\rthird\x1b"
	const readable = "héllo wörld 👋"
	document := func() *waProto.Message {
		return &waProto.Message{DocumentMessage: &waProto.DocumentMessage{
			FileName: proto.String("file" + special),
			Caption:  proto.String(readable + special),
			URL:      proto.String("https://example.invalid/d"),
			MediaKey: []byte("key"),
		}}
	}

	stubAutomaticDownloads(t, "/tmp/doc"+special, false)
	client := newTestClientWithSelf(&mockLIDStore{}, selfPhone)
	ms := newTestMessageStore(t)
	var entries []string
	logger := recordingLogger{&entries}

	out, err := os.CreateTemp(t.TempDir(), "stdout")
	if err != nil {
		t.Fatal(err)
	}
	oldStdout := os.Stdout
	os.Stdout = out
	t.Cleanup(func() { os.Stdout = oldStdout; _ = out.Close() })

	msg := buildTextMessage(phonePN, phonePN, types.EmptyJID, types.EmptyJID, false, readable+special)
	msg.Info.ID = "text" + special
	msg.Info.PushName = "Zoë" + special
	handleMessage(client, ms, msg, logger)
	msg.Info.ID = "doc" + special
	msg.Message = document()
	handleMessage(client, ms, msg, logger)

	history := historySyncFor(phonePN.String(), &waProto.HistorySyncMsg{Message: &waProto.WebMessageInfo{
		Key:              &waCommon.MessageKey{ID: proto.String("old" + special), FromMe: proto.Bool(false)},
		MessageTimestamp: proto.Uint64(1710000000),
		Message:          document(),
	}}, historyTextMsg("older", readable+special, time.Unix(1700000000, 0)))
	group := "120363000000000000@g.us"
	history.Data.Conversations = append(history.Data.Conversations,
		&waProto.Conversation{ID: proto.String(group), Name: proto.String("Group" + special)})
	handleHistorySync(client, ms, history, logger)

	handleCallOffer(client, ms, types.BasicCallMeta{
		From: phonePN, CallCreator: phonePN, CallID: "call" + special, Timestamp: time.Unix(1710000000, 0),
	}, "voice", false, logger)

	os.Stdout = oldStdout
	if _, err := out.Seek(0, io.SeekStart); err != nil {
		t.Fatal(err)
	}
	printed, err := io.ReadAll(out)
	if err != nil {
		t.Fatal(err)
	}

	for _, line := range append(strings.Split(string(printed), "\n"), entries...) {
		if strings.ContainsAny(line, "\n\r\x1b") || strings.HasPrefix(line, "second") {
			t.Errorf("unquoted value: %q", line)
		}
	}
	all := string(printed) + strings.Join(entries, "\n")
	for _, private := range []string{readable, "Zoë", "Group\n", "file\n", "/tmp/doc", phonePN.User, "120363000000000000", selfPhone.User} {
		if strings.Contains(all, private) {
			t.Errorf("%q is in the log: %q", private, all)
		}
	}
	if !strings.Contains(string(printed), "← document") || !strings.Contains(string(printed), "← text") {
		t.Errorf("an incoming message is not noted: %q", printed)
	}
}

// whatsmeow's own lines lose the numbers and names they hold.
func TestLibraryLinesAreRedacted(t *testing.T) {
	var entries []string
	logger := redactingLogger{recordingLogger{&entries}}
	logger.Sub("Recv").Warnf("Error decrypting message %s from %s: %s", "3EB0AB",
		"15550100123:4@s.whatsapp.net in 120363000000000000@g.us", `<message notify="Zoë Q" from="9988776655@lid">`)
	want := `Error decrypting message 3EB0AB from ?@s.whatsapp.net in ?@g.us: <message notify="?" from="?@lid">`
	if len(entries) != 1 || entries[0] != want {
		t.Errorf("got %q, want %q", entries, want)
	}
}
