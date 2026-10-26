import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import htm from "htm";

const html = htm.bind(React.createElement);
const REFRESH_MS = 10000;

async function getJson(url) {
  const response = await fetch(url);
  if (!response.ok) throw new Error(`${url}: ${response.status}`);
  return response.json();
}

async function postJson(url, body) {
  const response = await fetch(url, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!response.ok) throw new Error(`${url}: ${response.status}`);
  return response.json();
}

function ago(iso) {
  if (!iso) return "";
  const seconds = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 1000));
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  return `${Math.floor(seconds / 3600)}h`;
}

function fmtSeconds(value) {
  return value == null ? "–" : `${value.toFixed(1)}s`;
}

function useOperator() {
  const [name, setName] = useState(() => {
    try {
      return localStorage.getItem("argus.operator") || "";
    } catch {
      return "";
    }
  });
  const ensure = useCallback(() => {
    let current = name;
    if (!current) {
      current = window.prompt("Your name for the audit trail") || "";
      if (current) {
        setName(current);
        try {
          localStorage.setItem("argus.operator", current);
        } catch {
          return current;
        }
      }
    }
    return current;
  }, [name]);
  return ensure;
}

function Header({ health, connected }) {
  const agents = health?.agents || [];
  return html`<header>
    <h1>ARGUS</h1>
    <div class="pills">
      <span class=${`pill ${connected ? "ok" : "bad"}`}>ws ${connected ? "live" : "offline"}</span>
      <span class=${`pill ${health?.nats ? "ok" : "bad"}`}>nats</span>
      <span class=${`pill ${health?.db ? "ok" : "bad"}`}>db</span>
      ${agents.map(
        (a) =>
          html`<span key=${a.agent} class=${`pill ${a.healthy && Date.now() - new Date(a.last_seen).getTime() < 60000 ? "ok" : "warn"}`}
            >${a.agent}</span
          >`,
      )}
    </div>
  </header>`;
}

function Stats({ stats }) {
  const open = Object.entries(stats?.by_state || {})
    .filter(([state]) => state !== "closed")
    .reduce((sum, [, count]) => sum + count, 0);
  const cells = [
    ["open incidents", open],
    ["last 24h", stats?.incidents ?? "–"],
    ["MTTD", fmtSeconds(stats?.mttd_sec)],
    ["MTTR", fmtSeconds(stats?.mttr_sec)],
    ["resolved", stats?.by_outcome?.resolved ?? 0],
    ["escalated", stats?.by_outcome?.escalated ?? 0],
    ["false positive", stats?.by_outcome?.false_positive ?? 0],
    ["rolled back", stats?.by_outcome?.rolled_back ?? 0],
  ];
  return html`<div class="stats">
    ${cells.map(([label, value]) => html`<div key=${label} class="stat"><div class="label">${label}</div><div class="value">${value}</div></div>`)}
  </div>`;
}

function IncidentTable({ incidents, selected, onSelect }) {
  if (!incidents.length) return html`<div class="empty">No incidents yet.</div>`;
  return html`<table>
    <thead>
      <tr><th>state</th><th>service</th><th>sev</th><th>cause</th><th>runbook</th><th>conf</th><th>outcome</th><th>age</th></tr>
    </thead>
    <tbody>
      ${incidents.map(
        (i) => html`<tr key=${i.id} class=${selected === i.id ? "selected" : ""} onClick=${() => onSelect(i.id)}>
          <td><span class=${`state ${i.state}`}>${i.state}</span></td>
          <td>${i.service}</td>
          <td>${i.severity || ""}</td>
          <td>${i.cause_class || ""}</td>
          <td>${i.runbook_id || ""}</td>
          <td>${i.confidence != null ? i.confidence.toFixed(2) : ""}</td>
          <td><span class=${`outcome ${i.outcome || ""}`}>${i.outcome || ""}</span></td>
          <td class="muted">${ago(i.opened_at)}</td>
        </tr>`,
      )}
    </tbody>
  </table>`;
}

function Detail({ detail }) {
  if (!detail) return html`<div class="empty">Select an incident.</div>`;
  const { incident, events, diagnoses, executions, proposal } = detail;
  const diagnosis = diagnoses?.[diagnoses.length - 1];
  return html`<div>
    <div><strong>${incident.service}</strong> <span class=${`state ${incident.state}`}>${incident.state}</span>
      <span class="muted"> ${incident.id}</span></div>
    <h2 style=${{ marginTop: "12px" }}>timeline</h2>
    <ul class="timeline">
      ${events.map((e) => html`<li key=${e.id}><span class="t">${new Date(e.at).toLocaleTimeString()}</span>${e.from_state || "∅"} → ${e.to_state} <span class="muted">by ${e.by_agent}</span></li>`)}
    </ul>
    ${diagnosis &&
    html`<h2 style=${{ marginTop: "12px" }}>diagnosis · ${diagnosis.mode} · confidence ${Number(diagnosis.confidence).toFixed(2)}</h2>
      ${diagnosis.hypotheses.map(
        (h, index) => html`<div key=${index} class=${`hyp ${index === diagnosis.winner ? "winner" : ""}`}>
          <span class="score">${diagnosis.scores[index]?.total ?? ""}</span>
          <strong>${h.role}</strong> · ${h.cause_class} on ${h.cause_service} → ${h.runbook_id}
          <div class="muted">${h.rationale}</div>
        </div>`,
      )}`}
    ${proposal && html`<h2 style=${{ marginTop: "12px" }}>proposal</h2><div>${proposal.runbook_id} on ${proposal.target} · ${proposal.decision || "pending"} <span class="muted">${proposal.reason || ""}</span></div>`}
    ${executions?.length
      ? html`<h2 style=${{ marginTop: "12px" }}>executions</h2>
          ${executions.map((x) => html`<div key=${x.id}>${x.runbook_id} on ${x.target} · <strong>${x.status}</strong><pre>${JSON.stringify(x.detail, null, 1)}</pre></div>`)}`
      : null}
  </div>`;
}

function Pending({ pending, onDecide }) {
  if (!pending.length) return html`<div class="empty">Nothing waiting for a human.</div>`;
  return html`<table>
    <thead><tr><th>service</th><th>runbook</th><th>radius</th><th>reason</th><th></th></tr></thead>
    <tbody>
      ${pending.map(
        (p) => html`<tr key=${p.id}>
          <td>${p.target}</td><td>${p.runbook_id}</td><td>${p.blast_radius != null ? Number(p.blast_radius).toFixed(2) : ""}</td>
          <td class="muted">${p.reason || ""}</td>
          <td>
            <button onClick=${() => onDecide(p.incident_id, "approve")}>Approve</button>
            <button class="danger" onClick=${() => onDecide(p.incident_id, "reject")}>Reject</button>
          </td>
        </tr>`,
      )}
    </tbody>
  </table>`;
}

function App() {
  const [health, setHealth] = useState(null);
  const [stats, setStats] = useState(null);
  const [incidents, setIncidents] = useState([]);
  const [pending, setPending] = useState([]);
  const [selected, setSelected] = useState(null);
  const [detail, setDetail] = useState(null);
  const [connected, setConnected] = useState(false);
  const ensureOperator = useOperator();
  const timer = useRef(null);

  const refresh = useCallback(async () => {
    const [h, s, list, p] = await Promise.all([
      getJson("/api/health").catch(() => null),
      getJson("/api/stats").catch(() => null),
      getJson("/api/incidents?limit=100").catch(() => []),
      getJson("/api/proposals/pending").catch(() => []),
    ]);
    setHealth(h);
    setStats(s);
    setIncidents(list);
    setPending(p);
  }, []);

  const loadDetail = useCallback(async (id) => {
    if (!id) return;
    setDetail(await getJson(`/api/incidents/${id}`).catch(() => null));
  }, []);

  useEffect(() => {
    refresh();
    timer.current = setInterval(refresh, REFRESH_MS);
    return () => clearInterval(timer.current);
  }, [refresh]);

  useEffect(() => {
    loadDetail(selected);
  }, [selected, loadDetail]);

  useEffect(() => {
    let socket;
    let retry;
    const open = () => {
      const scheme = location.protocol === "https:" ? "wss" : "ws";
      socket = new WebSocket(`${scheme}://${location.host}/ws`);
      socket.onopen = () => setConnected(true);
      socket.onmessage = (event) => {
        const message = JSON.parse(event.data);
        refresh();
        if (selected && message.data?.incident_id === selected) loadDetail(selected);
      };
      socket.onclose = () => {
        setConnected(false);
        retry = setTimeout(open, 2000);
      };
    };
    open();
    return () => {
      clearTimeout(retry);
      if (socket) socket.close();
    };
  }, [refresh, loadDetail, selected]);

  const decide = useCallback(
    async (incidentId, action) => {
      const by = ensureOperator();
      if (!by) return;
      await postJson(`/api/incidents/${incidentId}/${action}`, { by }).catch((error) => window.alert(error.message));
      refresh();
    },
    [ensureOperator, refresh],
  );

  const sorted = useMemo(() => [...incidents].sort((a, b) => (a.state === "closed") - (b.state === "closed")), [incidents]);

  return html`<${React.Fragment}>
    <${Header} health=${health} connected=${connected} />
    <main>
      <${Stats} stats=${stats} />
      <section class="panel">
        <h2>incidents</h2>
        <${IncidentTable} incidents=${sorted} selected=${selected} onSelect=${setSelected} />
      </section>
      <section class="panel">
        <h2>detail</h2>
        <${Detail} detail=${detail} />
      </section>
      <section class="panel" style=${{ gridColumn: "1 / -1" }}>
        <h2>pending approvals</h2>
        <${Pending} pending=${pending} onDecide=${decide} />
      </section>
    </main>
  <//>`;
}

createRoot(document.getElementById("root")).render(html`<${App} />`);
