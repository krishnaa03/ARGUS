package metrics

import (
	"net/http"
	"strconv"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/collectors"
	"github.com/prometheus/client_golang/prometheus/promhttp"
)

type Metrics struct {
	Registry           *prometheus.Registry
	HTTPRequests       *prometheus.CounterVec
	HTTPDuration       *prometheus.HistogramVec
	DownstreamRequests *prometheus.CounterVec
	DownstreamDuration *prometheus.HistogramVec
	FaultActive        *prometheus.GaugeVec
}

var buckets = []float64{0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10}

func New() *Metrics {
	reg := prometheus.NewRegistry()
	m := &Metrics{
		Registry: reg,
		HTTPRequests: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "http_requests_total",
			Help: "HTTP requests served by route, method and status.",
		}, []string{"route", "method", "status"}),
		HTTPDuration: prometheus.NewHistogramVec(prometheus.HistogramOpts{
			Name:    "http_request_duration_seconds",
			Help:    "HTTP request latency by route.",
			Buckets: buckets,
		}, []string{"route"}),
		DownstreamRequests: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "downstream_requests_total",
			Help: "Downstream calls by dependency and outcome.",
		}, []string{"dependency", "outcome"}),
		DownstreamDuration: prometheus.NewHistogramVec(prometheus.HistogramOpts{
			Name:    "downstream_request_duration_seconds",
			Help:    "Downstream call latency by dependency.",
			Buckets: buckets,
		}, []string{"dependency"}),
		FaultActive: prometheus.NewGaugeVec(prometheus.GaugeOpts{
			Name: "fault_active",
			Help: "1 while an injected fault of this kind is active.",
		}, []string{"kind"}),
	}
	reg.MustRegister(
		collectors.NewGoCollector(),
		collectors.NewProcessCollector(collectors.ProcessCollectorOpts{}),
		m.HTTPRequests,
		m.HTTPDuration,
		m.DownstreamRequests,
		m.DownstreamDuration,
		m.FaultActive,
	)
	return m
}

func (m *Metrics) Handler() http.Handler {
	return promhttp.HandlerFor(m.Registry, promhttp.HandlerOpts{})
}

func (m *Metrics) ObserveHTTP(route, method string, status int, elapsed time.Duration) {
	m.HTTPRequests.WithLabelValues(route, method, strconv.Itoa(status)).Inc()
	m.HTTPDuration.WithLabelValues(route).Observe(elapsed.Seconds())
}

func (m *Metrics) ObserveDownstream(dependency string, ok bool, elapsed time.Duration) {
	outcome := "ok"
	if !ok {
		outcome = "error"
	}
	m.DownstreamRequests.WithLabelValues(dependency, outcome).Inc()
	m.DownstreamDuration.WithLabelValues(dependency).Observe(elapsed.Seconds())
}

func (m *Metrics) SetFault(kind string, active bool) {
	v := 0.0
	if active {
		v = 1
	}
	m.FaultActive.WithLabelValues(kind).Set(v)
}
