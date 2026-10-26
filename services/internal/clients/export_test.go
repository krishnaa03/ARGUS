package clients

import (
	"context"
	"net/http"
	"net/http/httptest"

	"github.com/KrishnaSaraf03/ARGUS/services/internal/httpserver"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/metrics"
)

func requestContext(req *http.Request) context.Context {
	var captured context.Context
	s := httpserver.New(httpserver.NewLogger("t", "error"), metrics.New(), nil, nil)
	s.Business().Get("/", func(_ http.ResponseWriter, r *http.Request) {
		captured = r.Context()
	})
	s.Router.ServeHTTP(httptest.NewRecorder(), req)
	return context.WithoutCancel(captured)
}
