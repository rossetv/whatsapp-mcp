package main

// PDF pages as text and pictures.
//
// Anybody may send a PDF, and this process holds the WhatsApp session, so PDFium
// runs compiled to WebAssembly: it sees no files, and its memory and time are bounded.

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"image"
	"image/draw"
	"image/jpeg"
	"io"
	"net/http"
	"runtime/debug"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/klippa-app/go-pdfium"
	"github.com/klippa-app/go-pdfium/enums"
	pdfiumerrors "github.com/klippa-app/go-pdfium/errors"
	"github.com/klippa-app/go-pdfium/references"
	"github.com/klippa-app/go-pdfium/requests"
	"github.com/klippa-app/go-pdfium/webassembly"
	"github.com/tetratelabs/wazero"
	"github.com/tetratelabs/wazero/api"
	"github.com/tetratelabs/wazero/experimental"
	"go.mau.fi/whatsmeow"
)

const (
	// An answer stops before the page that would take it over any of these; the first always goes in.
	maxPDFAnswerPictures = 512 << 10
	maxPDFAnswerText     = 60_000
	maxPDFAnswerPages    = 20
	pdfDimension         = 1024
	// A page with fewer letters and digits than this is read from its picture, so the picture is larger.
	fewPDFLetters    = 200
	pdfScanDimension = 1568
	pdfQuality       = 70
)

var (
	// pdfTimeout is for one answer. A var, so that a test can shorten it.
	pdfTimeout = 30 * time.Second
	// pdfCache keeps PDFium compiled: the first use takes over a second, later ones milliseconds.
	pdfCache = wazero.NewCompilationCache()

	errPDFDamaged = errors.New("this is not a PDF, or it is damaged")
	errPDFLocked  = errors.New("the PDF is locked with a password")
	errPDFSealed  = errors.New("the PDF is locked in a way that cannot be opened here")
	errPDFEmpty   = errors.New("the PDF has no pages")
)

// PDFRequest is the body of POST /api/pdf. Page is the first one wanted, and
// MaxDimension 0 leaves the size of each picture to the bridge.
type PDFRequest struct {
	PreviewRequest
	Page int `json:"page"`
}

// PDFResponse holds as many pages as fit in one answer, out of Pages in the file.
type PDFResponse struct {
	Pages int       `json:"pages"`
	Shown []PDFPage `json:"shown"`
}

// PDFPage is one page: its text, and a JPEG of how it looks. A damaged one has neither.
type PDFPage struct {
	Page    int    `json:"page"`
	Text    string `json:"text"`
	Cut     bool   `json:"cut,omitempty"`
	Damaged bool   `json:"damaged,omitempty"`
	Picture []byte `json:"picture"`
}

func (req *PDFRequest) check() error {
	if req.Page < 0 {
		return errors.New("page must be 1 or more")
	}
	if req.MaxDimension < 0 || req.MaxDimension > maxPreviewDimension {
		return fmt.Errorf("max_dimension must be from 1 to %d", maxPreviewDimension)
	}
	return nil
}

func (req *PDFRequest) answer(ctx context.Context, path string) (string, []byte, error) {
	release, err := takePreviewSlot(ctx)
	if err != nil {
		return "", nil, err
	}
	defer release()

	data, err := readPreviewFile(path)
	if err != nil {
		return "", nil, err
	}
	pages, err := renderPDF(ctx, data, max(req.Page, 1), req.MaxDimension)
	if err != nil {
		return "", nil, err
	}
	body, err := json.Marshal(pages)
	return "application/json", body, err
}

// registerPDFEndpoint wires POST /api/pdf onto an existing mux. It answers a PDFResponse.
func registerPDFEndpoint(mux *http.ServeMux, auth func(http.HandlerFunc) http.HandlerFunc, client *whatsmeow.Client, messageStore *MessageStore) {
	registerMediaEndpoint(mux, "/api/pdf", auth, client, messageStore, func() mediaRequest { return &PDFRequest{} })
}

// fixedMemory is the sandbox's memory in one block: memory that grows is copied,
// and a hostile PDF then takes several times the limit.
type fixedMemory []byte

func (m fixedMemory) Reallocate(size uint64) []byte {
	if size > uint64(len(m)) {
		return nil
	}
	return m[:size]
}

func (fixedMemory) Free() {}

// pdfiumConfig is the sandbox PDFium runs in. Without an FSConfig of our own, go-pdfium mounts the whole disk.
func pdfiumConfig(ctx context.Context) webassembly.Config {
	return webassembly.Config{
		Context: experimental.WithMemoryAllocator(ctx, experimental.MemoryAllocatorFunc(func(_, most uint64) experimental.LinearMemory {
			return fixedMemory(make([]byte, most))
		})),
		MaxTotal: 1,
		MaxIdle:  1,
		FSConfig: wazero.NewFSConfig(),
		Stdout:   io.Discard,
		Stderr:   io.Discard,
		RuntimeConfig: wazero.NewRuntimeConfig().
			WithCoreFeatures(api.CoreFeaturesV2 | experimental.CoreFeaturesExceptionHandling).
			WithMemoryLimitPages(maxPreviewMemory >> 16). // pages of 64 KB
			WithCloseOnContextDone(true).
			WithCompilationCache(pdfCache),
	}
}

func pdfTooMuch(page int) error {
	return fmt.Errorf("it took too long or too much memory to show page %d", page)
}

// allDamaged is said of the pages from first to last. It invites no further call:
// a file can claim a million pages that are not there.
func allDamaged(first, last, pages int) error {
	said := fmt.Sprintf("page %d is damaged", first)
	if last > first {
		said = fmt.Sprintf("the pages from %d to %d are damaged", first, last)
	}
	if last < pages {
		said += ", so those after them were not tried"
	}
	return errors.New(said)
}

// renderPDF returns the pages of data from first on that fit in one answer.
func renderPDF(ctx context.Context, data []byte, first, dimension int) (answer *PDFResponse, err error) {
	ctx, stop := context.WithCancel(ctx)
	defer stop()
	// The engine's own errors carry its stack trace, so the caller never gets one.
	defer func() {
		if recover() != nil {
			answer, err = nil, pdfTooMuch(first)
		}
	}()

	pool, err := webassembly.Init(pdfiumConfig(ctx))
	if err != nil {
		fmt.Printf("Warning: PDFium did not start: %v\n", err)
		return nil, errors.New("the PDF reader could not be started")
	}
	defer func() { _ = pool.Close() }()
	debug.FreeOSMemory()             // compiling leaves much behind
	time.AfterFunc(pdfTimeout, stop) // never called off, since closing runs the engine too

	instance, err := pool.GetInstanceWithContext(ctx)
	if err != nil {
		return nil, pdfTooMuch(first)
	}
	doc, err := instance.OpenDocument(&requests.OpenDocument{File: &data})
	switch {
	case errors.Is(err, pdfiumerrors.ErrPassword):
		return nil, errPDFLocked
	case errors.Is(err, pdfiumerrors.ErrSecurity):
		return nil, errPDFSealed
	case ctx.Err() != nil:
		return nil, pdfTooMuch(first)
	case err != nil:
		return nil, errPDFDamaged
	}
	count, err := instance.FPDF_GetPageCount(&requests.FPDF_GetPageCount{Document: doc.Document})
	if err != nil {
		return nil, errPDFDamaged
	}
	if count.PageCount < 1 {
		return nil, errPDFEmpty
	}
	if first > count.PageCount {
		noun := "pages"
		if count.PageCount == 1 {
			noun = "page"
		}
		return nil, fmt.Errorf("page %d was asked for, but the PDF has only %d %s", first, count.PageCount, noun)
	}

	answer = &PDFResponse{Pages: count.PageCount}
	pictures, characters, readable := 0, 0, false
	last := min(count.PageCount, first+maxPDFAnswerPages-1)
	for number := first; number <= last; number++ {
		page, err := renderPDFPage(instance, doc.Document, number, dimension)
		switch {
		case err == nil:
			readable = true
		case ctx.Err() == nil && !strings.Contains(err.Error(), "wasm error"):
			page = PDFPage{Page: number, Damaged: true} // the engine can go on
		case len(answer.Shown) > 0:
			return answer, nil // the next call starts at this page, and gets its error
		case number < count.PageCount:
			return nil, fmt.Errorf("%w; page %d may still be shown, but stop if it is refused too", pdfTooMuch(number), number+1)
		default:
			return nil, pdfTooMuch(number)
		}
		pictures += len(page.Picture)
		characters += utf8.RuneCountInString(page.Text)
		if len(answer.Shown) > 0 && (pictures > maxPDFAnswerPictures || characters > maxPDFAnswerText) {
			break
		}
		answer.Shown = append(answer.Shown, page)
	}
	if !readable {
		return nil, allDamaged(first, last, count.PageCount)
	}
	return answer, nil
}

func renderPDFPage(instance pdfium.Pdfium, doc references.FPDF_DOCUMENT, number, dimension int) (PDFPage, error) {
	page := requests.Page{ByIndex: &requests.PageByIndex{Document: doc, Index: number - 1}}
	text, cut, err := pdfText(instance, page)
	if err != nil {
		return PDFPage{}, err
	}
	if dimension == 0 {
		dimension = pdfDimension
		if lettersAndDigits(text) < fewPDFLetters {
			dimension = pdfScanDimension
		}
	}
	rendered, err := instance.RenderPageInPixels(&requests.RenderPageInPixels{
		Page: page, Width: dimension, Height: dimension,
		// These three together show what was filled into a form.
		RenderFlags: enums.FPDF_RENDER_FLAG_ANNOT, RenderForm: true, Document: &doc,
	})
	if err != nil {
		return PDFPage{}, err
	}
	defer rendered.Cleanup() // the picture is the engine's memory until here
	shown := rendered.Result.RenderedImage
	if rendered.Result.HasTransparency {
		shown = onWhite(shown)
	}
	var picture bytes.Buffer
	if err := jpeg.Encode(&picture, shown, &jpeg.Options{Quality: pdfQuality}); err != nil {
		return PDFPage{}, err
	}
	return PDFPage{Page: number, Text: text, Cut: cut, Picture: picture.Bytes()}, nil
}

// onWhite puts white paper behind a page that blends. PDFium leaves such a page
// transparent, which a JPEG shows as black, and its colours are not multiplied by alpha.
func onWhite(page image.Image) image.Image {
	if straight, ok := page.(*image.RGBA); ok {
		page = &image.NRGBA{Pix: straight.Pix, Stride: straight.Stride, Rect: straight.Rect}
	}
	paper := image.NewRGBA(page.Bounds())
	draw.Draw(paper, paper.Rect, image.White, image.Point{}, draw.Src)
	draw.Draw(paper, paper.Rect, page, page.Bounds().Min, draw.Over)
	return paper
}

// pdfText reads at most maxPDFAnswerText characters of a page, and tells whether there were more.
func pdfText(instance pdfium.Pdfium, page requests.Page) (text string, cut bool, err error) {
	loaded, err := instance.FPDFText_LoadPage(&requests.FPDFText_LoadPage{Page: page})
	if err != nil {
		return "", false, err
	}
	defer func() {
		_, _ = instance.FPDFText_ClosePage(&requests.FPDFText_ClosePage{TextPage: loaded.TextPage})
	}()
	count, err := instance.FPDFText_CountChars(&requests.FPDFText_CountChars{TextPage: loaded.TextPage})
	if err != nil || count.Count <= 0 {
		return "", false, err
	}
	read, err := instance.FPDFText_GetText(&requests.FPDFText_GetText{TextPage: loaded.TextPage, Count: min(count.Count, maxPDFAnswerText)})
	if err != nil {
		return "", false, err
	}
	return cleanPDFText(read.Text), count.Count > maxPDFAnswerText, nil
}

func cleanPDFText(text string) string {
	text = strings.Map(func(r rune) rune {
		if r == '\x02' || r == '\ufffe' { // PDFium's marks for a hyphen that ends a line
			return '-'
		}
		// Nor what a person looking at the page would not see: tags, and marks that reorder text.
		hidden := (r >= 0xE0000 && r <= 0xE007F) || unicode.Is(unicode.Bidi_Control, r)
		if hidden || (unicode.IsControl(r) && r != '\n' && r != '\t') {
			return -1
		}
		return r
	}, strings.ToValidUTF8(text, ""))
	return strings.TrimRightFunc(text, unicode.IsSpace)
}

func lettersAndDigits(text string) (n int) {
	for _, r := range text {
		if unicode.IsLetter(r) || unicode.IsDigit(r) {
			n++
		}
	}
	return n
}
