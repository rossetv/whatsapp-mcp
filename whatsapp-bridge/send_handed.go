package main

// Files handed over by another app wait in WHATSAPP_SEND_FILES for a yes from
// the person. /api/send-handed is the only way to send one: /api/send refuses
// every path in that folder, also where a media root contains it.

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"time"
	"unicode"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types"
)

// sendFilesDir is the resolved WHATSAPP_SEND_FILES; empty means the feature is off.
var sendFilesDir string

func resolveSendFiles() (string, error) {
	dir := strings.TrimSpace(os.Getenv("WHATSAPP_SEND_FILES"))
	if dir == "" {
		return "", nil
	}
	if !filepath.IsAbs(dir) {
		return "", fmt.Errorf("must be an absolute path, got %q", dir)
	}
	return filepath.EvalSymlinks(dir)
}

// inSendFiles compares folders by identity, as one name can be spelled in two cases.
func inSendFiles(resolved string) (bool, error) {
	if sendFilesDir == "" {
		return false, nil
	}
	waiting, err := os.Stat(sendFilesDir)
	if err != nil {
		return false, err
	}
	for path := resolved; ; path = filepath.Dir(path) {
		info, err := os.Stat(path)
		if err != nil {
			return false, err
		}
		if os.SameFile(info, waiting) {
			return true, nil
		}
		if path == filepath.Dir(path) {
			return false, nil
		}
	}
}

// openOutsideSendFiles opens rel one real step at a time: a link swapped in
// after the check could otherwise lead into the waiting folder.
func openOutsideSendFiles(root *os.Root, rel string) (*os.File, error) {
	waiting, err := os.Stat(sendFilesDir)
	if err != nil {
		return nil, err
	}
	changed := errors.New("media file changed while it was opened")
	parts := strings.Split(rel, string(os.PathSeparator))
	dir := root
	defer func() {
		if dir != root {
			_ = dir.Close()
		}
	}()
	for _, name := range parts[:len(parts)-1] {
		seen, err := dir.Lstat(name)
		if err != nil {
			return nil, err
		}
		if !seen.IsDir() {
			return nil, changed
		}
		next, err := dir.OpenRoot(name)
		if err != nil {
			return nil, err
		}
		if dir != root {
			_ = dir.Close()
		}
		dir = next
		opened, err := dir.Stat(".")
		if err != nil {
			return nil, err
		}
		if !os.SameFile(seen, opened) || os.SameFile(opened, waiting) {
			return nil, changed
		}
	}
	name := parts[len(parts)-1]
	seen, err := dir.Lstat(name)
	if err != nil {
		return nil, err
	}
	file, err := dir.OpenFile(name, os.O_RDONLY|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, err
	}
	opened, err := file.Stat()
	if err != nil || !os.SameFile(seen, opened) {
		_ = file.Close()
		return nil, changed
	}
	return file, nil
}

// readHandedFile reads a waiting file, named relative to the folder or by its path inside it.
func readHandedFile(path string) ([]byte, error) {
	if !filepath.IsAbs(path) {
		path = filepath.Join(sendFilesDir, path)
	}
	resolved, err := filepath.EvalSymlinks(path)
	if err != nil {
		return nil, err
	}
	rel, err := filepath.Rel(sendFilesDir, resolved)
	if err != nil {
		return nil, err
	}
	dir, err := os.OpenRoot(sendFilesDir)
	if err != nil {
		return nil, err
	}
	defer func() { _ = dir.Close() }()
	// The root refuses a rel that leaves it.
	file, err := dir.OpenFile(rel, os.O_RDONLY|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, err
	}
	defer func() { _ = file.Close() }()
	return readOpened(file)
}

// exactJID accepts only the full JID of one person or one group, written as WhatsApp writes it.
func exactJID(s string) (types.JID, bool) {
	jid, err := types.ParseJID(s)
	if err != nil || jid.String() != s || jid.Device != 0 || jid.RawAgent != 0 {
		return types.JID{}, false
	}
	digits := "0123456789"
	switch jid.Server {
	case types.DefaultUserServer, types.HiddenUserServer:
	case types.GroupServer:
		digits += "-"
	default:
		return types.JID{}, false
	}
	return jid, jid.User != "" && strings.Trim(jid.User, digits) == ""
}

const notARecipient = "the recipient must be the full JID of a person or a group"

// SendHandedRequest asks to send one waiting file.
type SendHandedRequest struct {
	Recipient string `json:"recipient"`
	Path      string `json:"path"`
	FileName  string `json:"file_name"`
	Caption   string `json:"caption,omitempty"`
	SHA256    string `json:"sha256"`
}

// SendHandedResponse says in Status what became of it: sent, not_sent or unclear.
type SendHandedResponse struct {
	Status    string `json:"status"`
	Message   string `json:"message"`
	MessageID string `json:"message_id,omitempty"`
}

// RecipientRequest asks what a JID is.
type RecipientRequest struct {
	JID string `json:"jid"`
}

// RecipientResponse describes a person or a group.
type RecipientResponse struct {
	Success      bool   `json:"success"`
	Message      string `json:"message,omitempty"`
	Kind         string `json:"kind,omitempty"`
	Name         string `json:"name,omitempty"`
	Participants int    `json:"participants,omitempty"`
	PhoneJID     string `json:"phone_jid,omitempty"`
	OnWhatsApp   *bool  `json:"on_whatsapp,omitempty"`
	// Of a group: how many are not in the address book (nil: it could not be read), and who is in it.
	NotInContacts *int   `json:"not_in_contacts,omitempty"`
	PeopleDigest  string `json:"people_digest,omitempty"`
}

// Seams for handler tests, which have no connected client.
var (
	deliverHanded = deliver
	groupInfoOf   = func(ctx context.Context, client *whatsmeow.Client, jid types.JID) (*types.GroupInfo, error) {
		return client.GetGroupInfo(ctx, jid)
	}
	isOnWhatsApp = func(ctx context.Context, client *whatsmeow.Client, phones []string) ([]types.IsOnWhatsAppResponse, error) {
		return client.IsOnWhatsApp(ctx, phones)
	}
)

const recipientTimeout = 20 * time.Second

func sendHandedFile(client *whatsmeow.Client, messageStore *MessageStore, req SendHandedRequest) (int, SendHandedResponse) {
	refuse := func(status int, reason string) (int, SendHandedResponse) {
		return status, SendHandedResponse{Status: statusNotSent, Message: notSent(reason)}
	}
	if sendFilesDir == "" {
		return refuse(http.StatusNotFound, "Sending handed files is not set up: WHATSAPP_SEND_FILES is unset")
	}
	if _, ok := exactJID(req.Recipient); !ok {
		return refuse(http.StatusBadRequest, "Refused: "+notARecipient)
	}
	// The name is what the person agreed to, so one that would be changed on the way is refused.
	if req.FileName == "" || req.FileName == "." || req.FileName == ".." ||
		strings.ContainsAny(req.FileName, `/\`) || strings.ContainsFunc(req.FileName, unicode.IsControl) {
		return refuse(http.StatusBadRequest, "file_name must be a plain file name")
	}
	if req.Path == "" || !validSHA256(req.SHA256) {
		return refuse(http.StatusBadRequest, "path and a sha256 of 64 hex digits are required")
	}
	data, err := readHandedFile(req.Path)
	if errors.Is(err, errMediaTooLarge) {
		return refuse(http.StatusRequestEntityTooLarge, err.Error())
	}
	if err != nil {
		return refuse(http.StatusForbidden, "The file is not waiting to be sent")
	}
	if sum := sha256.Sum256(data); !strings.EqualFold(hex.EncodeToString(sum[:]), req.SHA256) {
		return refuse(http.StatusConflict, "The file is not the one that was agreed to: its SHA-256 is different")
	}

	file := &outboundFile{name: req.FileName, data: data}
	// An audio message has no field for text; as a document the caption arrives.
	mediaType, _, _ := classifyMediaPath(req.FileName)
	file.asDocument = mediaType == whatsmeow.MediaAudio && req.Caption != ""

	status, message, id := deliverHanded(client, messageStore, req.Recipient, req.Caption, file, "", "", "", nil)
	code := http.StatusOK
	if status != statusSent {
		code = http.StatusInternalServerError
	}
	return code, SendHandedResponse{Status: status, Message: message, MessageID: id}
}

func describeRecipient(ctx context.Context, client *whatsmeow.Client, asked string) (int, RecipientResponse) {
	jid, ok := exactJID(asked)
	if !ok {
		return http.StatusBadRequest, RecipientResponse{Message: notARecipient}
	}
	ctx, cancel := context.WithTimeout(ctx, recipientTimeout)
	defer cancel()

	if jid.Server == types.GroupServer {
		info, err := groupInfoOf(ctx, client, jid)
		if err != nil {
			return http.StatusBadGateway, RecipientResponse{Message: fmt.Sprintf("Could not ask WhatsApp about the group: %v", err)}
		}
		answer := RecipientResponse{Success: true, Kind: "group", Name: info.Name}
		describePeople(ctx, client, info.Participants, &answer)
		return http.StatusOK, answer
	}

	answer := RecipientResponse{Success: true, Kind: "person"}
	phone := resolveUserJID(client, jid, types.EmptyJID)
	if phone.Server != types.DefaultUserServer {
		return http.StatusOK, answer // a LID whose number is not known
	}
	answer.PhoneJID = phone.String()
	// A LID came from WhatsApp itself, so only a number needs asking about.
	if jid.Server == types.DefaultUserServer {
		found, err := isOnWhatsApp(ctx, client, []string{"+" + phone.User})
		if err != nil {
			return http.StatusBadGateway, RecipientResponse{Message: fmt.Sprintf("Could not ask WhatsApp about the number: %v", err)}
		}
		on := len(found) > 0 && found[0].IsIn
		answer.OnWhatsApp = &on
	}
	return http.StatusOK, answer
}

// describePeople counts a group's people, the user among them, and those of the others the user has not saved.
func describePeople(ctx context.Context, client *whatsmeow.Client, people []types.GroupParticipant, answer *RecipientResponse) {
	if len(people) == 0 {
		return
	}
	var self []types.JID
	if client.Store.ID != nil {
		self = append(self, client.Store.ID.ToNonAD())
	}
	if !client.Store.LID.IsEmpty() {
		self = append(self, client.Store.LID.ToNonAD())
	}
	ids := make([]string, 0, len(people))
	unsaved, listed, readable := 0, false, true
	for _, p := range people {
		ids = append(ids, p.JID.ToNonAD().String())
		isSelf := func(j types.JID) bool { return !j.IsEmpty() && slices.Contains(self, j.ToNonAD()) }
		if isSelf(p.JID) || isSelf(p.PhoneNumber) || isSelf(p.LID) {
			listed = true
			continue
		}
		saved, err := inAddressBook(ctx, client, p)
		if err != nil {
			readable = false
		} else if !saved {
			unsaved++
		}
	}
	answer.Participants = len(people)
	if !listed {
		answer.Participants++
	}
	slices.Sort(ids)
	digest := sha256.Sum256([]byte(strings.Join(ids, "\n")))
	answer.PeopleDigest = hex.EncodeToString(digest[:])
	if readable {
		answer.NotInContacts = &unsaved
	}
}

// inAddressBook goes by the full name alone: the others can choose every other name. Someone whose number
// is not known does not count as saved.
func inAddressBook(ctx context.Context, client *whatsmeow.Client, p types.GroupParticipant) (bool, error) {
	number := p.PhoneNumber.ToNonAD()
	if number.Server != types.DefaultUserServer {
		number = resolveUserJID(client, p.JID, types.EmptyJID)
	}
	if number.Server != types.DefaultUserServer {
		return false, nil
	}
	lid := p.LID.ToNonAD()
	if p.JID.Server == types.HiddenUserServer {
		lid = p.JID.ToNonAD()
	} else if lid.IsEmpty() {
		var err error
		if lid, err = client.Store.LIDs.GetLIDForPN(ctx, number); err != nil {
			return false, err
		}
	}
	for _, id := range []types.JID{number, lid} {
		if id.IsEmpty() {
			continue
		}
		contact, err := client.Store.Contacts.GetContact(ctx, id)
		if err != nil {
			return false, err
		}
		if strings.TrimSpace(contact.FullName) != "" {
			return true, nil
		}
	}
	return false, nil
}

func registerHandedEndpoints(mux *http.ServeMux, auth func(http.HandlerFunc) http.HandlerFunc, client *whatsmeow.Client, messageStore *MessageStore) {
	reply := func(w http.ResponseWriter, code int, body any) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(code)
		_ = json.NewEncoder(w).Encode(body)
	}

	mux.HandleFunc("/api/send-handed", auth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
			return
		}
		fmt.Printf("→ /api/send-handed from=%q user_agent=%q\n", r.RemoteAddr, r.UserAgent())
		if err := http.NewResponseController(w).SetWriteDeadline(time.Now().Add(sendAnswerTimeout)); err != nil {
			fmt.Printf("Warning: could not extend the send deadline: %v\n", err)
		}
		var req SendHandedRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			reply(w, http.StatusBadRequest, SendHandedResponse{Status: statusNotSent, Message: notSent("Invalid request format")})
			return
		}
		code, answer := sendHandedFile(client, messageStore, req)
		fmt.Printf("← /api/send-handed status=%s\n", answer.Status)
		reply(w, code, answer)
	}))

	mux.HandleFunc("/api/recipient", auth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
			return
		}
		var req RecipientRequest
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			reply(w, http.StatusBadRequest, RecipientResponse{Message: "Invalid request format"})
			return
		}
		code, answer := describeRecipient(r.Context(), client, req.JID)
		reply(w, code, answer)
	}))
}
