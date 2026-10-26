package topology

import (
	"fmt"
	"os"
	"path/filepath"
	"sort"

	"gopkg.in/yaml.v3"
)

type Service struct {
	Container         string            `yaml:"container"`
	URL               string            `yaml:"url"`
	AdminURL          string            `yaml:"admin_url"`
	DependsOn         []string          `yaml:"depends_on"`
	DownstreamProxies map[string]string `yaml:"downstream_proxies"`
	DatastoreProxy    string            `yaml:"datastore_proxy"`
}

type Infra struct {
	Container string `yaml:"container"`
}

type Proxy struct {
	Listen   string `yaml:"listen"`
	Upstream string `yaml:"upstream"`
}

type Topology struct {
	Gateway        string             `yaml:"gateway"`
	ToxiproxyURL   string             `yaml:"toxiproxy_url"`
	Services       map[string]Service `yaml:"services"`
	Infrastructure map[string]Infra   `yaml:"infrastructure"`
	Banned         []string           `yaml:"banned"`
	Proxies        map[string]Proxy   `yaml:"proxies"`
}

func Load(path string) (*Topology, error) {
	raw, err := os.ReadFile(filepath.Clean(path))
	if err != nil {
		return nil, fmt.Errorf("read topology: %w", err)
	}
	return Parse(raw)
}

func Parse(raw []byte) (*Topology, error) {
	var t Topology
	if err := yaml.Unmarshal(raw, &t); err != nil {
		return nil, fmt.Errorf("parse topology: %w", err)
	}
	if err := t.validate(); err != nil {
		return nil, err
	}
	return &t, nil
}

func (t *Topology) validate() error {
	if len(t.Services) == 0 {
		return fmt.Errorf("topology has no services")
	}
	if _, ok := t.Services[t.Gateway]; !ok {
		return fmt.Errorf("gateway %q is not a service", t.Gateway)
	}
	for name, svc := range t.Services {
		if svc.Container == "" || svc.URL == "" || svc.AdminURL == "" {
			return fmt.Errorf("service %s needs container, url and admin_url", name)
		}
		for dep, proxy := range svc.DownstreamProxies {
			if _, ok := t.Proxies[proxy]; !ok {
				return fmt.Errorf("service %s proxy for %s references unknown proxy %q", name, dep, proxy)
			}
		}
		if svc.DatastoreProxy != "" {
			if _, ok := t.Proxies[svc.DatastoreProxy]; !ok {
				return fmt.Errorf("service %s datastore proxy %q is unknown", name, svc.DatastoreProxy)
			}
		}
	}
	return nil
}

func (t *Topology) Service(name string) (Service, error) {
	svc, ok := t.Services[name]
	if !ok {
		return Service{}, fmt.Errorf("unknown service %q (known: %v)", name, t.ServiceNames())
	}
	return svc, nil
}

func (t *Topology) ServiceNames() []string {
	names := make([]string, 0, len(t.Services))
	for name := range t.Services {
		names = append(names, name)
	}
	sort.Strings(names)
	return names
}

func (t *Topology) DefaultDownstreamProxy(name string) (string, error) {
	svc, err := t.Service(name)
	if err != nil {
		return "", err
	}
	for _, dep := range svc.DependsOn {
		if _, isService := t.Services[dep]; !isService {
			continue
		}
		if proxy, ok := svc.DownstreamProxies[dep]; ok {
			return proxy, nil
		}
	}
	if svc.DatastoreProxy != "" {
		return svc.DatastoreProxy, nil
	}
	return "", fmt.Errorf("service %s has no downstream proxy", name)
}

func (t *Topology) OutageProxy(name string) (string, error) {
	svc, err := t.Service(name)
	if err != nil {
		return "", err
	}
	if svc.DatastoreProxy != "" {
		return svc.DatastoreProxy, nil
	}
	return t.DefaultDownstreamProxy(name)
}
