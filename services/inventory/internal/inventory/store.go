package inventory

import (
	"context"
	"errors"
	"fmt"
	"strconv"
	"time"

	"github.com/redis/go-redis/v9"
)

var ErrInsufficient = errors.New("insufficient stock")

const (
	SeedSKUs      = 20
	SeedQty       = 1_000_000
	RestockBelow  = 10_000
	keyPrefix     = "stock:"
	reserveScript = `local cur = tonumber(redis.call('GET', KEYS[1]) or '0')
local want = tonumber(ARGV[1])
if cur < want then return -1 end
return redis.call('DECRBY', KEYS[1], want)`
)

type Store struct {
	rdb     *redis.Client
	reserve *redis.Script
}

func NewStore(rdb *redis.Client) *Store {
	return &Store{rdb: rdb, reserve: redis.NewScript(reserveScript)}
}

func key(sku string) string {
	return keyPrefix + sku
}

func SKU(i int) string {
	return fmt.Sprintf("sku-%03d", i)
}

func (s *Store) Ping(ctx context.Context) error {
	if err := s.rdb.Ping(ctx).Err(); err != nil {
		return fmt.Errorf("redis ping: %w", err)
	}
	return nil
}

func (s *Store) Get(ctx context.Context, sku string) (int64, error) {
	v, err := s.rdb.Get(ctx, key(sku)).Result()
	if errors.Is(err, redis.Nil) {
		return 0, nil
	}
	if err != nil {
		return 0, fmt.Errorf("get stock: %w", err)
	}
	n, err := strconv.ParseInt(v, 10, 64)
	if err != nil {
		return 0, fmt.Errorf("parse stock %q: %w", v, err)
	}
	return n, nil
}

func (s *Store) Reserve(ctx context.Context, sku string, qty int64) (int64, error) {
	res, err := s.reserve.Run(ctx, s.rdb, []string{key(sku)}, qty).Int64()
	if err != nil {
		return 0, fmt.Errorf("reserve: %w", err)
	}
	if res < 0 {
		return 0, ErrInsufficient
	}
	return res, nil
}

func (s *Store) Release(ctx context.Context, sku string, qty int64) (int64, error) {
	n, err := s.rdb.IncrBy(ctx, key(sku), qty).Result()
	if err != nil {
		return 0, fmt.Errorf("release: %w", err)
	}
	return n, nil
}

func (s *Store) Restock(ctx context.Context, sku string, qty int64) (int64, error) {
	n, err := s.rdb.IncrBy(ctx, key(sku), qty).Result()
	if err != nil {
		return 0, fmt.Errorf("restock: %w", err)
	}
	return n, nil
}

func (s *Store) Seed(ctx context.Context) error {
	for i := 1; i <= SeedSKUs; i++ {
		if err := s.rdb.SetNX(ctx, key(SKU(i)), SeedQty, 0).Err(); err != nil {
			return fmt.Errorf("seed %s: %w", SKU(i), err)
		}
	}
	return nil
}

func (s *Store) TopUp(ctx context.Context) (int, error) {
	topped := 0
	for i := 1; i <= SeedSKUs; i++ {
		cur, err := s.Get(ctx, SKU(i))
		if err != nil {
			return topped, err
		}
		if cur < RestockBelow {
			if err := s.rdb.Set(ctx, key(SKU(i)), SeedQty, 0).Err(); err != nil {
				return topped, fmt.Errorf("top up %s: %w", SKU(i), err)
			}
			topped++
		}
	}
	return topped, nil
}

func (s *Store) RunTopUp(ctx context.Context, every time.Duration, onError func(error)) {
	t := time.NewTicker(every)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			if _, err := s.TopUp(ctx); err != nil && ctx.Err() == nil {
				onError(err)
			}
		}
	}
}
