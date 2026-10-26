package payments

import (
	"errors"
	"net/http"
	"time"

	"github.com/go-chi/chi/v5"
	"github.com/google/uuid"

	"github.com/KrishnaSaraf03/ARGUS/services/internal/problem"
)

type chargeRequest struct {
	OrderID     string `json:"order_id"`
	AmountPaise int64  `json:"amount_paise"`
}

type chargeResponse struct {
	ID     string `json:"id"`
	Status string `json:"status"`
}

func Register(r chi.Router, store Store, now func() time.Time) {
	if now == nil {
		now = time.Now
	}
	r.Post("/charge", func(w http.ResponseWriter, r *http.Request) {
		var req chargeRequest
		if err := problem.Decode(r, &req); err != nil {
			problem.WriteError(w, r, err, http.StatusBadRequest)
			return
		}
		if req.OrderID == "" || len(req.OrderID) > 64 {
			problem.Write(w, r, problem.New(http.StatusBadRequest, "invalid order_id", "order_id must be 1..64 characters"))
			return
		}
		if req.AmountPaise < 1 || req.AmountPaise > 100_000_000 {
			problem.Write(w, r, problem.New(http.StatusBadRequest, "invalid amount", "amount_paise must be in 1..100000000"))
			return
		}
		p := Payment{ID: uuid.NewString(), OrderID: req.OrderID, AmountPaise: req.AmountPaise, Status: "captured", CreatedAt: now().UTC()}
		if err := store.Insert(r.Context(), p); err != nil {
			problem.WriteError(w, r, err, http.StatusServiceUnavailable)
			return
		}
		problem.WriteJSON(w, http.StatusCreated, chargeResponse{ID: p.ID, Status: p.Status})
	})
	r.Get("/payments/{id}", func(w http.ResponseWriter, r *http.Request) {
		p, err := store.Get(r.Context(), chi.URLParam(r, "id"))
		if errors.Is(err, ErrNotFound) {
			problem.Write(w, r, problem.New(http.StatusNotFound, "not found", "no such payment"))
			return
		}
		if err != nil {
			problem.WriteError(w, r, err, http.StatusServiceUnavailable)
			return
		}
		problem.WriteJSON(w, http.StatusOK, p)
	})
}
