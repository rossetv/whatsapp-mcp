package main

import (
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
)

func TestCheckHealth(t *testing.T) {
	const token = "0123456789abcdef-secret"
	status := http.StatusOK
	bridge := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/health" || r.Header.Get("Authorization") != "Bearer "+token {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.WriteHeader(status)
	}))
	defer bridge.Close()
	mcp, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = mcp.Close() }()

	port := func(address string) string {
		_, p, _ := net.SplitHostPort(address)
		return p
	}
	t.Chdir(t.TempDir())
	t.Setenv("WHATSAPP_BRIDGE_TOKEN", "")
	t.Setenv("WHATSAPP_MCP_HOST", "127.0.0.1")
	t.Setenv("WHATSAPP_MCP_PORT", port(mcp.Addr().String()))
	t.Setenv("WHATSAPP_BRIDGE_PORT", port(bridge.Listener.Addr().String()))

	fails := func(name, want string) {
		t.Helper()
		err := checkHealth()
		if err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("%s: got %v, want an error with %q", name, err, want)
		} else if strings.Contains(err.Error(), token) {
			t.Errorf("%s: the token is in the error", name)
		}
	}

	fails("no token file", "bridge token")
	if _, err := os.Stat(tokenFilePath); !os.IsNotExist(err) {
		t.Fatal("the check made a token file")
	}
	if err := os.Mkdir("store", 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(tokenFilePath, []byte(token+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := checkHealth(); err != nil {
		t.Fatalf("healthy: %v", err)
	}
	status = http.StatusServiceUnavailable
	fails("WhatsApp not connected", "status 503")
	status = http.StatusOK

	_ = mcp.Close()
	fails("MCP server down", "MCP server")
}
