package load

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"math/rand"
	"net/http"
	"sort"
	"sync"
	"time"
)

type Config struct {
	Gateway  string
	RPS      float64
	Duration time.Duration
	SKUs     int
	Workers  int
	Report   time.Duration
}

type Summary struct {
	At      time.Time `json:"at"`
	Sent    int64     `json:"sent"`
	OK      int64     `json:"ok"`
	Errors  int64     `json:"errors"`
	P50Ms   float64   `json:"p50_ms"`
	P95Ms   float64   `json:"p95_ms"`
	Elapsed float64   `json:"elapsed_s"`
}

type Generator struct {
	cfg     Config
	client  *http.Client
	out     io.Writer
	mu      sync.Mutex
	recent  []string
	samples []float64
	sent    int64
	ok      int64
	errors  int64
	rng     *rand.Rand
}

func New(cfg Config, out io.Writer) *Generator {
	if cfg.Workers <= 0 {
		cfg.Workers = 16
	}
	if cfg.SKUs <= 0 {
		cfg.SKUs = 20
	}
	if cfg.Report <= 0 {
		cfg.Report = 10 * time.Second
	}
	if cfg.RPS <= 0 {
		cfg.RPS = 20
	}
	return &Generator{
		cfg:    cfg,
		client: &http.Client{Timeout: 5 * time.Second},
		out:    out,
		rng:    rand.New(rand.NewSource(time.Now().UnixNano())),
	}
}

func Interval(rps float64) time.Duration {
	if rps <= 0 {
		return time.Second
	}
	return time.Duration(float64(time.Second) / rps)
}

func SKU(i int) string {
	return fmt.Sprintf("sku-%03d", i)
}

func (g *Generator) Run(ctx context.Context) error {
	if g.cfg.Duration > 0 {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, g.cfg.Duration)
		defer cancel()
	}
	jobs := make(chan struct{}, g.cfg.Workers*2)
	var wg sync.WaitGroup
	for i := 0; i < g.cfg.Workers; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for range jobs {
				g.one(ctx)
			}
		}()
	}
	start := time.Now()
	ticker := time.NewTicker(Interval(g.cfg.RPS))
	report := time.NewTicker(g.cfg.Report)
	defer ticker.Stop()
	defer report.Stop()
loop:
	for {
		select {
		case <-ctx.Done():
			break loop
		case <-ticker.C:
			select {
			case jobs <- struct{}{}:
			default:
				g.count(false)
			}
		case <-report.C:
			if err := g.report(start); err != nil {
				close(jobs)
				wg.Wait()
				return err
			}
		}
	}
	close(jobs)
	wg.Wait()
	return g.report(start)
}

func (g *Generator) pick() (method, path string, body []byte) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if len(g.recent) > 0 && g.rng.Intn(100) < 20 {
		return http.MethodGet, "/orders/" + g.recent[g.rng.Intn(len(g.recent))], nil
	}
	sku := SKU(1 + g.rng.Intn(g.cfg.SKUs))
	qty := 1 + g.rng.Intn(3)
	raw, err := json.Marshal(map[string]any{"sku": sku, "qty": qty})
	if err != nil {
		return http.MethodGet, "/healthz", nil
	}
	return http.MethodPost, "/orders", raw
}

func (g *Generator) one(ctx context.Context) {
	method, path, body := g.pick()
	var reader io.Reader
	if body != nil {
		reader = bytes.NewReader(body)
	}
	req, err := http.NewRequestWithContext(context.WithoutCancel(ctx), method, g.cfg.Gateway+path, reader)
	if err != nil {
		g.count(false)
		return
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	start := time.Now()
	resp, err := g.client.Do(req)
	elapsed := time.Since(start)
	if err != nil {
		g.observe(elapsed, false)
		return
	}
	raw, readErr := io.ReadAll(io.LimitReader(resp.Body, 1<<16))
	if closeErr := resp.Body.Close(); closeErr != nil && readErr == nil {
		readErr = closeErr
	}
	ok := readErr == nil && resp.StatusCode < http.StatusInternalServerError
	g.observe(elapsed, ok)
	if ok && method == http.MethodPost && resp.StatusCode == http.StatusCreated {
		var created struct {
			ID string `json:"id"`
		}
		if json.Unmarshal(raw, &created) == nil && created.ID != "" {
			g.remember(created.ID)
		}
	}
}

func (g *Generator) remember(id string) {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.recent = append(g.recent, id)
	if len(g.recent) > 256 {
		g.recent = g.recent[len(g.recent)-256:]
	}
}

func (g *Generator) count(ok bool) {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.sent++
	if ok {
		g.ok++
	} else {
		g.errors++
	}
}

func (g *Generator) observe(elapsed time.Duration, ok bool) {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.sent++
	if ok {
		g.ok++
	} else {
		g.errors++
	}
	g.samples = append(g.samples, float64(elapsed.Microseconds())/1000)
}

func Percentile(samples []float64, p float64) float64 {
	if len(samples) == 0 {
		return 0
	}
	sorted := append([]float64(nil), samples...)
	sort.Float64s(sorted)
	idx := int(float64(len(sorted)-1) * p)
	return sorted[idx]
}

func (g *Generator) snapshot(start time.Time) Summary {
	g.mu.Lock()
	defer g.mu.Unlock()
	s := Summary{
		At:      time.Now().UTC(),
		Sent:    g.sent,
		OK:      g.ok,
		Errors:  g.errors,
		P50Ms:   Percentile(g.samples, 0.50),
		P95Ms:   Percentile(g.samples, 0.95),
		Elapsed: time.Since(start).Seconds(),
	}
	g.samples = g.samples[:0]
	return s
}

func (g *Generator) report(start time.Time) error {
	raw, err := json.Marshal(g.snapshot(start))
	if err != nil {
		return fmt.Errorf("encode summary: %w", err)
	}
	if _, err := g.out.Write(append(raw, '\n')); err != nil {
		return fmt.Errorf("write summary: %w", err)
	}
	return nil
}
