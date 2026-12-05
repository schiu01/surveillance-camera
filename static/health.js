const appBase = document.body.dataset.appBase;
const timezone = document.body.dataset.timezone || undefined;
const REFRESH_MS = 15000;
const STATUS_LABELS = { ok: "Healthy", warning: "Warning", error: "Problem", info: "Info" };
const ISO_PATTERN = /\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\b/g;

function localTime(iso) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString(undefined, { timeZone: timezone, dateStyle: "medium", timeStyle: "medium" });
}

function formatValue(value) {
  if (value === null || value === undefined || value === "") return "—";
  return String(value).replace(ISO_PATTERN, localTime);
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function renderCheck(check) {
  const card = element("section", `health-card panel status-${check.status}`);
  const heading = element("div", "health-card-heading");
  heading.append(element("h3", "", check.title), element("span", `health-badge status-${check.status}`, STATUS_LABELS[check.status] || check.status));
  card.append(heading, element("p", "health-summary", check.summary));
  if (check.details.length) {
    const list = element("dl", "health-details");
    for (const detail of check.details) {
      const row = element("div", detail.status ? `status-${detail.status}` : "");
      row.append(element("dt", "", detail.label), element("dd", "", formatValue(detail.value)));
      list.append(row);
    }
    card.append(list);
  }
  return card;
}

async function refreshHealth() {
  const checkedAt = document.querySelector("#health-checked-at");
  try {
    const response = await fetch(`${appBase}/api/health`, { cache: "no-store" });
    if (response.status === 401) {
      window.location.reload();
      return;
    }
    if (!response.ok) throw new Error(`Health check failed (HTTP ${response.status})`);
    const report = await response.json();
    const problems = report.checks.filter((check) => check.status === "error" || check.status === "warning");
    const badge = document.querySelector("#health-overall-badge");
    badge.className = `health-badge status-${report.status}`;
    badge.textContent = STATUS_LABELS[report.status] || report.status;
    document.querySelector("#health-overall").className = `health-overall panel status-${report.status}`;
    document.querySelector("#health-overall-title").textContent = problems.length
      ? `${problems.length} check${problems.length === 1 ? "" : "s"} need${problems.length === 1 ? "s" : ""} attention`
      : "Everything is working";
    document.querySelector("#health-overall-summary").textContent = problems.length
      ? problems.map((check) => `${check.title}: ${check.summary}`).join(" ")
      : "All checks passed. This page refreshes every 15 seconds.";
    const order = { error: 0, warning: 1, ok: 2, info: 3 };
    const checks = [...report.checks].sort((a, b) => order[a.status] - order[b.status]);
    document.querySelector("#health-checks").replaceChildren(...checks.map(renderCheck));
    checkedAt.textContent = `Checked ${localTime(report.checked_at)}`;
  } catch (error) {
    checkedAt.textContent = error.message;
  }
}

document.querySelector("#health-refresh").addEventListener("click", refreshHealth);
refreshHealth();
window.setInterval(refreshHealth, REFRESH_MS);
