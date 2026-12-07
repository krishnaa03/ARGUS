package main

import (
	"context"
	"fmt"
	"os"

	"github.com/KrishnaSaraf03/ARGUS/services/api-gateway/internal/gateway"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/admin"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/clients"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/config"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/faults"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/httpserver"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/metrics"
)

func main() {
	if httpserver.HealthcheckRequested(os.Args[1:]) {
		os.Exit(httpserver.Healthcheck(os.Getenv("PORT")))
	}
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func run() error {
	env := config.New()
	common := config.LoadCommon(env, "api-gateway")
	ordersURL := env.MustString("ORDERS_URL")
	if err := env.Err(); err != nil {
		return fmt.Errorf("config: %w", err)
	}
	log := httpserver.NewLogger(common.ServiceName, common.LogLevel)
	m := metrics.New()
	engine := faults.New(m.SetFault)
	defer engine.Clear()
	gw := &gateway.Gateway{Orders: clients.New("orders", ordersURL, common.DownstreamTimeout, m)}
	srv := httpserver.New(log, m, gw.Ready, engine.Middleware())
	gw.Register(srv.Business())
	return srv.Run(context.Background(), httpserver.RunConfig{
		Port:      common.Port,
		AdminPort: common.AdminPort,
		Admin:     admin.NewRouter(common.AdminToken, engine, log),
	})
}
