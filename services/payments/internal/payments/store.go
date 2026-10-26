package payments

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

var ErrNotFound = errors.New("payment not found")

type Payment struct {
	ID          string    `json:"id"`
	OrderID     string    `json:"order_id"`
	AmountPaise int64     `json:"amount_paise"`
	Status      string    `json:"status"`
	CreatedAt   time.Time `json:"created_at"`
}

type Store interface {
	Insert(ctx context.Context, p Payment) error
	Get(ctx context.Context, id string) (Payment, error)
}

const schema = `CREATE TABLE IF NOT EXISTS payments (
	id UUID PRIMARY KEY,
	order_id TEXT NOT NULL,
	amount_paise BIGINT NOT NULL,
	status TEXT NOT NULL,
	created_at TIMESTAMPTZ NOT NULL
)`

func Schema() []string {
	return []string{schema, `CREATE INDEX IF NOT EXISTS payments_order_idx ON payments (order_id)`}
}

type PgStore struct {
	pool *pgxpool.Pool
}

func NewPgStore(pool *pgxpool.Pool) *PgStore {
	return &PgStore{pool: pool}
}

func (s *PgStore) Insert(ctx context.Context, p Payment) error {
	_, err := s.pool.Exec(ctx,
		`INSERT INTO payments (id, order_id, amount_paise, status, created_at) VALUES ($1, $2, $3, $4, $5)`,
		p.ID, p.OrderID, p.AmountPaise, p.Status, p.CreatedAt)
	if err != nil {
		return fmt.Errorf("insert payment: %w", err)
	}
	return nil
}

func (s *PgStore) Get(ctx context.Context, id string) (Payment, error) {
	var p Payment
	err := s.pool.QueryRow(ctx,
		`SELECT id, order_id, amount_paise, status, created_at FROM payments WHERE id = $1`, id).
		Scan(&p.ID, &p.OrderID, &p.AmountPaise, &p.Status, &p.CreatedAt)
	if errors.Is(err, pgx.ErrNoRows) {
		return Payment{}, ErrNotFound
	}
	if err != nil {
		return Payment{}, fmt.Errorf("get payment: %w", err)
	}
	return p, nil
}

type MemStore struct {
	mu    sync.Mutex
	items map[string]Payment
	Fail  error
}

func NewMemStore() *MemStore {
	return &MemStore{items: map[string]Payment{}}
}

func (s *MemStore) Insert(_ context.Context, p Payment) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.Fail != nil {
		return s.Fail
	}
	s.items[p.ID] = p
	return nil
}

func (s *MemStore) Get(_ context.Context, id string) (Payment, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.Fail != nil {
		return Payment{}, s.Fail
	}
	p, ok := s.items[id]
	if !ok {
		return Payment{}, ErrNotFound
	}
	return p, nil
}
