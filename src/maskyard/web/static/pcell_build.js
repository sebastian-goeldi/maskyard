(() => {
  const form = document.getElementById("pcell-build-form");
  const inputs = document.getElementById("pcell-build-inputs");
  const select = document.getElementById("pcell-build-select");
  const fieldsets = document.querySelectorAll("#pcell-build-parameters > fieldset");
  const status = document.getElementById("pcell-build-status");
  const submit = form.querySelector('button[type="submit"]');
  const defaults = new Map(
    Array.from(inputs.querySelectorAll("[data-parameter-type]"), (input) => [input, input.value]),
  );

  function showParameters() {
    fieldsets.forEach((fieldset, index) => {
      fieldset.hidden = index !== select.selectedIndex;
      fieldset.disabled = fieldset.hidden;
    });
    status.textContent = "";
  }

  function requestBody() {
    const entries = [];
    for (const input of fieldsets[select.selectedIndex].querySelectorAll("[data-parameter-type]")) {
      const kind = input.dataset.parameterType;
      if (!input.hasAttribute("data-required") && input.value === defaults.get(input)) continue;
      if (kind !== "str" && input.value === "") continue;
      let value;
      if (kind === "json") {
        value = JSON.stringify(JSON.parse(input.value));
      } else if (kind === "int") {
        if (!/^[+-]?\d+$/.test(input.value)) {
          throw new Error(`${input.labels[0].textContent} must be entered as a whole number.`);
        }
        value = BigInt(input.value).toString();
      } else if (kind === "float") {
        value = JSON.stringify(input.valueAsNumber);
      } else if (kind === "bool") {
        value = input.value;
      } else {
        value = JSON.stringify(input.value);
      }
      entries.push(`${JSON.stringify(input.name)}:${value}`);
    }
    return `{${entries.join(",")}}`;
  }

  async function request(url, options) {
    const response = await fetch(url, options);
    const data = await response.json();
    if (!response.ok) {
      const detail = Array.isArray(data.detail)
        ? data.detail.map(({ loc, msg }) => `${loc.join(".")}: ${msg}`).join("; ")
        : data.detail;
      throw new Error(detail || "The viewer could not complete the request.");
    }
    return data;
  }

  document.getElementById("pcell-search").addEventListener("input", (event) => {
    const query = event.target.value.toLowerCase();
    for (const option of select.options) option.hidden = ![option.text, option.parentElement.label || ""].join(" ").toLowerCase().includes(query);
    const match = Array.from(select.options).find(option => !option.hidden);
    submit.disabled = !match;
    if (match) select.value = match.value;
    showParameters();
  });
  select.addEventListener("change", showParameters);
  showParameters();
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    status.classList.remove("text-danger");
    submit.disabled = true;
    inputs.disabled = true;
    try {
      const buildUrl = form.dataset.buildUrl.replace(
        /__pcell__\/builds$/,
        () => `${encodeURIComponent(select.value)}/builds`,
      );
      status.textContent = "Submitting build…";
      let job = await request(buildUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: requestBody(),
      });
      const statusUrl = form.dataset.statusUrl.replace(/__job__$/, job.id);
      while (job.status === "queued" || job.status === "running") {
        status.textContent = job.shared_with ? "Following an identical build…" :
          job.status === "queued" ? "Build queued…" : "Building PCell…";
        await new Promise((resolve) => setTimeout(resolve, 500));
        job = await request(statusUrl, { cache: "no-store" });
      }
      if (job.status === "succeeded") {
        status.textContent = "Opening saved cell…";
        window.location.assign(form.dataset.cellUrl.replace(/__cell__$/, job.cell_id));
        return;
      }
      throw new Error(job.error || "PCell build failed.");
    } catch (error) {
      status.classList.add("text-danger");
      status.textContent = error.message;
    } finally {
      inputs.disabled = false;
      submit.disabled = false;
    }
  });
})();
