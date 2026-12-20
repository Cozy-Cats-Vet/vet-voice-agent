// Live page: the agent's current calls, from /live.json (polled), with a connected-time clock per call.
// Everything shown is set with textContent: numbers and names come from the phone network and records.
"use strict";

(function () {
  const rows = document.getElementById("lv-calls");
  const empty = document.getElementById("lv-empty");
  const agent = document.getElementById("lv-agent");
  const detail = document.getElementById("lv-detail");
  let calls = [];
  let skew = 0; // server clock minus this computer's clock, in ms

  function phone(n) {
    const d = (n || "").replace(/\D/g, "").slice(-10);
    return d.length === 10 ? `(${d.slice(0, 3)}) ${d.slice(3, 6)}-${d.slice(6)}` : (n || "Unknown");
  }

  function clock(sinceIso) {
    const s = Math.max(0, Math.floor((Date.now() + skew - new Date(sinceIso)) / 1000));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
    const mm = String(m).padStart(h ? 2 : 1, "0"), ss = String(r).padStart(2, "0");
    return h ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
  }

  function cell(text, cls) {
    const td = document.createElement("td");
    if (cls) td.className = cls;
    td.textContent = text;
    return td;
  }

  function draw() {
    rows.replaceChildren();
    for (const c of calls) {
      const tr = document.createElement("tr");
      const urg = document.createElement("td");
      if (c.urgency === "emergency" || c.urgency === "same_day") {
        const b = document.createElement("span");
        b.className = `badge ${c.urgency}`;
        b.textContent = c.urgency === "emergency" ? "Emergency" : "Same day";
        urg.append(b);
      }
      tr.append(
        urg,
        cell(clock(c.started_at), "num"),
        cell(phone(c.caller_number), "num"),
        cell(c.client_name || "Not identified"),
        cell(`${c.status} (${clock(c.status_since)})`),
        cell(c.transfer_attempts ? String(c.transfer_attempts) : "")
      );
      if (c.urgency === "emergency") tr.className = "emergency";
      else if (c.status === "ringing the front desk") tr.className = "ringing";
      rows.append(tr);
    }
    empty.hidden = calls.length > 0;
  }

  async function poll() {
    try {
      const res = await fetch("/live.json", { cache: "no-store" });
      const data = await res.json();
      if (data.updated_at) skew = new Date(data.updated_at) - Date.now() + (data.age_s || 0) * 1000;
      calls = data.calls || [];
      const a = data.agent || {};
      if (!data.running) {
        agent.textContent = "Agent not running";
        agent.className = "badge emergency";
        detail.textContent = data.updated_at ? `Last heard from ${data.age_s} s ago.` : "It hasn't written a status yet.";
      } else if (!a.registered) {
        agent.textContent = "Not connected to the phone system";
        agent.className = "badge emergency";
        detail.textContent = a.registration ? `Phone system says: ${a.registration}` : "";
      } else {
        agent.textContent = "Agent ready";
        agent.className = "badge live";
        detail.textContent = `${calls.length} call${calls.length === 1 ? "" : "s"} now.`;
      }
    } catch (e) {
      agent.textContent = "Can't reach the portal";
      agent.className = "badge emergency";
      detail.textContent = "";
    }
    draw();
  }

  poll();
  setInterval(poll, 3000);
  setInterval(draw, 1000);
})();
