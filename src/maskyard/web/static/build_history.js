(() => {
  const el = id => document.getElementById(id);
  const { api, cell, dashboard } = el("builds").dataset;
  const body = el("builds").querySelector("tbody");
  let offset = 0;
  let timer;
  let loading = false;

  function add(parent, tag, text, cls = "") {
    const node = document.createElement(tag);
    node.className = cls;
    node.textContent = text;
    parent.append(node);
    return node;
  }

  async function request(url, method = "GET") {
    const response = await fetch(url, { method, cache: "no-store" });
    if (!response.ok) throw new Error((await response.json()).detail || "Request failed");
    return response.json();
  }

  async function action(button, job, verb) {
    if (verb === "cancel" && !confirm("Cancel this build for everyone sharing it?")) return;
    button.disabled = true;
    try {
      await request(api + "/" + job.id + "/" + verb, "POST");
      if (verb === "retry") offset = 0;
      await refresh();
    } catch (error) {
      el("notice").textContent = error.message;
      button.disabled = false;
    }
  }

  function render(job, opened) {
    const row = body.insertRow();
    row.id = "build-" + job.id;
    const label = row.insertCell();
    const details = add(label, "details", "");
    details.open = opened.has(row.id);
    add(details, "summary", job.name, "fw-semibold");
    add(details, "pre", JSON.stringify(job.parameters, null, 2), "small my-2");
    add(details, "div", job.submission_id || job.id, "small text-break text-body-secondary");
    if (job.retry_of) add(details, "div", "Retry of " + job.retry_of, "small");
    if (job.shared_with) add(details, "div", "Shared with " + job.shared_with, "small");
    row.insertCell().textContent = new Date(job.created).toLocaleString();
    const state = row.insertCell();
    const active = ["queued", "running"].includes(job.status);
    const text = job.cached ? "Cached" : active && job.cancel_requested ? "Cancelling" : job.phase;
    const color = active ? "primary" : job.status === "succeeded" ? "success" :
      job.phase === "cancelled" ? "secondary" : "danger";
    add(state, "span", text, "badge text-capitalize text-bg-" + color);
    if (job.shared_with) add(state, "small", "Shared", "ms-2");
    if (job.error) add(state, "div", job.error, "small mt-1");
    row.insertCell().textContent = job.duration + " s";
    const actions = add(row.insertCell(), "div", "", "d-flex gap-2 flex-wrap");
    if (job.cell_id) add(actions, "a", "Layout").href = cell.replace("__cell__", job.cell_id);
    if (dashboard && job.submission_id) {
      const link = add(actions, "a", "Job and logs", "text-nowrap");
      link.href = dashboard.replace(/\/$/, "") + "/#/jobs/" +
        encodeURIComponent(job.ray_job_id || job.submission_id);
      link.target = "_blank";
      link.rel = "noopener noreferrer";
    }
    if (active || job.status === "failed") {
      const button = add(actions, "button", active ? "Cancel" : "Retry", "btn btn-sm btn-outline-secondary");
      button.disabled = active && job.cancel_requested;
      button.onclick = () => action(button, job, active ? "cancel" : "retry");
    }
  }

  async function refresh() {
    if (loading) return;
    loading = true;
    clearTimeout(timer);
    try {
      const rows = await request(api + "?offset=" + offset);
      const opened = new Set([...body.querySelectorAll("details[open]")].map(d => d.closest("tr").id));
      body.replaceChildren();
      rows.forEach(job => render(job, opened));
      el("notice").textContent = rows.length ? "Requests " + (offset + 1) + "–" + (offset + rows.length) : "No builds on this page.";
      el("newer").disabled = !offset;
      el("older").disabled = rows.length < 50;
      if (rows.some(j => ["queued", "running"].includes(j.status))) timer = setTimeout(refresh, 2000);
    } catch (error) {
      el("notice").textContent = error.message;
    } finally {
      loading = false;
    }
  }
  el("refresh").onclick = refresh;
  el("older").onclick = () => { if (!loading) { offset += 50; refresh(); } };
  el("newer").onclick = () => { if (!loading) { offset = Math.max(0, offset - 50); refresh(); } };
  refresh();
})();
