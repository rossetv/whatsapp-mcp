package main

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"hash/crc32"
	"image"
	"image/color"
	"image/gif"
	"image/jpeg"
	"image/png"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
)

const (
	previewTestToken = "preview-test-token"
	previewTestChat  = "15551234567@s.whatsapp.net"
)

// previewStore holds one message, whose attachment is file.
func previewStore(t *testing.T, mediaType string, file []byte) *MessageStore {
	t.Helper()
	t.Chdir(t.TempDir())
	messageStore := newTestMessageStore(t)
	timestamp := time.Date(2026, time.March, 4, 12, 0, 0, 0, time.UTC)
	if err := messageStore.StoreChat(previewTestChat, "", timestamp); err != nil {
		t.Fatalf("store chat: %v", err)
	}
	if err := messageStore.StoreMessage(
		"picture", previewTestChat, previewTestChat, "", timestamp, false,
		mediaType, "", "https://example.invalid/media", []byte("media-key"),
		make([]byte, 32), make([]byte, 32), 1, "",
	); err != nil {
		t.Fatalf("store message: %v", err)
	}
	original := downloadMediaData
	downloadMediaData = func(*whatsmeow.Client, *MediaDownloader) ([]byte, error) { return file, nil }
	t.Cleanup(func() { downloadMediaData = original })
	return messageStore
}

func previewRequest(address string, maxDimension int) *http.Request {
	body := fmt.Sprintf(`{"message_id":"picture","chat_jid":%q,"max_dimension":%d}`, previewTestChat, maxDimension)
	request := httptest.NewRequest(http.MethodPost, address+"/api/preview", strings.NewReader(body))
	request.RequestURI = "" // set for a server, and refused by a client
	request.Header.Set("Authorization", "Bearer "+previewTestToken)
	return request
}

// previewServer serves the bridge's REST API with one stored message, whose attachment is file.
func previewServer(t *testing.T, mediaType string, file []byte) func(maxDimension int) *httptest.ResponseRecorder {
	t.Helper()
	messageStore := previewStore(t, mediaType, file)
	mux := newRESTMux(newTestClient(&mockLIDStore{}), messageStore, 8080, previewTestToken, nil)
	return func(maxDimension int) *httptest.ResponseRecorder {
		answer := httptest.NewRecorder()
		mux.ServeHTTP(answer, previewRequest("http://localhost:8080", maxDimension))
		return answer
	}
}

func shownPicture(t *testing.T, answer *httptest.ResponseRecorder) image.Image {
	t.Helper()
	if answer.Code != http.StatusOK || answer.Header().Get("Content-Type") != "image/jpeg" {
		t.Fatalf("answer = %d %s: %.200s", answer.Code, answer.Header().Get("Content-Type"), answer.Body)
	}
	picture, err := jpeg.Decode(answer.Body)
	if err != nil {
		t.Fatalf("the answer is not a JPEG: %v", err)
	}
	return picture
}

func refusal(t *testing.T, answer *httptest.ResponseRecorder) string {
	t.Helper()
	var said DownloadMediaResponse
	if err := json.Unmarshal(answer.Body.Bytes(), &said); err != nil {
		t.Fatalf("answer = %d, not JSON: %v", answer.Code, err)
	}
	if answer.Code != http.StatusUnprocessableEntity || said.Success {
		t.Fatalf("answer = %d %+v, want a refusal", answer.Code, said)
	}
	return said.Message
}

// halves is a picture that is red on the left, and on the right blue or, if clear is set, transparent.
func halves(w, h int, clear bool) *image.NRGBA {
	picture := image.NewNRGBA(image.Rect(0, 0, w, h))
	for y := range h {
		for x := range w {
			switch {
			case x < w/2:
				picture.SetNRGBA(x, y, color.NRGBA{R: 0xff, A: 0xff})
			case !clear:
				picture.SetNRGBA(x, y, color.NRGBA{B: 0xff, A: 0xff})
			}
		}
	}
	return picture
}

func encoded(t *testing.T, encode func(io.Writer) error) []byte {
	t.Helper()
	var file bytes.Buffer
	if err := encode(&file); err != nil {
		t.Fatalf("encode: %v", err)
	}
	return file.Bytes()
}

// greyJPEG writes a JPEG of w by h pixels in one grey. Every bit of its scans is 0: a block's DC
// coefficient takes one and, in a baseline picture, the end of the block another.
func greyJPEG(w, h, scans int, progressive bool) []byte {
	file := []byte{0xff, 0xd8, 0xff, 0xdb, 0, 67, 0}
	file = append(file, bytes.Repeat([]byte{1}, 64)...)
	frame, lastCoefficient, bitsPerBlock := byte(0xc0), byte(63), 2
	if progressive {
		frame, lastCoefficient, bitsPerBlock = 0xc2, 0, 1
	}
	file = append(file, 0xff, frame, 0, 17, 8, byte(h>>8), byte(h), byte(w>>8), byte(w), 3, 1, 0x22, 0, 2, 0x11, 0, 3, 0x11, 0)
	for _, table := range []byte{0x00, 0x10} {
		file = append(file, 0xff, 0xc4, 0, 20, table, 1)
		file = append(file, make([]byte, 16)...)
	}
	blocks := ((w + 15) / 16) * ((h + 15) / 16) * 6
	for range scans {
		file = append(file, 0xff, 0xda, 0, 12, 3, 1, 0, 2, 0, 3, 0, 0, lastCoefficient, 0)
		file = append(file, make([]byte, (blocks*bitsPerBlock+7)/8)...)
	}
	return append(file, 0xff, 0xd9)
}

// pngHeader is a PNG of w by h pixels that ends where the pixels would start.
func pngHeader(w, h int) []byte {
	chunk := binary.BigEndian.AppendUint32([]byte("IHDR"), uint32(w))
	chunk = binary.BigEndian.AppendUint32(chunk, uint32(h))
	chunk = append(chunk, 8, 6, 0, 0, 0)
	file := append([]byte("\x89PNG\r\n\x1a\n"), 0, 0, 0, 13)
	return binary.BigEndian.AppendUint32(append(file, chunk...), crc32.ChecksumIEEE(chunk))
}

func TestPreviewIsNeverLargerThanAsked(t *testing.T) {
	// 400 by 200 pixels of transparent green, which Go cannot encode.
	clearWebP, err := hex.DecodeString("524946461a000000574542505650384c0d0000002f8fc13110e87f010a5080020000")
	if err != nil {
		t.Fatal(err)
	}
	blackAndWhite, err := hex.DecodeString("524946463a00000057454250565038202e0000003003009d012a400020003eb550a14ba724a321ac0800e016896900005c19a212cd0000fef5e4fcff48ea10000000")
	if err != nil {
		t.Fatal(err)
	}
	black := color.RGBA{A: 0xff}
	red, blue, white, grey := color.RGBA{0xff, 0, 0, 0xff}, color.RGBA{0, 0, 0xff, 0xff}, color.RGBA{0xff, 0xff, 0xff, 0xff}, color.RGBA{0x80, 0x80, 0x80, 0xff}
	for _, tc := range []struct {
		name         string
		file         []byte
		maxDimension int
		w, h         int
		left, right  color.RGBA
	}{
		{"JPEG", encoded(t, func(w io.Writer) error { return jpeg.Encode(w, halves(1080, 1440, false), nil) }), 256, 192, 256, red, blue},
		{"baseline JPEG with a scan for each component", greyJPEG(1080, 1440, 3, false), 256, 192, 256, grey, grey},
		{"progressive JPEG", greyJPEG(1080, 1440, 10, true), 256, 192, 256, grey, grey},
		{"transparent PNG", encoded(t, func(w io.Writer) error { return png.Encode(w, halves(900, 300, true)) }), 256, 256, 85, red, white},
		{"GIF", encoded(t, func(w io.Writer) error { return gif.Encode(w, halves(600, 600, false), nil) }), 100, 100, 100, red, blue},
		{"transparent WebP", clearWebP, 256, 256, 128, white, white},
		{"lossy WebP", blackAndWhite, 32, 32, 16, black, white},
		{"a small picture", encoded(t, func(w io.Writer) error { return png.Encode(w, halves(40, 20, false)) }), 2048, 40, 20, red, blue},
		{"a thin picture", encoded(t, func(w io.Writer) error { return png.Encode(w, halves(3000, 1, false)) }), 256, 256, 1, red, blue},
		{"a phone photo of 50 megapixels", greyJPEG(8192, 6144, 1, false), 1024, 1024, 768, grey, grey},
	} {
		t.Run(tc.name, func(t *testing.T) {
			picture := shownPicture(t, previewServer(t, "document", tc.file)(tc.maxDimension))
			if got := picture.Bounds().Size(); got != image.Pt(tc.w, tc.h) {
				t.Fatalf("size = %v, want %dx%d", got, tc.w, tc.h)
			}
			for x, want := range map[int]color.RGBA{tc.w / 4: tc.left, tc.w * 3 / 4: tc.right} {
				got := color.RGBAModel.Convert(picture.At(x, tc.h/2)).(color.RGBA)
				for _, pair := range [][2]uint8{{got.R, want.R}, {got.G, want.G}, {got.B, want.B}} {
					if difference := int(pair[0]) - int(pair[1]); difference < -12 || difference > 12 {
						t.Fatalf("pixel at x=%d is %v, want %v", x, got, want)
					}
				}
			}
		})
	}
}

// redThenClear is a WebP frame of 64 by 32 pixels, lossy and with its own alpha: red on the left, transparent on the right.
const redThenClear = "414c504814000000110f30ff1111422c98cc5f3a84de88fe47157c0356503820400000005003009d012a400020003f398ebe56af29a6a3ac0801e027096300d0cc216ec7757c5000fee4017eb8b9b230d7ffe378fee53fc53e3d105dfad8aa5840000000"

// animatedWebP is a WebP of 128 by 64 pixels whose one frame has this place, size and content.
func animatedWebP(x, y, w, h int, content []byte) []byte {
	three := func(n int) []byte { return []byte{byte(n), byte(n >> 8), byte(n >> 16)} }
	chunk := func(name string, parts ...[]byte) []byte {
		body := bytes.Join(parts, nil)
		return append(binary.LittleEndian.AppendUint32([]byte(name), uint32(len(body))), body...)
	}
	return chunk("RIFF", []byte("WEBP"),
		chunk("VP8X", []byte{0x12, 0, 0, 0}, three(127), three(63)),
		chunk("ANIM", make([]byte, 6)),
		chunk("ANMF", three(x/2), three(y/2), three(w-1), three(h-1), three(100), []byte{0}, content))
}

func TestPreviewShowsAFirstFrameWhereItLies(t *testing.T) {
	frame, err := hex.DecodeString(redThenClear)
	if err != nil {
		t.Fatal(err)
	}
	moving := &gif.GIF{Config: image.Config{Width: 128, Height: 64}, Delay: []int{10}}
	still := image.NewPaletted(image.Rect(64, 32, 128, 64), color.Palette{color.RGBA{0xff, 0, 0, 0xff}, color.Transparent})
	for i := range still.Pix {
		still.Pix[i] = uint8(i % 64 / 32)
	}
	moving.Image = append(moving.Image, still)
	for name, file := range map[string][]byte{
		"WebP": animatedWebP(64, 32, 64, 32, frame),
		"GIF":  encoded(t, func(w io.Writer) error { return gif.EncodeAll(w, moving) }),
	} {
		t.Run(name, func(t *testing.T) {
			picture := shownPicture(t, previewServer(t, "sticker", file)(64))
			if got := picture.Bounds().Size(); got != image.Pt(64, 32) {
				t.Fatalf("size = %v, want the canvas at half its size, 64x32", got)
			}
			for at, want := range map[image.Point]string{{X: 40, Y: 24}: "red", {X: 58, Y: 24}: "white", {X: 8, Y: 8}: "white"} {
				r, g, _, _ := picture.At(at.X, at.Y).RGBA()
				if got := map[bool]string{true: "white", false: "red"}[g>>8 > 0xe0]; r>>8 < 0xd0 || got != want {
					t.Errorf("pixel %v is %v, want %s", at, picture.At(at.X, at.Y), want)
				}
			}
		})
	}
}

func TestPreviewRefusesAFrameThatLies(t *testing.T) {
	frame, err := hex.DecodeString(redThenClear)
	if err != nil {
		t.Fatal(err)
	}
	whole := animatedWebP(0, 0, 64, 32, frame)
	cutShort := bytes.Clone(whole)
	binary.LittleEndian.PutUint32(cutShort[bytes.Index(whole, []byte("ANMF"))+4:], 1<<32-1)
	for name, file := range map[string][]byte{
		"outside its canvas":           animatedWebP(66, 0, 64, 32, frame),
		"with a size it does not have": animatedWebP(0, 0, 128, 64, frame),
		"longer than its file":         cutShort,
		"without a picture":            animatedWebP(0, 0, 64, 32, nil),
		"missing":                      whole[:bytes.Index(whole, []byte("ANMF"))],
	} {
		t.Run(name, func(t *testing.T) {
			if got := refusal(t, previewServer(t, "sticker", file)(64)); !strings.Contains(got, "damaged") {
				t.Fatalf("message = %q", got)
			}
		})
	}
}

func TestPreviewRefusesWhatCouldBringTheBridgeDown(t *testing.T) {
	image.RegisterFormat("broken", "BROKEN", nil, func(io.Reader) (image.Config, error) { panic("index out of range") })
	whole := greyJPEG(1600, 1600, 1, false)
	// The decoder goes by the first frame header, and reads every scan before it stumbles over a second one.
	disguised := greyJPEG(64, 64, 4, false)
	progressive := greyJPEG(64, 64, 1, true)
	header := bytes.Index(progressive, []byte{0xff, 0xc2})
	disguised = append(disguised[:len(disguised)-2], progressive[header:]...)
	for _, tc := range []struct {
		name string
		file []byte
		want string
	}{
		{"a header that claims a huge picture", pngHeader(60000, 60000), "60000 x 60000"},
		{"a picture that is all one row, whose memory its area does not tell", pngHeader(65536, 1), "65535"},
		{"a header whose size overflows", pngHeader(1<<31-1, 1<<31-1), "damaged"},
		{"a progressive JPEG, which takes more memory than a baseline one of its size", greyJPEG(8192, 6144, 1, true), "26 megapixels"},
		{"a small JPEG that repeats its scan", greyJPEG(64, 64, 31, true), "more scans"},
		{"a baseline JPEG, which has one scan for each of its components at most", greyJPEG(64, 64, 4, false), "more scans"},
		{"a baseline JPEG that ends as a progressive one", disguised, "more scans"},
		{"a file that is too heavy", append(whole, make([]byte, maxPreviewFileBytes)...), "32 MB"},
		{"a decoder that panics", []byte("BROKEN"), "damaged"},
		{"a truncated picture", whole[:len(whole)/2], "damaged"},
		{"a video", []byte("\x00\x00\x00\x18ftypmp42"), "not a JPEG, PNG, GIF or WebP"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := refusal(t, previewServer(t, "document", tc.file)(256)); !strings.Contains(got, tc.want) {
				t.Fatalf("message = %q, want %q in it", got, tc.want)
			}
		})
	}
	shownPicture(t, previewServer(t, "image", whole)(256))
}

func TestJPEGCostSeesWhatTheDecoderWillCopy(t *testing.T) {
	cmyk := []byte{0xff, 0xd8, 0xff, 0xc2, 0, 20, 8, 0, 8, 0, 8, 4, 0xf0, 0x11, 0, 0xf1, 0x11, 0, 0xf2, 0x11, 0, 0xf3, 0x11, 0}
	adobeRGB := append([]byte{0xff, 0xd8, 0xff, 0xee, 0, 14}, "Adobe\x00\x64\x00\x00\x00\x00\x00"...)
	adobeRGB = append(adobeRGB, greyJPEG(8, 8, 1, false)[2:]...)
	for _, tc := range []struct {
		name string
		file []byte
		want int
	}{
		{"baseline", greyJPEG(8, 8, 1, false), 4},
		{"progressive with halved colour", greyJPEG(8, 8, 1, true), 10},
		{"progressive CMYK", cmyk, 24},
		{"RGB", adobeRGB, 8},
	} {
		if got, _ := jpegCost(tc.file); got != tc.want {
			t.Errorf("%s: %d bytes for a pixel, want %d", tc.name, got, tc.want)
		}
	}
}

func TestPreviewDecodesOnePictureAtATime(t *testing.T) {
	path := t.TempDir() + "/picture"
	if err := os.WriteFile(path, greyJPEG(16, 16, 1, false), 0o600); err != nil {
		t.Fatal(err)
	}
	previewSlot <- struct{}{}
	ctx, cancel := context.WithTimeout(t.Context(), 20*time.Millisecond)
	defer cancel()
	_, err := previewFile(ctx, path, 256)
	<-previewSlot
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("a second picture was decoded beside the first: err = %v", err)
	}
	if _, err := previewFile(t.Context(), path, 256); err != nil {
		t.Fatalf("nothing is shown once the first is done: %v", err)
	}
}

func TestPreviewAnswersAfterTheServersWriteTimeout(t *testing.T) {
	messageStore := previewStore(t, "image", greyJPEG(16, 16, 1, false))
	server := httptest.NewUnstartedServer(newRESTMux(newTestClient(&mockLIDStore{}), messageStore, 8080, previewTestToken, nil))
	server.Config.WriteTimeout = 100 * time.Millisecond
	server.Start()
	defer server.Close()

	previewSlot <- struct{}{} // another picture is being decoded
	time.AfterFunc(300*time.Millisecond, func() { <-previewSlot })
	request := previewRequest(server.URL, 256)
	request.Host = "localhost:8080"
	answer, err := server.Client().Do(request)
	if err != nil {
		t.Fatalf("no answer to a picture that had to wait: %v", err)
	}
	defer func() { _ = answer.Body.Close() }()
	if answer.StatusCode != http.StatusOK {
		t.Fatalf("answer = %d", answer.StatusCode)
	}
}

func TestPreviewChecksTheRequest(t *testing.T) {
	ask := previewServer(t, "image", greyJPEG(16, 16, 1, false))
	for _, maxDimension := range []int{-1, 0, 2049} {
		if answer := ask(maxDimension); answer.Code != http.StatusBadRequest {
			t.Errorf("max_dimension %d: answer = %d, want 400", maxDimension, answer.Code)
		}
	}
}
