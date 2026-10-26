package orders

import (
	"net/http"

	"github.com/go-chi/chi/v5"

	"github.com/KrishnaSaraf03/ARGUS/services/internal/problem"
)

func Register(r chi.Router, svc *Service) {
	r.Post("/orders", func(w http.ResponseWriter, r *http.Request) {
		var req CreateRequest
		if err := problem.Decode(r, &req); err != nil {
			problem.WriteError(w, r, err, http.StatusBadRequest)
			return
		}
		order, err := svc.Create(r.Context(), req)
		if err != nil {
			problem.WriteError(w, r, err, http.StatusInternalServerError)
			return
		}
		problem.WriteJSON(w, http.StatusCreated, order)
	})
	r.Get("/orders/{id}", func(w http.ResponseWriter, r *http.Request) {
		order, err := svc.Get(r.Context(), chi.URLParam(r, "id"))
		if err != nil {
			problem.WriteError(w, r, err, http.StatusInternalServerError)
			return
		}
		problem.WriteJSON(w, http.StatusOK, order)
	})
}
