package topology

import (
	"os"
	"path/filepath"
	"testing"
)

const sample = `
gateway: api-gateway
toxiproxy_url: http://localhost:8474
services:
  api-gateway:
    container: c-gw
    url: http://localhost:8080
    admin_url: http://localhost:9080
    depends_on: [orders]
    downstream_proxies: {orders: gateway_orders}
  orders:
    container: c-orders
    url: http://localhost:8081
    admin_url: http://localhost:9081
    depends_on: [inventory, postgres]
    downstream_proxies: {inventory: orders_inventory, postgres: orders_postgres}
    datastore_proxy: orders_postgres
  inventory:
    container: c-inv
    url: http://localhost:8082
    admin_url: http://localhost:9082
    depends_on: [redis]
    downstream_proxies: {redis: inventory_redis}
    datastore_proxy: inventory_redis
infrastructure:
  postgres: {container: c-pg}
  redis: {container: c-redis}
banned: [postgres, redis]
proxies:
  gateway_orders: {listen: "0.0.0.0:18081", upstream: "orders:8080"}
  orders_inventory: {listen: "0.0.0.0:18082", upstream: "inventory:8080"}
  orders_postgres: {listen: "0.0.0.0:15432", upstream: "postgres:5432"}
  inventory_redis: {listen: "0.0.0.0:16379", upstream: "redis:6379"}
`

func TestParseAndProxySelection(t *testing.T) {
	topo, err := Parse([]byte(sample))
	if err != nil {
		t.Fatal(err)
	}
	if got := topo.ServiceNames(); len(got) != 3 || got[0] != "api-gateway" {
		t.Fatalf("names = %v", got)
	}
	cases := map[string][2]string{
		"api-gateway": {"gateway_orders", "gateway_orders"},
		"orders":      {"orders_inventory", "orders_postgres"},
		"inventory":   {"inventory_redis", "inventory_redis"},
	}
	for svc, want := range cases {
		down, err := topo.DefaultDownstreamProxy(svc)
		if err != nil || down != want[0] {
			t.Fatalf("%s downstream = %q err %v", svc, down, err)
		}
		out, err := topo.OutageProxy(svc)
		if err != nil || out != want[1] {
			t.Fatalf("%s outage = %q err %v", svc, out, err)
		}
	}
	if _, err := topo.Service("nope"); err == nil {
		t.Fatal("expected unknown service error")
	}
	if _, err := topo.DefaultDownstreamProxy("nope"); err == nil {
		t.Fatal("expected error")
	}
}

func TestValidation(t *testing.T) {
	for _, bad := range []string{
		"gateway: x\nservices: {}\n",
		"gateway: x\nservices:\n  y: {container: c, url: u, admin_url: a}\n",
		"gateway: y\nservices:\n  y: {container: c, url: u}\n",
		"gateway: y\nservices:\n  y: {container: c, url: u, admin_url: a, downstream_proxies: {z: nope}}\n",
		"gateway: y\nservices:\n  y: {container: c, url: u, admin_url: a, datastore_proxy: nope}\n",
		"gateway: [\n",
	} {
		if _, err := Parse([]byte(bad)); err == nil {
			t.Fatalf("expected error for %q", bad)
		}
	}
}

func TestLoadFile(t *testing.T) {
	path := filepath.Join(t.TempDir(), "t.yaml")
	if err := os.WriteFile(path, []byte(sample), 0o600); err != nil {
		t.Fatal(err)
	}
	topo, err := Load(path)
	if err != nil || topo.Gateway != "api-gateway" {
		t.Fatalf("load: %v", err)
	}
	if _, err := Load(filepath.Join(t.TempDir(), "missing.yaml")); err == nil {
		t.Fatal("expected missing file error")
	}
}
