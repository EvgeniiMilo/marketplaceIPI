// Package ml — клиент к локальному FastAPI ML-сервису (ml/service).
package ml

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"path/filepath"
	"strings"
	"time"
)

var ErrUnavailable = errors.New("ml service unavailable")

// Prediction — ответ /predict FastAPI в упрощённом виде.
type Prediction struct {
	Condition    int     `json:"condition"`
	Stains       string  `json:"stains"`
	Holes        string  `json:"holes"`
	Confidence   float64 `json:"confidence"`
	ModelVersion string  `json:"model_version"`
}

// ConditionBucket — condition 1-5 (1 худшее, 5 лучшее) -> корзина для UI.
// По порогам из ml/service/model.py: 1,2 -> poor; 3 -> fair; 4 -> good; 5 -> excellent.
func ConditionBucket(condition int) string {
	switch {
	case condition <= 2:
		return "poor"
	case condition == 3:
		return "fair"
	case condition == 4:
		return "good"
	case condition == 5:
		return "excellent"
	}
	return "fair"
}

type Client struct {
	BaseURL string
	HTTP    *http.Client
}

func NewClient(baseURL string) *Client {
	if baseURL == "" {
		baseURL = "http://localhost:8000"
	}
	return &Client{
		BaseURL: strings.TrimRight(baseURL, "/"),
		HTTP:    &http.Client{Timeout: 30 * time.Second},
	}
}

// Predict отправляет список фото (URL) в POST /predict и возвращает предсказание.
func (c *Client) Predict(ctx context.Context, imageURLs []string) (*Prediction, error) {
	if len(imageURLs) == 0 {
		return nil, errors.New("at least one image is required")
	}
	if len(imageURLs) > 3 {
		return nil, errors.New("max 3 images allowed")
	}

	var body bytes.Buffer
	mw := multipart.NewWriter(&body)
	for _, raw := range imageURLs {
		u := strings.TrimSpace(raw)
		if u == "" {
			return nil, errors.New("empty image url")
		}
		fw, err := mw.CreateFormFile("images", filepath.Base(u))
		if err != nil {
			return nil, err
		}
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, u, nil)
		if err != nil {
			return nil, fmt.Errorf("%w: %v", ErrUnavailable, err)
		}
		resp, err := c.HTTP.Do(req)
		if err != nil {
			return nil, fmt.Errorf("%w: %v", ErrUnavailable, err)
		}
		if _, err := io.Copy(fw, resp.Body); err != nil {
			resp.Body.Close()
			return nil, fmt.Errorf("%w: %v", ErrUnavailable, err)
		}
		resp.Body.Close()
	}

	mw.Close()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.BaseURL+"/predict", &body)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", mw.FormDataContentType())
	resp, err := c.HTTP.Do(req)
	if err != nil {
		return nil, ErrUnavailable
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("%w: status %d", ErrUnavailable, resp.StatusCode)
	}
	var p Prediction
	if err := json.NewDecoder(resp.Body).Decode(&p); err != nil {
		return nil, fmt.Errorf("%w: decode: %v", ErrUnavailable, err)
	}
	if p.Condition < 1 || p.Condition > 5 {
		return nil, fmt.Errorf("%w: bad condition %d", ErrUnavailable, p.Condition)
	}
	return &p, nil
}
