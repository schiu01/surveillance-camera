// Collapsible Configuration sections. Each section's open/closed state is remembered per browser.
(() => {
  const STORAGE_KEY = "watchtower.configSections";
  const sections = [...document.querySelectorAll("section.configuration-panel")]
    .filter(section => section.querySelector(":scope > .chart-heading h2"));

  const readState = () => {
    try {
      return JSON.parse(window.localStorage.getItem(STORAGE_KEY) || "{}");
    } catch {
      return {};
    }
  };
  const writeState = state => {
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
    } catch {
      // Remembering open sections is a convenience only.
    }
  };
  const slug = text => text.trim().toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");

  const stored = readState();

  function setExpanded(section, expanded, remember = true) {
    section.classList.toggle("collapsed", !expanded);
    section.querySelector(".section-toggle").setAttribute("aria-expanded", String(expanded));
    if (remember) {
      const state = readState();
      state[section.dataset.sectionKey] = expanded;
      writeState(state);
    }
    section.dispatchEvent(new CustomEvent("sectiontoggle", { detail: { expanded } }));
  }

  sections.forEach((section, index) => {
    const heading = section.querySelector(":scope > .chart-heading");
    const titleBlock = heading.firstElementChild;
    const title = heading.querySelector("h2").textContent;
    const key = slug(title);
    section.dataset.sectionKey = key;

    const body = document.createElement("div");
    body.className = "configuration-section-body";
    body.id = `configuration-section-${index + 1}`;
    [...section.children].filter(child => child !== heading).forEach(child => body.append(child));
    section.append(body);

    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "section-toggle";
    toggle.setAttribute("aria-controls", body.id);
    toggle.setAttribute("aria-label", title);
    toggle.innerHTML = '<span aria-hidden="true">▸</span>';
    toggle.addEventListener("click", () => setExpanded(section, section.classList.contains("collapsed")));
    heading.classList.add("collapsible-heading");
    heading.prepend(toggle);
    // The title text toggles too; controls on the right of the heading keep their own behaviour.
    titleBlock.classList.add("section-title");
    titleBlock.addEventListener("click", () => toggle.click());
    // Using a heading control (e.g. Add camera, Enable alerts) opens the section so its result is visible.
    heading.addEventListener("click", event => {
      if (
        section.classList.contains("collapsed")
        && !event.target.closest(".section-toggle")
        && event.target.closest("button, input, label, select")
        && !event.target.closest(".section-title")
      ) {
        setExpanded(section, true);
      }
    });

    // Sections start collapsed on a first visit so the page reads as a short list.
    setExpanded(section, stored[key] ?? false, false);
  });

  // Open the section that holds a field failing validation, so the browser can point to it.
  document.addEventListener("invalid", event => {
    const section = event.target.closest?.("section.configuration-panel.collapsed");
    if (section) setExpanded(section, true);
  }, true);

  document.querySelector("#expand-sections")?.addEventListener("click", () => {
    sections.forEach(section => setExpanded(section, true));
  });
  document.querySelector("#collapse-sections")?.addEventListener("click", () => {
    sections.forEach(section => setExpanded(section, false));
  });
})();
