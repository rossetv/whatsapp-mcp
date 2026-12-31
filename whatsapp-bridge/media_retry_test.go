package main

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"os"
	"slices"
	"strings"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waMmsRetry"
	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"go.mau.fi/whatsmeow/util/gcmutil"
	"go.mau.fi/whatsmeow/util/hkdfutil"
	waLog "go.mau.fi/whatsmeow/util/log"
	"google.golang.org/protobuf/proto"
)

const (
	newPath   = "/v/t62.0-24/fresh.enc?oh=made&oe=up"
	groupChat = "120363000000000001@g.us"
)

// deletedStore holds a voice note that WhatsApp's servers answer 410 for, until it is asked for at newPath.
func deletedStore(t *testing.T) *MessageStore {
	t.Helper()
	return refusedStore(t, whatsmeow.ErrMediaDownloadFailedWith410)
}

func refusedStore(t *testing.T, refusal error) *MessageStore {
	t.Helper()
	messageStore := lateMediaStore(t, nil)
	fetchMedia = func(_ context.Context, _ *whatsmeow.Client, d *MediaDownloader) ([]byte, error) {
		if d.DirectPath != newPath {
			return nil, fmt.Errorf("failed to download media: %w", refusal)
		}
		return []byte("note"), nil
	}
	return messageStore
}

// phone answers each request with what reply gives for it, or not at all, and returns the requests.
func phone(t *testing.T, reply func(types.MessageInfo) *events.MediaRetry) *[]types.MessageInfo {
	t.Helper()
	asked := &[]types.MessageInfo{}
	original := sendMediaRetryReceipt
	sendMediaRetryReceipt = func(_ context.Context, _ *whatsmeow.Client, message *types.MessageInfo, _ []byte) error {
		*asked = append(*asked, *message)
		if answer := reply(*message); answer != nil {
			deliverMediaRetry(answer)
		}
		return nil
	}
	t.Cleanup(func() { sendMediaRetryReceipt = original })
	return asked
}

// encrypted is an answer as the phone sends it, under the media key of lateMediaStore.
func encrypted(t *testing.T, id string, result waMmsRetry.MediaRetryNotification_ResultType) *events.MediaRetry {
	t.Helper()
	plain, err := proto.Marshal(&waMmsRetry.MediaRetryNotification{Result: result.Enum(), DirectPath: proto.String(newPath)})
	if err != nil {
		t.Fatal(err)
	}
	iv := make([]byte, 12)
	key := hkdfutil.SHA256([]byte("key"), nil, []byte("WhatsApp Media Retry Notification"), 32)
	ciphertext, err := gcmutil.Encrypt(key, iv, plain, []byte(id))
	if err != nil {
		t.Fatal(err)
	}
	return &events.MediaRetry{MessageID: id, Ciphertext: ciphertext, IV: iv}
}

func notOnPhone(id string) *events.MediaRetry {
	return &events.MediaRetry{MessageID: id, Error: &events.MediaRetryError{Code: 2}}
}

// about marks an answer as the phone's to that request.
func about(message types.MessageInfo, answer *events.MediaRetry) *events.MediaRetry {
	answer.ChatID, answer.SenderID = message.Chat, message.Sender
	return answer
}

func shortPhoneWait(t *testing.T) {
	t.Helper()
	total, second := phoneAnswerTimeout, phoneSecondAskAfter
	phoneAnswerTimeout, phoneSecondAskAfter = 200*time.Millisecond, 10*time.Millisecond
	t.Cleanup(func() { phoneAnswerTimeout, phoneSecondAskAfter = total, second })
}

func TestAFileWhatsAppNoLongerGivesOutIsGotBackFromThePhone(t *testing.T) {
	for _, test := range []struct {
		name, address string
		refusal       error
	}{
		{"403", "https://example.invalid/media", whatsmeow.ErrMediaDownloadFailedWith403},
		{"404", "https://example.invalid/media", whatsmeow.ErrMediaDownloadFailedWith404},
		{"410", "https://example.invalid/media", whatsmeow.ErrMediaDownloadFailedWith410},
		{"no address", "", errors.New("not to be tried")},
		{"address without a path", "https://web.whatsapp.net", errors.New("not to be tried")},
	} {
		t.Run(test.name, func(t *testing.T) {
			messageStore := refusedStore(t, test.refusal)
			if _, err := messageStore.db.Exec("UPDATE messages SET url = ?", test.address); err != nil {
				t.Fatal(err)
			}
			asked := phone(t, func(m types.MessageInfo) *events.MediaRetry {
				return encrypted(t, m.ID, waMmsRetry.MediaRetryNotification_SUCCESS)
			})

			_, _, _, path, err := downloadMedia(newTestClient(&mockLIDStore{}), messageStore, "note", lateChat)
			if err != nil || len(*asked) != 1 {
				t.Fatalf("asked %d times: %v", len(*asked), err)
			}
			if err := os.Remove(path); err != nil {
				t.Fatal(err)
			}
			// The new address was kept.
			if _, _, _, _, err := downloadMedia(newTestClient(&mockLIDStore{}), messageStore, "note", lateChat); err != nil || len(*asked) != 1 {
				t.Fatalf("asked %d times: %v", len(*asked), err)
			}
			if len(mediaRetryWaiters) != 0 {
				t.Fatal("a waiter was left behind")
			}
		})
	}
}

func TestAPhoneThatDoesNotGiveTheFile(t *testing.T) {
	number, lid := types.NewJID("15551234567", types.DefaultUserServer), types.NewJID("99900000000001", types.HiddenUserServer)
	member, memberLID := types.NewJID("15557654321", types.DefaultUserServer), types.NewJID("99900000000002", types.HiddenUserServer)
	lids := &mockLIDStore{
		lidByPN: map[types.JID]types.JID{number: lid, member: memberLID},
		pnByLID: map[types.JID]types.JID{lid: number, memberLID: member},
	}
	status := types.StatusBroadcastJID.String()
	answers := map[string]struct {
		give func(*testing.T, string) *events.MediaRetry
		want error
	}{
		"unencrypted": {func(_ *testing.T, id string) *events.MediaRetry { return notOnPhone(id) }, errPhoneHasNot},
		"NOT_FOUND": {func(t *testing.T, id string) *events.MediaRetry {
			return encrypted(t, id, waMmsRetry.MediaRetryNotification_NOT_FOUND)
		}, errPhoneHasNot},
		"GENERAL_ERROR": {func(t *testing.T, id string) *events.MediaRetry {
			return encrypted(t, id, waMmsRetry.MediaRetryNotification_GENERAL_ERROR)
		}, errPhoneNotUploaded},
		"DECRYPTION_ERROR": {func(t *testing.T, id string) *events.MediaRetry {
			return encrypted(t, id, waMmsRetry.MediaRetryNotification_DECRYPTION_ERROR)
		}, errPhoneNotUploaded},
		"another code": {func(_ *testing.T, id string) *events.MediaRetry {
			return &events.MediaRetry{MessageID: id, Error: &events.MediaRetryError{Code: 1}}
		}, errPhoneNotUploaded},
		"unreadable": {func(_ *testing.T, id string) *events.MediaRetry {
			return &events.MediaRetry{MessageID: id, Ciphertext: []byte("noise"), IV: make([]byte, 12)}
		}, errPhoneNotUploaded},
	}
	for _, test := range []struct {
		name, chat, sender string
		fromMe             bool
		lids               *mockLIDStore
		want               []string // chat and participant of each request
	}{
		{"no LID known", lateChat, "15551234567", false, &mockLIDStore{}, []string{lateChat + " "}},
		{"chat by LID too", lateChat, "15551234567", true, lids, []string{lateChat + " ", lid.String() + " "}},
		{"group member", groupChat, member.User, false, lids, []string{groupChat + " " + member.String(), groupChat + " " + memberLID.String()}},
		{"status", status, member.User, false, lids, []string{status + " " + member.String(), status + " " + memberLID.String()}},
		{"member stored by LID", groupChat, memberLID.User, false, lids, []string{groupChat + " " + member.String(), groupChat + " " + memberLID.String()}},
		{"member by LID, number unknown", groupChat, "99900000000003", false, &mockLIDStore{}, []string{groupChat + " 99900000000003@s.whatsapp.net", groupChat + " 99900000000003@lid"}},
	} {
		for name, answer := range answers {
			t.Run(test.name+" "+name, func(t *testing.T) {
				messageStore := deletedStore(t)
				if _, err := messageStore.db.Exec("UPDATE messages SET chat_jid = ?, sender = ?, is_from_me = ?", test.chat, test.sender, test.fromMe); err != nil {
					t.Fatal(err)
				}
				asked := phone(t, func(m types.MessageInfo) *events.MediaRetry { return about(m, answer.give(t, m.ID)) })

				_, _, _, _, err := downloadMedia(newTestClient(test.lids), messageStore, "note", test.chat)
				var got []string
				for _, m := range *asked {
					participant := ""
					if m.IsGroup {
						participant = m.Sender.String()
					}
					got = append(got, m.Chat.String()+" "+participant)
					if m.IsFromMe != test.fromMe {
						t.Errorf("from_me = %v", m.IsFromMe)
					}
				}
				if !errors.Is(err, answer.want) || !slices.Equal(got, test.want) {
					t.Fatalf("asked %q: %v", got, err)
				}
			})
		}
	}
}

// The group member is asked about twice: by number, then by LID.
func TestTheAnswersToTwoRequests(t *testing.T) {
	notThere := func(m types.MessageInfo) *events.MediaRetry { return about(m, notOnPhone(m.ID)) }
	failed := func(m types.MessageInfo) *events.MediaRetry {
		return about(m, &events.MediaRetry{MessageID: m.ID, Error: &events.MediaRetryError{Code: 1}})
	}
	found := func(m types.MessageInfo) *events.MediaRetry {
		return about(m, encrypted(t, m.ID, waMmsRetry.MediaRetryNotification_SUCCESS))
	}
	type reply = func(types.MessageInfo) *events.MediaRetry
	for _, test := range []struct {
		name          string
		first, second reply // what the phone says to each request
		late          reply // about the first request, arriving once the second is out
		want          error
	}{
		{"silent, then found", nil, found, nil, nil},
		{"silent, then not there", nil, notThere, nil, errPhoneHasNot},
		{"first answered late with the file", nil, nil, found, nil},
		{"first not there again, then found", notThere, found, notThere, nil},
		{"first failed again, then found", failed, found, failed, nil},
		{"not there, then silent", notThere, nil, nil, errPhoneHasNot},
		{"failed, then silent", failed, nil, nil, errPhoneNotUploaded},
		{"not there, then failed", notThere, failed, nil, errPhoneHasNot},
		{"silent twice", nil, nil, nil, errPhoneSilent},
	} {
		t.Run(test.name, func(t *testing.T) {
			shortPhoneWait(t)
			messageStore := deletedStore(t)
			if _, err := messageStore.db.Exec("UPDATE messages SET chat_jid = ?, sender = '15557654321'", groupChat); err != nil {
				t.Fatal(err)
			}
			var first types.MessageInfo
			asked := phone(t, func(m types.MessageInfo) *events.MediaRetry {
				answer := test.first
				if m.Sender.Server == types.HiddenUserServer {
					if test.late != nil {
						deliverMediaRetry(test.late(first))
					}
					answer = test.second
				} else {
					first = m
				}
				if answer == nil {
					return nil
				}
				return answer(m)
			})

			_, _, _, _, err := downloadMedia(newTestClient(&mockLIDStore{}), messageStore, "note", groupChat)
			if !errors.Is(err, test.want) || len(*asked) != 2 {
				t.Fatalf("asked %d times: %v", len(*asked), err)
			}
		})
	}
}

func TestAPhoneThatCannotBeAsked(t *testing.T) {
	messageStore := deletedStore(t)
	phone(t, nil)
	sendMediaRetryReceipt = func(context.Context, *whatsmeow.Client, *types.MessageInfo, []byte) error {
		return errors.New("not connected")
	}

	if _, _, _, _, err := downloadMedia(newTestClient(&mockLIDStore{}), messageStore, "note", lateChat); !errors.Is(err, errPhoneNotAsked) {
		t.Fatal(err)
	}
}

func TestTheNewCopyIsFetchedWithinTheSameTime(t *testing.T) {
	shortPhoneWait(t)
	phoneSecondAskAfter = 100 * time.Millisecond
	messageStore := deletedStore(t)
	if _, err := messageStore.db.Exec("UPDATE messages SET chat_jid = ?, sender = '15557654321'", groupChat); err != nil {
		t.Fatal(err)
	}
	var deadlines []time.Time
	fetchMedia = func(ctx context.Context, _ *whatsmeow.Client, d *MediaDownloader) ([]byte, error) {
		deadline, _ := ctx.Deadline()
		deadlines = append(deadlines, deadline)
		if d.DirectPath != newPath {
			return nil, whatsmeow.ErrMediaDownloadFailedWith410
		}
		return nil, errors.New("connection reset")
	}
	phone(t, func(m types.MessageInfo) *events.MediaRetry {
		if m.Sender.Server != types.HiddenUserServer {
			return nil // so that time passes before the second fetch
		}
		return about(m, encrypted(t, m.ID, waMmsRetry.MediaRetryNotification_SUCCESS))
	})

	_, _, _, _, err := downloadMedia(newTestClient(&mockLIDStore{}), messageStore, "note", groupChat)
	if !errors.Is(err, errNewCopyNotFetched) || len(deadlines) != 2 {
		t.Fatalf("fetched %d times: %v", len(deadlines), err)
	}
	if deadlines[1].IsZero() || deadlines[1].Sub(deadlines[0]) > 50*time.Millisecond {
		t.Fatalf("the second fetch had %v more than the first", deadlines[1].Sub(deadlines[0]))
	}
}

func TestANewClientPassesThePhonesAnswerOn(t *testing.T) {
	answers, done := awaitMediaRetry("note")
	defer done()

	newWhatsAppClient(&store.Device{}, waLog.Noop).DangerousInternals().DispatchEvent(notOnPhone("note"))

	if len(answers) != 1 {
		t.Fatal("the answer reached nobody")
	}
}

func TestAnotherMessagesAnswerLeavesTheWaitToRunOut(t *testing.T) {
	shortPhoneWait(t)
	messageStore := deletedStore(t)
	phone(t, func(types.MessageInfo) *events.MediaRetry { return notOnPhone("another") })

	status, body := askForDownload(t, messageStore, time.Minute)
	if status != http.StatusGone || !strings.Contains(body, `"message":"`+string(errPhoneSilent)+`"`) {
		t.Fatalf("answer = %d %s", status, body)
	}
	deliverMediaRetry(notOnPhone("note")) // too late: nobody waits
	if len(mediaRetryWaiters) != 0 {
		t.Fatal("a waiter was left behind")
	}
}

func TestEveryoneWaitingForAMessageHearsTheAnswer(t *testing.T) {
	first, firstDone := awaitMediaRetry("note")
	second, secondDone := awaitMediaRetry("note")
	defer secondDone()
	firstDone()
	third, thirdDone := awaitMediaRetry("note")
	defer thirdDone()

	deliverMediaRetry(notOnPhone("note"))

	if len(first) != 0 || len(second) != 1 || len(third) != 1 {
		t.Fatalf("heard %d, %d, %d", len(first), len(second), len(third))
	}
}

func TestAnAutomaticDownloadDoesNotAskThePhone(t *testing.T) {
	messageStore := deletedStore(t)
	asked := phone(t, func(types.MessageInfo) *events.MediaRetry { return nil })

	_, _, _, _, err := downloadMediaForMessage(newTestClient(&mockLIDStore{}), messageStore, "note", lateChat)
	if !errors.Is(err, whatsmeow.ErrMediaDownloadFailedWith410) || len(*asked) != 0 {
		t.Fatalf("asked %d times: %v", len(*asked), err)
	}
}
