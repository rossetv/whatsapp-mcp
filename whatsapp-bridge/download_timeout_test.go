package main

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
	"time"
	"unsafe"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/socket"
)

const lateChat = "15551234567@s.whatsapp.net"

// connectedClient passes IsConnected without a connection, which whatsmeow has no way to fake.
func connectedClient() *whatsmeow.Client {
	field := func(owner any, name string) reflect.Value {
		value := reflect.ValueOf(owner).Elem().FieldByName(name)
		return reflect.NewAt(value.Type(), unsafe.Pointer(value.UnsafeAddr()))
	}
	client, noise, frames := newTestClient(&mockLIDStore{}), &socket.NoiseSocket{}, &socket.FrameSocket{}
	store := field(frames, "conn").MethodByName("Store")
	store.Call([]reflect.Value{reflect.New(store.Type().In(0).Elem())})
	field(noise, "fs").Elem().Set(reflect.ValueOf(frames))
	field(client, "socket").Elem().Set(reflect.ValueOf(noise))
	return client
}

// lateMediaStore holds one message with a voice note that is not on the disk yet, and fetches it with fetch.
func lateMediaStore(t *testing.T, fetch func(context.Context) ([]byte, error)) *MessageStore {
	t.Helper()
	t.Chdir(t.TempDir())
	messageStore := newTestMessageStore(t)
	timestamp := time.Date(2026, time.March, 4, 12, 0, 0, 0, time.UTC)
	if err := messageStore.StoreChat(lateChat, "", timestamp); err != nil {
		t.Fatal(err)
	}
	if err := messageStore.StoreMessage("note", lateChat, lateChat, "", timestamp, false, "audio", "",
		"https://example.invalid/media", []byte("key"), make([]byte, 32), make([]byte, 32), 1, ""); err != nil {
		t.Fatal(err)
	}
	original := fetchMedia
	fetchMedia = func(ctx context.Context, _ *whatsmeow.Client, _ *MediaDownloader) ([]byte, error) { return fetch(ctx) }
	t.Cleanup(func() { fetchMedia = original })
	return messageStore
}

func askForDownload(t *testing.T, messageStore *MessageStore, writeTimeout time.Duration) (int, string) {
	t.Helper()
	server := httptest.NewUnstartedServer(newRESTMux(connectedClient(), messageStore, 8080, sendToken, nil))
	server.Config.WriteTimeout = writeTimeout
	server.Start()
	defer server.Close()
	request, err := http.NewRequest(http.MethodPost, server.URL+"/api/download",
		strings.NewReader(`{"message_id":"note","chat_jid":"`+lateChat+`"}`))
	if err != nil {
		t.Fatal(err)
	}
	request.Host = "localhost:8080"
	request.Header.Set("Authorization", "Bearer "+sendToken)
	answer, err := server.Client().Do(request)
	if err != nil {
		t.Fatalf("no answer to a slow download: %v", err)
	}
	defer func() { _ = answer.Body.Close() }()
	body, _ := io.ReadAll(answer.Body)
	return answer.StatusCode, string(body)
}

func TestARequestedDownloadIsGivenUp(t *testing.T) {
	original := requestedDownloadTimeout
	requestedDownloadTimeout = 50 * time.Millisecond
	t.Cleanup(func() { requestedDownloadTimeout = original })
	messageStore := lateMediaStore(t, func(ctx context.Context) ([]byte, error) {
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(5 * time.Second):
			return []byte("late"), nil
		}
	})
	if status, body := askForDownload(t, messageStore, time.Minute); status != http.StatusGatewayTimeout {
		t.Fatalf("answer = %d %s, want 504", status, body)
	}
}

func TestADownloadIsAnsweredAfterTheServersWriteTimeout(t *testing.T) {
	messageStore := lateMediaStore(t, func(context.Context) ([]byte, error) {
		time.Sleep(300 * time.Millisecond)
		return []byte("note"), nil
	})
	if status, body := askForDownload(t, messageStore, 100*time.Millisecond); status != http.StatusOK {
		t.Fatalf("answer = %d %s", status, body)
	}
}

func TestAnAutomaticDownloadMayTakeItsTime(t *testing.T) {
	messageStore := lateMediaStore(t, func(ctx context.Context) ([]byte, error) {
		if _, limited := ctx.Deadline(); limited {
			t.Error("a large file on a slow connection would never be saved")
		}
		return []byte("note"), nil
	})
	if success, _, _, _, err := downloadMediaForMessage(nil, messageStore, "note", lateChat); !success || err != nil {
		t.Fatalf("not saved: %v", err)
	}
}
