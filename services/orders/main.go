package main

import (
	"context"
	"fmt"
	"os"
	"time"

	"github.com/KrishnaSaraf03/ARGUS/services/internal/admin"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/clients"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/config"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/faults"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/httpserver"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/metrics"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/pgstore"
	"github.com/KrishnaSaraf03/ARGUS/services/orders/internal/orders"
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
	common := config.LoadCommon(env, "orders")
	dbURL := env.MustString("DATABASE_URL")
	connectWait := env.Duration("PG_CONNECT_WAIT", 60*time.Second)
	inventoryURL := env.MustString("INVENTORY_URL")
	paymentsURL := env.MustString("PAYMENTS_URL")
	if err := env.Err(); err != nil {
		return fmt.Errorf("config: %w", err)
	}
	log := httpserver.NewLogger(common.ServiceName, common.LogLevel)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	pool, err := pgstore.Connect(ctx, dbURL, log, connectWait)
	if err != nil {
		return err
	}
	defer pool.Close()
	if err := pgstore.Migrate(ctx, pool, orders.Schema()...); err != nil {
		return err
	}

	m := metrics.New()
	engine := faults.New(m.SetFault)
	defer engine.Clear()
	svc := &orders.Service{
		Store:     orders.NewPgStore(pool),
		Inventory: clients.New("inventory", inventoryURL, common.DownstreamTimeout, m),
		Payments:  clients.New("payments", paymentsURL, common.DownstreamTimeout, m),
		Log:       log,
		Now:       time.Now,
	}
	srv := httpserver.New(log, m, pgstore.Ready(pool), engine.Middleware())
	orders.Register(srv.Business(), svc)
	return srv.Run(ctx, httpserver.RunConfig{
		Port:      common.Port,
		AdminPort: common.AdminPort,
		Admin:     admin.NewRouter(common.AdminToken, engine, log),
	})
}
