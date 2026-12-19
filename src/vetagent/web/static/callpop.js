// Call pop: live list of incoming calls plus desktop notifications. Fed by /callpop/events (Server-Sent Events).
// Everything shown is set with textContent: caller names come from the phone network and aren't trusted.
"use strict";

(function () {
  const list = document.getElementById("cp-calls");
  const empty = document.getElementById("cp-empty");
  const conn = document.getElementById("cp-conn");
  const ami = document.getElementById("cp-ami");
  const notifyBtn = document.getElementById("cp-notify");
  const notifyState = document.getElementById("cp-notify-state");
  const testBtn = document.getElementById("cp-test");
  const calls = new Map(); // call_id -> {data, el, note}
  const MAX = 10;

  function phone(n) {
    const d = (n || "").replace(/\D/g, "").slice(-10);
    return d.length === 10 ? `(${d.slice(0, 3)}) ${d.slice(3, 6)}-${d.slice(6)}` : (n || "Unknown caller");
  }

  function when(iso) {
    const t = new Date(iso);
    return isNaN(t) ? "" : t.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  }

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }

  function petsText(pets) {
    return (pets || []).map((p) => (p.species ? `${p.name} (${p.species})` : p.name)).join(", ");
  }

  function headline(c) {
    const clients = c.clients || [];
    if (clients.length === 1) return clients[0].name;
    if (clients.length > 1) return `${clients.length} clients share this number`;
    return c.name || phone(c.number);
  }

  function render(entry) {
    const c = entry.data;
    const li = entry.el || el("li", "card cp-call");
    li.replaceChildren();
    const top = el("div", "cp-top");
    top.append(el("strong", "cp-who", headline(c)), el("span", "cp-num", phone(c.number)), el("span", "sub", when(c.at)));
    li.append(top);
    if (c.lookup === "pending") li.append(el("div", "sub", "Looking up the caller..."));
    if (c.error) li.append(el("div", "danger-text", c.error));
    if (c.lookup === "done" && !c.error && !(c.clients || []).length) li.append(el("div", "sub", "Not found in the practice system (new client?)."));
    for (const cl of c.clients || []) {
      const row = el("div", "cp-client");
      if (cl.url) {
        const a = el("a", "", cl.name);
        a.href = cl.url;
        a.target = "_blank";
        a.rel = "noopener";
        row.append(a);
      } else {
        row.append(el("span", "", cl.name));
      }
      const pets = petsText(cl.pets);
      if (pets) row.append(el("span", "sub", " · " + pets));
      for (const p of cl.pets || []) for (const a of p.alerts || []) row.append(el("span", "chip warn", `${p.name}: ${a}`));
      li.append(row);
    }
    entry.el = li;
    return li;
  }

  function show(c, fresh) {
    let entry = calls.get(c.call_id);
    if (!entry) {
      entry = { data: c };
      calls.set(c.call_id, entry);
      list.prepend(render(entry));
      while (list.children.length > MAX) {
        const last = list.lastElementChild;
        for (const [id, e] of calls) if (e.el === last) calls.delete(id);
        last.remove();
      }
    } else {
      entry.data = c;
      render(entry);
    }
    empty.hidden = calls.size > 0;
    if (fresh) notify(entry);
  }

  // ---- desktop notifications ----

  function notify(entry) {
    if (!("Notification" in window) || Notification.permission !== "granted") return;
    const c = entry.data;
    const first = (c.clients || [])[0];
    const body = [phone(c.number), first ? petsText(first.pets) : "", c.lookup === "pending" ? "Looking up..." : ""]
      .filter(Boolean).join("\n");
    if (entry.note) entry.note.onclick = null;
    // Same tag: the lookup result replaces the first notification instead of adding a second one.
    const n = new Notification("Incoming call: " + headline(c), { body, tag: c.call_id, requireInteraction: true });
    n.onclick = () => {
      const url = (c.clients || []).length === 1 ? c.clients[0].url : "";
      if (url) window.open(url, "_blank", "noopener");
      else window.focus();
      n.close();
    };
    entry.note = n;
  }

  function notifyUi() {
    if (!("Notification" in window)) {
      notifyState.textContent = "This browser can't show desktop notifications.";
      return;
    }
    if (!window.isSecureContext) {
      notifyState.textContent = "Notifications need the https:// address of this page.";
      return;
    }
    const p = Notification.permission;
    notifyBtn.hidden = p !== "default";
    notifyState.textContent = p === "granted" ? "Desktop notifications on."
      : p === "denied" ? "Notifications are blocked for this site: allow them from the lock icon in the address bar." : "";
  }

  notifyBtn.addEventListener("click", async () => {
    await Notification.requestPermission();
    notifyUi();
  });

  if (testBtn) {
    testBtn.addEventListener("click", () => fetch("/callpop/test", { method: "POST" }));
  }

  // ---- live feed ----

  function status(m) {
    const labels = { connected: "Phone system connected", disconnected: "Phone system not connected", off: "Phone system not set up" };
    ami.textContent = labels[m.ami] ? labels[m.ami] + (m.detail ? ": " + m.detail : "") : "";
    ami.className = m.ami === "connected" ? "sub" : "danger-text";
  }

  function connect() {
    const es = new EventSource("/callpop/events");
    es.onopen = () => { conn.textContent = "Live"; conn.className = "badge live"; };
    es.onerror = () => { conn.textContent = "Reconnecting..."; conn.className = "badge emergency"; };
    es.onmessage = (ev) => {
      const m = JSON.parse(ev.data);
      if (m.type === "hello") {
        status(m);
        for (const c of (m.recent || []).slice().reverse()) if (!calls.has(c.call_id)) show(c, false);
      } else if (m.type === "status") {
        status(m);
      } else if (m.type === "incoming_call") {
        show(m, true);
      } else if (m.type === "caller_lookup") {
        const entry = calls.get(m.call_id);
        if (entry) {
          entry.data = { ...entry.data, lookup: "done", clients: m.clients, error: m.error };
          render(entry);
          if (entry.note) notify(entry);
        }
      }
    };
  }

  notifyUi();
  connect();
})();
