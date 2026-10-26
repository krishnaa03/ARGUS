package jsonl

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sync"
)

type Writer struct {
	mu   sync.Mutex
	path string
}

func New(path string) *Writer {
	return &Writer{path: path}
}

func (w *Writer) Append(record any) error {
	if w == nil || w.path == "" {
		return nil
	}
	raw, err := json.Marshal(record)
	if err != nil {
		return fmt.Errorf("encode record: %w", err)
	}
	w.mu.Lock()
	defer w.mu.Unlock()
	if err := os.MkdirAll(filepath.Dir(w.path), 0o750); err != nil {
		return fmt.Errorf("create results dir: %w", err)
	}
	f, err := os.OpenFile(w.path, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o600)
	if err != nil {
		return fmt.Errorf("open %s: %w", w.path, err)
	}
	if _, err := f.Write(append(raw, '\n')); err != nil {
		closeErr := f.Close()
		return fmt.Errorf("write %s: %w", w.path, joinErr(err, closeErr))
	}
	if err := f.Close(); err != nil {
		return fmt.Errorf("close %s: %w", w.path, err)
	}
	return nil
}

func joinErr(err, closeErr error) error {
	if closeErr == nil {
		return err
	}
	return fmt.Errorf("%w (close: %w)", err, closeErr)
}
