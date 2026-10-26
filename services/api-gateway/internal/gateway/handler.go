package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"

	"github.com/go-chi/chi/v5"

	"github.com/KrishnaSaraf03/ARGUS/services/internal/clients"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/problem"
)

type Gateway struct {
	Orders *clients.Client
}

func (g *Gateway) Ready(ctx context.Context) error {
	resp, err := g.Orders.Do(ctx, http.MethodGet, "/healthz", nil)
	if err != nil {
		return fmt.Errorf("orders unreachable: %w", err)
	}
	if resp.Status != http.StatusOK {
		return fmt.Errorf("orders health status %d", resp.Status)
	}
	return nil
}

func (g *Gateway) Register(r chi.Router) {
	r.Post("/orders", func(w http.ResponseWriter, r *http.Request) {
		var body json.RawMessage
		if err := problem.Decode(r, &body); err != nil {
			problem.WriteError(w, r, err, http.StatusBadRequest)
			return
		}
		g.forward(w, r, http.MethodPost, "/orders", body)
	})
	r.Get("/orders/{id}", func(w http.ResponseWriter, r *http.Request) {
		g.forward(w, r, http.MethodGet, "/orders/"+chi.URLParam(r, "id"), nil)
	})
}

func (g *Gateway) forward(w http.ResponseWriter, r *http.Request, method, path string, body json.RawMessage) {
	var in any
	if body != nil {
		in = body
	}
	resp, err := g.Orders.Do(r.Context(), method, path, in)
	if err != nil {
		var se *clients.StatusError
		detail := err.Error()
		if errors.As(err, &se) {
			detail = fmt.Sprintf("orders responded %d", se.Status)
		}
		problem.Write(w, r, problem.New(http.StatusBadGateway, "orders unavailable", detail))
		return
	}
	contentType := "application/json"
	if resp.Status >= http.StatusBadRequest {
		contentType = problem.ContentType
	}
	w.Header().Set("Content-Type", contentType)
	w.WriteHeader(resp.Status)
	if _, err := w.Write(resp.Body); err != nil {
		return
	}
}
