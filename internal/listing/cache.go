package listing

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"log/slog"
	"time"

	"github.com/redis/go-redis/v9"
)

const (
	catalogKeyPrefix    = "marketplace:catalog:v1:"
	catalogVersionKey   = catalogKeyPrefix + "version"
	catalogTTL          = 30 * time.Second
	catalogCacheTimeout = 150 * time.Millisecond
)

type CatalogCache struct {
	client *redis.Client
	log    *slog.Logger
}

func NewCatalogCache(client *redis.Client, log *slog.Logger) *CatalogCache {
	return &CatalogCache{client: client, log: log}
}

func (c *CatalogCache) Invalidate(ctx context.Context) {
	// The database change has committed even if the HTTP request was canceled.
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), catalogCacheTimeout)
	defer cancel()
	if err := c.client.Set(ctx, catalogVersionKey, rand.Text(), 0).Err(); err != nil {
		c.log.Warn("catalog cache invalidation failed", "err", err)
	}
}

func (c *CatalogCache) version(ctx context.Context) (string, error) {
	version, err := c.client.Get(ctx, catalogVersionKey).Result()
	if !errors.Is(err, redis.Nil) {
		return version, err
	}

	version = rand.Text()
	created, err := c.client.SetNX(ctx, catalogVersionKey, version, 0).Result()
	if !created {
		return "", err
	}
	return version, nil
}

func loadCatalogValue[T any](ctx context.Context, cache *CatalogCache, key string, load func() (*T, error)) (*T, error) {
	if cache == nil {
		return load()
	}

	readCtx, cancel := context.WithTimeout(ctx, catalogCacheTimeout)
	version, err := cache.version(readCtx)
	if err != nil || version == "" {
		cancel()
		return load()
	}

	// An invalidation switches versions. In-flight reads can only fill the old version.
	key = catalogKeyPrefix + version + ":" + key
	data, err := cache.client.Get(readCtx, key).Bytes()
	cancel()
	if err == nil {
		var cached *T
		if json.Unmarshal(data, &cached) == nil && cached != nil {
			return cached, nil
		}
	} else if !errors.Is(err, redis.Nil) {
		return load()
	}

	value, err := load()
	if err != nil || value == nil {
		return value, err
	}
	data, err = json.Marshal(value)
	if err == nil {
		writeCtx, cancel := context.WithTimeout(ctx, catalogCacheTimeout)
		defer cancel()
		_ = cache.client.Set(writeCtx, key, data, catalogTTL).Err()
	}
	return value, nil
}
