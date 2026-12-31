package main

// WhatsApp deletes files from its servers after some weeks. The phone often still
// has them, and a linked device may ask it to upload one again.

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"sync"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waMmsRetry"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

// Some MCP clients give up on a call after a minute.
var (
	phoneAnswerTimeout  = 45 * time.Second
	phoneSecondAskAfter = 15 * time.Second
)

// mediaGoneError says in plain words why a deleted file was not got back.
type mediaGoneError string

func (e mediaGoneError) Error() string { return string(e) }

const (
	errPhoneHasNot       mediaGoneError = "WhatsApp no longer gives out this file, and your phone does not have it any more"
	errPhoneSilent       mediaGoneError = "WhatsApp no longer gives out this file, and your phone did not answer. Open WhatsApp on the phone, then try again"
	errPhoneNotAsked     mediaGoneError = "WhatsApp no longer gives out this file, and your phone could not be asked for it. Try again later"
	errPhoneNotUploaded  mediaGoneError = "WhatsApp no longer gives out this file, and your phone could not upload it again. Try again later"
	errNewCopyNotFetched mediaGoneError = "WhatsApp no longer gives out this file, and the new copy from your phone could not be fetched. Try again later"
)

// sendMediaRetryReceipt lets tests stand in for the phone.
var sendMediaRetryReceipt = func(ctx context.Context, client *whatsmeow.Client, message *types.MessageInfo, mediaKey []byte) error {
	return client.SendMediaRetryReceipt(ctx, message, mediaKey)
}

var (
	mediaRetryMu      sync.Mutex
	mediaRetryWaiters = make(map[string][]chan *events.MediaRetry)
)

// awaitMediaRetry receives the phone's answers about a message until done is called.
func awaitMediaRetry(messageID string) (answers <-chan *events.MediaRetry, done func()) {
	waiter := make(chan *events.MediaRetry, 8) // both forms can be answered, more than once
	mediaRetryMu.Lock()
	defer mediaRetryMu.Unlock()
	mediaRetryWaiters[messageID] = append(mediaRetryWaiters[messageID], waiter)
	return waiter, func() {
		mediaRetryMu.Lock()
		defer mediaRetryMu.Unlock()
		left := slices.DeleteFunc(mediaRetryWaiters[messageID], func(c chan *events.MediaRetry) bool { return c == waiter })
		if len(left) == 0 {
			delete(mediaRetryWaiters, messageID)
		} else {
			mediaRetryWaiters[messageID] = left
		}
	}
}

// deliverMediaRetry goes by message ID alone: the chat in an answer can be in the other JID form.
func deliverMediaRetry(answer *events.MediaRetry) {
	mediaRetryMu.Lock()
	defer mediaRetryMu.Unlock()
	for _, waiter := range mediaRetryWaiters[answer.MessageID] {
		select {
		case waiter <- answer:
		default: // it has plenty it has not read yet
		}
	}
}

// hasMediaPath reports whether a stored address points at a file.
func hasMediaPath(address string) bool {
	parsed, err := url.Parse(address)
	return err == nil && len(parsed.Path) > 1
}

func isDeletedFromServers(err error) bool {
	return errors.Is(err, whatsmeow.ErrMediaDownloadFailedWith403) ||
		errors.Is(err, whatsmeow.ErrMediaDownloadFailedWith404) ||
		errors.Is(err, whatsmeow.ErrMediaDownloadFailedWith410)
}

// downloadFromPhone has the phone upload a file again, then downloads it, all by deadline.
func downloadFromPhone(deadline time.Time, client *whatsmeow.Client, messageStore *MessageStore, messageID, chatJID string, downloader *MediaDownloader) ([]byte, error) {
	ctx, cancel := context.WithDeadline(context.Background(), deadline)
	defer cancel()
	fmt.Printf("Asking the phone for the file of message %q\n", messageID)
	directPath, err := askPhoneForMedia(ctx, client, messageStore, messageID, chatJID, downloader.MediaKey)
	if err != nil {
		fmt.Printf("The phone did not give back the file of message %q: %v\n", messageID, err)
		return nil, err
	}
	fmt.Printf("The phone uploaded the file of message %q again\n", messageID)

	// The key and hashes stay the same. Kept before the download, so that a later one need not ask again.
	downloader.URL, downloader.DirectPath = "https://mmg.whatsapp.net"+directPath, directPath
	if err := messageStore.StoreMediaInfo(messageID, chatJID, downloader.URL, downloader.MediaKey,
		downloader.FileSHA256, downloader.FileEncSHA256, downloader.FileLength); err != nil {
		fmt.Printf("Warning: could not store the new address of message %q\n", messageID)
	}

	if downloader.Timeout = time.Until(deadline); downloader.Timeout <= 0 {
		return nil, context.DeadlineExceeded
	}
	data, err := downloadMediaData(client, downloader)
	if err == nil || errors.Is(err, context.DeadlineExceeded) || errors.As(err, new(*http.MaxBytesError)) {
		return data, err
	}
	return nil, errNewCopyNotFetched
}

// askPhoneForMedia returns the direct path of the phone's new upload. It asks by the
// first form, then by the second if that one brings no file or nothing for a while.
func askPhoneForMedia(ctx context.Context, client *whatsmeow.Client, messageStore *MessageStore, messageID, chatJID string, mediaKey []byte) (string, error) {
	forms, err := mediaRetryForms(ctx, client, messageStore, messageID, chatJID)
	if err != nil {
		return "", errPhoneNotAsked
	}
	ctx, cancel := context.WithTimeout(ctx, phoneAnswerTimeout)
	defer cancel()
	answers, done := awaitMediaRetry(messageID)
	defer done()

	if err := sendMediaRetryReceipt(ctx, client, &forms[0], mediaKey); err != nil {
		return "", errPhoneNotAsked
	}
	asked := 1
	var silence <-chan time.Time
	if len(forms) > 1 {
		silence = time.After(phoneSecondAskAfter)
	}
	verdict := errPhoneSilent
	for {
		select {
		case <-ctx.Done():
			return "", verdict
		case <-silence:
		case answer := <-answers:
			directPath, refusal := readMediaRetry(answer, mediaKey)
			if refusal == "" {
				return directPath, nil
			}
			if verdict != errPhoneHasNot {
				verdict = refusal
			}
			if asked == len(forms) {
				// A late or repeated answer about the first form says nothing of the second.
				if len(forms) > 1 && answer.ChatID == forms[0].Chat && answer.SenderID == forms[0].Sender {
					continue
				}
				return "", verdict
			}
		}
		if err := sendMediaRetryReceipt(ctx, client, &forms[asked], mediaKey); err != nil {
			return "", errPhoneNotAsked
		}
		asked, silence = asked+1, nil
	}
}

// readMediaRetry returns the new direct path an answer gives, or why it gives none.
func readMediaRetry(answer *events.MediaRetry, mediaKey []byte) (string, mediaGoneError) {
	result, err := whatsmeow.DecryptMediaRetryNotification(answer, mediaKey)
	switch {
	case errors.Is(err, whatsmeow.ErrMediaNotAvailableOnPhone),
		err == nil && result.GetResult() == waMmsRetry.MediaRetryNotification_NOT_FOUND:
		return "", errPhoneHasNot
	case err != nil || result.GetResult() != waMmsRetry.MediaRetryNotification_SUCCESS ||
		!strings.HasPrefix(result.GetDirectPath(), "/"):
		return "", errPhoneNotUploaded
	}
	return result.GetDirectPath(), ""
}

// mediaRetryForms names the message as it is stored, by phone number, and then by
// LID, as the phone may file the chat or a group member by that.
func mediaRetryForms(ctx context.Context, client *whatsmeow.Client, messageStore *MessageStore, messageID, chatJID string) ([]types.MessageInfo, error) {
	var sender string
	var fromMe bool
	if err := messageStore.db.QueryRow("SELECT sender, is_from_me FROM messages WHERE id = ? AND chat_jid = ?",
		messageID, chatJID).Scan(&sender, &fromMe); err != nil {
		return nil, err
	}
	chat, err := types.ParseJID(chatJID)
	if err != nil {
		return nil, err
	}
	stored := types.MessageInfo{ID: messageID, MessageSource: types.MessageSource{
		Chat:     chat,
		IsFromMe: fromMe,
		IsGroup:  chat.Server == types.GroupServer || chat.Server == types.BroadcastServer,
	}}
	lids := client.Store.LIDs

	if !stored.IsGroup {
		forms := []types.MessageInfo{stored}
		if chat.Server == types.DefaultUserServer {
			if lid, err := lids.GetLIDForPN(ctx, chat); err == nil && !lid.IsEmpty() {
				byLID := stored
				byLID.Chat = lid
				forms = append(forms, byLID)
			}
		}
		return forms, nil
	}

	// The sender column holds the user part alone, of a phone number or else of a LID.
	user := bareSenderUser(sender)
	stored.Sender = types.NewJID(user, types.DefaultUserServer)
	if pn, err := lids.GetPNForLID(ctx, types.NewJID(user, types.HiddenUserServer)); err == nil && !pn.IsEmpty() {
		stored.Sender = pn.ToNonAD()
	}
	byLID := stored
	byLID.Sender = types.NewJID(user, types.HiddenUserServer) // right where the stored user is a LID with no known number
	if lid, err := lids.GetLIDForPN(ctx, stored.Sender); err == nil && !lid.IsEmpty() {
		byLID.Sender = lid.ToNonAD()
	}
	return []types.MessageInfo{stored, byLID}, nil
}
