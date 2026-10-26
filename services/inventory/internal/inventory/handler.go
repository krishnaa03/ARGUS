package inventory

import (
	"errors"
	"net/http"

	"github.com/go-chi/chi/v5"

	"github.com/KrishnaSaraf03/ARGUS/services/internal/problem"
)

type quantityRequest struct {
	SKU string `json:"sku"`
	Qty int64  `json:"qty"`
}

type stockResponse struct {
	SKU string `json:"sku"`
	Qty int64  `json:"qty"`
}

func (q quantityRequest) validate() error {
	if q.SKU == "" || len(q.SKU) > 64 {
		return problem.New(http.StatusBadRequest, "invalid sku", "sku must be 1..64 characters")
	}
	if q.Qty < 1 || q.Qty > 1_000_000 {
		return problem.New(http.StatusBadRequest, "invalid qty", "qty must be in 1..1000000")
	}
	return nil
}

func Register(r chi.Router, store *Store) {
	r.Get("/stock/{sku}", func(w http.ResponseWriter, r *http.Request) {
		sku := chi.URLParam(r, "sku")
		qty, err := store.Get(r.Context(), sku)
		if err != nil {
			problem.WriteError(w, r, err, http.StatusServiceUnavailable)
			return
		}
		problem.WriteJSON(w, http.StatusOK, stockResponse{SKU: sku, Qty: qty})
	})
	r.Post("/reserve", func(w http.ResponseWriter, r *http.Request) {
		var req quantityRequest
		if err := problem.Decode(r, &req); err != nil {
			problem.WriteError(w, r, err, http.StatusBadRequest)
			return
		}
		if err := req.validate(); err != nil {
			problem.WriteError(w, r, err, http.StatusBadRequest)
			return
		}
		remaining, err := store.Reserve(r.Context(), req.SKU, req.Qty)
		if errors.Is(err, ErrInsufficient) {
			problem.Write(w, r, problem.New(http.StatusConflict, "insufficient stock", "not enough units of "+req.SKU))
			return
		}
		if err != nil {
			problem.WriteError(w, r, err, http.StatusServiceUnavailable)
			return
		}
		problem.WriteJSON(w, http.StatusOK, stockResponse{SKU: req.SKU, Qty: remaining})
	})
	adjust := func(fn func(r *http.Request, sku string, qty int64) (int64, error)) http.HandlerFunc {
		return func(w http.ResponseWriter, r *http.Request) {
			var req quantityRequest
			if err := problem.Decode(r, &req); err != nil {
				problem.WriteError(w, r, err, http.StatusBadRequest)
				return
			}
			if err := req.validate(); err != nil {
				problem.WriteError(w, r, err, http.StatusBadRequest)
				return
			}
			n, err := fn(r, req.SKU, req.Qty)
			if err != nil {
				problem.WriteError(w, r, err, http.StatusServiceUnavailable)
				return
			}
			problem.WriteJSON(w, http.StatusOK, stockResponse{SKU: req.SKU, Qty: n})
		}
	}
	r.Post("/release", adjust(func(r *http.Request, sku string, qty int64) (int64, error) {
		return store.Release(r.Context(), sku, qty)
	}))
	r.Post("/restock", adjust(func(r *http.Request, sku string, qty int64) (int64, error) {
		return store.Restock(r.Context(), sku, qty)
	}))
}
