package orders

import (
	"context"
	"errors"
	"fmt"
	"hash/fnv"
	"sync"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

var ErrNotFound = errors.New("order not found")

type Order struct {
	ID          string    `json:"id"`
	SKU         string    `json:"sku"`
	Qty         int       `json:"qty"`
	AmountPaise int64     `json:"amount_paise"`
	Status      string    `json:"status"`
	PaymentID   string    `json:"payment_id"`
	CreatedAt   time.Time `json:"created_at"`
}

type Store interface {
	Insert(ctx context.Context, o Order) error
	Get(ctx context.Context, id string) (Order, error)
}

const schema = `CREATE TABLE IF NOT EXISTS orders (
	id UUID PRIMARY KEY,
	sku TEXT NOT NULL,
	qty INTEGER NOT NULL,
	amount_paise BIGINT NOT NULL,
	status TEXT NOT NULL,
	payment_id TEXT NOT NULL,
	created_at TIMESTAMPTZ NOT NULL
)`

func Schema() []string {
	return []string{schema, `CREATE INDEX IF NOT EXISTS orders_created_idx ON orders (created_at DESC)`}
}

func UnitPricePaise(sku string) int64 {
	h := fnv.New32a()
	if _, err := h.Write([]byte(sku)); err != nil {
		return 19900
	}
	return 19900 + int64(h.Sum32()%801)*100
}

type PgStore struct {
	pool *pgxpool.Pool
}

func NewPgStore(pool *pgxpool.Pool) *PgStore {
	return &PgStore{pool: pool}
}

func (s *PgStore) Insert(ctx context.Context, o Order) error {
	_, err := s.pool.Exec(ctx,
		`INSERT INTO orders (id, sku, qty, amount_paise, status, payment_id, created_at) VALUES ($1, $2, $3, $4, $5, $6, $7)`,
		o.ID, o.SKU, o.Qty, o.AmountPaise, o.Status, o.PaymentID, o.CreatedAt)
	if err != nil {
		return fmt.Errorf("insert order: %w", err)
	}
	return nil
}

func (s *PgStore) Get(ctx context.Context, id string) (Order, error) {
	var o Order
	err := s.pool.QueryRow(ctx,
		`SELECT id, sku, qty, amount_paise, status, payment_id, created_at FROM orders WHERE id = $1`, id).
		Scan(&o.ID, &o.SKU, &o.Qty, &o.AmountPaise, &o.Status, &o.PaymentID, &o.CreatedAt)
	if errors.Is(err, pgx.ErrNoRows) {
		return Order{}, ErrNotFound
	}
	if err != nil {
		return Order{}, fmt.Errorf("get order: %w", err)
	}
	return o, nil
}

type MemStore struct {
	mu    sync.Mutex
	items map[string]Order
	Fail  error
}

func NewMemStore() *MemStore {
	return &MemStore{items: map[string]Order{}}
}

func (s *MemStore) Insert(_ context.Context, o Order) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.Fail != nil {
		return s.Fail
	}
	s.items[o.ID] = o
	return nil
}

func (s *MemStore) Get(_ context.Context, id string) (Order, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.Fail != nil {
		return Order{}, s.Fail
	}
	o, ok := s.items[id]
	if !ok {
		return Order{}, ErrNotFound
	}
	return o, nil
}
