package main

import (
	"context"
	"fmt"
	"os"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/KrishnaSaraf03/ARGUS/services/internal/admin"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/config"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/faults"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/httpserver"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/metrics"
	"github.com/KrishnaSaraf03/ARGUS/services/inventory/internal/inventory"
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
	common := config.LoadCommon(env, "inventory")
	redisAddr := env.String("REDIS_ADDR", "localhost:6379")
	topUpEvery := env.Duration("TOPUP_INTERVAL", 30*time.Second)
	connectWait := env.Duration("REDIS_CONNECT_WAIT", 60*time.Second)
	if err := env.Err(); err != nil {
		return fmt.Errorf("config: %w", err)
	}
	log := httpserver.NewLogger(common.ServiceName, common.LogLevel)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	rdb := redis.NewClient(&redis.Options{Addr: redisAddr, DialTimeout: 2 * time.Second, ReadTimeout: 2 * time.Second, WriteTimeout: 2 * time.Second})
	defer func() {
		if err := rdb.Close(); err != nil {
			log.Error("redis_close_failed", "error", err)
		}
	}()
	store := inventory.NewStore(rdb)
	if err := waitForRedis(ctx, store, log, connectWait); err != nil {
		return err
	}
	if err := store.Seed(ctx); err != nil {
		return fmt.Errorf("seed: %w", err)
	}
	go store.RunTopUp(ctx, topUpEvery, func(err error) { log.Error("topup_failed", "error", err) })

	m := metrics.New()
	engine := faults.New(m.SetFault)
	defer engine.Clear()
	srv := httpserver.New(log, m, store.Ping, engine.Middleware())
	inventory.Register(srv.Business(), store)
	return srv.Run(ctx, httpserver.RunConfig{
		Port:      common.Port,
		AdminPort: common.AdminPort,
		Admin:     admin.NewRouter(common.AdminToken, engine, log),
	})
}

func waitForRedis(ctx context.Context, store *inventory.Store, log interface {
	Warn(string, ...any)
}, wait time.Duration) error {
	deadline := time.Now().Add(wait)
	for attempt := 1; ; attempt++ {
		err := store.Ping(ctx)
		if err == nil {
			return nil
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("redis not reachable after %d attempts: %w", attempt, err)
		}
		log.Warn("redis_not_ready", "attempt", attempt, "error", err)
		select {
		case <-ctx.Done():
			return fmt.Errorf("waiting for redis: %w", ctx.Err())
		case <-time.After(2 * time.Second):
		}
	}
}
