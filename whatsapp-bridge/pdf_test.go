package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"image"
	"image/jpeg"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/tetratelabs/wazero"
)

const (
	pdfA4      = "0 0 595 842"
	pdfCatalog = "<</Type/Catalog/Pages 2 0 R>>"
	pdfOnePage = "<</Type/Pages/Count 1/Kids[3 0 R]>>"
	pdfFont    = "<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"
)

// madePDF builds a file from objects 1 to n; object 1 is the catalog.
func madePDF(trailer string, objects ...string) []byte {
	var b bytes.Buffer
	var offsets []int
	b.WriteString("%PDF-1.6\n")
	for _, object := range objects {
		offsets = append(offsets, b.Len())
		fmt.Fprintf(&b, "%d 0 obj\n%s\nendobj\n", len(offsets), object)
	}
	table := b.Len()
	fmt.Fprintf(&b, "xref\n0 %d\n0000000000 65535 f \n", len(offsets)+1)
	for _, offset := range offsets {
		fmt.Fprintf(&b, "%010d 00000 n \n", offset)
	}
	fmt.Fprintf(&b, "trailer<</Size %d/Root 1 0 R%s>>\nstartxref\n%d\n%%%%EOF", len(offsets)+1, trailer, table)
	return b.Bytes()
}

func pdfStream(dictionary, content string) string {
	return fmt.Sprintf("<<%s/Length %d>>stream\n%s\nendstream", dictionary, len(content), content)
}

// pdfPageObject is an A4 page whose content is object contents.
func pdfPageObject(contents int, resources, extra string) string {
	return fmt.Sprintf("<</Type/Page/Parent 2 0 R/MediaBox[%s]/Resources<<%s>>/Contents %d 0 R%s>>", pdfA4, resources, contents, extra)
}

// textPDF has one page for each content, written with the font F1.
func textPDF(contents ...string) []byte {
	kids := ""
	objects := []string{pdfCatalog, "", pdfFont}
	for _, content := range contents {
		number := len(objects) + 1
		kids += fmt.Sprintf("%d 0 R ", number)
		objects = append(objects, pdfPageObject(number+1, "/Font<</F1 3 0 R>>", ""), pdfStream("", content))
	}
	objects[1] = fmt.Sprintf("<</Type/Pages/Count %d/Kids[%s]>>", len(contents), kids)
	return madePDF("", objects...)
}

func pdfLine(text string) string {
	return "BT /F1 24 Tf 50 700 Td (" + text + ") Tj ET"
}

// askPDF serves one stored document and returns what asks /api/pdf about it.
func askPDF(t *testing.T, file []byte) func(fields string) *httptest.ResponseRecorder {
	t.Helper()
	mux := newRESTMux(newTestClient(&mockLIDStore{}), previewStore(t, "document", file), 8080, previewTestToken, nil)
	return func(fields string) *httptest.ResponseRecorder {
		body := fmt.Sprintf(`{"message_id":"picture","chat_jid":%q%s}`, previewTestChat, fields)
		request := httptest.NewRequest(http.MethodPost, "http://localhost:8080/api/pdf", strings.NewReader(body))
		request.Header.Set("Authorization", "Bearer "+previewTestToken)
		answer := httptest.NewRecorder()
		mux.ServeHTTP(answer, request)
		return answer
	}
}

func shownPages(t *testing.T, answer *httptest.ResponseRecorder) PDFResponse {
	t.Helper()
	var pages PDFResponse
	if answer.Code != http.StatusOK || answer.Header().Get("Content-Type") != "application/json" {
		t.Fatalf("answer = %d: %.300s", answer.Code, answer.Body)
	}
	if err := json.Unmarshal(answer.Body.Bytes(), &pages); err != nil || len(pages.Shown) == 0 {
		t.Fatalf("no pages in the answer (%v): %.300s", err, answer.Body)
	}
	return pages
}

func pagePicture(t *testing.T, page PDFPage) image.Image {
	t.Helper()
	picture, err := jpeg.Decode(bytes.NewReader(page.Picture))
	if err != nil {
		t.Fatalf("page %d has no JPEG: %v", page.Page, err)
	}
	return picture
}

// darkPixels counts in the band of the picture from top to bottom, in hundredths of its height.
func darkPixels(picture image.Image, top, bottom int) (dark int) {
	size := picture.Bounds().Size()
	for y := size.Y * top / 100; y < size.Y*bottom/100; y++ {
		for x := range size.X {
			if red, _, _, _ := picture.At(x, y).RGBA(); red < 0x4000 {
				dark++
			}
		}
	}
	return dark
}

func TestPDFGivesTextAndPictureOfAPage(t *testing.T) {
	long := strings.Repeat("A made-up line of words. ", 2)
	var lines strings.Builder
	lines.WriteString("BT /F1 10 Tf 20 800 Td ")
	for range 10 {
		fmt.Fprintf(&lines, "(%s) Tj 0 -14 Td ", long)
	}
	lines.WriteString("ET")

	// PDFium leaves the paper of a page that blends transparent; it must still come out white.
	transparent := madePDF("", pdfCatalog, pdfOnePage,
		pdfPageObject(4, "/ExtGState<</G <</BM/Screen>>>>", ""),
		pdfStream("", "/G gs 1 0 0 rg 50 50 200 200 re f"))

	for name, test := range map[string]struct {
		file   []byte
		fields string
		text   string
		height int
	}{
		"a page of text":             {textPDF(lines.String()), "", "A made-up line of words.", 1024},
		"a page with little text":    {textPDF(pdfLine("Hello page")), "", "Hello page", 1568},
		"a page without text":        {transparent, "", "", 1568},
		"a size that was asked for":  {textPDF(pdfLine("Hello page")), `,"max_dimension":300`, "Hello page", 300},
		"the size asked for is kept": {textPDF(lines.String()), `,"max_dimension":2048`, "A made-up", 2048},
	} {
		t.Run(name, func(t *testing.T) {
			pages := shownPages(t, askPDF(t, test.file)(test.fields))
			page := pages.Shown[0]
			if pages.Pages != 1 || page.Page != 1 || page.Cut || !strings.Contains(page.Text, test.text) || (test.text == "") != (page.Text == "") {
				t.Fatalf("page = %d of %d, cut %v, text %.80q", page.Page, pages.Pages, page.Cut, page.Text)
			}
			if strings.ContainsRune(page.Text, '\r') {
				t.Fatalf("the text keeps carriage returns: %q", page.Text)
			}
			picture := pagePicture(t, page)
			if height := picture.Bounds().Dy(); height != test.height {
				t.Fatalf("height = %d, want %d", height, test.height)
			}
			if red, green, blue, _ := picture.At(1, 1).RGBA(); red < 0xf000 || green < 0xf000 || blue < 0xf000 {
				t.Fatalf("the corner is not white: %x %x %x", red, green, blue)
			}
		})
	}
}

func TestPDFShowsAFilledFormField(t *testing.T) {
	form := madePDF("",
		"<</Type/Catalog/Pages 2 0 R/AcroForm<</NeedAppearances true/Fields[6 0 R]/DR<</Font<</F1 5 0 R>>>>/DA(/F1 24 Tf 0 g)>>>>",
		pdfOnePage, pdfPageObject(4, "/Font<</F1 5 0 R>>", "/Annots[6 0 R]"), pdfStream("", ""), pdfFont,
		"<</Type/Annot/Subtype/Widget/FT/Tx/T(n)/V(FILLED VALUE)/F 4/Rect[50 500 450 540]/DA(/F1 24 Tf 0 g)>>")

	picture := pagePicture(t, shownPages(t, askPDF(t, form)("")).Shown[0])

	// The field lies 36 to 41 hundredths down the page.
	if dark := darkPixels(picture, 35, 42); dark < 100 {
		t.Fatalf("the field's value is not in the picture: %d dark pixels", dark)
	}
}

func TestPDFStopsAtTheBudgetAndGoesOnFromThePage(t *testing.T) {
	// 25,000 characters to a page, so that the third would pass the limit of 60,000.
	full := "BT /F1 1 Tf 10 800 Td " + strings.Repeat("("+strings.Repeat("a", 250)+") Tj 0 -2 Td ", 100) + "ET"
	// Noise does not shrink, so few such pictures fit in 512 KB.
	noise := make([]byte, 0, 1<<17)
	for i, seed := 0, uint32(1); i < 1<<16; i++ {
		seed = seed*1664525 + 1013904223
		noise = fmt.Appendf(noise, "%02x", seed>>24)
	}
	noisy := []string{pdfCatalog, "<</Type/Pages/Count 4/Kids[3 0 R 3 0 R 3 0 R 3 0 R]>>",
		pdfPageObject(4, "/XObject<</I 5 0 R>>", ""), pdfStream("", "q 595 0 0 842 0 0 cm /I Do Q"),
		pdfStream("/Type/XObject/Subtype/Image/Width 256/Height 256/ColorSpace/DeviceGray/BitsPerComponent 8/Filter/ASCIIHexDecode", string(noise))}

	for name, file := range map[string][]byte{"text": textPDF(full, full, full, full), "pictures": madePDF("", noisy...)} {
		t.Run(name, func(t *testing.T) {
			ask := askPDF(t, file)
			first := shownPages(t, ask(""))
			if first.Pages != 4 || len(first.Shown) >= 4 || first.Shown[0].Page != 1 {
				t.Fatalf("first answer shows %d pages of %d", len(first.Shown), first.Pages)
			}
			pictures, characters := 0, 0
			for _, page := range first.Shown {
				pictures, characters = pictures+len(page.Picture), characters+len(page.Text)
			}
			if len(first.Shown) > 1 && (pictures > maxPDFAnswerPictures || characters > maxPDFAnswerText) {
				t.Fatalf("the answer is over the budget: %d bytes, %d characters", pictures, characters)
			}
			next := len(first.Shown) + 1
			if got := shownPages(t, ask(fmt.Sprintf(`,"page":%d`, next))).Shown[0].Page; got != next {
				t.Fatalf("asked for page %d, got %d", next, got)
			}
		})
	}
}

func TestPDFTextKeepsAHyphenAtTheEndOfALine(t *testing.T) {
	file := textPDF("BT /F1 24 Tf 50 700 Td (Reference INV-) Tj 0 -28 Td (2031 is made up) Tj ET")

	if text := shownPages(t, askPDF(t, file)("")).Shown[0].Text; !strings.Contains(text, "INV-2031") {
		t.Fatalf("text = %q", text)
	}
}

func TestPDFCutsTheTextOfAPage(t *testing.T) {
	huge := "BT /F1 1 Tf 10 800 Td " + strings.Repeat("("+strings.Repeat("a", 250)+") Tj 0 -2 Td ", 300) + "ET"

	page := shownPages(t, askPDF(t, textPDF(huge))("")).Shown[0]

	if !page.Cut || len(page.Text) > maxPDFAnswerText || len(page.Text) < maxPDFAnswerText/2 {
		t.Fatalf("cut = %v, %d characters", page.Cut, len(page.Text))
	}
}

// damagedPDF has a good first page, and says it has count pages.
func damagedPDF(count int) []byte {
	return madePDF("", pdfCatalog, fmt.Sprintf("<</Type/Pages/Count %d/Kids[3 0 R 9 0 R]>>", count),
		pdfPageObject(4, "", ""), pdfStream("", ""))
}

func TestPDFStepsOverADamagedPage(t *testing.T) {
	file := madePDF("", pdfCatalog, "<</Type/Pages/Count 3/Kids[3 0 R 9 0 R 3 0 R]>>", pdfPageObject(4, "", ""), pdfStream("", ""))

	shown := shownPages(t, askPDF(t, file)("")).Shown

	if len(shown) != 3 || shown[0].Damaged || !shown[1].Damaged || shown[1].Page != 2 || shown[2].Damaged {
		t.Fatalf("shown = %+v, want the second of three damaged", shown)
	}
	pagePicture(t, shown[2])
}

func TestPDFShowsAFewPagesHoweverSmall(t *testing.T) {
	file := textPDF(make([]string, maxPDFAnswerPages+5)...)

	if shown := shownPages(t, askPDF(t, file)(`,"max_dimension":10`)).Shown; len(shown) != maxPDFAnswerPages {
		t.Fatalf("%d pages in one answer, want %d", len(shown), maxPDFAnswerPages)
	}
}

func TestPDFTextLeavesOutWhatAPersonWouldNotSee(t *testing.T) {
	if got := cleanPDFText("a\U000E0041b\u202Ec\x07\td\n "); got != "abc\td" {
		t.Fatalf("text = %q", got)
	}
}

func TestPDFRefusesInPlainWords(t *testing.T) {
	locked := madePDF("/Encrypt<</Filter/Standard/V 1/R 2/P -4/O<"+strings.Repeat("41", 32)+">/U<"+strings.Repeat("42", 32)+">>>/ID[<00><00>]",
		pdfCatalog, pdfOnePage, pdfPageObject(4, "", ""), pdfStream("", ""))
	sealed := madePDF("/Encrypt<</Filter/Adobe.PubSec/V 1>>/ID[<00><00>]",
		pdfCatalog, pdfOnePage, pdfPageObject(4, "", ""), pdfStream("", ""))

	for name, test := range map[string]struct {
		file   []byte
		fields string
		status int
		want   string
	}{
		"a password":        {locked, "", 422, "the PDF is locked with a password"},
		"damaged":           {[]byte("%PDF-1.4\nnot really"), "", 422, "this is not a PDF, or it is damaged"},
		"no pages":          {madePDF("", pdfCatalog, "<</Type/Pages/Count 0/Kids[]>>"), "", 422, "the PDF has no pages"},
		"a certificate":     {sealed, "", 422, "the PDF is locked in a way that cannot be opened here"},
		"a damaged page":    {damagedPDF(2), `,"page":2`, 422, "page 2 is damaged"},
		"damaged pages":     {damagedPDF(9), `,"page":3`, 422, "the pages from 3 to 9 are damaged"},
		"a false count":     {damagedPDF(1_000_000), `,"page":3`, 422, "the pages from 3 to 22 are damaged, so those after them were not tried"},
		"past the end":      {textPDF(""), `,"page":3`, 422, "page 3 was asked for, but the PDF has only 1 page"},
		"a negative page":   {nil, `,"page":-1`, 400, "page must be 1 or more"},
		"too small a size":  {nil, `,"max_dimension":-1`, 400, "max_dimension must be from 1 to 2048"},
		"too large a size":  {nil, `,"max_dimension":2049`, 400, "max_dimension must be from 1 to 2048"},
		"a word for a page": {nil, `,"page":"two"`, 400, "Invalid request format"},
	} {
		t.Run(name, func(t *testing.T) {
			answer := askPDF(t, test.file)(test.fields)
			var said DownloadMediaResponse
			if err := json.Unmarshal(answer.Body.Bytes(), &said); err != nil || said.Success {
				t.Fatalf("answer = %d %.200s, want a refusal", answer.Code, answer.Body)
			}
			if answer.Code != test.status || said.Message != test.want {
				t.Fatalf("answer = %d %q, want %d %q", answer.Code, said.Message, test.status, test.want)
			}
		})
	}
}

// hostilePDF draws forms that each draw the next ten times over: 10^9 fills. Its second page is blank.
func hostilePDF() []byte {
	objects := []string{pdfCatalog, "<</Type/Pages/Count 2/Kids[3 0 R 14 0 R]>>", pdfPageObject(4, "/XObject<</X 5 0 R>>", ""), pdfStream("", "/X Do")}
	for i := range 9 {
		body := strings.Repeat("/X Do ", 10)
		resources := fmt.Sprintf("/Resources<</XObject<</X %d 0 R>>>>", 6+i)
		if i == 8 {
			body, resources = "0 0 500 500 re f", ""
		}
		objects = append(objects, pdfStream("/Type/XObject/Subtype/Form/BBox[0 0 595 842]"+resources, body))
	}
	return madePDF("", append(objects, pdfPageObject(15, "", ""), pdfStream("", ""))...)
}

func TestPDFGivesUpOnAPageThatCostsTooMuch(t *testing.T) {
	// Each of these fills is blended on its own, which takes minutes.
	slow := madePDF("", pdfCatalog, pdfOnePage, pdfPageObject(4, "/ExtGState<</G <</ca 0.5/BM/Luminosity>>>>", ""),
		pdfStream("", "/G gs "+strings.Repeat("1 0 0 rg 0 0 595 842 re f\n", 200_000)))
	original := pdfTimeout
	pdfTimeout = 4 * time.Second
	t.Cleanup(func() { pdfTimeout = original })

	for name, test := range map[string]struct {
		file []byte
		rest string
	}{"a bomb": {hostilePDF(), "; page 2 may still be shown, but stop if it is refused too"}, "a slow page": {slow, ""}} {
		t.Run(name, func(t *testing.T) {
			answer := askPDF(t, test.file)("")
			want := "it took too long or too much memory to show page 1" + test.rest
			if got := refusal(t, answer); answer.Code != http.StatusUnprocessableEntity || got != want {
				t.Fatalf("answer = %d %q", answer.Code, got)
			}
			shownPages(t, askPDF(t, textPDF(pdfLine("Still here")))(""))
			if test.rest != "" {
				shownPages(t, askPDF(t, test.file)(`,"page":2`))
			}
		})
	}

	t.Run("a later page", func(t *testing.T) {
		two := textPDF(pdfLine("Quick"), "/G gs "+strings.Repeat("1 0 0 rg 0 0 595 842 re f\n", 200_000))
		two = bytes.Replace(two, []byte("/Font<</F1 3 0 R>>"), []byte("/Font<</F1 3 0 R>>/ExtGState<</G <</ca 0.5/BM/Luminosity>>>>"), 2)

		pages := shownPages(t, askPDF(t, two)(""))

		if pages.Pages != 2 || len(pages.Shown) != 1 {
			t.Fatalf("shown %d pages of %d, want the first of two", len(pages.Shown), pages.Pages)
		}
	})
}

// go-pdfium mounts the whole disk unless it is given a file system, and this one has nothing mounted.
func TestPDFSandboxHasNoFiles(t *testing.T) {
	config := pdfiumConfig(t.Context())
	if config.FSConfig == nil || !reflect.DeepEqual(config.FSConfig, wazero.NewFSConfig()) {
		t.Fatalf("the sandbox is given a file system: %#v", config.FSConfig)
	}
}
