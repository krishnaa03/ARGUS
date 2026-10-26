package admin

import (
	"crypto/subtle"
	"errors"
	"log/slog"
	"net/http"
	"strings"

	"github.com/go-chi/chi/v5"

	"github.com/KrishnaSaraf03/ARGUS/services/internal/faults"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/problem"
)

type Engine interface {
	Inject(kind string, params map[string]any) (faults.Status, error)
	Clear() bool
	Active() *faults.Status
}

type injectRequest struct {
	Kind   string         `json:"kind"`
	Params map[string]any `json:"params"`
}

func NewRouter(token string, engine Engine, log *slog.Logger) http.Handler {
	r := chi.NewRouter()
	r.Use(auth(token))
	r.Post("/admin/fault", func(w http.ResponseWriter, r *http.Request) {
		var req injectRequest
		if err := problem.Decode(r, &req); err != nil {
			problem.WriteError(w, r, err, http.StatusBadRequest)
			return
		}
		st, err := engine.Inject(req.Kind, req.Params)
		switch {
		case errors.Is(err, faults.ErrAlreadyActive):
			problem.Write(w, r, problem.New(http.StatusConflict, "fault already active", err.Error()))
			return
		case errors.Is(err, faults.ErrUnknownKind), errors.Is(err, faults.ErrBadParams):
			problem.Write(w, r, problem.New(http.StatusBadRequest, "invalid fault", err.Error()))
			return
		case err != nil:
			log.Error("fault_inject_failed", "error", err)
			problem.Write(w, r, problem.New(http.StatusInternalServerError, "inject failed", err.Error()))
			return
		}
		log.Warn("fault_injected", "kind", st.Kind, "params", st.Params)
		problem.WriteJSON(w, http.StatusOK, st)
	})
	r.Delete("/admin/fault", func(w http.ResponseWriter, _ *http.Request) {
		cleared := engine.Clear()
		if cleared {
			log.Warn("fault_cleared")
		}
		problem.WriteJSON(w, http.StatusOK, map[string]bool{"cleared": cleared})
	})
	r.Get("/admin/fault", func(w http.ResponseWriter, _ *http.Request) {
		st := engine.Active()
		if st == nil {
			problem.WriteJSON(w, http.StatusOK, map[string]any{"kind": nil})
			return
		}
		problem.WriteJSON(w, http.StatusOK, st)
	})
	return r
}

func auth(token string) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			header := r.Header.Get("Authorization")
			const prefix = "Bearer "
			if !strings.HasPrefix(header, prefix) {
				problem.Write(w, r, problem.New(http.StatusUnauthorized, "unauthorized", "bearer token required"))
				return
			}
			got := strings.TrimPrefix(header, prefix)
			if subtle.ConstantTimeCompare([]byte(got), []byte(token)) != 1 {
				problem.Write(w, r, problem.New(http.StatusUnauthorized, "unauthorized", "bad token"))
				return
			}
			next.ServeHTTP(w, r)
		})
	}
}
