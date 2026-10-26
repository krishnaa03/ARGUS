package jsonl

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestAppendCreatesDirAndAppendsLines(t *testing.T) {
	path := filepath.Join(t.TempDir(), "nested", "out.jsonl")
	w := New(path)
	if err := w.Append(map[string]any{"a": 1}); err != nil {
		t.Fatal(err)
	}
	if err := w.Append(map[string]any{"b": "x"}); err != nil {
		t.Fatal(err)
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(string(raw)), "\n")
	if len(lines) != 2 || lines[0] != `{"a":1}` || lines[1] != `{"b":"x"}` {
		t.Fatalf("lines = %v", lines)
	}
}

func TestAppendNoopWithoutPathAndFailsOnBadValue(t *testing.T) {
	var w *Writer
	if err := w.Append(map[string]any{"a": 1}); err != nil {
		t.Fatal(err)
	}
	if err := New("").Append(1); err != nil {
		t.Fatal(err)
	}
	if err := New(filepath.Join(t.TempDir(), "x.jsonl")).Append(make(chan int)); err == nil {
		t.Fatal("expected encode error")
	}
	dir := t.TempDir()
	if err := New(dir).Append(map[string]any{}); err == nil {
		t.Fatal("expected open error when path is a directory")
	}
}
