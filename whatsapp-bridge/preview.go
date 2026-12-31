package main

// Pictures shrunk by the bridge itself, for an MCP server without ffmpeg.
//
// Anybody may send a picture, and this process holds the WhatsApp session, so
// what a picture costs is worked out from its headers before it is decoded.

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"image"
	"image/color"
	"image/draw"
	_ "image/gif" // registers the decoder
	"image/jpeg"
	_ "image/png" // registers the decoder
	"io"
	"net/http"
	"os"
	"runtime/debug"
	"time"

	"go.mau.fi/whatsmeow"
	_ "golang.org/x/image/webp" // registers the decoder
)

const (
	maxPreviewDimension = 2048
	maxPreviewFileBytes = 32 << 20
	// maxPreviewMemory leaves most of a 1 GB container to the session: 67 megapixels at 4 bytes each.
	maxPreviewMemory = 256 << 20
	// maxPreviewSide bounds what is held for one row, which the area does not tell. No JPEG or GIF has a longer one.
	maxPreviewSide = 1<<16 - 1
	// maxProgressiveScans is well above the ten or so of a real progressive JPEG.
	maxProgressiveScans = 30
	// previewAnswerTimeout is as long as the MCP server waits; pictures queue for their turn.
	previewAnswerTimeout = 2 * time.Minute
	previewQuality       = 85
)

var (
	errPreviewFormat  = errors.New("this is not a JPEG, PNG, GIF or WebP picture")
	errPreviewDamaged = errors.New("the picture is damaged or of a kind that cannot be read")
	errPreviewBytes   = fmt.Errorf("the message's file is larger than the %d MB limit", maxPreviewFileBytes>>20)
	errPreviewScans   = errors.New("the picture is a JPEG with more scans than a real one has")
)

// previewSlot lets one picture or PDF be worked on at a time.
var previewSlot = make(chan struct{}, 1)

// PreviewRequest is the body of POST /api/preview.
type PreviewRequest struct {
	MessageID    string `json:"message_id"`
	ChatJID      string `json:"chat_jid"`
	MaxDimension int    `json:"max_dimension"`
}

// mediaRequest is a request for something made out of a message's attachment.
type mediaRequest interface {
	message() (messageID, chatJID string)
	check() error
	answer(ctx context.Context, path string) (contentType string, body []byte, err error)
}

func (req *PreviewRequest) message() (string, string) { return req.MessageID, req.ChatJID }

func (req *PreviewRequest) check() error {
	if req.MaxDimension < 1 || req.MaxDimension > maxPreviewDimension {
		return fmt.Errorf("max_dimension must be from 1 to %d", maxPreviewDimension)
	}
	return nil
}

func (req *PreviewRequest) answer(ctx context.Context, path string) (string, []byte, error) {
	preview, err := previewFile(ctx, path, req.MaxDimension)
	return "image/jpeg", preview, err
}

// registerPreviewEndpoint wires POST /api/preview onto an existing mux. It answers a JPEG.
func registerPreviewEndpoint(mux *http.ServeMux, auth func(http.HandlerFunc) http.HandlerFunc, client *whatsmeow.Client, messageStore *MessageStore) {
	registerMediaEndpoint(mux, "/api/preview", auth, client, messageStore, func() mediaRequest { return &PreviewRequest{} })
}

// registerMediaEndpoint answers what newRequest makes of a message's attachment,
// or a DownloadMediaResponse that says why there is nothing.
func registerMediaEndpoint(mux *http.ServeMux, pattern string, auth func(http.HandlerFunc) http.HandlerFunc, client *whatsmeow.Client, messageStore *MessageStore, newRequest func() mediaRequest) {
	mux.HandleFunc(pattern, auth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
			return
		}

		if err := http.NewResponseController(w).SetWriteDeadline(time.Now().Add(previewAnswerTimeout)); err != nil {
			fmt.Printf("Warning: could not extend the preview deadline: %v\n", err)
		}

		refuse := func(status int, message string) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(status)
			_ = json.NewEncoder(w).Encode(DownloadMediaResponse{Message: message})
		}

		req := newRequest()
		if err := json.NewDecoder(r.Body).Decode(req); err != nil {
			refuse(http.StatusBadRequest, "Invalid request format")
			return
		}
		messageID, chatJID := req.message()
		if messageID == "" || chatJID == "" {
			refuse(http.StatusBadRequest, "Message ID and Chat JID are required")
			return
		}
		if err := req.check(); err != nil {
			refuse(http.StatusBadRequest, err.Error())
			return
		}

		_, _, _, path, err := downloadMedia(client, messageStore, messageID, chatJID)
		if err != nil {
			refuse(http.StatusInternalServerError, fmt.Sprintf("Failed to download media: %v", err))
			return
		}
		contentType, body, err := req.answer(r.Context(), path)
		if err != nil {
			refuse(http.StatusUnprocessableEntity, err.Error())
			return
		}
		w.Header().Set("Content-Type", contentType)
		_, _ = w.Write(body)
	}))
}

// previewFile returns the picture at path as a JPEG whose longer side is at most limit.
func previewFile(ctx context.Context, path string, limit int) ([]byte, error) {
	release, err := takePreviewSlot(ctx)
	if err != nil {
		return nil, err
	}
	defer release()

	data, err := readPreviewFile(path)
	if err != nil {
		return nil, err
	}
	return renderPreview(data, limit)
}

// takePreviewSlot waits for the turn to work on an attachment; release ends it.
func takePreviewSlot(ctx context.Context) (release func(), err error) {
	select {
	case previewSlot <- struct{}{}:
	case <-ctx.Done():
		return nil, ctx.Err()
	}
	return func() {
		debug.FreeOSMemory() // or the next one would come on top of this one
		<-previewSlot
	}, nil
}

func readPreviewFile(path string) ([]byte, error) {
	file, err := os.Open(path)
	if err != nil {
		return nil, errors.New("the message's file cannot be opened")
	}
	defer func() { _ = file.Close() }()
	info, err := file.Stat()
	if err != nil {
		return nil, errors.New("the message's file cannot be read")
	}
	if info.Size() > maxPreviewFileBytes {
		return nil, errPreviewBytes
	}
	data := make([]byte, info.Size())
	if _, err := io.ReadFull(file, data); err != nil {
		return nil, errors.New("the message's file cannot be read")
	}
	return data, nil
}

func renderPreview(data []byte, limit int) (preview []byte, err error) {
	defer func() {
		if recover() != nil {
			preview, err = nil, errPreviewDamaged
		}
	}()

	config, format, err := image.DecodeConfig(bytes.NewReader(data))
	if errors.Is(err, image.ErrFormat) {
		return nil, errPreviewFormat
	}
	if err != nil || config.Width < 1 || config.Height < 1 {
		return nil, errPreviewDamaged
	}
	perPixel, err := previewCost(format, config.ColorModel, data)
	if err != nil {
		return nil, err
	}
	if max(config.Width, config.Height) > maxPreviewSide {
		return nil, fmt.Errorf("the picture is too large: %d x %d pixels, and the limit for a side is %d",
			config.Width, config.Height, maxPreviewSide)
	}
	// Divided, since the product can overflow on a 32-bit machine.
	if config.Width > maxPreviewMemory/perPixel/config.Height {
		return nil, fmt.Errorf("the picture is too large: %d x %d pixels, and the limit for its kind is %d megapixels",
			config.Width, config.Height, maxPreviewMemory/perPixel/1_000_000)
	}

	canvas := image.Rect(0, 0, config.Width, config.Height)
	still, at := io.Reader(bytes.NewReader(data)), image.Point{}
	if format == "webp" && isAnimatedWebP(data) {
		if still, at, err = firstWebPFrame(data, canvas); err != nil {
			return nil, err
		}
	}
	picture, _, err := image.Decode(still)
	if err != nil {
		return nil, errPreviewDamaged
	}
	if format == "webp" {
		widenColours(picture)
	}
	var out bytes.Buffer
	if err := jpeg.Encode(&out, shrinkOnWhite(picture, canvas.Sub(at), limit), &jpeg.Options{Quality: previewQuality}); err != nil {
		return nil, err
	}
	return out.Bytes(), nil
}

func isAnimatedWebP(data []byte) bool {
	return len(data) > 20 && string(data[12:16]) == "VP8X" && data[20]&2 != 0
}

// firstWebPFrame wraps the first frame of an animated WebP as a still one, since x/image/webp reads no other,
// and tells where on the canvas it lies. The decoder checks the frame's size against the picture inside it.
func firstWebPFrame(data []byte, canvas image.Rectangle) (still io.Reader, at image.Point, err error) {
	for rest := data[12:]; len(rest) >= 8; {
		name, claimed := string(rest[:4]), binary.LittleEndian.Uint32(rest[4:])
		rest = rest[8:]
		if uint64(claimed) > uint64(len(rest)) {
			break
		}
		size := int(claimed)
		chunk := rest[:size]
		rest = rest[min(size+size%2, len(rest)):]
		if name != "ANMF" {
			continue
		}
		if len(chunk) < 20 {
			break
		}
		three := func(i int) int { return int(chunk[i]) | int(chunk[i+1])<<8 | int(chunk[i+2])<<16 }
		at = image.Pt(2*three(0), 2*three(3))
		if !(image.Rectangle{Min: at, Max: at.Add(image.Pt(three(6)+1, three(9)+1))}).In(canvas) {
			break
		}
		frame := chunk[16:]
		header := binary.LittleEndian.AppendUint32([]byte("RIFF"), uint32(22+len(frame)))
		header = append(header, "WEBPVP8X\x0a\x00\x00\x00\x00\x00\x00\x00"...)
		if string(frame[:4]) == "ALPH" {
			header[20] = 0x10
		}
		header = append(header, chunk[6:12]...)
		return io.MultiReader(bytes.NewReader(header), bytes.NewReader(frame)), at, nil
	}
	return nil, image.Point{}, errPreviewDamaged
}

// widenColours corrects a lossy WebP, which keeps brightness in 16 to 235 and colour in 16 to 240: Go takes
// all such pictures for a JPEG's, where both go from 0 to 255, and would show white as grey.
func widenColours(picture image.Image) {
	var planes *image.YCbCr
	switch lossy := picture.(type) {
	case *image.YCbCr:
		planes = lossy
	case *image.NYCbCrA:
		planes = &lossy.YCbCr
	default:
		return
	}
	var brightness, colour [256]uint8
	for i := range 256 {
		brightness[i] = uint8(min(255, max(0, i-16)*255/219))
		colour[i] = uint8(min(255, max(0, 128+(i-128)*255/224)))
	}
	for i, value := range planes.Y {
		planes.Y[i] = brightness[value]
	}
	for i := range planes.Cb {
		planes.Cb[i], planes.Cr[i] = colour[planes.Cb[i]], colour[planes.Cr[i]]
	}
}

// previewCost returns the most bytes that decoding holds for each pixel, never
// less than 4 so that the memory limit also bounds the time.
func previewCost(format string, model color.Model, data []byte) (perPixel int, err error) {
	switch format {
	case "jpeg":
		return jpegCost(data)
	case "gif":
		return 4, nil
	case "png":
		// Twice the picture, since an interlaced one is decoded in parts and then merged.
		switch model {
		case color.Gray16Model, color.RGBA64Model, color.NRGBA64Model:
			return 16, nil
		}
		return 8, nil
	}
	// Lossless WebP can hold two copies of 4 bytes.
	return 8, nil
}

// jpegCost walks a JPEG's markers in the way image/jpeg does. The decoder goes over
// the whole picture again for each scan, and a progressive JPEG keeps 4 bytes for
// every sample of every component until the last one. Any other JPEG has at most one
// scan for each component.
func jpegCost(data []byte) (perPixel int, err error) {
	perPixel = 4
	scans, mostScans := 0, 0
	converted := false // RGB and CMYK are copied into a second picture
walk:
	for i := 2; i+3 < len(data); {
		marker := data[i+1]
		switch {
		case data[i] != 0xff || marker == 0xff:
			i++
			continue
		case marker == 0x00 || marker >= 0xd0 && marker <= 0xd7: // no length follows
			i += 2
			continue
		}
		size := int(data[i+2])<<8 | int(data[i+3])
		if marker == 0xd9 || size < 2 {
			break walk
		}
		segment := data[i+4 : max(i+4, min(i+2+size, len(data)))]
		switch marker {
		case 0xc0, 0xc1, 0xc2:
			if mostScans > 0 || len(segment) < 6 || len(segment) < 6+3*int(segment[5]) {
				break walk // the decoder goes no further either
			}
			var ids []byte
			samples, across, down := 0, 1, 1
			for part := segment[6 : 6+3*int(segment[5])]; len(part) > 0; part = part[3:] {
				h, v := int(part[1]>>4), int(part[1]&15)
				ids = append(ids, part[0])
				samples += h * v
				across, down = max(across, h), max(down, v)
			}
			converted = converted || len(ids) == 4 || string(ids) == "RGB"
			mostScans = len(ids)
			if marker == 0xc2 {
				mostScans = maxProgressiveScans
				perPixel += (4*samples + across*down - 1) / (across * down)
			}
		case 0xda:
			scans++
		case 0xee:
			converted = converted || len(segment) >= 12 && string(segment[:5]) == "Adobe" && segment[11] == 0
		}
		i += 2 + size
	}
	if scans > mostScans {
		return 0, errPreviewScans
	}
	if converted {
		perPixel += 4
	}
	return perPixel, nil
}

// shrinkOnWhite draws the part of src that from covers on white, its longer side at most
// limit, each new pixel the average of what it covers. It goes row by row, because the
// scalers in x/image/draw hold 32 bytes for every source row and new column: 400 MB for
// a large photo.
func shrinkOnWhite(src image.Image, from image.Rectangle, limit int) *image.RGBA {
	fromW, fromH := from.Dx(), from.Dy()
	w, h := fromW, fromH
	if longer := max(w, h); longer > limit {
		w, h = max(1, w*limit/longer), max(1, h*limit/longer)
	}
	dst := image.NewRGBA(image.Rect(0, 0, w, h))
	row := image.NewRGBA(image.Rect(0, 0, fromW, 1))
	across := make([]uint64, 3*w) // the source row, shrunk to the new width
	sums := make([]uint64, 3*w)   // the new row so far
	area := uint64(fromW) * uint64(fromH)

	y, roomY := 0, fromH
	for fromY := range fromH {
		draw.Draw(row, row.Rect, image.White, image.Point{}, draw.Src)
		draw.Draw(row, row.Rect, src, from.Min.Add(image.Pt(0, fromY)), draw.Over)

		clear(across)
		x, roomX := 0, fromW
		for fromX := range fromW {
			pixel := row.Pix[4*fromX : 4*fromX+3]
			for rest := w; rest > 0; {
				part := min(rest, roomX)
				across[3*x] += uint64(pixel[0]) * uint64(part)
				across[3*x+1] += uint64(pixel[1]) * uint64(part)
				across[3*x+2] += uint64(pixel[2]) * uint64(part)
				rest, roomX = rest-part, roomX-part
				if roomX == 0 {
					x, roomX = x+1, fromW
				}
			}
		}

		for rest := h; rest > 0; {
			part := min(rest, roomY)
			for i, sum := range across {
				sums[i] += sum * uint64(part)
			}
			rest, roomY = rest-part, roomY-part
			if roomY == 0 {
				for x := range w {
					pixel := dst.Pix[y*dst.Stride+4*x:]
					for c := range 3 {
						pixel[c] = uint8((sums[3*x+c] + area/2) / area)
					}
					pixel[3] = 0xff
				}
				clear(sums)
				y, roomY = y+1, fromH
			}
		}
	}
	return dst
}
