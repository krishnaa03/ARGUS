package orders

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"time"

	"github.com/google/uuid"

	"github.com/KrishnaSaraf03/ARGUS/services/internal/clients"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/problem"
)

type Service struct {
	Store     Store
	Inventory *clients.Client
	Payments  *clients.Client
	Log       *slog.Logger
	Now       func() time.Time
}

type CreateRequest struct {
	SKU string `json:"sku"`
	Qty int    `json:"qty"`
}

func (r CreateRequest) Validate() error {
	if r.SKU == "" || len(r.SKU) > 64 {
		return problem.New(http.StatusBadRequest, "invalid sku", "sku must be 1..64 characters")
	}
	if r.Qty < 1 || r.Qty > 10 {
		return problem.New(http.StatusBadRequest, "invalid qty", "qty must be in 1..10")
	}
	return nil
}

type quantityBody struct {
	SKU string `json:"sku"`
	Qty int    `json:"qty"`
}

type chargeBody struct {
	OrderID     string `json:"order_id"`
	AmountPaise int64  `json:"amount_paise"`
}

type chargeReply struct {
	ID     string `json:"id"`
	Status string `json:"status"`
}

func (s *Service) Create(ctx context.Context, req CreateRequest) (Order, error) {
	if err := req.Validate(); err != nil {
		return Order{}, err
	}
	status, err := s.Inventory.DoJSON(ctx, http.MethodPost, "/reserve", quantityBody(req), nil)
	if err != nil {
		return Order{}, upstream("inventory", err)
	}
	if status == http.StatusConflict {
		return Order{}, problem.New(http.StatusConflict, "insufficient stock", "inventory could not reserve "+req.SKU)
	}
	if status >= http.StatusBadRequest {
		return Order{}, problem.New(http.StatusBadGateway, "inventory rejected reservation", fmt.Sprintf("status %d", status))
	}
	id := uuid.NewString()
	amount := UnitPricePaise(req.SKU) * int64(req.Qty)
	var charge chargeReply
	status, err = s.Payments.DoJSON(ctx, http.MethodPost, "/charge", chargeBody{OrderID: id, AmountPaise: amount}, &charge)
	if err != nil || status != http.StatusCreated {
		s.release(ctx, req)
		if err != nil {
			return Order{}, upstream("payments", err)
		}
		return Order{}, problem.New(http.StatusBadGateway, "payment failed", fmt.Sprintf("status %d", status))
	}
	order := Order{
		ID:          id,
		SKU:         req.SKU,
		Qty:         req.Qty,
		AmountPaise: amount,
		Status:      "confirmed",
		PaymentID:   charge.ID,
		CreatedAt:   s.Now().UTC(),
	}
	if err := s.Store.Insert(ctx, order); err != nil {
		s.release(ctx, req)
		return Order{}, problem.New(http.StatusServiceUnavailable, "order store unavailable", err.Error())
	}
	return order, nil
}

func (s *Service) release(ctx context.Context, req CreateRequest) {
	if _, err := s.Inventory.DoJSON(context.WithoutCancel(ctx), http.MethodPost, "/release", quantityBody(req), nil); err != nil {
		s.Log.Error("release_failed", "sku", req.SKU, "qty", req.Qty, "error", err)
	}
}

func (s *Service) Get(ctx context.Context, id string) (Order, error) {
	o, err := s.Store.Get(ctx, id)
	if errors.Is(err, ErrNotFound) {
		return Order{}, problem.New(http.StatusNotFound, "not found", "no such order")
	}
	if err != nil {
		return Order{}, problem.New(http.StatusServiceUnavailable, "order store unavailable", err.Error())
	}
	return o, nil
}

func upstream(dependency string, err error) error {
	var se *clients.StatusError
	if errors.As(err, &se) {
		return problem.New(http.StatusBadGateway, dependency+" failed", fmt.Sprintf("%s responded %d", dependency, se.Status))
	}
	return problem.New(http.StatusBadGateway, dependency+" unavailable", err.Error())
}
