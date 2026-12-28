/* Static demo shim: serve the captured state and refuse every write. */
(() => {
  "use strict";

  const banner = document.createElement("div");
  banner.className = "demo-banner";
  banner.innerHTML = "<strong>Read-only demo</strong>"
    + "<span>Snapshot of Project Atlas — actions that change data need the local server.</span>";
  document.body.prepend(banner);

  const realFetch = window.fetch.bind(window);

  const readJson = async (path) => {
    const response = await realFetch(path, { cache: "no-store" });
    if (!response.ok) throw new Error(`${response.status} ${response.statusText}`);
    return response.json();
  };

  const reply = (body, status = 200) => new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

  const emptyPresentation = () => ({
    available: false,
    markdown: "",
    path: "",
    name: "",
    size: 0,
    updated: "",
    truncated: false,
  });

  window.fetch = async (input, init = {}) => {
    const raw = typeof input === "string" ? input : input.url;
    const url = new URL(raw, location.href);
    if (!url.pathname.startsWith("/api/")) return realFetch(input, init);

    const method = String(init.method || "GET").toUpperCase();
    if (method !== "GET") {
      return reply({ error: "This is a read-only demo; changes need the local Atlas server." }, 403);
    }

    try {
      if (url.pathname === "/api/state") return reply(await readJson("data/state.json"));
      if (url.pathname === "/api/sync") return reply(await readJson("data/sync.json"));
      if (url.pathname === "/api/health") return reply(await readJson("data/health.json"));

      const match = url.pathname.match(/^\/api\/project\/([^/]+)\/presentation$/);
      if (match) {
        const id = decodeURIComponent(match[1]);
        try {
          return reply(await readJson(`data/presentations/${encodeURIComponent(id)}.json`));
        } catch {
          return reply(emptyPresentation());
        }
      }
      return reply({ error: "This endpoint is not part of the static demo." }, 404);
    } catch (error) {
      return reply({ error: String(error.message || error) }, 500);
    }
  };

  // The archive route is the only GET the demo cannot serve; send the
  // Project Atlas card's download button to the published release instead.
  const ATLAS_RELEASE_URL = "https://github.com/ninicksicard/Atlas/archive/refs/tags/v0.1.0.tar.gz";
  const rewriteArchiveLinks = () => {
    for (const link of document.querySelectorAll("a.sync-download")) {
      const href = link.getAttribute("href") || "";
      if (!/\/project\/(?:project-atlas|atlas)\/archive$/.test(href)) continue;
      if (link.dataset.atlasRelease === "1") continue;
      link.href = ATLAS_RELEASE_URL;
      link.dataset.atlasRelease = "1";
      link.removeAttribute("download");
      link.title = "Download the Atlas release as a .tar.gz";
    }
  };
  new MutationObserver(rewriteArchiveLinks).observe(document.body, {
    childList: true,
    subtree: true,
  });
  rewriteArchiveLinks();
})();
