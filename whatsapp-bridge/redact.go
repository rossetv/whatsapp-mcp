package main

import (
	"fmt"
	"regexp"

	waLog "go.mau.fi/whatsmeow/util/log"
)

// whatsmeow writes its own log lines, with whom they are about: an address holds a phone
// number, and a node's notify attribute a person's name.
var (
	logAddress = regexp.MustCompile(`[0-9A-Za-z._:+-]+@(s\.whatsapp\.net|c\.us|lid|g\.us|newsletter|broadcast)`)
	logName    = regexp.MustCompile(`notify="[^"]*"`)
)

type redactingLogger struct{ next waLog.Logger }

func redacted(format string, args []interface{}) string {
	line := logAddress.ReplaceAllString(fmt.Sprintf(format, args...), "?@$1")
	return logName.ReplaceAllString(line, `notify="?"`)
}

func (l redactingLogger) Warnf(f string, a ...interface{})  { l.next.Warnf("%s", redacted(f, a)) }
func (l redactingLogger) Errorf(f string, a ...interface{}) { l.next.Errorf("%s", redacted(f, a)) }
func (l redactingLogger) Infof(f string, a ...interface{})  { l.next.Infof("%s", redacted(f, a)) }
func (l redactingLogger) Debugf(f string, a ...interface{}) { l.next.Debugf("%s", redacted(f, a)) }
func (l redactingLogger) Sub(module string) waLog.Logger    { return redactingLogger{l.next.Sub(module)} }
