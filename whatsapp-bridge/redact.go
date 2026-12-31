package main

import (
	"fmt"
	"io"
	"reflect"
	"regexp"
	"strings"
	"time"

	waLog "go.mau.fi/whatsmeow/util/log"
)

var (
	// A node printed as XML holds whatever WhatsApp sent: names, a group's subject and
	// description. Only its tag is left, also where an error quotes it.
	logNode    = regexp.MustCompile(`(?s)<([A-Za-z_][\w:.-]*)[\s/>].*>`)
	logAddress = regexp.MustCompile(`[0-9A-Za-z._:+-]+@(s\.whatsapp\.net|c\.us|lid|g\.us|newsletter|broadcast|hosted\.lid|hosted|bot|msgr|interop)`)
	// A link to a file carries the signature that opens it. Its host stays.
	logURL = regexp.MustCompile(`(https?://[^\s/"'?#]+)[^\s"']*`)
	// A phone number on its own, with the device whatsmeow adds: 15550100123_1:4. The word
	// boundaries spare the digits inside a message's id. The first half is a WhatsApp version,
	// which stays: it is what a refused client is mended with.
	logNumber = regexp.MustCompile(`\b2\.[0-9]{4}\.[0-9]+\b|\b[0-9]{7,}(_[0-9]+)?(:[0-9]+)?\b`)
)

func redactText(s string) string {
	s = logNode.ReplaceAllString(s, "<$1>")
	s = logURL.ReplaceAllString(s, "$1/?")
	s = logAddress.ReplaceAllString(s, "?@$1")
	return logNumber.ReplaceAllStringFunc(s, func(found string) string {
		if strings.Contains(found, ".") {
			return found
		}
		return "?"
	})
}

// redactedArg formats its value as the verb asks and then takes the private parts out.
type redactedArg struct{ value any }

func (a redactedArg) Format(f fmt.State, verb rune) {
	_, _ = io.WriteString(f, redactText(fmt.Sprintf(fmt.FormatString(f, verb), a.value)))
}

// redactLine leaves numbers, sizes and times as they are: a number that names somebody
// reaches a log as text, so everything that is not plainly a quantity is redacted.
func redactLine(format string, args []any) string {
	// %T never calls Format, so such a line is redacted as a whole.
	if strings.Contains(format, "%T") {
		return redactText(fmt.Sprintf(format, args...))
	}
	safe := make([]any, len(args))
	for i, arg := range args {
		safe[i] = redactedArg{arg}
		if _, ok := arg.(time.Time); ok {
			safe[i] = arg
			continue
		}
		switch reflect.ValueOf(arg).Kind() {
		case reflect.Bool, reflect.Float32, reflect.Float64,
			reflect.Int, reflect.Int8, reflect.Int16, reflect.Int32, reflect.Int64,
			reflect.Uint, reflect.Uint8, reflect.Uint16, reflect.Uint32, reflect.Uint64:
			safe[i] = arg
		}
	}
	return fmt.Sprintf(format, safe...)
}

// redactingLogger is for every logger of the bridge and of whatsmeow, whose lines say
// whom they are about.
type redactingLogger struct{ next waLog.Logger }

// redacting wraps a logger once: a line redacted twice would lose its sizes.
func redacting(l waLog.Logger) waLog.Logger {
	if _, done := l.(redactingLogger); done || l == nil {
		return l
	}
	return redactingLogger{l}
}

func (l redactingLogger) Warnf(f string, a ...any)  { l.next.Warnf("%s", redactLine(f, a)) }
func (l redactingLogger) Errorf(f string, a ...any) { l.next.Errorf("%s", redactLine(f, a)) }
func (l redactingLogger) Infof(f string, a ...any)  { l.next.Infof("%s", redactLine(f, a)) }
func (l redactingLogger) Debugf(f string, a ...any) { l.next.Debugf("%s", redactLine(f, a)) }
func (l redactingLogger) Sub(m string) waLog.Logger { return redactingLogger{l.next.Sub(m)} }
