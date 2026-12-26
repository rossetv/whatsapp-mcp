package main

import (
	"context"
	"errors"
	"io"
	"io/fs"
	"net/http"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
	"unsafe"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/store"
)

const tooLargeWords = "larger than 64 MB, so it is not fetched"

type mediaServer struct{ length int64 }

func (s mediaServer) RoundTrip(*http.Request) (*http.Response, error) {
	return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(io.LimitReader(zeros{}, s.length))}, nil
}

// servingClient downloads through the bridge's media client from a server whose every file is length bytes.
func servingClient(length int64) *whatsmeow.Client {
	client := connectedClient()
	cache := reflect.ValueOf(client).Elem().FieldByName("mediaConnCache")
	reflect.NewAt(cache.Type(), unsafe.Pointer(cache.UnsafeAddr())).Elem().Set(reflect.ValueOf(&whatsmeow.MediaConn{
		Hosts: []whatsmeow.MediaConnHost{{Hostname: "media.example.test"}}, TTL: 3600, FetchedAt: time.Now(),
	}))
	client.SetMediaHTTPClient(mediaHTTPClient(mediaServer{length}))
	return client
}

// statedLength stores a message whose sender states that its file is length bytes long.
func statedLength(t *testing.T, length uint64) *MessageStore {
	t.Helper()
	messageStore := lateMediaStore(t, func(context.Context) ([]byte, error) { return []byte("note"), nil })
	if err := messageStore.StoreMediaInfo("note", lateChat, "https://mmg.whatsapp.net/media",
		[]byte("key"), make([]byte, 32), []byte(strings.Repeat("e", 32)), length); err != nil {
		t.Fatal(err)
	}
	return messageStore
}

func assertNoChatFiles(t *testing.T) {
	t.Helper()
	err := filepath.WalkDir("store", func(path string, entry fs.DirEntry, err error) error {
		if err == nil && !entry.IsDir() && !strings.Contains(entry.Name(), ".db") {
			t.Errorf("left on disk: %s", path)
		}
		return err
	})
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		t.Fatal(err)
	}
}

func TestADownloadOfAFileStatedAsOver64MBIsRefusedBeforeItIsFetched(t *testing.T) {
	messageStore := statedLength(t, 64<<20+1)
	fetchMedia = func(context.Context, *whatsmeow.Client, *MediaDownloader) ([]byte, error) {
		t.Error("the file was fetched")
		return []byte("note"), nil
	}
	status, body := askForDownload(t, messageStore, time.Minute)
	if status != http.StatusRequestEntityTooLarge || !strings.Contains(body, tooLargeWords) {
		t.Fatalf("answer = %d %s", status, body)
	}
	assertNoChatFiles(t)
}

func TestADownloadOfAFileStatedAs64MBIsFetched(t *testing.T) {
	if status, body := askForDownload(t, statedLength(t, 64<<20), time.Minute); status != http.StatusOK {
		t.Fatalf("answer = %d %s", status, body)
	}
}

func TestADownloadEndsOnceItRunsPast64MB(t *testing.T) {
	realFetch := fetchMedia
	messageStore := statedLength(t, 1)
	fetchMedia = realFetch
	// Encryption adds up to 16 bytes of padding and 10 of a check code.
	const longest = 64<<20 + 26
	for _, test := range []struct {
		length  int64
		refused bool
	}{{longest, false}, {longest + 1, true}} {
		// Zeros never pass the hash check, so the longest file that is read whole still fails.
		_, _, _, _, err := downloadMedia(servingClient(test.length), messageStore, "note", lateChat)
		if err == nil || strings.Contains(err.Error(), tooLargeWords) != test.refused {
			t.Errorf("%d bytes: %v, refused should be %v", test.length, err, test.refused)
		}
		assertNoChatFiles(t)
	}
}

func assertCapsMedia(t *testing.T, client *whatsmeow.Client) {
	t.Helper()
	// whatsmeow has no getter for the client it fetches media with.
	field := reflect.ValueOf(client).Elem().FieldByName("mediaHTTP")
	media := *(**http.Client)(unsafe.Pointer(field.UnsafeAddr()))
	if _, capped := media.Transport.(cappedMedia); !capped {
		t.Errorf("media is fetched through %T, which has no cap", media.Transport)
	}
}

func TestAClientCapsItsDownloads(t *testing.T) {
	assertCapsMedia(t, newWhatsAppClient(&store.Device{}, nil))
}

func TestTheClientOfANewPairingCapsItsDownloads(t *testing.T) {
	c := newConnectionManager(false)
	defer c.cancel()
	c.client.Store(whatsmeow.NewClient(&store.Device{Deleted: true}, nil))
	c.replaceDeletedClient(func() *store.Device { return &store.Device{} }, func(*whatsmeow.Client) {})
	assertCapsMedia(t, c.client.Load())
}

func TestADownloadThatIsNoChatFileIsNotCapped(t *testing.T) {
	const length = 65 << 20
	response, err := mediaHTTPClient(mediaServer{length}).Get("https://media.example.test/history")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = response.Body.Close() }()
	if read, err := io.Copy(io.Discard, response.Body); read != length || err != nil {
		t.Fatalf("read %d of %d: %v", read, int64(length), err)
	}
}
