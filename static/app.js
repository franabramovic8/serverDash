const byId = (id) => document.getElementById(id);
const historyPoints = [];
let metricsInFlight = false;
let smartLoadedAt = 0;
let cpuStressPollTimer = null;
let cpuStressStatusInFlight = false;
let cpuStressWasRunning = false;
const THEME_KEY = "serverdash-theme";
try {
  document.documentElement.dataset.theme = localStorage.getItem(THEME_KEY) === "dark" ? "dark" : "light";
} catch (_error) {
  document.documentElement.dataset.theme = "light";
}

function updateThemeButton() {
  const themeColor = document.querySelector('meta[name="theme-color"]');
  if (themeColor) themeColor.content = document.documentElement.dataset.theme === "dark" ? "#0c1420" : "#f4f7fb";
  const button = byId("theme-toggle");
  if (!button) return;
  const isDark = document.documentElement.dataset.theme === "dark";
  const label = isDark ? "Switch to light mode" : "Switch to dark mode";
  button.textContent = isDark ? "☀" : "☾";
  button.title = label;
  button.setAttribute("aria-label", label);
  button.setAttribute("aria-pressed", String(isDark));
}

updateThemeButton();
if (byId("theme-toggle")) {
  byId("theme-toggle").addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem(THEME_KEY, next); } catch (_error) { /* Theme still applies for this page. */ }
    updateThemeButton();
  });
}

function gib(bytes) {
  if (!Number.isFinite(bytes)) return "—";
  const value = bytes / (1024 ** 3);
  return `${value.toFixed(value >= 100 ? 0 : 1)} GiB`;
}

function shortDuration(seconds) {
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor((seconds % 86400) / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  if (days) return `${days}d ${hours}h`;
  if (hours) return `${hours}h ${minutes}m`;
  return `${minutes}m`;
}

function setMeter(id, value) {
  const meter = byId(id);
  if (meter) meter.style.width = `${Math.max(0, Math.min(100, Number(value) || 0))}%`;
}

function renderCpuStress(state) {
  const start = byId("cpu-stress-start");
  const stop = byId("cpu-stress-stop");
  const status = byId("cpu-stress-status");
  if (!start || !stop || !status) return;
  const running = Boolean(state && state.running);
  start.hidden = running;
  stop.hidden = !running;
  if (running) {
    cpuStressWasRunning = true;
    const workers = Number(state.workers) || 4;
    const seconds = Math.max(0, Number(state.remaining_seconds) || 0);
    status.textContent = `Running on ${workers} CPU threads · ${seconds}s left`;
    if (!cpuStressPollTimer) cpuStressPollTimer = window.setInterval(loadCpuStressStatus, 1000);
    return;
  }
  if (cpuStressPollTimer) {
    window.clearInterval(cpuStressPollTimer);
    cpuStressPollTimer = null;
  }
  status.textContent = state && state.message ? state.message : (cpuStressWasRunning ? "Test complete" : "Optional · all CPU threads");
  cpuStressWasRunning = false;
}

async function loadCpuStressStatus() {
  if (cpuStressStatusInFlight) return;
  cpuStressStatusInFlight = true;
  try {
    const response = await fetch("/api/cpu-stress", { credentials: "same-origin", cache: "no-store" });
    if (response.status === 401) {
      location.assign("/login");
      return;
    }
    if (!response.ok) throw new Error("Stress test status unavailable");
    renderCpuStress(await response.json());
  } catch (_error) {
    const status = byId("cpu-stress-status");
    if (status) status.textContent = "Status unavailable · test auto-stops after 30 seconds";
  } finally {
    cpuStressStatusInFlight = false;
  }
}

async function sendCpuStressAction(path) {
  const start = byId("cpu-stress-start");
  const stop = byId("cpu-stress-stop");
  const status = byId("cpu-stress-status");
  if (!start || !stop || !status) return;
  start.disabled = true;
  stop.disabled = true;
  status.textContent = path.endsWith("/stop") ? "Stopping test…" : "Starting test…";
  try {
    const response = await fetch(path, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    const result = await response.json();
    if (response.status === 401) {
      location.assign("/login");
      return;
    }
    if (!response.ok) throw new Error(result.error || "CPU stress test unavailable");
    renderCpuStress(result);
  } catch (reason) {
    status.textContent = reason.message || "Could not control the CPU stress test";
  } finally {
    start.disabled = false;
    stop.disabled = false;
  }
}

if (byId("cpu-stress-start")) {
  byId("cpu-stress-start").addEventListener("click", () => sendCpuStressAction("/api/cpu-stress"));
  byId("cpu-stress-stop").addEventListener("click", () => sendCpuStressAction("/api/cpu-stress/stop"));
}

function paintChart(cpu, memory) {
  historyPoints.push({ cpu: Number(cpu) || 0, memory: Number(memory) || 0 });
  if (historyPoints.length > 20) historyPoints.shift();
  const line = (key) => historyPoints.map((point, index) => {
    const x = historyPoints.length === 1 ? 600 : index * 600 / (historyPoints.length - 1);
    const y = 150 - (Math.max(0, Math.min(100, point[key])) / 100) * 130;
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(" ");
  const cpuPoints = line("cpu");
  byId("cpu-line").setAttribute("points", cpuPoints);
  byId("memory-line").setAttribute("points", line("memory"));
  if (historyPoints.length) {
    const firstX = historyPoints.length === 1 ? 600 : 0;
    const lastX = historyPoints.length === 1 ? 600 : 600;
    byId("cpu-area").setAttribute("d", `M${firstX},150 L${cpuPoints.replaceAll(" ", " L")} L${lastX},150 Z`);
  }
}

function updateServices(services) {
  const list = byId("service-list");
  list.replaceChildren();
  (services || []).forEach((service) => {
    const row = document.createElement("div");
    row.className = "service-row";
    const name = document.createElement("span");
    name.textContent = service.name;
    const state = document.createElement("span");
    state.className = `service-state${service.active ? "" : " is-down"}`;
    const dot = document.createElement("i");
    dot.setAttribute("aria-hidden", "true");
    const label = document.createElement("span");
    label.textContent = service.status || (service.active ? "Running" : "Stopped");
    state.append(dot, label);
    row.append(name, state);
    list.append(row);
  });
}

function portUrl(service, port, protocol) {
  if (protocol !== "tcp") return null;
  const rawHost = window.location.hostname;
  const host = rawHost.includes(":") ? `[${rawHost}]` : rawHost;
  if (service === "serverDash" && port === 8443) return `${window.location.origin}/`;
  if (service === "Pi-hole web" && (port === 80 || port === 443)) return `${port === 443 ? "https" : "http"}://${host}${port === 80 ? "" : `:${port}`}/admin/`;
  if (service === "Cockpit" && port === 9090) return `https://${host}:${port}/`;
  if (service === "Transmission" && port === 9091) return `http://${host}:${port}/transmission/web/`;
  if (service === "Jellyfin" && (port === 8096 || port === 8920)) return `${port === 8920 ? "https" : "http"}://${host}:${port}/`;
  return null;
}

function updatePorts(ports) {
  const list = byId("ports-list");
  if (!list) return;
  list.replaceChildren();
  if (!Array.isArray(ports) || ports.length === 0) {
    const empty = document.createElement("li");
    empty.className = "port-row ports-empty";
    empty.textContent = "No listening ports were reported.";
    list.append(empty);
    return;
  }
  ports.forEach((entry) => {
    const row = document.createElement("li");
    row.className = "port-row";
    const service = document.createElement("span");
    service.className = "port-service";
    service.textContent = entry.service || entry.process || "Unknown service";
    const number = document.createElement("span");
    number.className = "port-number";
    number.append(document.createTextNode(String(entry.port)));
    const protocol = document.createElement("span");
    protocol.className = "port-protocol";
    protocol.textContent = entry.protocol || "?";
    number.append(protocol);
    const url = portUrl(entry.service, entry.port, entry.protocol);
    if (url) {
      const link = document.createElement("a");
      link.className = "port-link";
      link.href = url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = "Open";
      number.append(link);
    }
    const purpose = document.createElement("span");
    purpose.className = "port-purpose";
    purpose.textContent = entry.purpose || "Listening service";
    const address = document.createElement("span");
    address.className = "port-address";
    const addresses = (entry.addresses || []).map((value) => {
      if (value === "0.0.0.0" || value === "::" || value === "*") return "All interfaces";
      return String(value).replace("%", " · ");
    });
    address.textContent = addresses.length ? [...new Set(addresses)].join(", ") : "Address unavailable";
    row.append(service, number, purpose, address);
    list.append(row);
  });
}

function updateMetrics(data) {
  byId("host-name").textContent = data.host || "NAS";
  byId("overall-state").textContent = "NAS online";
  document.querySelector(".pulse-dot").className = "pulse-dot";
  byId("updated-at").textContent = `Updated ${new Date(data.updated_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })}`;
  byId("footer-clock").textContent = new Date().toLocaleString([], { dateStyle: "medium", timeStyle: "short" });

  const cpu = Number(data.cpu_percent) || 0;
  const memory = data.memory || {};
  byId("cpu-value").textContent = cpu.toFixed(0);
  setMeter("cpu-meter", cpu);
  byId("memory-value").textContent = Number(memory.percent || 0).toFixed(0);
  setMeter("memory-meter", memory.percent);
  byId("memory-used").textContent = `${gib(memory.used_bytes)} used`;
  byId("memory-total").textContent = `${gib(memory.total_bytes)} total`;
  byId("temperature-value").textContent = Number.isFinite(data.temperature_c) ? Number(data.temperature_c).toFixed(0) : "—";
  byId("temperature-state").textContent = Number.isFinite(data.temperature_c) ? "Sensor available" : "No sensor";
  if (data.power && data.power.available && Number.isFinite(data.power.watts)) {
    byId("power-value").textContent = Number(data.power.watts).toFixed(1);
    byId("power-unit").textContent = "W";
    byId("power-sensor").textContent = data.power.sensor || "Package sensor";
  } else {
    byId("power-value").textContent = "—";
    byId("power-unit").textContent = "";
    byId("power-sensor").textContent = "No power sensor detected";
  }
  byId("uptime-value").textContent = shortDuration(data.uptime_seconds || 0);
  paintChart(cpu, memory.percent);
  renderCpuStress(data.cpu_stress);

  const disk = data.disk || {};
  byId("drive-model").textContent = `${disk.model || "System drive"} · ${gib(disk.total_bytes)}`;
  byId("disk-used").textContent = gib(disk.used_bytes);
  byId("disk-total").textContent = gib(disk.total_bytes);
  byId("disk-free").textContent = `${gib(disk.free_bytes)} free`;
  byId("disk-percent").textContent = `${Number(disk.percent || 0).toFixed(0)}% used`;
  setMeter("disk-meter", disk.percent);

  const network = data.network || {};
  const internet = network.internet || {};
  const internetPill = byId("internet-pill");
  internetPill.textContent = internet.online ? "Online" : "Offline";
  internetPill.className = `status-pill ${internet.online ? "status-healthy" : "status-critical"}`;
  byId("latency").textContent = Number.isFinite(internet.latency_ms) ? `${Math.round(internet.latency_ms)} ms` : "—";
  byId("rx-rate").textContent = `${Number(network.rx_mbps || 0).toFixed(2)} Mbps`;
  byId("tx-rate").textContent = `${Number(network.tx_mbps || 0).toFixed(2)} Mbps`;
  byId("network-link").textContent = `${network.interface || "—"} · ${network.link_mbps ? `${network.link_mbps} Mbps` : "link speed unavailable"}`;
  byId("local-address").textContent = network.local_ip || "—";
  byId("gateway-address").textContent = network.gateway || "—";
  const tailscale = network.tailscale || {};
  byId("tailscale-address").textContent = (tailscale.ips || []).find((ip) => ip.includes(".")) || (tailscale.online ? "Connected" : "Unavailable");

  updateServices(data.services);
  updatePorts(data.ports);
  const shares = data.shares || [];
  byId("share-count").textContent = shares.length;
  document.querySelector(".share-summary").title = shares.length ? `Shares: ${shares.join(", ")}` : "No Samba shares detected";
}

async function loadMetrics() {
  if (metricsInFlight) return;
  metricsInFlight = true;
  try {
    const response = await fetch("/api/metrics", { credentials: "same-origin", cache: "no-store" });
    if (response.status === 401) {
      location.assign("/login");
      return;
    }
    if (!response.ok) throw new Error("metrics unavailable");
    updateMetrics(await response.json());
  } catch (_error) {
    byId("overall-state").textContent = "Reconnecting";
    document.querySelector(".pulse-dot").className = "pulse-dot is-warning";
  } finally {
    metricsInFlight = false;
  }
}

function smartItem(label, value) {
  const item = document.createElement("div");
  item.className = "smart-item";
  const title = document.createElement("span");
  title.textContent = label;
  const reading = document.createElement("strong");
  reading.textContent = value;
  item.append(title, reading);
  return item;
}

async function loadSmart() {
  const content = byId("smart-content");
  if (Date.now() - smartLoadedAt < 60_000) return;
  content.replaceChildren();
  const loading = document.createElement("p");
  loading.className = "muted";
  loading.textContent = "Reading drive health…";
  content.append(loading);
  try {
    const response = await fetch("/api/smart", { credentials: "same-origin", cache: "no-store" });
    const data = await response.json();
    if (!response.ok || !data.available) throw new Error("SMART unavailable");
    const health = data.smart_status && data.smart_status.passed === true;
    const pill = byId("disk-health-pill");
    pill.textContent = health ? "Drive healthy" : "Check drive";
    pill.className = `status-pill ${health ? "status-healthy" : "status-warning"}`;
    const attrs = (data.ata_smart_attributes && data.ata_smart_attributes.table) || [];
    const attrValue = (names) => {
      const found = attrs.find((entry) => names.some((name) => entry.name.toLowerCase().includes(name)));
      return found && found.raw && Number.isFinite(found.raw.value) ? found.raw.value : 0;
    };
    const temp = data.temperature && Number.isFinite(data.temperature.current) ? `${data.temperature.current} °C` : "Not reported";
    const hours = data.power_on_time && Number.isFinite(data.power_on_time.hours) ? `${data.power_on_time.hours.toLocaleString()} hr` : `${attrValue(["power_on_hours"]).toLocaleString()} hr`;
    const reallocated = attrValue(["reallocated_sector", "reallocated_event"]);
    const pending = attrValue(["current_pending_sector"]);
    const uncorrectable = attrValue(["offline_uncorrectable"]);
    const statusText = data.smart_status ? (health ? "Passed" : "Failed") : "Not reported";
    content.replaceChildren(
      smartItem("Overall SMART", statusText),
      smartItem("Drive temperature", temp),
      smartItem("Power-on time", hours),
      smartItem("Reallocated sectors", reallocated.toLocaleString()),
      smartItem("Pending sectors", pending.toLocaleString()),
      smartItem("Uncorrectable", uncorrectable.toLocaleString()),
    );
    smartLoadedAt = Date.now();
  } catch (_error) {
    byId("disk-health-pill").textContent = "SMART unavailable";
    byId("disk-health-pill").className = "status-pill status-neutral";
    content.replaceChildren();
    const message = document.createElement("p");
    message.className = "muted";
    message.textContent = "Could not read the drive’s SMART report.";
    content.append(message);
  }
}

const smartDetails = byId("smart-details");
if (smartDetails) {
  smartDetails.addEventListener("toggle", () => {
    if (smartDetails.open) loadSmart();
  });
}

if (byId("logout")) {
  byId("logout").addEventListener("click", async () => {
    await fetch("/api/logout", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    location.assign("/login");
  });
}

if (byId("speedtest-button")) {
  byId("speedtest-button").addEventListener("click", async () => {
    const button = byId("speedtest-button");
    const resultText = byId("speedtest-result");
    button.disabled = true;
    button.textContent = "Testing…";
    resultText.textContent = "Measuring the NAS connection. This transfers data.";
    try {
      const response = await fetch("/api/speedtest", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      const result = await response.json();
      if (response.status === 401) {
        location.assign("/login");
        return;
      }
      if (!response.ok) throw new Error(result.error || "Speed test failed");
      const provider = result.provider ? ` · ${result.provider}` : "";
      resultText.textContent = `↓ ${result.download_mbps} Mbps  ↑ ${result.upload_mbps} Mbps  ·  ${result.ping_ms} ms ping${provider}`;
    } catch (reason) {
      resultText.textContent = reason.message || "Speed test failed. Try again later.";
    } finally {
      button.disabled = false;
      button.textContent = "Run speed test";
    }
  });
}

if (byId("login-form")) {
  byId("login-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = byId("login-submit");
    const error = byId("login-error");
    button.disabled = true;
    button.textContent = "Signing in…";
    error.textContent = "";
    try {
      const response = await fetch("/api/login", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username: byId("username").value, password: byId("password").value }),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "Sign-in failed");
      byId("password").value = "";
      location.assign("/");
    } catch (reason) {
      error.textContent = reason.message || "Unable to sign in";
      button.disabled = false;
      button.textContent = "Sign in securely";
      byId("password").value = "";
      byId("password").focus();
    }
  });
}

if (byId("activity-chart")) {
  loadMetrics();
  window.setInterval(loadMetrics, 3000);
}

