package httpserver

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/go-chi/chi/v5"
	"github.com/go-chi/chi/v5/middleware"
	"github.com/google/uuid"

	"github.com/KrishnaSaraf03/ARGUS/services/internal/metrics"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/problem"
)

type ctxKey int

const requestIDKey ctxKey = iota

const HeaderRequestID = "X-Request-Id"

type ReadyFunc func(ctx context.Context) error

type Server struct {
	Router       chi.Router
	Log          *slog.Logger
	Metrics      *metrics.Metrics
	business     chi.Router
	shuttingDown atomic.Bool
}

func NewLogger(service, level string) *slog.Logger {
	var lvl slog.Level
	if err := lvl.UnmarshalText([]byte(level)); err != nil {
		lvl = slog.LevelInfo
	}
	h := slog.NewJSONHandler(os.Stdout, &slog.HandlerOptions{Level: lvl})
	return slog.New(h).With("service", service)
}

func RequestID(ctx context.Context) string {
	if v, ok := ctx.Value(requestIDKey).(string); ok {
		return v
	}
	return ""
}

func New(log *slog.Logger, m *metrics.Metrics, ready ReadyFunc, business func(http.Handler) http.Handler) *Server {
	s := &Server{Router: chi.NewRouter(), Log: log, Metrics: m}
	s.Router.Use(requestID, s.logging, recoverer(log))
	s.Router.Get("/healthz", func(w http.ResponseWriter, _ *http.Request) {
		if s.shuttingDown.Load() {
			problem.WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"status": "shutting_down"})
			return
		}
		problem.WriteJSON(w, http.StatusOK, map[string]string{"status": "ok"})
	})
	s.Router.Get("/readyz", func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
		defer cancel()
		if s.shuttingDown.Load() {
			problem.WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"status": "shutting_down"})
			return
		}
		if ready != nil {
			if err := ready(ctx); err != nil {
				problem.WriteJSON(w, http.StatusServiceUnavailable, map[string]string{"status": "not_ready", "detail": err.Error()})
				return
			}
		}
		problem.WriteJSON(w, http.StatusOK, map[string]string{"status": "ready"})
	})
	s.Router.Method(http.MethodGet, "/metrics", m.Handler())
	s.Router.Group(func(r chi.Router) {
		r.Use(s.instrument)
		if business != nil {
			r.Use(business)
		}
		r.NotFound(func(w http.ResponseWriter, r *http.Request) {
			problem.Write(w, r, problem.New(http.StatusNotFound, "not found", "no such route"))
		})
		r.MethodNotAllowed(func(w http.ResponseWriter, r *http.Request) {
			problem.Write(w, r, problem.New(http.StatusMethodNotAllowed, "method not allowed", r.Method))
		})
		s.business = r
	})
	return s
}

func (s *Server) Business() chi.Router {
	return s.business
}

func requestID(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		id := r.Header.Get(HeaderRequestID)
		if id == "" {
			id = uuid.NewString()
		}
		w.Header().Set(HeaderRequestID, id)
		next.ServeHTTP(w, r.WithContext(context.WithValue(r.Context(), requestIDKey, id)))
	})
}

func (s *Server) logging(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		ww := middleware.NewWrapResponseWriter(w, r.ProtoMajor)
		next.ServeHTTP(ww, r)
		if r.URL.Path == "/metrics" || r.URL.Path == "/healthz" || r.URL.Path == "/readyz" {
			return
		}
		attrs := []any{
			"request_id", RequestID(r.Context()),
			"method", r.Method,
			"path", r.URL.Path,
			"status", ww.Status(),
			"duration_ms", float64(time.Since(start).Microseconds()) / 1000,
		}
		if ww.Status() >= http.StatusInternalServerError {
			s.Log.Error("request", attrs...)
			return
		}
		s.Log.Info("request", attrs...)
	})
}

func (s *Server) instrument(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		ww := middleware.NewWrapResponseWriter(w, r.ProtoMajor)
		next.ServeHTTP(ww, r)
		route := chi.RouteContext(r.Context()).RoutePattern()
		if route == "" {
			route = "unmatched"
		}
		s.Metrics.ObserveHTTP(route, r.Method, ww.Status(), time.Since(start))
	})
}

func recoverer(log *slog.Logger) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			defer func() {
				if rec := recover(); rec != nil {
					if err, ok := rec.(error); ok && errors.Is(err, http.ErrAbortHandler) {
						panic(rec)
					}
					log.Error("panic", "request_id", RequestID(r.Context()), "panic", fmt.Sprint(rec))
					problem.Write(w, r, problem.New(http.StatusInternalServerError, "internal error", "unexpected failure"))
				}
			}()
			next.ServeHTTP(w, r)
		})
	}
}

type RunConfig struct {
	Port      int
	AdminPort int
	Admin     http.Handler
	Drain     time.Duration
}

func (s *Server) Run(ctx context.Context, cfg RunConfig) error {
	ctx, stop := signal.NotifyContext(ctx, syscall.SIGTERM, syscall.SIGINT)
	defer stop()
	if cfg.Drain <= 0 {
		cfg.Drain = 10 * time.Second
	}
	main := &http.Server{
		Addr:              net.JoinHostPort("", strconv.Itoa(cfg.Port)),
		Handler:           s.Router,
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       30 * time.Second,
		WriteTimeout:      90 * time.Second,
		IdleTimeout:       120 * time.Second,
	}
	servers := []*http.Server{main}
	if cfg.Admin != nil {
		servers = append(servers, &http.Server{
			Addr:              net.JoinHostPort("", strconv.Itoa(cfg.AdminPort)),
			Handler:           cfg.Admin,
			ReadHeaderTimeout: 5 * time.Second,
		})
	}
	errCh := make(chan error, len(servers))
	for _, srv := range servers {
		go func(srv *http.Server) {
			s.Log.Info("listening", "addr", srv.Addr)
			if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
				errCh <- fmt.Errorf("listen %s: %w", srv.Addr, err)
				return
			}
			errCh <- nil
		}(srv)
	}
	var runErr error
	select {
	case <-ctx.Done():
		s.Log.Info("shutdown_signal")
	case err := <-errCh:
		runErr = err
	}
	s.shuttingDown.Store(true)
	shutdownCtx, cancel := context.WithTimeout(context.Background(), cfg.Drain)
	defer cancel()
	for _, srv := range servers {
		if err := srv.Shutdown(shutdownCtx); err != nil {
			runErr = errors.Join(runErr, fmt.Errorf("shutdown %s: %w", srv.Addr, err))
		}
	}
	return runErr
}

func Healthcheck(port string) int {
	if port == "" {
		port = "8080"
	}
	client := &http.Client{Timeout: 3 * time.Second}
	req, err := http.NewRequestWithContext(context.Background(), http.MethodGet, "http://127.0.0.1:"+port+"/healthz", nil)
	if err != nil {
		return 1
	}
	resp, err := client.Do(req)
	if err != nil {
		return 1
	}
	defer func() { _ = resp.Body.Close() }()
	if resp.StatusCode != http.StatusOK {
		return 1
	}
	return 0
}

func HealthcheckRequested(args []string) bool {
	return len(args) > 0 && args[0] == "-healthcheck"
}
