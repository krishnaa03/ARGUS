package config

import (
	"errors"
	"fmt"
	"os"
	"strconv"
	"strings"
	"time"
)

type Loader struct {
	lookup func(string) (string, bool)
	errs   []error
}

func New() *Loader {
	return &Loader{lookup: os.LookupEnv}
}

func NewFromMap(values map[string]string) *Loader {
	return &Loader{lookup: func(key string) (string, bool) {
		v, ok := values[key]
		return v, ok
	}}
}

func (l *Loader) raw(key string) (string, bool) {
	v, ok := l.lookup(key)
	if !ok {
		return "", false
	}
	v = strings.TrimSpace(v)
	if v == "" {
		return "", false
	}
	return v, true
}

func (l *Loader) fail(key string, err error) {
	l.errs = append(l.errs, fmt.Errorf("%s: %w", key, err))
}

func (l *Loader) MustString(key string) string {
	v, ok := l.raw(key)
	if !ok {
		l.fail(key, errors.New("required"))
		return ""
	}
	return v
}

func (l *Loader) String(key, def string) string {
	v, ok := l.raw(key)
	if !ok {
		return def
	}
	return v
}

func (l *Loader) Int(key string, def int) int {
	v, ok := l.raw(key)
	if !ok {
		return def
	}
	n, err := strconv.Atoi(v)
	if err != nil {
		l.fail(key, fmt.Errorf("invalid integer %q", v))
		return def
	}
	return n
}

func (l *Loader) Float(key string, def float64) float64 {
	v, ok := l.raw(key)
	if !ok {
		return def
	}
	f, err := strconv.ParseFloat(v, 64)
	if err != nil {
		l.fail(key, fmt.Errorf("invalid float %q", v))
		return def
	}
	return f
}

func (l *Loader) Duration(key string, def time.Duration) time.Duration {
	v, ok := l.raw(key)
	if !ok {
		return def
	}
	d, err := time.ParseDuration(v)
	if err != nil {
		l.fail(key, fmt.Errorf("invalid duration %q", v))
		return def
	}
	if d <= 0 {
		l.fail(key, fmt.Errorf("duration must be positive, got %q", v))
		return def
	}
	return d
}

func (l *Loader) Port(key string, def int) int {
	p := l.Int(key, def)
	if p < 1 || p > 65535 {
		l.fail(key, fmt.Errorf("port out of range: %d", p))
		return def
	}
	return p
}

func (l *Loader) Err() error {
	if len(l.errs) == 0 {
		return nil
	}
	return errors.Join(l.errs...)
}

type Common struct {
	ServiceName       string
	Port              int
	AdminPort         int
	AdminToken        string
	LogLevel          string
	DownstreamTimeout time.Duration
}

func LoadCommon(l *Loader, defaultName string) Common {
	c := Common{
		ServiceName:       l.String("SERVICE_NAME", defaultName),
		Port:              l.Port("PORT", 8080),
		AdminPort:         l.Port("ADMIN_PORT", 9090),
		AdminToken:        l.MustString("ADMIN_TOKEN"),
		LogLevel:          strings.ToLower(l.String("LOG_LEVEL", "info")),
		DownstreamTimeout: l.Duration("DOWNSTREAM_TIMEOUT", 2*time.Second),
	}
	switch c.LogLevel {
	case "debug", "info", "warn", "error":
	default:
		l.fail("LOG_LEVEL", fmt.Errorf("unknown level %q", c.LogLevel))
	}
	if c.Port == c.AdminPort {
		l.fail("ADMIN_PORT", errors.New("must differ from PORT"))
	}
	return c
}
