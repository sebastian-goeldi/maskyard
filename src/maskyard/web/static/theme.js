(() => {
  const key = "maskyard-theme";
  const system = window.matchMedia("(prefers-color-scheme: dark)");
  const root = document.documentElement;

  function savedPreference() {
    try {
      const value = window.localStorage.getItem(key);
      if (value === "light" || value === "dark") return value;
    } catch {
      // Storage can be disabled by the browser.
    }
    return "system";
  }

  let preference = savedPreference();
  function applyTheme() {
    const theme = preference === "system" ? (system.matches ? "dark" : "light") : preference;
    if (root.dataset.bsTheme === theme) return;
    root.dataset.bsTheme = theme;
    document.dispatchEvent(new Event("maskyard-theme-change"));
  }

  applyTheme();
  system.addEventListener("change", applyTheme);

  document.addEventListener("DOMContentLoaded", () => {
    const control = document.getElementById("theme-control");
    const toggle = document.getElementById("theme-toggle");
    const icon = document.getElementById("theme-icon");
    const options = [...control.querySelectorAll("[data-theme-mode]")];

    function updateControl() {
      for (const option of options) {
        const selected = option.dataset.themeMode === preference;
        option.classList.toggle("active", selected);
        option.setAttribute("aria-pressed", String(selected));
      }
      const selected = options.find((option) => option.dataset.themeMode === preference);
      icon.replaceChildren(selected.querySelector("svg").cloneNode(true));
      const label = `Theme: ${selected.getAttribute("aria-label")}`;
      toggle.setAttribute("aria-label", label);
      toggle.title = label;
    }

    for (const option of options) {
      option.addEventListener("click", () => {
        preference = option.dataset.themeMode;
        applyTheme();
        updateControl();
        toggle.focus();
        try {
          if (preference === "system") window.localStorage.removeItem(key);
          else window.localStorage.setItem(key, preference);
        } catch {
          // Keep the selection for this page when it cannot be saved.
        }
      });
    }

    updateControl();
    control.hidden = false;

    window.addEventListener("storage", (event) => {
      if (event.key !== key && event.key !== null) return;
      preference = savedPreference();
      applyTheme();
      updateControl();
    });
  });
})();
