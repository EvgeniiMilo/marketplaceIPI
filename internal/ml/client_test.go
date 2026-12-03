package ml_test

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/falsefeelings/internal/ml"
)

func TestConditionBucket(t *testing.T) {
	assert.Equal(t, "poor", ml.ConditionBucket(1))
	assert.Equal(t, "poor", ml.ConditionBucket(2))
	assert.Equal(t, "fair", ml.ConditionBucket(3))
	assert.Equal(t, "good", ml.ConditionBucket(4))
	assert.Equal(t, "excellent", ml.ConditionBucket(5))
	assert.Equal(t, "fair", ml.ConditionBucket(99))
}

func TestClientPredict_SuccessAndErrors(t *testing.T) {
	// Сервер отдаёт тестовое изображение по GET и предсказание по POST /predict
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/img1.jpg":
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte("fake-jpeg-bytes"))
		case r.Method == http.MethodPost && r.URL.Path == "/predict":
			err := r.ParseMultipartForm(10 << 20)
			assert.NoError(t, err)
			files := r.MultipartForm.File["images"]
			assert.Len(t, files, 1)

			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(ml.Prediction{
				Condition:    4,
				Stains:       "minor",
				Holes:        "none",
				Confidence:   0.87,
				ModelVersion: "E5b_masked_coral_aux",
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	client := ml.NewClient(srv.URL)
	ctx := context.Background()

	t.Run("successful multipart prediction", func(t *testing.T) {
		pred, err := client.Predict(ctx, []string{srv.URL + "/img1.jpg"})
		require.NoError(t, err)
		assert.Equal(t, 4, pred.Condition)
		assert.Equal(t, "minor", pred.Stains)
		assert.Equal(t, "none", pred.Holes)
		assert.InDelta(t, 0.87, pred.Confidence, 0.001)
		assert.Equal(t, "E5b_masked_coral_aux", pred.ModelVersion)
	})

	t.Run("validation errors on image slice", func(t *testing.T) {
		_, err := client.Predict(ctx, nil)
		require.ErrorContains(t, err, "at least one image")

		_, err = client.Predict(ctx, []string{"1", "2", "3", "4"})
		require.ErrorContains(t, err, "max 3 images")

		_, err = client.Predict(ctx, []string{"   "})
		require.ErrorContains(t, err, "empty image url")
	})

	t.Run("returns ErrUnavailable when ML service responds 503", func(t *testing.T) {
		downSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method == http.MethodGet {
				_, _ = w.Write([]byte("img"))
				return
			}
			w.WriteHeader(http.StatusServiceUnavailable)
		}))
		defer downSrv.Close()

		c := ml.NewClient(downSrv.URL)
		_, err := c.Predict(ctx, []string{downSrv.URL + "/photo.jpg"})
		require.ErrorIs(t, err, ml.ErrUnavailable)
	})

	t.Run("returns ErrUnavailable on out-of-range condition", func(t *testing.T) {
		badSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method == http.MethodGet {
				_, _ = w.Write([]byte("img"))
				return
			}
			_ = json.NewEncoder(w).Encode(ml.Prediction{Condition: 9, Confidence: 0.9})
		}))
		defer badSrv.Close()

		c := ml.NewClient(badSrv.URL)
		_, err := c.Predict(ctx, []string{badSrv.URL + "/photo.jpg"})
		require.ErrorIs(t, err, ml.ErrUnavailable)
	})

	t.Run("returns ErrUnavailable on timeout", func(t *testing.T) {
		slowSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method == http.MethodGet {
				_, _ = w.Write([]byte("img"))
				return
			}
			time.Sleep(150 * time.Millisecond)
		}))
		defer slowSrv.Close()

		c := ml.NewClient(slowSrv.URL)
		c.HTTP.Timeout = 30 * time.Millisecond
		_, err := c.Predict(ctx, []string{slowSrv.URL + "/photo.jpg"})
		require.ErrorIs(t, err, ml.ErrUnavailable)
	})
}
