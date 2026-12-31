// `whatsapp-bridge health` is a container's health check: the MCP server's port accepts and
// this bridge says that WhatsApp answers it. It only reads, and exits without opening the store.
package main

import (
	"cmp"
	"fmt"
	"net"
	"net/http"
	"os"
	"strings"
	"time"
)

const healthTimeout = 3 * time.Second

// checkHealth never puts the token in what it returns: the error is shown by `docker inspect`.
func checkHealth() error {
	address := net.JoinHostPort(
		cmp.Or(os.Getenv("WHATSAPP_MCP_HOST"), "127.0.0.1"),
		cmp.Or(os.Getenv("WHATSAPP_MCP_PORT"), "8000"))
	conn, err := net.DialTimeout("tcp", address, healthTimeout)
	if err != nil {
		return fmt.Errorf("MCP server: %w", err)
	}
	_ = conn.Close()

	// Not loadOrCreateBridgeToken: a check must not make a token.
	token := strings.TrimSpace(os.Getenv("WHATSAPP_BRIDGE_TOKEN"))
	if token == "" {
		data, err := os.ReadFile(tokenFilePath)
		if err != nil {
			return fmt.Errorf("bridge token: %w", err)
		}
		token = strings.TrimSpace(string(data))
	}
	url := "http://127.0.0.1:" + cmp.Or(os.Getenv("WHATSAPP_BRIDGE_PORT"), "8080") + "/api/health"
	req, err := http.NewRequest(http.MethodGet, url, nil)
	if err != nil {
		return fmt.Errorf("bridge: %w", err)
	}
	req.Header.Set("Authorization", "Bearer "+token)
	// No proxy: the token stays inside the container.
	client := http.Client{Timeout: healthTimeout, Transport: &http.Transport{Proxy: nil}}
	resp, err := client.Do(req)
	if err != nil {
		return fmt.Errorf("bridge: %w", err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("bridge: status %d", resp.StatusCode)
	}
	return nil
}
