//go:build integration

package integration

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"testing"
	"time"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
)

func apiBase() string {
	if u := os.Getenv("API_URL"); u != "" {
		return u
	}
	return "http://localhost:8080"
}

func TestE2E_HealthAuthAndCatalogFlow(t *testing.T) {
	client := &http.Client{Timeout: 5 * time.Second}
	base := apiBase()

	// 1. Проверка доступности API и подключений к БД/Redis
	resp, err := client.Get(base + "/api/health")
	require.NoError(t, err)
	defer resp.Body.Close()
	assert.Equal(t, http.StatusOK, resp.StatusCode)

	// 2. Регистрация нового пользователя (проверка записи в PostgreSQL + Argon2id)
	email := fmt.Sprintf("e2e_%d@student.spbstu.ru", time.Now().UnixNano())
	regBody, _ := json.Marshal(map[string]string{
		"email":    email,
		"password": "StrongPassword2026!",
		"display_name":     "E2E Tester",
	})
	regResp, err := client.Post(base+"/api/auth/register", "application/json", bytes.NewReader(regBody))
	require.NoError(t, err)
	defer regResp.Body.Close()
	assert.Contains(t, []int{http.StatusOK, http.StatusCreated}, regResp.StatusCode)

	// 3. Проверка чтения каталога и аукционов из БД
	listResp, err := client.Get(base + "/api/listings")
	require.NoError(t, err)
	defer listResp.Body.Close()
	assert.Equal(t, http.StatusOK, listResp.StatusCode)

	aucResp, err := client.Get(base + "/api/auctions")
	require.NoError(t, err)
	defer aucResp.Body.Close()
	assert.Equal(t, http.StatusOK, aucResp.StatusCode)
}
