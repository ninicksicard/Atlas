/* Project Atlas — a view over project.yml + project.ui.yml. */
(() => {
  "use strict";

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

  const state = {
    data: null,
    selected: null,
    selection: [],
    anchor: null,
    mergeTarget: null,
    filter: "all",
    family: null,
    device: null,
    query: "",
    busy: false,
    github: null,
    githubStale: false,
    ghRepos: null,
    codeberg: null,
    codebergStale: false,
    cbRepos: null,
    detailTab: "overview",
    presentations: {},
    presentationLoading: {},
    presentationStale: false,
  };

  const LINK_KINDS = [
    "related", "template", "derived_from", "duplicate_of", "supersedes",
    "eda", "cad", "firmware", "docs", "library", "github", "codeberg",
  ];
  const ROLES = ["source", "mirror", "backup", "variant", "stale"];
  const ROLE_ORDER = ["source", "backup", "mirror", "variant", "stale"];

  const plural = (count, one, many = `${one}s`) => `${count} ${count === 1 ? one : many}`;

  function sizeLabel(bytes) {
    let value = Number(bytes) || 0;
    if (!value) return "";
    const units = ["B", "KB", "MB", "GB"];
    let index = 0;
    while (value >= 1024 && index < units.length - 1) {
      value /= 1024;
      index += 1;
    }
    return `${index === 0 ? value : value.toFixed(1)} ${units[index]}`;
  }

  function copySummary(stats) {
    if (!stats) return "";
    const parts = [];
    const roles = stats.by_role || {};
    for (const role of ROLE_ORDER) {
      if (roles[role]) parts.push(plural(roles[role], role));
    }
    if (stats.offline) parts.push(`${stats.offline} offline`);
    const absent = stats.absent ?? stats.missing;
    if (absent) parts.push(`${absent} not found`);
    if (stats.behind) parts.push(`${stats.behind} behind`);
    if (stats.empty) parts.push(`${stats.empty} empty`);
    return parts.join(" · ") || plural(stats.total, "copy", "copies");
  }

  function copyDotClass(copy) {
    if (copy.state === "offline") return "offline";
    if (!copy.exists) return "missing";
    if (copy.role === "stale") return "stale";
    if (copy.kind === "dir" && copy.files === 0) return "is-empty";
    return "";
  }

  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));

  /* ── markdown (README presentation) ─────────────────────── */

  function markdownSlug(text) {
    return String(text || "")
      .toLowerCase()
      .normalize("NFKD")
      .replace(/[\u0300-\u036f]/g, "")
      .replace(/<[^>]*>/g, "")
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "") || "section";
  }

  function markdownPlain(raw) {
    return String(raw || "")
      .replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1")
      .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
      .replace(/`([^`]*)`/g, "$1")
      .replace(/[*_~]/g, "")
      .replace(/<[^>]*>/g, "")
      .trim();
  }

  function markdownAssetUrl(project, raw) {
    let path = String(raw || "").trim().replace(/^<|>$/g, "");
    path = path.split("#")[0].split("?")[0];
    if (!path) return "";
    try {
      path = decodeURIComponent(path);
    } catch {
      /* Keep the literal path when it is not percent-encoded. */
    }
    const clean = String(path).replace(/^\/+/, "");
    return `./assets/${encodeURIComponent(project.id)}/${clean.split("/").map(encodeURIComponent).join("/")}`;
  }

  function markdownUrl(raw, project, image = false) {
    const url = String(raw || "").trim().replace(/^<|>$/g, "");
    if (!url) return "";
    if (/^https?:\/\//i.test(url) || /^mailto:/i.test(url)) return url;
    if (url.startsWith("#")) return url;
    if (image && !/^[a-z][a-z0-9+.-]*:/i.test(url) && !url.startsWith("//")) {
      return markdownAssetUrl(project, url);
    }
    return "";
  }

  function renderInlineMarkdown(raw, project) {
    const tokens = [];
    const stash = (html) => `\uE000${tokens.push(html) - 1}\uE001`;
    let text = String(raw ?? "");

    // Code spans win over every other inline rule.
    text = text.replace(/(`+)([\s\S]*?)\1/g, (match, ticks, code) =>
      stash(`<code>${esc(code.replace(/^ | $/g, ""))}</code>`));

    text = text.replace(
      /!\[([^\]]*)\]\(\s*<?([^)\s>]+)>?(?:\s+["']([^"']*)["'])?\s*\)/g,
      (match, alt, src, title) => {
        const url = markdownUrl(src, project, true);
        if (!url) {
          return stash(`<span class="md-image-missing">${esc(alt || "image unavailable")}</span>`);
        }
        const caption = title || alt;
        return stash(
          `<img src="${esc(url)}" alt="${esc(alt)}"${caption ? ` title="${esc(caption)}"` : ""} loading="lazy" referrerpolicy="no-referrer">`,
        );
      },
    );

    text = text.replace(
      /\[([^\]]+)\]\(\s*<?([^)\s>]+)>?(?:\s+["']([^"']*)["'])?\s*\)/g,
      (match, label, href, title) => {
        const url = markdownUrl(href, project);
        const inner = renderInlineMarkdown(label, project);
        if (!url) {
          return stash(`<span class="md-local-link" title="Local file: ${esc(href)}">${inner}</span>`);
        }
        const external = /^https?:\/\//i.test(url);
        return stash(
          `<a href="${esc(url)}"${title ? ` title="${esc(title)}"` : ""}${external ? ' target="_blank" rel="noopener noreferrer"' : ""}>${inner}</a>`,
        );
      },
    );

    text = text.replace(/<(https?:\/\/[^>\s]+)>/gi, (match, url) =>
      stash(`<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(url)}</a>`));
    text = text.replace(/<([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})>/g,
      (match, email) => stash(`<a href="mailto:${esc(email)}">${esc(email)}</a>`));

    text = esc(text)
      .replace(/\*\*(?=\S)([\s\S]*?\S)\*\*/g, "<strong>$1</strong>")
      .replace(/__(?=\S)([\s\S]*?\S)__/g, "<strong>$1</strong>")
      .replace(/~~(?=\S)([\s\S]*?\S)~~/g, "<del>$1</del>")
      .replace(/(^|[\s(])\*(?=\S)([^*\n]*?\S)\*(?=$|[\s).,;:!?])/g, "$1<em>$2</em>")
      .replace(/(^|[\s(])_(?=\S)([^_\n]*?\S)_(?=$|[\s).,;:!?])/g, "$1<em>$2</em>");

    return text.replace(/\uE000(\d+)\uE001/g, (match, index) =>
      tokens[Number(index)] ?? match);
  }

  function renderMarkdown(markdown, project, options = {}) {
    const lines = String(markdown || "").replace(/\r\n?/g, "\n").split("\n");
    if (options.dropFirstH1) {
      const index = lines.findIndex((line) => line.trim());
      if (index >= 0 && /^ {0,3}#\s+/.test(lines[index])) lines.splice(index, 1);
    }

    const headings = [];
    const usedIds = new Map();
    const listLine = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/;
    const fenceLine = /^ {0,3}(`{3,}|~{3,})(.*)$/;
    const headingLine = /^ {0,3}(#{1,6})\s+(.+?)\s*#*\s*$/;
    const ruleLine = /^ {0,3}((\*\s*){3,}|(-\s*){3,}|(_\s*){3,})$/;
    const tableSeparator = /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/;

    const indentOf = (line) => (line.match(/^\s*/)?.[0] || "").replace(/\t/g, "    ").length;
    const startsBlock = (line) => fenceLine.test(line)
      || headingLine.test(line)
      || ruleLine.test(line)
      || /^ {0,3}>/.test(line)
      || listLine.test(line);

    function splitRow(row) {
      const clean = row.trim()
        .replace(/^\|/, "")
        .replace(/\|$/, "")
        .replace(/\\\|/g, "\uE100");
      return clean.split("|").map((cell) => cell.replace(/\uE100/g, "|").trim());
    }

    function parseList(source, start) {
      const first = source[start].match(listLine);
      const baseIndent = indentOf(source[start]);
      const ordered = /^\d/.test(first[2]);
      const items = [];
      let i = start;
      while (i < source.length) {
        const match = source[i].match(listLine);
        if (!match
          || indentOf(source[i]) !== baseIndent
          || /^\d/.test(match[2]) !== ordered) break;
        let content = match[3];
        i += 1;
        const children = [];
        while (i < source.length) {
          const next = source[i];
          if (!next.trim()) {
            let lookahead = i + 1;
            while (lookahead < source.length && !source[lookahead].trim()) lookahead += 1;
            if (lookahead < source.length && indentOf(source[lookahead]) > baseIndent) {
              children.push("");
              i += 1;
              continue;
            }
            break;
          }
          const nextIndent = indentOf(next);
          if (nextIndent > baseIndent) {
            // Keep indentation relative to this item so nested lists survive.
            children.push(next.slice(Math.min(nextIndent, baseIndent + 2)));
            i += 1;
            continue;
          }
          if (!listLine.test(next) && !startsBlock(next)) {
            content += ` ${next.trim()}`;
            i += 1;
            continue;
          }
          break;
        }
        const childHtml = children.length ? parseBlocks(children) : "";
        let task = "";
        const taskMatch = content.match(/^\[([ xX])\]\s+(.*)$/);
        if (taskMatch) {
          content = taskMatch[2];
          task = `<input type="checkbox" disabled${taskMatch[1].toLowerCase() === "x" ? " checked" : ""}> `;
        }
        items.push(
          `<li${task ? ' class="md-task"' : ""}>${task}${renderInlineMarkdown(content, project)}${childHtml}</li>`,
        );
        if (i < source.length && !source[i].trim()) {
          let lookahead = i;
          while (lookahead < source.length && !source[lookahead].trim()) lookahead += 1;
          const sibling = source[lookahead]?.match(listLine);
          if (sibling
            && indentOf(source[lookahead]) === baseIndent
            && /^\d/.test(sibling[2]) === ordered) {
            i = lookahead;
            continue;
          }
          break;
        }
      }
      const tag = ordered ? "ol" : "ul";
      return [`<${tag}>${items.join("")}</${tag}>`, i];
    }

    function parseBlocks(source) {
      const out = [];
      let i = 0;
      while (i < source.length) {
        const line = source[i];
        if (!line.trim()) {
          i += 1;
          continue;
        }

        const fence = line.match(fenceLine);
        if (fence) {
          const marker = fence[1][0];
          const length = fence[1].length;
          const language = fence[2].trim().split(/\s+/)[0] || "";
          const close = new RegExp(
            `^ {0,3}${marker === "`" ? "`" : "~"}{${length},}\\s*$`,
          );
          const code = [];
          i += 1;
          while (i < source.length && !close.test(source[i])) {
            code.push(source[i]);
            i += 1;
          }
          if (i < source.length) i += 1;
          out.push(
            `<div class="md-code"><div class="md-code-head"><span>${esc(language || "text")}</span></div>`
            + `<pre><code>${esc(code.join("\n"))}</code></pre></div>`,
          );
          continue;
        }

        const heading = line.match(headingLine);
        if (heading) {
          const level = heading[1].length;
          const text = heading[2];
          const plain = markdownPlain(text);
          const base = markdownSlug(plain);
          const seen = usedIds.get(base) || 0;
          usedIds.set(base, seen + 1);
          const id = `md-${seen ? `${base}-${seen + 1}` : base}`;
          headings.push({ level, text: plain, id });
          out.push(`<h${level} id="${esc(id)}">${renderInlineMarkdown(text, project)}</h${level}>`);
          i += 1;
          continue;
        }

        if (ruleLine.test(line)) {
          out.push("<hr>");
          i += 1;
          continue;
        }

        if (/^ {0,3}>/.test(line)) {
          const quoted = [];
          while (i < source.length && /^ {0,3}>/.test(source[i])) {
            quoted.push(source[i].replace(/^ {0,3}> ?/, ""));
            i += 1;
          }
          out.push(`<blockquote>${parseBlocks(quoted)}</blockquote>`);
          continue;
        }

        if (line.includes("|") && i + 1 < source.length && tableSeparator.test(source[i + 1])) {
          const header = splitRow(line);
          const align = splitRow(source[i + 1]).map((cell) => {
            const left = cell.startsWith(":");
            const right = cell.endsWith(":");
            return left && right ? "center" : right ? "right" : left ? "left" : "";
          });
          i += 2;
          const rows = [];
          while (i < source.length && source[i].trim() && source[i].includes("|")) {
            rows.push(splitRow(source[i]));
            i += 1;
          }
          const cell = (tag, value, index) => {
            const position = align[index] ? ` style="text-align:${align[index]}"` : "";
            return `<${tag}${position}>${renderInlineMarkdown(value || "", project)}</${tag}>`;
          };
          out.push(
            `<div class="md-table-wrap"><table><thead><tr>${header.map((value, index) => cell("th", value, index)).join("")}</tr></thead>`
            + `<tbody>${rows.map((row) => `<tr>${header.map((unused, index) => cell("td", row[index], index)).join("")}</tr>`).join("")}</tbody></table></div>`,
          );
          continue;
        }

        if (listLine.test(line)) {
          const [html, next] = parseList(source, i);
          out.push(html);
          i = next;
          continue;
        }

        const paragraph = [];
        while (i < source.length) {
          const current = source[i];
          if (!current.trim()) break;
          if (paragraph.length && (
            startsBlock(current)
            || (current.includes("|") && i + 1 < source.length && tableSeparator.test(source[i + 1]))
          )) break;
          paragraph.push(current);
          i += 1;
        }
        out.push(`<p>${paragraph.map((part) => {
          const hard = / {2,}$/.test(part);
          const text = renderInlineMarkdown(part.replace(/ {2,}$/, ""), project);
          return text + (hard ? "<br>" : "");
        }).join(" ")}</p>`);
      }
      return out.join("\n");
    }

    return { html: parseBlocks(lines), headings };
  }

  const FOLDER_ICON = '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M2.8 5.2h5l1.6 1.8h7.8v7.6a1.6 1.6 0 0 1-1.6 1.6H4.4a1.6 1.6 0 0 1-1.6-1.6V5.2Z" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/><path d="M2.8 7h14.4" fill="none" stroke="currentColor" stroke-width="1.4"/></svg>';

  const revealButton = (path, enabled = true) => `
    <button class="reveal-btn" type="button" data-reveal="${esc(path)}"
            title="Open in file manager" aria-label="Open in file manager" ${enabled ? "" : "disabled"}>
      ${FOLDER_ICON}
    </button>`;

  const launchControl = (item, index) => {
    const title = item.detail || item.label;
    if (item.kind === "url") {
      return `<a class="launch-btn" href="${esc(item.url)}" target="_blank" rel="noopener"
                 title="${esc(title)}">${esc(item.label)} <span class="launch-arrow">↗</span></a>`;
    }
    const arrow = item.kind === "open" ? "↗" : "▶";
    return `<button class="launch-btn" type="button" data-launch-index="${index}"
                    title="${esc(title)}">${esc(item.label)} <span class="launch-arrow">${arrow}</span></button>`;
  };

  function shortPath(path) {
    return String(path || "")
      .replace(/^\/run\/media\/[^/]+\/[0-9a-f-]{36}\//, "…/")
      .replace(/^\/home\/[^/]+\//, "~/");
  }

  const projects = () => state.data?.projects || [];
  const byId = (id) => projects().find((project) => project.id === id);
  const selectedProjects = () => state.selection.map(byId).filter(Boolean);

  async function api(path, options = {}) {
    const response = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...options,
    });
    let payload = null;
    try {
      payload = await response.json();
    } catch {
      payload = null;
    }
    if (!response.ok) {
      const error = new Error(payload?.error || `${response.status} ${response.statusText}`);
      error.status = response.status;
      throw error;
    }
    return payload;
  }

  /* ── render ─────────────────────────────────────────────── */

  function renderAll() {
    if (!state.data) return;
    renderCounts();
    renderSidebar();
    renderCards();
    renderDetail();
    renderHeader();
    renderGithubButton();
    renderCodebergButton();
    renderServerInfo();
  }

  function renderCounts() {
    const all = projects();
    const review = all.filter((project) => project.needs_review).length;
    $("#allCount").textContent = all.length;
    $("#reviewCount").textContent = review;
    $("#navReviewCount").textContent = review;
    $("#reviewCount").classList.toggle("hidden", review === 0);
  }

  function renderSidebar() {
    const all = projects();
    const families = new Map();
    for (const project of all) {
      if (!project.family) continue;
      families.set(project.family, (families.get(project.family) || 0) + 1);
    }
    const familyList = $("#families");
    if (families.size === 0) {
      familyList.innerHTML = '<li class="muted" style="padding:5px 10px;font-size:12px">No families yet</li>';
    } else {
      familyList.innerHTML = [...families.entries()]
        .sort((a, b) => a[0].localeCompare(b[0]))
        .map(([name, count]) => `
          <li><button type="button" data-family="${esc(name)}" class="${state.family === name ? "active" : ""}">
            <span class="label">${esc(name)}</span><span class="count">${count}</span>
          </button></li>`)
        .join("");
    }

    const roots = state.data.roots || [];
    const counts = {};
    for (const project of all) counts[project.root] = (counts[project.root] || 0) + 1;
    $("#roots").innerHTML = roots.map((root) => `
      <li title="${esc(root.path)}">
        <span class="root-dot ${root.available ? "" : "off"}"></span>
        <span class="root-name">${esc(root.label)}${root.writable ? " · rw" : ""}</span>
        <span class="root-count">${counts[root.label] || 0}</span>
      </li>`).join("");

    renderDevices();

    $("#scanInfo").textContent = `${state.data.stats.projects} cards · ${state.data.stats.copies} copies · scan depth ${state.data.config.scan_depth}`;
    $("#workspacePath").textContent = state.data.config.workspace_root;
  }

  function renderDevices() {
    const list = $("#devices");
    if (!list) return;
    const status = syncStatus();
    if (!status.available) {
      list.innerHTML = `<li class="device-empty" title="${esc(status.reason || "")}">
        Syncthing unavailable</li>`;
      return;
    }

    const counts = {};
    for (const share of Object.values(status.shares || {})) {
      for (const peer of share.devices || []) {
        counts[peer.id] = (counts[peer.id] || 0) + 1;
      }
    }

    const devices = status.devices || [];
    const waiting = pairingRequests(status).length;
    if (!devices.length) {
      list.innerHTML = `<li class="device-empty">${waiting
        ? `${waiting} device${waiting === 1 ? "" : "s"} waiting to pair`
        : "No other device paired"}</li>`;
      return;
    }

    list.innerHTML = devices.map((device) => {
      const count = counts[device.id] || 0;
      const name = device.here ? `${device.name} · this browser` : device.name;
      const title = [
        device.address || device.id,
        `${count} shared project${count === 1 ? "" : "s"}`,
      ].join(" · ");
      return `
        <li title="${esc(title)}">
          <button type="button" class="device-row ${state.device === device.id ? "active" : ""}"
                  data-device="${esc(device.id)}">
            <span class="device-main">
              <span class="device-dot ${device.connected ? "online" : ""}"></span>
              <span class="label">${esc(name)}</span>
            </span>
            <span class="count">${count}</span>
          </button>
        </li>`;
    }).join("") + (waiting
      ? `<li class="device-empty">${waiting} device${waiting === 1 ? "" : "s"} waiting to pair</li>`
      : "");
  }

  function visibleProjects() {
    const query = state.query.trim().toLowerCase();
    return projects()
      .filter((project) => {
        if (state.filter === "review" && !project.needs_review) return false;
        if (state.family && project.family !== state.family) return false;
        if (state.device) {
          const share = shareOf(project);
          if (!share || !(share.devices || []).some((peer) => peer.id === state.device)) {
            return false;
          }
        }
        if (!query) return true;
        const haystack = [
          project.id, project.name, project.summary, project.role,
          project.family, ...(project.tags || []),
          ...(project.copies || []).map((copy) => copy.path),
          ...(project.links || []).map((link) => link.target),
        ].join(" ").toLowerCase();
        return haystack.includes(query);
      })
      .sort((a, b) => {
        if (a.needs_review !== b.needs_review) return a.needs_review ? -1 : 1;
        return a.name.localeCompare(b.name);
      });
  }

  function renderHeader() {
    const title = state.selection.length > 1
      ? `${state.selection.length} projects selected`
      : state.filter === "review"
        ? "Needs review"
        : state.device
          ? `Device · ${deviceName(state.device)}`
          : state.family ? `Family · ${state.family}` : "All projects";
    $("#viewTitle").textContent = title;
    const visible = visibleProjects();
    const totalCopies = visible.reduce((sum, project) => sum + project.copies.length, 0);
    const missing = visible.reduce(
      (sum, project) => sum + project.copies.filter((copy) => !copy.exists).length, 0,
    );
    $("#viewMeta").textContent = [
      `${visible.length} of ${projects().length} projects`,
      `${totalCopies} copies`,
      missing ? `${missing} missing` : "all copies reachable",
    ].join(" · ");

    $("#reviewBanner").classList.toggle("hidden", state.filter !== "review");
    $("#resetFilter").classList.toggle(
      "hidden", !(state.filter !== "all" || state.family || state.device || state.query),
    );
    $$("#filters .filter").forEach((button) => {
      button.classList.toggle(
        "active", button.dataset.filter === state.filter && !state.family && !state.device,
      );
    });
  }

  function syncBadge(project) {
    const share = shareOf(project);
    const peers = share?.devices || [];
    if (!peers.length) return "";
    const detail = peers.map(
      (peer) => `${peer.name || deviceName(peer.id)}: ${SYNC_LABELS[peer.state] || peer.state}`,
    ).join(" · ");
    const title = `${share.paused ? "paused · " : ""}${detail}`;
    return `<span class="sync-flag" title="${esc(title)}">${peers.length} device${peers.length === 1 ? "" : "s"}</span>`;
  }

  function renderCards() {
    const visible = visibleProjects();
    const container = $("#cards");
    container.innerHTML = visible.map((project) => {
      const copies = project.copies || [];
      const dots = copies.slice(0, 10).map((copy) => `
        <span class="copy-dot ${copyDotClass(copy)}"
              title="${esc(`${copy.role} · ${copy.path} — ${copy.exists ? `${copy.files} files` : "missing"}`)}"></span>`).join("");
      const chips = [`<span class="chip role-${esc(project.role)}" title="${esc(project.role)}">${esc(project.role)}</span>`];
      if (project.family) {
        chips.push(`<span class="chip family" title="${esc(project.family)}">${esc(project.family)}</span>`);
      }
      const tags = (project.tags || []).slice(0, 4)
        .map((tag) => `<span class="tag">${esc(tag)}</span>`).join("");
      const isSelected = state.selection.includes(project.id);
      const isMulti = state.selection.length > 1;
      return `
        <article class="card ${isMulti && isSelected ? "multi" : ""} ${state.selected === project.id ? "selected" : ""}" data-id="${esc(project.id)}" tabindex="0" role="button" aria-label="${esc(project.name)}">
          <div class="card-top">
            <div class="card-top-chips">${chips.join("")}</div>
            <div class="card-top-flags">
              ${(project.launch || []).length ? `<span class="launch-flag" title="${esc(project.launch.map((item) => `${item.label}: ${item.detail}`).join(" · "))}">open</span>` : ""}
              ${syncBadge(project)}
              ${project.merge || project.merge_into ? '<span class="merge-flag">merge</span>' : ""}
              <span class="select-mark ${isSelected ? "on" : ""}" aria-hidden="true"></span>
              ${project.needs_review ? '<span class="review-flag">review</span>' : ""}
            </div>
          </div>
          <h3>${esc(project.name)}</h3>
          <p class="summary">${esc(project.summary || "No summary yet.")}</p>
          ${tags ? `<div class="card-tags">${tags}</div>` : ""}
          <footer>
            <div class="copy-summary" title="Copy roles and health">${esc(copySummary(project.copy_stats))}</div>
            <div class="card-meta">
              <span class="copy-dots" title="${copies.length} known copies">${dots}</span>
              <span class="meta-links">${(project.links || []).length} ${(project.links || []).length === 1 ? "link" : "links"}</span>
            </div>
          </footer>
        </article>`;
    }).join("");

    const empty = visible.length === 0;
    $("#cards").classList.toggle("hidden", empty);
    $("#empty").classList.toggle("hidden", !empty);
    if (empty) {
      $("#empty h3").textContent = projects().length ? "Nothing matches" : "No projects yet";
    }
  }

  function copyRow(copy, readOnly, extra = false) {
    const files = copy.files ?? 0;
    const fresh = copy.freshness || {};
    const freshLabels = {
      current: "current",
      behind: "behind the folder",
      "source-newer": "folder newer",
      differs: "differs from the folder",
      unknown: "not compared",
    };
    const freshLabel = freshLabels[fresh.verdict] || "";
    const status = copy.exists
      ? `${files}${copy.truncated ? "+" : ""} ${files === 1 && !copy.truncated ? "file" : "files"}${copy.bytes ? ` · ${sizeLabel(copy.bytes)}` : ""}${copy.last_modified ? ` · ${copy.last_modified}` : ""}`
      : (copy.reason || "missing");
    return `
      <div class="row copy-row${extra ? " extra hidden" : ""}" data-bundled="${esc(copy.bundled || "")}">
        <span class="status-dot ${copy.exists && copy.kind === "file" ? "file" : copyDotClass(copy)}"
              title="${esc(copy.reason || (copy.exists ? "present" : "missing"))}"></span>
        <div class="row-main">
          <div class="path-line">
            <textarea class="path-input" rows="2" spellcheck="false" title="${esc(copy.path)}" ${readOnly ? "disabled" : ""}>${esc(copy.path)}</textarea>
            ${revealButton(copy.path, copy.exists)}
          </div>
          <div class="row-line">
            <select class="role-select" ${readOnly ? "disabled" : ""}>
              ${ROLES.map((role) => `<option value="${role}" ${copy.role === role ? "selected" : ""}>${role}</option>`).join("")}
            </select>
            <span class="row-meta" title="${esc(copy.reason || "")}">${esc(status)}</span>
            ${freshLabel ? `<span class="row-meta ${fresh.verdict === "current" ? "" : "warn"}" title="Compared with the project folder">${esc(freshLabel)}</span>` : ""}
          </div>
          ${copy.bundled ? `<span class="row-meta">bundled as <code>${esc(copy.bundled)}</code></span>` : ""}
          <input class="note-input" value="${esc(copy.note || "")}" placeholder="note" ${readOnly ? "disabled" : ""}>
        </div>
        ${readOnly ? "" : '<button class="remove" type="button" title="Remove copy">×</button>'}
      </div>`;
  }

  function linkRow(link, readOnly) {
    const target = String(link.target || "");
    const repoLink = /^https?:\/\/(www\.)?(github\.com|codeberg\.org)\//i.test(target);
    return `
      <div class="row link-row">
        <div class="row-line">
          <select class="link-kind" ${readOnly ? "disabled" : ""}>
            ${LINK_KINDS.map((kind) => `<option value="${kind}" ${link.kind === kind ? "selected" : ""}>${kind}</option>`).join("")}
          </select>
          <input class="link-target" value="${esc(link.target || "")}" list="projectTargets" spellcheck="false" ${readOnly ? "disabled" : ""}>
        </div>
        <div class="row-line">
          <input class="note-input link-note" value="${esc(link.note || "")}" placeholder="note" ${readOnly ? "disabled" : ""}>
          ${repoLink ? `<span class="link-sync" data-link-target="${esc(target)}" title="Comparing the folder with the remote repository"></span>` : ""}
          ${readOnly ? "" : '<button class="remove" type="button" title="Remove link">×</button>'}
        </div>
      </div>`;
  }

  function dateLabel(value) {
    const match = String(value || "").match(/^\d{4}-\d{2}-\d{2}/);
    return match ? match[0] : String(value || "");
  }

  const presentationToggle = (project, readOnly) => `
    <label class="toggle" title="Ask the agent to write a presentation-ready README with structure, visuals and diagrams. The agent still shows the plan first.">
      Presentation requested
      <input type="checkbox" data-action="presentation"
             ${project.actions?.presentation ? "checked" : ""}
             ${readOnly || state.presentationStale ? "disabled" : ""}>
      <span class="switch"></span>
    </label>`;

  function showcaseMetrics(project) {
    const stats = project.copy_stats || {};
    const metrics = [
      ["Indexed files", Number(stats.files || 0).toLocaleString()],
      ["Tracked size", sizeLabel(stats.bytes) || "—"],
      ["Known copies", String(stats.total ?? (project.copies || []).length)],
      ["Last updated", dateLabel(project.updated) || "—"],
    ];
    return `
      <section class="showcase-section">
        <h2>At a glance</h2>
        <div class="showcase-metrics">${metrics.map(([label, value]) => `
          <div class="showcase-metric"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`).join("")}</div>
      </section>`;
  }

  function showcaseCopyMap(project) {
    const copies = [...(project.copies || [])].sort(
      (a, b) => ROLE_ORDER.indexOf(a.role) - ROLE_ORDER.indexOf(b.role),
    );
    if (!copies.length) {
      return '<p class="showcase-muted">No copies recorded yet.</p>';
    }
    const freshLabels = {
      current: "current",
      behind: "behind the folder",
      "source-newer": "folder newer",
      differs: "differs from the folder",
      unknown: "not compared",
    };
    const maxFiles = Math.max(...copies.map((copy) => Number(copy.files) || 0), 1);
    return `<div class="showcase-copy-map">${copies.map((copy, index) => {
      const fresh = freshLabels[copy.freshness?.verdict] || "";
      const files = Number(copy.files) || 0;
      const percent = copy.exists ? Math.max(2, Math.round((files / maxFiles) * 100)) : 0;
      const status = copy.exists
        ? `${files.toLocaleString()}${copy.truncated ? "+" : ""} files${copy.bytes ? ` · ${sizeLabel(copy.bytes)}` : ""}`
        : (copy.reason || "not available");
      return `
        <div class="showcase-copy">
          <div class="showcase-copy-spine">
            <span class="status-dot ${copy.exists && copy.kind === "file" ? "file" : copyDotClass(copy)}"></span>
            ${index < copies.length - 1 ? "<i></i>" : ""}
          </div>
          <div class="showcase-copy-body">
            <div class="showcase-copy-line">
              <span class="chip role-${esc(copy.role)}">${esc(copy.role)}</span>
              <code title="${esc(copy.path)}">${esc(shortPath(copy.path))}</code>
              ${revealButton(copy.path, copy.exists)}
            </div>
            <div class="showcase-copy-bar" title="${files.toLocaleString()} files">
              <span style="width:${percent}%"></span>
            </div>
            <div class="showcase-copy-meta">
              <span>${esc(status)}</span>
              ${fresh ? `<span class="${copy.freshness.verdict === "current" ? "" : "warn"}">${esc(fresh)}</span>` : ""}
            </div>
          </div>
        </div>`;
    }).join("")}</div>`;
  }

  function showcaseLinks(project) {
    const links = project.links || [];
    if (!links.length) return "";
    const rows = links.map((link) => {
      const target = String(link.target || "");
      const linked = byId(target);
      const label = linked?.name || target;
      const external = /^https?:\/\//i.test(target);
      const content = `
        <span class="showcase-link-kind">${esc(link.kind)}</span>
        <strong>${esc(label)}</strong>
        ${link.note ? `<span class="showcase-link-note">${esc(link.note)}</span>` : ""}`;
      if (linked) {
        return `<button class="showcase-link" type="button" data-showcase-project="${esc(linked.id)}">${content}</button>`;
      }
      if (external) {
        return `<a class="showcase-link" href="${esc(target)}" target="_blank" rel="noopener noreferrer">${content}</a>`;
      }
      return `<div class="showcase-link">${content}</div>`;
    }).join("");
    return `
      <section class="showcase-section">
        <h2>Connected work</h2>
        <div class="showcase-links">${rows}</div>
      </section>`;
  }

  function showcaseRequest(project, readOnly, hasReadme = false) {
    if (readOnly) {
      return '<p class="showcase-request-note">This card lives on a read-only root. Add a card in a writable root to request a presentation.</p>';
    }
    const requested = Boolean(project.actions?.presentation);
    const title = requested
      ? (hasReadme ? "Presentation update requested" : "Presentation requested")
      : (hasReadme ? "Want a stronger presentation?" : "Request this presentation");
    const note = requested
      ? (hasReadme
        ? "The agent will review README.md and plan a richer presentation with diagrams and visual explanations. Nothing is written until you confirm the plan."
        : "The agent will write README.md and turn it into a deliberate presentation page. Nothing is written until you confirm the plan.")
      : (hasReadme
        ? "Ask the agent to improve README.md with structure, diagrams and visual explanations."
        : "Ask the agent to write README.md and shape it into a deliberate presentation page.");
    return `
      <section class="showcase-request ${requested ? "requested" : ""}">
        <div class="showcase-request-copy">
          <span class="showcase-kicker">Review request</span>
          <strong>${title}</strong>
          <p>${note}</p>
        </div>
        ${presentationToggle(project, readOnly)}
      </section>`;
  }

  function presentationContent(project, readOnly) {
    if (state.presentationStale) {
      return `
        <div class="showcase-empty">
          <div class="showcase-empty-mark">↻</div>
          <h2>Relaunch Atlas to open presentations</h2>
          <p>The running server predates this view. Relaunch Atlas, then open this tab again.</p>
        </div>`;
    }
    if (!state.presentations[project.id]) {
      return `
        <div class="showcase-loading">
          <span class="showcase-spinner"></span>
          <p>Reading README.md…</p>
        </div>`;
    }
    const info = state.presentations[project.id];
    const metrics = showcaseMetrics(project);
    if (info.error) {
      return `${metrics}
        <div class="showcase-empty">
          <div class="showcase-empty-mark">!</div>
          <h2>Could not load README.md</h2>
          <p>${esc(info.error)}</p>
        </div>`;
    }
    if (!info.available) {
      return `${metrics}
        <div class="showcase-empty">
          <div class="showcase-empty-mark">◎</div>
          <h2>No README.md yet</h2>
          <p>This view is built from the project's own README.md. Add one to turn it into a
          readable page with real detail, diagrams and links.</p>
          ${showcaseRequest(project, readOnly)}
          ${readOnly ? "" : '<p class="section-note">Tick the request and press <strong>Save review</strong>. The agent will propose the presentation before writing.</p>'}
        </div>`;
    }

    const { html, headings } = renderMarkdown(info.markdown, project, { dropFirstH1: true });
    const toc = headings.filter((heading) => heading.level === 2);
    const copyMap = showcaseCopyMap(project);
    const links = showcaseLinks(project);
    return `
      ${metrics}
      <section class="showcase-section">
        <h2>Where this project lives</h2>
        ${copyMap}
      </section>
      <article class="showcase-readme">
        <div class="showcase-readme-head">
          <div class="showcase-readme-title">
            <span class="showcase-readme-mark">MD</span>
            <div>
              <strong>${esc(info.name || "README.md")}</strong>
              <span>${info.updated ? `Updated ${esc(dateLabel(info.updated))}` : "Project README"}${info.truncated ? " · truncated" : ""}</span>
            </div>
          </div>
          <div class="showcase-readme-meta">
            ${revealButton(info.path || project.card_path, true)}
          </div>
        </div>
        ${toc.length > 1 ? `
          <details class="showcase-toc" open>
            <summary>In this README <span>${toc.length}</span></summary>
            <div>${toc.map((heading) => `
              <a href="#${esc(heading.id)}">${esc(heading.text)}</a>`).join("")}</div>
          </details>` : ""}
        <div class="md">${html}</div>
        <p class="showcase-readme-foot">Rendered read-only from ${esc(info.name || "README.md")}. Edit the file in the project folder to change this page.</p>
      </article>
      ${links}
      ${showcaseRequest(project, readOnly, true)}
    `;
  }

  function renderMergePanel(selected) {
    const detail = $("#detail");
    const layout = $("#layout");
    detail.classList.remove("hidden");
    layout.classList.add("with-detail");

    const ids = selected.map((project) => project.id);
    if (!state.mergeTarget || !ids.includes(state.mergeTarget)) {
      state.mergeTarget = ids[0];
    }
    const target = state.mergeTarget;

    detail.innerHTML = `
      <div class="detail-head">
        <button class="ghost icon-only close detail-close" type="button" aria-label="Close">×</button>
        <div class="detail-eyebrow">Selection</div>
        <h2>${selected.length} projects</h2>
        <p class="detail-summary">Choose the project that should absorb the others. Nothing is moved yet.</p>
        <div class="detail-badges">
          <span class="chip">${selected.length} selected</span>
          <span class="chip">merge request only</span>
        </div>
      </div>

      <div class="detail-body">
        <section>
          <h3>Selected <span class="count">${selected.length}</span></h3>
          <div class="merge-list">
            ${selected.map((project) => `
              <label class="merge-row ${project.id === target ? "active" : ""}">
                <input type="radio" name="mergeTarget" value="${esc(project.id)}" ${project.id === target ? "checked" : ""}>
                <span class="merge-main">
                  <strong>${esc(project.name)}</strong>
                  <span>${esc(project.role)} · ${plural((project.copies || []).length, "copy", "copies")}${project.merge_into ? ` · merge → ${esc(project.merge_into)}` : ""}</span>
                </span>
                <button class="remove" type="button" data-remove-member="${esc(project.id)}" title="Remove from selection">×</button>
              </label>`).join("")}
          </div>
          <p class="section-note">Click a row to choose the target. The others become members of the request.</p>
        </section>

        <section>
          <h3>Merge note</h3>
          <textarea id="mergeNote" placeholder="Why should these become one project? What should survive?"></textarea>
        </section>

        <p class="section-note">This records a merge request in each card. Nothing is moved or deleted now;
        <code>/atlas-review</code> plans and executes the merge.</p>
      </div>

      <div class="detail-actions">
        <button id="mergeClear" class="ghost" type="button">Clear selection</button>
        <button id="mergeRequest" class="primary" type="button">Request merge</button>
      </div>
    `;

    detail.querySelector(".detail-close").addEventListener("click", clearSelection);
    $$('input[name="mergeTarget"]', detail).forEach((input) => {
      input.addEventListener("change", () => {
        state.mergeTarget = input.value;
        renderMergePanel(selectedProjects());
      });
    });
    $$("[data-remove-member]", detail).forEach((button) => {
      button.addEventListener("click", (event) => {
        event.preventDefault();
        event.stopPropagation();
        const id = button.dataset.removeMember;
        state.selection = state.selection.filter((candidate) => candidate !== id);
        state.selected = state.selection.length === 1 ? state.selection[0] : null;
        state.anchor = state.selection[0] || null;
        if (!state.selection.includes(state.mergeTarget)) {
          state.mergeTarget = state.selection[0] || null;
        }
        syncHash();
        renderCards();
        renderDetail();
      });
    });
    $("#mergeClear", detail).addEventListener("click", clearSelection);
    $("#mergeRequest", detail).addEventListener("click", requestMerge);
    $("#detailResizer").classList.toggle("hidden", window.innerWidth <= 900);
  }

  async function requestMerge() {
    if (state.busy) return;
    if (state.selection.length < 2) {
      toast("Select at least two projects", true);
      return;
    }
    const note = $("#mergeNote", $("#detail"))?.value || "";
    const target = state.mergeTarget;
    const button = $("#mergeRequest", $("#detail"));
    state.busy = true;
    button.disabled = true;
    button.textContent = "Requesting…";

    try {
      const result = await api("/api/merge", {
        method: "POST",
        body: JSON.stringify({ target, members: state.selection, note }),
      });
      state.data = result.state;
      state.selection = [target];
      state.selected = target;
      state.anchor = target;
      state.mergeTarget = target;
      syncHash();
      renderAll();
      toast(`Merge requested into ${result.project.name}`);
    } catch (error) {
      button.disabled = false;
      button.textContent = "Request merge";
      toast(error.message, true);
    } finally {
      state.busy = false;
    }
  }

  function renderDetail() {
    const detail = $("#detail");
    const layout = $("#layout");
    const selected = selectedProjects();
    if (selected.length > 1) {
      renderMergePanel(selected);
      return;
    }
    const project = selected[0] || (state.selected ? byId(state.selected) : null);
    if (!project) {
      detail.classList.add("hidden");
      layout.classList.remove("with-detail");
      $("#detailResizer").classList.add("hidden");
      detail.innerHTML = "";
      return;
    }
    detail.classList.remove("hidden");
    layout.classList.add("with-detail");

    const readOnly = !project.writable;
    const launch = project.launch || [];
    const targets = projects().filter((item) => item.id !== project.id)
      .map((item) => `<option value="${esc(item.id)}">${esc(item.name)}</option>`).join("");

    const stats = project.copy_stats || {
      total: (project.copies || []).length, by_role: {}, missing: 0, empty: 0, newest: null,
    };
    const sortedCopies = [...(project.copies || [])].sort(
      (a, b) => ROLE_ORDER.indexOf(a.role) - ROLE_ORDER.indexOf(b.role),
    );
    const glance = [{ label: plural(stats.total, "copy", "copies"), warn: false }];
    for (const role of ROLE_ORDER) {
      if (stats.by_role?.[role]) {
        glance.push({ label: plural(stats.by_role[role], role), warn: role === "stale" });
      }
    }
    if (stats.bundled) glance.push({ label: `${stats.bundled} bundled`, warn: false });
    if (stats.offline) glance.push({ label: `${stats.offline} offline`, warn: true });
    const absent = stats.absent ?? stats.missing ?? 0;
    if (absent) glance.push({ label: `${absent} not found`, warn: true });
    if (stats.behind) glance.push({ label: `${stats.behind} behind`, warn: true });
    if (stats.empty) glance.push({ label: `${stats.empty} empty`, warn: true });
    if (stats.newest) glance.push({ label: `newest ${stats.newest}`, warn: false });

    const cues = [];
    if ((stats.by_role?.variant || 0) > 1) {
      cues.push(`${stats.by_role.variant} variants are different implementations, not backups`);
    }
    if (stats.by_role?.stale) {
      cues.push(`${plural(stats.by_role.stale, "stale copy", "stale copies")} can be retired from the registry`);
    }
    if (stats.offline) {
      cues.push(`${plural(stats.offline, "copy lives", "copies live")} on a volume that is not mounted`);
    }
    if (stats.behind) {
      cues.push(`${plural(stats.behind, "copy is", "copies are")} behind the project folder`);
    }
    if (stats.empty) cues.push(`${plural(stats.empty, "empty folder")} holds nothing`);
    const cue = cues.length ? `${cues.join("; ")}.` : "";

    detail.innerHTML = `
      <div class="detail-head">
        <button class="ghost icon-only close detail-close" type="button" aria-label="Close">×</button>
        <div class="detail-eyebrow">
          <span class="chip role-${esc(project.role)}">${esc(project.role)}</span>
          ${project.family ? `<span>${esc(project.family)}</span>` : ""}
          <span>·</span><span>${esc(project.root)}</span>
        </div>
        <h2>${esc(project.name)}</h2>
        <p class="detail-summary">${esc(project.summary || "No summary yet.")}</p>
        ${launch.length ? `
          <div class="detail-launch">
            ${launch.map((item, index) => launchControl(item, index)).join("")}
          </div>` : ""}
        ${project.launch_error ? `<p class="launch-error">Launch config: ${esc(project.launch_error)}</p>` : ""}
        <div class="detail-path">
          <code>${esc(project.card_path)}</code>
          ${revealButton(project.card_path)}
        </div>
        <div class="detail-badges">
          <span class="chip">${readOnly ? "read-only root" : "writable"}</span>
          ${project.has_ui ? '<span class="chip">has ui state</span>' : '<span class="chip">no ui state yet</span>'}
          ${project.needs_review ? '<span class="chip" style="color:var(--accent);border-color:rgba(224,164,92,.35)">needs review</span>' : ""}
          <span class="chip">${(project.copies || []).length} copies</span>
          <span class="chip repo-sync hidden" id="repoSync"></span>
          ${project.github?.repo ? `<span class="chip" title="GitHub repository">gh ${esc(project.github.repo)}</span>` : ""}
          ${project.codeberg?.repo ? `<span class="chip" title="Codeberg repository">codeberg ${esc(project.codeberg.repo)}</span>` : ""}
        </div>
        ${project.merge ? `
          <div class="merge-banner">
            Merge target for ${(project.merge.members || []).map((id) => `<code>${esc(byId(id)?.name || id)}</code>`).join(", ") || "—"}
            · requested ${esc(project.merge.requested_at || "")}
          </div>` : project.merge_into ? `
          <div class="merge-banner">Merge requested into <code>${esc(byId(project.merge_into)?.name || project.merge_into)}</code></div>` : ""}
        ${project.import && project.actions.import_ok ? `
          <div class="merge-banner import-banner">
            Import requested from <code title="${esc(project.import.from)}">${esc(shortPath(project.import.from))}</code>
            · waiting for the agent
          </div>` : ""}
      </div>

      <nav class="detail-tabs" role="tablist" aria-label="Project views">
        <button class="detail-tab ${state.detailTab === "overview" ? "active" : ""}" type="button"
                role="tab" data-detail-tab="overview" aria-selected="${state.detailTab === "overview"}">
          Overview
        </button>
        <button class="detail-tab ${state.detailTab === "presentation" ? "active" : ""}" type="button"
                role="tab" data-detail-tab="presentation" aria-selected="${state.detailTab === "presentation"}">
          Presentation
        </button>
      </nav>

      ${state.detailTab === "presentation" ? `
      <div class="detail-body showcase-body">
        ${presentationContent(project, readOnly)}
      </div>
      ` : `
      <div class="detail-body">
        <section>
          <h3>Copies <span class="count">${stats.total}</span></h3>
          <div class="copy-glance">
            ${glance.map((item) => `<span class="${item.warn ? "warn" : ""}">${esc(item.label)}</span>`).join("")}
          </div>
          ${cue ? `<p class="section-note">${esc(cue)}</p>` : ""}
          <div id="copyRows">
            ${sortedCopies.map((copy, index) => copyRow(copy, readOnly, index >= 3)).join("") || '<p class="muted" style="font-size:12px">No copies recorded.</p>'}
          </div>
          ${sortedCopies.length > 3
            ? `<button class="add-row" id="toggleCopies" type="button">Show all ${sortedCopies.length} copies</button>`
            : ""}
          ${readOnly ? "" : '<button class="add-row" id="addCopy" type="button">+ Add copy path</button>'}
        </section>

        ${project.import ? `
        <section id="importSection">
          <h3>Import
            <span class="chip">${esc(project.actions.import_ok ? "requested" : (project.import.status || "offered"))}</span>
          </h3>
          <div class="import-grid">
            <div>
              <span class="plan-label">From</span>
              <code title="${esc(project.import.from)}">${esc(shortPath(project.import.from))}</code>
            </div>
            <div>
              <span class="plan-label">Into</span>
              <code title="${esc(project.import.to || project.card_path)}">${esc(shortPath(project.import.to || project.card_path.replace(/\/project\.yml$/, "")))}</code>
            </div>
          </div>
          ${project.import.completed_at ? `<p class="section-note">Imported ${esc(project.import.completed_at)} · ${esc(project.import.files)} files. The source is still in place.</p>` : `
          <p class="section-note">This card was created for a folder outside the workspace. The local folder starts empty;
          <strong>Import requested</strong> in Review actions asks the agent to copy the source in. The original is never moved or deleted.</p>`}
        </section>` : ""}

        ${(project.consolidation?.items || []).length ? `
        <section id="bundledSection">
          <h3>Bundled variants <span class="count">${project.consolidation.items.length}</span>
            ${project.consolidation.completed_at ? `<span class="chip">gathered ${esc(project.consolidation.completed_at)}</span>` : ""}
          </h3>
          <p class="section-note">Copied into this project. The originals above were left untouched.</p>
          <div class="variant-list">
            ${project.consolidation.items.map((item) => `
              <div class="variant">
                <code>${esc(item.to)}</code>
                <span class="variant-meta">${esc(item.files)} files · from ${esc(shortPath(item.from))}${item.note ? ` · ${esc(item.note)}` : ""}</span>
              </div>`).join("")}
          </div>
        </section>` : ""}

        <section>
          <h3>Links <span class="count">${(project.links || []).length}</span></h3>
          <div id="linkRows">
            ${(project.links || []).map((link) => linkRow(link, readOnly)).join("") || '<p class="muted" style="font-size:12px">No links yet.</p>'}
          </div>
          <datalist id="projectTargets">${targets}</datalist>
          ${readOnly ? "" : '<button class="add-row" id="addLink" type="button">+ Link another project</button>'}
        </section>

        <section id="actionsSection">
          <h3>Review actions
            <span class="hint" tabindex="0" data-tip="Requests only. Nothing here runs automatically: the agent reads your marks, proposes a plan, then waits for you.">i</span>
          </h3>
          <p class="section-note">Tick only what you want requested. Unchecked means no action.</p>
          <div class="toggle-grid">
            <label class="toggle" title="Allow the agent to rename this project and update its references.">Rename allowed
              <input type="checkbox" data-action="rename_ok" ${project.actions.rename_ok ? "checked" : ""} ${readOnly ? "disabled" : ""}>
              <span class="switch"></span>
            </label>
            <label class="toggle" title="Allow this project to be made public. The agent still shows the plan first.">Publish allowed
              <input type="checkbox" data-action="publish_ok" ${project.actions.publish_ok ? "checked" : ""} ${readOnly ? "disabled" : ""}>
              <span class="switch"></span>
            </label>
            <label class="toggle" title="Allow moving this project out of the active set. Nothing is deleted.">Archive allowed
              <input type="checkbox" data-action="archive_ok" ${project.actions.archive_ok ? "checked" : ""} ${readOnly ? "disabled" : ""}>
              <span class="switch"></span>
            </label>
            <label class="toggle" title="Copy every variant into this project as variants/<name>/. Originals stay where they are.">Gather variants
              <input type="checkbox" data-action="consolidate" ${project.actions.consolidate ? "checked" : ""} ${readOnly ? "disabled" : ""}>
              <span class="switch"></span>
            </label>
            <label class="toggle" title="After gathering variants, audit every copy: which volume is offline, which is behind the folder, which duplicates a gathered variant. Sets roles and records the audit; nothing is deleted.">Clean up copies
              <input type="checkbox" data-action="cleanup" ${project.actions.cleanup ? "checked" : ""} ${readOnly ? "disabled" : ""}>
              <span class="switch"></span>
            </label>
            <label class="toggle" title="Inspect the code, filenames and file types, then propose a better summary, role, tags and variant grouping.">Analyze project
              <input type="checkbox" data-action="analyze" ${project.actions.analyze ? "checked" : ""} ${readOnly ? "disabled" : ""}>
              <span class="switch"></span>
            </label>
            <label class="toggle" title="Ask the agent to write a presentation-ready README with structure, visuals and diagrams. The agent still shows the plan first.">Presentation requested
              <input type="checkbox" data-action="presentation" ${project.actions.presentation ? "checked" : ""} ${readOnly || state.presentationStale ? "disabled" : ""}>
              <span class="switch"></span>
            </label>
            <label class="toggle" title="Ask the agent to work out how this project opens or runs, then add a launch button to the card.">Launch button requested
              <input type="checkbox" data-action="launch" ${project.actions.launch ? "checked" : ""} ${readOnly ? "disabled" : ""}>
              <span class="switch"></span>
            </label>
            ${project.import ? `
            <label class="toggle" title="Ask the agent to copy the remote source folder into this project folder. The source is never moved.">Import requested
              <input type="checkbox" data-action="import_ok" ${project.actions.import_ok ? "checked" : ""} ${readOnly ? "disabled" : ""}>
              <span class="switch"></span>
            </label>` : ""}
            <label class="toggle" title="Allow the agent to commit and push this folder to the GitHub repository below, once you confirm the plan.">Push allowed (GitHub)
              <input type="checkbox" data-action="push_ok" ${project.actions.push_ok ? "checked" : ""} ${readOnly ? "disabled" : ""}>
              <span class="switch"></span>
            </label>
            <label class="toggle" title="Allow the agent to commit and push this folder to the Codeberg repository below, once you confirm the plan.">Push allowed (Codeberg)
              <input type="checkbox" data-action="codeberg_push_ok" ${project.actions.codeberg_push_ok ? "checked" : ""} ${readOnly || state.codebergStale ? "disabled" : ""}>
              <span class="switch"></span>
            </label>
          </div>
          ${state.codebergStale ? `<p class="section-note">The running server predates the Codeberg push option. Relaunch Atlas, then tick it again.</p>` : ""}
          ${state.presentationStale ? `<p class="section-note">The running server predates the presentation view. Relaunch Atlas, then tick it again.</p>` : ""}
          ${launch.length || project.launch_error || project.actions.launch ? `
          <div class="launch-info">
            ${launch.map((item) => `
              <div>
                <code>${esc(item.label)}</code>
                <span class="launch-kind">${esc(item.kind)}</span>
                <code class="launch-detail">${esc(item.detail)}</code>
                ${item.note ? `<span class="muted">— ${esc(item.note)}</span>` : ""}
              </div>`).join("")}
            ${project.launch_error ? `<div class="launch-error">${esc(project.launch_error)}</div>` : ""}
            ${project.actions.launch && !launch.length ? "<div>No launch button yet — the agent will inspect the project and add one.</div>" : ""}
            <span class="section-note">The button runs exactly this, on the Atlas host. It is written by the agent in <code>project.ui.yml</code>, or hand-written in <code>project.yml</code> as a fallback.</span>
          </div>` : ""}
          <p class="section-note" style="margin-top:8px">Gathering copies files into <code>variants/</code>; cleaning up audits copies and fixes their roles. Neither moves nor deletes an original.</p>
          <div class="field" style="margin-top:10px">
            <label for="backupTo">Backup destination <span class="muted">(optional)</span></label>
            <input id="backupTo" type="text" value="${esc(project.actions.backup_to || "")}" placeholder="Leave empty for no backup" spellcheck="false" ${readOnly ? "disabled" : ""}>
            ${(project.backup_suggestions || []).length ? `
              <div class="backup-suggestions">
                <span class="muted">Suggestions</span>
                ${project.backup_suggestions.map((suggestion) => `
                  <button class="suggest" type="button" data-path="${esc(suggestion.path)}" ${readOnly ? "disabled" : ""} title="${esc(suggestion.reason)}">
                    ${esc(suggestion.label)} / ${esc(project.id)}${suggestion.available ? "" : " · offline"}
                  </button>`).join("")}
              </div>` : ""}
            <span class="section-note">Suggestions only. Click one to fill the field; nothing is copied until you ask.</span>
          </div>
        </section>

        ${pushSection(project, readOnly, "github")}
        ${pushSection(project, readOnly, "codeberg")}

        ${syncSection(project)}

        <section>
          <h3>Review note</h3>
          <textarea id="reviewNote" class="tall" placeholder="What should happen to this project? The agent reads this." ${readOnly ? "disabled" : ""}>${esc(project.review || "")}</textarea>
        </section>

        <section>
          <h3>UI notes</h3>
          <textarea id="uiNotes" placeholder="Working notes kept in project.ui.yml" ${readOnly ? "disabled" : ""}>${esc(project.ui_notes || "")}</textarea>
        </section>

        <section>
          <h3>Next step</h3>
          <div class="next-box"><span>next</span>${esc(project.next || "Not set in project.yml.")}</div>
        </section>

        <section>
          <h3>Project notes <span class="count">read-only</span></h3>
          <p class="prose">${esc(project.notes || "No notes in project.yml.")}</p>
        </section>

        ${readOnly ? '<div class="readonly-note">This card lives on a read-only root. Add a card in the workspace to mark it up.</div>' : ""}
      </div>
      `}

      ${readOnly ? "" : `
        <div class="detail-actions">
          <span id="saveState"></span>
          <button id="saveBtn" class="primary" type="button">Save review</button>
        </div>`}
    `;

    // events
    detail.querySelector(".detail-close").addEventListener("click", closeDetail);
    $$("[data-detail-tab]", detail).forEach((button) => {
      button.addEventListener("click", () => setDetailTab(button.dataset.detailTab));
    });
    const tablist = $(".detail-tabs", detail);
    if (tablist) {
      tablist.addEventListener("keydown", (event) => {
        if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
        event.preventDefault();
        const tabs = $$("[data-detail-tab]", tablist);
        const current = tabs.indexOf(document.activeElement);
        const next = tabs[
          (current + (event.key === "ArrowRight" ? 1 : tabs.length - 1)) % tabs.length
        ];
        setDetailTab(next.dataset.detailTab);
      });
    }

    if (state.detailTab === "overview") {
      for (const provider of ["github", "codeberg"]) {
        const open = $(`[data-push-open='${provider}']`, detail);
        if (open) {
          open.addEventListener(
            "click",
            provider === "github" ? openGithub : openCodeberg,
          );
        }
        const prefix = pushPrefix(provider);
        const check = $(`#${prefix}Check`, detail);
        if (check) check.addEventListener("click", () => checkPush(project, provider));
        const repo = $(`#${prefix}Repo`, detail);
        if (repo) repo.addEventListener("focus", () => loadPushRepos(provider), { once: true });
      }
      bindSync(project);
      loadRepoStatus(project);
      const toggleCopies = $("#toggleCopies", detail);
      if (toggleCopies) {
        toggleCopies.addEventListener("click", () => {
          const extras = $$(".copy-row.extra", detail);
          const collapsed = extras.length > 0 && extras[0].classList.contains("hidden");
          extras.forEach((row) => row.classList.toggle("hidden", !collapsed));
          toggleCopies.textContent = collapsed
            ? "Show fewer copies"
            : `Show all ${$$(".copy-row", detail).length} copies`;
        });
      }
      if (!readOnly) {
        $("#addCopy", detail).addEventListener("click", () => {
          const holder = $("#copyRows", detail);
          const empty = holder.querySelector("p.muted");
          if (empty) empty.remove();
          holder.insertAdjacentHTML("beforeend", copyRow(
            { path: "", role: "variant", note: "", exists: false, files: 0, kind: "missing" },
            false,
          ));
          const rows = $$(".copy-row", holder);
          rows[rows.length - 1].querySelector(".path-input").focus();
        });

        $("#addLink", detail).addEventListener("click", () => {
          const holder = $("#linkRows", detail);
          const empty = holder.querySelector("p.muted");
          if (empty) empty.remove();
          holder.insertAdjacentHTML("beforeend", linkRow(
            { kind: "related", target: "", note: "" }, false,
          ));
          const rows = $$(".link-row", holder);
          rows[rows.length - 1].querySelector(".link-target").focus();
        });

        $$(".suggest", detail).forEach((button) => {
          button.addEventListener("click", () => {
            const target = $("#backupTo", detail);
            target.value = button.dataset.path;
            target.focus();
          });
        });
      }
    }

    if (state.detailTab === "presentation") {
      loadPresentation(project.id);
    }
    if (!readOnly) {
      const saveBtn = $("#saveBtn", detail);
      if (saveBtn) saveBtn.addEventListener("click", saveProject);
    }
    $("#detailResizer").classList.toggle("hidden", window.innerWidth <= 900);
  }

  function setDetailTab(tab) {
    if (!["overview", "presentation"].includes(tab) || state.detailTab === tab) return;
    state.detailTab = tab;
    renderDetail();
    const detail = $("#detail");
    if (detail) {
      detail.scrollTop = 0;
      $(`[data-detail-tab="${tab}"]`, detail)?.focus();
    }
  }

  async function loadPresentation(projectId) {
    if (state.presentationStale
      || state.presentations[projectId]
      || state.presentationLoading[projectId]) return;
    state.presentationLoading[projectId] = true;
    try {
      state.presentations[projectId] = await api(
        `/api/project/${encodeURIComponent(projectId)}/presentation`,
      );
    } catch (error) {
      state.presentations[projectId] = { available: false, error: error.message, markdown: "" };
    } finally {
      delete state.presentationLoading[projectId];
      if (state.selected === projectId && state.detailTab === "presentation") {
        renderDetail();
      }
    }
  }

  /* ── server ─────────────────────────────────────────────── */

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function renderServerInfo() {
    const node = $("#serverInfo");
    if (!node) return;
    const server = state.data?.server;
    if (!server) {
      node.textContent = "";
      return;
    }
    const relaunch = server.relaunch;
    node.textContent = `server ${server.boot_id} · pid ${server.pid}`
      + (relaunch?.mode === "blocked" ? " · relaunch unavailable" : "");
    node.title = relaunch
      ? relaunch.mode === "blocked"
        ? relaunch.reason || "Relaunch is not available for this process"
        : `${relaunch.mode === "systemd" ? `systemd unit ${relaunch.unit}` : "detached re-exec"}`
          + ` · log ${relaunch.log_file || "none"}`
      : "This process does not know how it was started; relaunch it by hand";
  }

  function showRelaunch(logFile = "") {
    $("#relaunchTitle").textContent = "Relaunching Project Atlas";
    $("#relaunchText").textContent =
      "The server hands the port to a fresh process. This page reconnects by itself.";
    $("#relaunchLog").textContent = logFile ? `log · ${logFile}` : "";
    $("#relaunchSpinner").classList.remove("failed");
    $("#relaunchReload").classList.add("hidden");
    $("#relaunchOverlay").classList.remove("hidden");
  }

  function failRelaunch(message, title = "The server did not come back") {
    $("#relaunchTitle").textContent = title;
    $("#relaunchText").textContent = message;
    $("#relaunchSpinner").classList.add("failed");
    $("#relaunchReload").classList.remove("hidden");
  }

  async function probeHealth() {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 1500);
    try {
      const response = await fetch(`/api/health?_=${Date.now()}`, {
        cache: "no-store",
        signal: controller.signal,
      });
      return response.ok ? await response.json() : null;
    } catch {
      return null;
    } finally {
      clearTimeout(timer);
    }
  }

  async function relaunchServer() {
    const server = state.data?.server;
    if (!server) {
      failRelaunch(
        "This build predates the Relaunch button. Restart the server once by hand "
        + "(python3 app.py, or systemctl --user restart project-atlas); from then on the button works.",
        "Restart the server once",
      );
      $("#relaunchOverlay").classList.remove("hidden");
      return;
    }
    const relaunch = server.relaunch;
    if (!relaunch || relaunch.mode === "blocked") {
      failRelaunch(
        relaunch?.reason
          || "This server does not know how it was started. Restart it from the terminal that runs it.",
        "Relaunch is not available here",
      );
      $("#relaunchOverlay").classList.remove("hidden");
      return;
    }
    if (!window.confirm("Relaunch the Atlas server?\n\nThe page reconnects in a few seconds.")) {
      return;
    }
    const before = server.boot_id;
    showRelaunch(server.relaunch?.log_file || "");
    let answer = null;
    try {
      answer = await api("/api/relaunch", { method: "POST", body: "{}" });
    } catch (error) {
      failRelaunch(error.status === 404
        ? "This build predates the Relaunch button. Restart the server once by hand (python3 app.py); the button works from then on."
        : error.message);
      return;
    }
    if (answer?.log_file) $("#relaunchLog").textContent = `log · ${answer.log_file}`;

    const deadline = Date.now() + 30000;
    while (Date.now() < deadline) {
      await sleep(600);
      const health = await probeHealth();
      if (health?.boot_id && health.boot_id !== before) {
        location.reload();
        return;
      }
    }
    failRelaunch(
      "No answer after 30 seconds. Check the log above, then reload — the old process may still be serving.",
    );
  }

  /* ── github ─────────────────────────────────────────────── */

  function githubStatus() {
    return state.github || { connected: false };
  }

  function renderGithubButton() {
    const status = githubStatus();
    const button = $("#githubBtn");
    if (!button) return;
    $("#githubBtnLabel").textContent = status.connected ? `@${status.login}` : "GitHub";
    $("#githubDot").classList.toggle("on", Boolean(status.connected));
    button.title = status.connected
      ? `GitHub connected as @${status.login} — click to manage`
      : "Connect a GitHub account";
    button.setAttribute(
      "aria-label",
      status.connected ? `GitHub connected as @${status.login}` : "Connect a GitHub account",
    );
  }

  function pushStatus(provider) {
    return state[provider] || { connected: false };
  }

  function pushPrefix(provider) {
    return provider === "github" ? "gh" : "cbPush";
  }

  function pushSection(project, readOnly, provider) {
    const isGithub = provider === "github";
    const label = isGithub ? "GitHub" : "Codeberg";
    const mark = isGithub ? "Push allowed (GitHub)" : "Push allowed (Codeberg)";
    const prefix = pushPrefix(provider);
    const status = pushStatus(provider);
    const destination = project[provider] || {};
    const stale = isGithub ? state.githubStale : state.codebergStale;
    const last = destination.last_push;
    const owner = status.connected ? `${status.login}/` : "";
    const placeholder = `${owner}${project.id}`;
    const account = stale
      ? `<span class="gh-inline muted"><span class="gh-dot"></span>The running server predates this panel</span>`
      : status.connected
        ? `<span class="gh-inline"><span class="gh-dot on"></span>@${esc(status.login)}</span>
           <button class="ghost small" type="button" data-push-open="${provider}">Manage account</button>`
        : `<span class="gh-inline muted"><span class="gh-dot"></span>No account connected</span>
           <button class="ghost small" type="button" data-push-open="${provider}">Connect ${label}</button>`;
    const lastLine = last
      ? `Last push ${esc(String(last.at || "").slice(0, 10))} ·
         <code>${esc(String(last.commit || "").slice(0, 7) || "—")}</code> ·
         <a href="${esc(last.url)}" target="_blank" rel="noreferrer">open repository</a>`
      : `<span class="muted">Never pushed from Atlas.</span>`;
    const repos = (isGithub ? state.ghRepos : state.cbRepos) || [];
    const options = repos
      .map((repo) => `<option value="${esc(repo.full_name)}"></option>`)
      .join("");
    const sectionId = isGithub ? "githubSection" : "codebergSection";

    return `
      <section id="${sectionId}">
        <h3>${label} <span class="count">push</span></h3>
        <p class="section-note">Where “${mark}” sends this project. Atlas creates the repository
          on your account only when it is missing; the agent still shows the plan first.</p>
        <div class="gh-account-line">${account}</div>
        <div class="field">
          <label for="${prefix}Repo">Repository</label>
          <input id="${prefix}Repo" list="${prefix}RepoOptions" value="${esc(destination.repo || "")}"
                 placeholder="${esc(placeholder)}" spellcheck="false" autocomplete="off"
                 ${readOnly ? "disabled" : ""}>
          <datalist id="${prefix}RepoOptions">${options}</datalist>
        </div>
        <div class="gh-grid">
          <div class="field">
            <label for="${prefix}Visibility">Visibility</label>
            <select id="${prefix}Visibility" ${readOnly ? "disabled" : ""}>
              <option value="private" ${destination.visibility !== "public" ? "selected" : ""}>private</option>
              <option value="public" ${destination.visibility === "public" ? "selected" : ""}>public</option>
            </select>
          </div>
          <div class="field">
            <label for="${prefix}Branch">Branch</label>
            <input id="${prefix}Branch" value="${esc(destination.branch || "main")}" spellcheck="false"
                   autocomplete="off" ${readOnly ? "disabled" : ""}>
          </div>
        </div>
        <label class="gh-check">
          <input type="checkbox" id="${prefix}Create" ${destination.create !== false ? "checked" : ""} ${readOnly ? "disabled" : ""}>
          <span>Create the repository if it does not exist</span>
        </label>
        <div class="gh-last">${lastLine}</div>
        <button class="ghost small" id="${prefix}Check" type="button" ${stale ? "disabled title=\"Restart the server first\"" : ""}>Check what would be pushed</button>
        <div class="gh-plan ${stale ? "" : "hidden"}" id="${prefix}Plan">${stale
          ? `<div class="gh-plan-line warn">Restart the Atlas server to enable ${label}: <code>python3 app.py</code></div>`
          : ""}</div>
      </section>`;
  }

  function normalizeRepoUrl(value) {
    return String(value || "").trim()
      .replace(/^https?:\/\//i, "")
      .replace(/^www\./i, "")
      .replace(/\.git$/i, "")
      .replace(/\/+$/, "")
      .toLowerCase();
  }

  function repoBadge(status) {
    if (!status?.is_repo) {
      return { label: "no git repo", tone: "muted", title: "This project folder is not a git repository." };
    }
    if (!status.origin) {
      return { label: "no origin", tone: "muted", title: "The repository has no origin remote." };
    }
    if (!status.upstream) {
      return {
        label: "no upstream",
        tone: "muted",
        title: `Branch ${status.branch || "?"} has no upstream branch; push once to create one.`,
      };
    }
    const ahead = Number(status.ahead) || 0;
    const behind = Number(status.behind) || 0;
    let label = "in sync";
    let tone = "ok";
    if (ahead && behind) {
      label = `↑ ${ahead} · ↓ ${behind}`;
      tone = "bad";
    } else if (ahead) {
      label = `↑ ${ahead} ahead`;
      tone = "warn";
    } else if (behind) {
      label = `↓ ${behind} behind`;
      tone = "warn";
    }
    const title = [
      `origin ${status.origin}`,
      `upstream ${status.upstream}`,
      `ahead ${ahead}, behind ${behind}`,
      status.dirty ? `${status.dirty} uncommitted` : "clean working tree",
      "compared with the last fetch or push",
    ].join(" · ");
    return { label, tone, title };
  }

  function setSyncBadge(node, badge) {
    node.textContent = badge.label;
    node.title = badge.title;
    node.className = `link-sync ${badge.tone}`;
  }

  function renderRepoStatus(detail, status) {
    const origin = normalizeRepoUrl(status?.origin || "");
    const badge = repoBadge(status);
    const header = $("#repoSync", detail);
    if (header) {
      header.textContent = `repo ${badge.label}`;
      header.title = badge.title;
      header.className = `chip repo-sync ${badge.tone}${status?.is_repo && status?.origin ? "" : " hidden"}`;
    }
    $$(".link-sync", detail).forEach((node) => {
      const target = normalizeRepoUrl(node.dataset.linkTarget || "");
      if (!target) return;
      if (!status?.is_repo) {
        setSyncBadge(node, repoBadge(status));
      } else if (!origin) {
        setSyncBadge(node, repoBadge(status));
      } else if (target !== origin) {
        setSyncBadge(node, {
          label: "not origin",
          tone: "muted",
          title: "Ahead/behind is tracked for this folder's origin remote only.",
        });
      } else {
        setSyncBadge(node, badge);
      }
    });
  }

  async function loadRepoStatus(project) {
    const detail = $("#detail");
    if (!detail) return;
    try {
      const status = await api(`/api/project/${encodeURIComponent(project.id)}/git`);
      if (state.selected !== project.id || !detail.isConnected) return;
      renderRepoStatus(detail, status);
    } catch {
      /* an older server has no /git route: leave the badges unset */
    }
  }

  function renderPlan(plan) {
    const files = plan.files || {};
    const repo = plan.repository || {};
    const target = plan.target || {};
    const facts = [
      `${files.count || 0} files`,
      `${((files.bytes || 0) / 1e6).toFixed(1)} MB`,
      repo.commits ? `${repo.commits} commit${repo.commits === 1 ? "" : "s"}` : "first commit",
      target.exists === false ? `creates ${target.repo}` : target.exists ? "repository exists" : "existence unknown",
    ];
    const rows = [`<div class="gh-plan-line">${facts.map(esc).join(" · ")}</div>`];
    for (const secret of plan.secrets || []) {
      rows.push(`<div class="gh-plan-line ${secret.blocking ? "bad" : "warn"}">${
        secret.blocking ? "blocked" : "warning"}: <code>${esc(secret.path)}</code> — ${esc(secret.reason)}</div>`);
    }
    for (const blocker of plan.blockers || []) {
      rows.push(`<div class="gh-plan-line bad">${esc(blocker)}</div>`);
    }
    for (const warning of plan.warnings || []) {
      rows.push(`<div class="gh-plan-line warn">${esc(warning)}</div>`);
    }
    rows.push(`<div class="gh-plan-line ${plan.ready ? "ok" : "bad"}">${
      plan.ready ? "ready to push" : "not ready"}</div>`);
    return rows.join("");
  }

  async function checkPush(project, provider) {
    const prefix = pushPrefix(provider);
    const detail = $("#detail");
    const node = $(`#${prefix}Plan`, detail);
    const button = $(`#${prefix}Check`, detail);
    if (!node || !button) return;
    node.classList.remove("hidden");
    node.innerHTML = '<span class="muted">Checking the folder and the repository…</span>';
    button.disabled = true;
    try {
      const plan = await api(`/api/${provider}/plan`, {
        method: "POST",
        body: JSON.stringify({
          project: project.id,
          repo: $(`#${prefix}Repo`, detail).value.trim(),
          visibility: $(`#${prefix}Visibility`, detail).value,
          branch: $(`#${prefix}Branch`, detail).value.trim(),
        }),
      });
      node.innerHTML = renderPlan(plan);
    } catch (error) {
      node.innerHTML = `<span class="error">${esc(error.message)}</span>`;
    } finally {
      button.disabled = false;
    }
  }

  async function loadPushRepos(provider) {
    const key = provider === "github" ? "ghRepos" : "cbRepos";
    const prefix = pushPrefix(provider);
    if (state[key] || !pushStatus(provider).connected) return;
    try {
      const result = await api(`/api/${provider}/repos`);
      state[key] = result.repos || [];
      const list = $(`#${prefix}RepoOptions`);
      if (list) {
        list.innerHTML = state[key]
          .map((repo) => `<option value="${esc(repo.full_name)}"></option>`).join("");
      }
    } catch {
      /* the field still accepts owner/name typed by hand */
    }
  }

  function openGithub() {
    const status = githubStatus();
    $("#ghError").textContent = "";
    $("#ghToken").value = "";
    if (state.githubStale) {
      $("#ghAccount").classList.add("hidden");
      $("#ghConnectForm").classList.add("hidden");
      $("#ghSave").classList.add("hidden");
      $("#ghDisconnect").classList.add("hidden");
      $("#ghError").textContent =
        "The running Atlas server predates this panel. Restart it (python3 app.py) to enable GitHub.";
      $("#githubModal").classList.remove("hidden");
      return;
    }
    if (status.connected) {
      $("#ghAccount").classList.remove("hidden");
      const avatar = $("#ghAvatar");
      avatar.alt = `@${status.login}`;
      avatar.onerror = () => avatar.classList.add("hidden");
      avatar.classList.toggle("hidden", !status.avatar_url);
      if (status.avatar_url) avatar.src = status.avatar_url;
      $("#ghLogin").textContent = `@${status.login}`;
      const scopes = (status.scopes || []).join(", ") || "fine-grained token";
      $("#ghMeta").textContent = `token ${status.token_hint || "…"} · ${scopes} · ${status.auth_file || ""}`;
      $("#ghConnectForm").classList.add("hidden");
      $("#ghSave").classList.add("hidden");
      $("#ghDisconnect").classList.remove("hidden");
    } else {
      $("#ghAccount").classList.add("hidden");
      $("#ghConnectForm").classList.remove("hidden");
      $("#ghSave").classList.remove("hidden");
      $("#ghDisconnect").classList.add("hidden");
      $("#ghStorageNote").textContent = status.auth_file
        ? `Stored at ${status.auth_file} (mode 600), outside every project.` : "";
      setTimeout(() => $("#ghToken").focus(), 30);
    }
    $("#githubModal").classList.remove("hidden");
  }

  function closeGithub() {
    $("#githubModal").classList.add("hidden");
    $("#ghToken").value = "";
    $("#ghError").textContent = "";
  }

  async function connectGithub() {
    const token = $("#ghToken").value.trim();
    if (!token) {
      $("#ghError").textContent = "Paste a token first.";
      return;
    }
    const button = $("#ghSave");
    button.disabled = true;
    $("#ghError").textContent = "Checking the token with GitHub…";
    try {
      const result = await api("/api/github/connect", {
        method: "POST",
        body: JSON.stringify({ token }),
      });
      state.github = result.github;
      state.data = result.state;
      state.ghRepos = null;
      renderAll();
      openGithub();
      toast(`Connected as @${result.github.login}`);
    } catch (error) {
      $("#ghError").textContent = error.message;
    } finally {
      button.disabled = false;
      $("#ghToken").value = "";
    }
  }

  async function disconnectGithub() {
    if (!window.confirm("Forget the stored GitHub token?")) return;
    try {
      const result = await api("/api/github/disconnect", { method: "POST", body: "{}" });
      state.github = result.github;
      state.data = result.state;
      state.ghRepos = null;
      renderAll();
      openGithub();
      toast("GitHub disconnected");
    } catch (error) {
      $("#ghError").textContent = error.message;
    }
  }

  /* ── codeberg ───────────────────────────────────────────── */

  function codebergStatus() {
    return state.codeberg || { connected: false };
  }

  function renderCodebergButton() {
    const status = codebergStatus();
    const button = $("#codebergBtn");
    if (!button) return;
    $("#codebergBtnLabel").textContent = status.connected ? `@${status.login}` : "Codeberg";
    $("#codebergDot").classList.toggle("on", Boolean(status.connected));
    button.title = status.connected
      ? `Codeberg connected as @${status.login} — click to manage`
      : "Connect a Codeberg account";
    button.setAttribute(
      "aria-label",
      status.connected ? `Codeberg connected as @${status.login}` : "Connect a Codeberg account",
    );
  }

  function openCodeberg() {
    const status = codebergStatus();
    $("#cbError").textContent = "";
    $("#cbToken").value = "";
    if (state.codebergStale) {
      $("#cbAccount").classList.add("hidden");
      $("#cbConnectForm").classList.add("hidden");
      $("#cbSave").classList.add("hidden");
      $("#cbDisconnect").classList.add("hidden");
      $("#cbError").textContent =
        "The running Atlas server predates this panel. Restart it (python3 app.py) to enable Codeberg.";
      $("#codebergModal").classList.remove("hidden");
      return;
    }
    if (status.connected) {
      $("#cbAccount").classList.remove("hidden");
      const avatar = $("#cbAvatar");
      avatar.alt = `@${status.login}`;
      avatar.onerror = () => avatar.classList.add("hidden");
      avatar.classList.toggle("hidden", !status.avatar_url);
      if (status.avatar_url) avatar.src = status.avatar_url;
      $("#cbLogin").textContent = `@${status.login}`;
      const meta = [`token ${status.token_hint || "…"}`];
      if (status.name) meta.push(status.name);
      meta.push(status.auth_file || "");
      $("#cbMeta").textContent = meta.filter(Boolean).join(" · ");
      $("#cbConnectForm").classList.add("hidden");
      $("#cbSave").classList.add("hidden");
      $("#cbDisconnect").classList.remove("hidden");
    } else {
      $("#cbAccount").classList.add("hidden");
      $("#cbConnectForm").classList.remove("hidden");
      $("#cbSave").classList.remove("hidden");
      $("#cbDisconnect").classList.add("hidden");
      $("#cbStorageNote").textContent = status.auth_file
        ? `Stored at ${status.auth_file} (mode 600), outside every project.` : "";
      setTimeout(() => $("#cbToken").focus(), 30);
    }
    $("#codebergModal").classList.remove("hidden");
  }

  function closeCodeberg() {
    $("#codebergModal").classList.add("hidden");
    $("#cbToken").value = "";
    $("#cbError").textContent = "";
  }

  async function connectCodeberg() {
    const token = $("#cbToken").value.trim();
    if (!token) {
      $("#cbError").textContent = "Paste a token first.";
      return;
    }
    const button = $("#cbSave");
    button.disabled = true;
    $("#cbError").textContent = "Checking the token with Codeberg…";
    try {
      const result = await api("/api/codeberg/connect", {
        method: "POST",
        body: JSON.stringify({ token }),
      });
      state.codeberg = result.codeberg;
      state.data = result.state;
      state.cbRepos = null;
      renderAll();
      openCodeberg();
      toast(`Connected to Codeberg as @${result.codeberg.login}`);
    } catch (error) {
      $("#cbError").textContent = error.message;
    } finally {
      button.disabled = false;
      $("#cbToken").value = "";
    }
  }

  async function disconnectCodeberg() {
    if (!window.confirm("Forget the stored Codeberg token?")) return;
    try {
      const result = await api("/api/codeberg/disconnect", { method: "POST", body: "{}" });
      state.codeberg = result.codeberg;
      state.data = result.state;
      state.cbRepos = null;
      renderAll();
      openCodeberg();
      toast("Codeberg disconnected");
    } catch (error) {
      $("#cbError").textContent = error.message;
    }
  }

  /* ── sync ───────────────────────────────────────────────── */

  const SYNC_LABELS = {
    synced: "in sync",
    syncing: "syncing",
    waiting: "waiting to be accepted",
    offline: "offline",
    unknown: "no answer yet",
    paused: "paused",
  };

  function syncStatus() {
    return state.data?.sync || { available: false, devices: [], shares: {} };
  }

  function shareOf(project) {
    return (syncStatus().shares || {})[project.id] || null;
  }

  function deviceName(id) {
    const device = (syncStatus().devices || []).find((item) => item.id === id);
    return device ? device.name : "the device";
  }

  function syncPeerLine(device) {
    const label = SYNC_LABELS[device.state] || device.state;
    const progress = device.state === "syncing" && device.completion
      ? ` ${device.completion}%` : "";
    return `<span class="sync-peer">
        <span class="sync-dot ${esc(device.state)}"></span>
        ${esc(device.name)} · ${esc(label)}${progress}
      </span>`;
  }

  function downloadLink(project) {
    const href = `/api/project/${encodeURIComponent(project.id)}/archive`;
    return `<a class="sync-download" href="${href}" download
      title="Download this folder as a tar.gz instead of syncing it">Download .tar.gz</a>`;
  }

  function pairingRequests(status) {
    const paired = new Set((status.devices || []).map((device) => device.id));
    return (status.pairing || []).filter((request) => !paired.has(request.id));
  }

  function pairingRow(status) {
    const requests = pairingRequests(status);
    if (!requests.length) return "";
    return requests.map((request) => `
      <div class="pair-request" data-pairing="${esc(request.id)}">
        <div class="pair-text">
          <strong>${esc(request.name)}</strong>
          <span class="muted">${esc(request.address || request.id.slice(0, 7))} wants to pair</span>
        </div>
        <div class="pair-actions">
          <button class="primary small" type="button" data-pair="${esc(request.id)}">Pair</button>
          <button class="ghost small" type="button" data-dismiss="${esc(request.id)}">Dismiss</button>
        </div>
      </div>`).join("");
  }

  function syncBody(project) {
    const status = syncStatus();
    const download = downloadLink(project);
    if (!status.available) {
      return `<p class="section-note">${esc(status.reason || "Syncthing is not reachable from the Atlas server.")}
        Start the Syncthing daemon on this machine, or set <code>syncthing.api_key</code> in
        <code>config.json</code>.</p>
        ${pairingRow(status)}
        <div class="sync-foot">${download}</div>`;
    }
    const devices = status.devices || [];
    const pairing = pairingRow(status);
    if (!devices.length) {
      return `${pairing}
        <p class="section-note">No other device is paired with this machine yet. Run
        <code>scripts/peer-setup.sh</code> on that device — it announces itself here, or paste its
        device ID below.</p>
        ${byIdForm()}
        <div class="sync-foot">${download}</div>`;
    }
    const share = shareOf(project);
    const here = status.here;
    const options = devices.map((device) => `
      <option value="${esc(device.id)}" ${device.id === here ? "selected" : ""}>
        ${esc(device.name)}${device.id === here ? " · this device" : ""}${device.connected ? "" : " · offline"}
      </option>`).join("");
    const label = here ? "Copy to this device" : "Copy to a device";
    const peers = share && (share.devices || []).length
      ? `<div class="sync-peers">${share.devices.map(syncPeerLine).join("")}</div>`
      : "";
    return `
      ${pairing}
      <div class="sync-controls">
        <select id="syncDevice" aria-label="Device to copy to">${options}</select>
        <button class="primary small" id="syncCopy" type="button">${esc(label)}</button>
      </div>
      ${peers}
      <p class="section-note">${share
        ? "Send-only: changes here flow to the device; changes made there stay there."
        : "Syncthing offers the folder, so the device accepts it once — unless Auto Accept is on there."}</p>
      ${share ? '<button class="ghost small" id="syncStop" type="button">Stop sharing</button>' : ""}
      <div class="sync-foot">${download}</div>
    `;
  }

  function byIdForm() {
    return `
      <details class="sync-id">
        <summary>Pair by device ID</summary>
        <div class="sync-id-row">
          <input id="syncIdInput" type="text" placeholder="XXXXXXX-XXXXXXX-…"
                 spellcheck="false" autocomplete="off">
          <button class="ghost small" id="syncIdPair" type="button">Pair</button>
        </div>
      </details>`;
  }

  function syncSection(project) {
    return `
      <section id="syncSection">
        <h3>On another device <span class="count">syncthing</span></h3>
        <p class="section-note">Give a device its own copy of this folder. Syncthing keeps it up to
          date after this page is closed; nothing is downloaded through the browser.</p>
        <div id="syncBody">${syncBody(project)}</div>
      </section>`;
  }

  function paintSync(project) {
    const body = $("#syncBody");
    if (!body || !project) return;
    body.innerHTML = syncBody(project);
    bindSync(project);
  }

  function bindSync(project) {
    const body = $("#syncBody");
    if (!body) return;
    const copy = $("#syncCopy", body);
    if (copy) copy.addEventListener("click", () => copyToDevice(project));
    const stop = $("#syncStop", body);
    if (stop) stop.addEventListener("click", () => stopSync(project));
    $$("[data-pair]", body).forEach((button) => {
      button.addEventListener("click", () => pairDevice(button.dataset.pair));
    });
    $$("[data-dismiss]", body).forEach((button) => {
      button.addEventListener("click", () => dismissPairing(button.dataset.dismiss));
    });
    const pairButton = $("#syncIdPair", body);
    if (pairButton) {
      pairButton.addEventListener("click", () => {
        const value = ($("#syncIdInput", body)?.value || "").trim();
        if (value) pairDevice(value);
      });
    }
  }

  async function pairDevice(id) {
    try {
      const result = await api("/api/sync/pair", {
        method: "POST",
        body: JSON.stringify({ id }),
      });
      state.data.sync = result.sync;
      paintSync(byId(state.selected));
      renderDevices();
      renderCards();
      toast(`${result.device.name} is paired — it is in the device list now`);
    } catch (error) {
      toast(error.message, true);
    }
  }

  async function dismissPairing(id) {
    try {
      const result = await api("/api/sync/dismiss", {
        method: "POST",
        body: JSON.stringify({ id }),
      });
      state.data.sync = result.sync;
      paintSync(byId(state.selected));
      renderDevices();
      renderCards();
      toast("Pairing request dismissed");
    } catch (error) {
      toast(error.message, true);
    }
  }

  async function refreshSync() {
    try {
      const snapshot = await api("/api/sync");
      if (state.data) state.data.sync = snapshot;
      if (state.device && !(snapshot.devices || []).some((device) => device.id === state.device)) {
        state.device = null;
      }
      return snapshot;
    } catch {
      return null;
    }
  }

  async function copyToDevice(project) {
    const button = $("#syncCopy");
    const select = $("#syncDevice");
    if (!button || !select) return;
    const device = select.value;
    button.disabled = true;
    button.textContent = "Sharing…";
    try {
      const result = await api("/api/sync/share", {
        method: "POST",
        body: JSON.stringify({ project: project.id, device }),
      });
      state.data.sync = result.sync;
      paintSync(project);
      renderDevices();
      renderCards();
      const name = deviceName(device);
      toast(result.share?.already
        ? `${project.name} is already shared with ${name}`
        : `${project.name} is offered to ${name} — accept the folder in Syncthing there`);
      for (const warning of result.share?.warnings || []) toast(warning, true);
    } catch (error) {
      paintSync(project);
      toast(error.message, true);
    }
  }

  async function stopSync(project) {
    const sure = window.confirm(
      `Stop sharing ${project.name} through Syncthing? The copy on the device stays where it is; it just stops updating.`,
    );
    if (!sure) return;
    try {
      const result = await api("/api/sync/unshare", {
        method: "POST",
        body: JSON.stringify({ project: project.id }),
      });
      state.data.sync = result.sync;
      paintSync(project);
      renderDevices();
      renderCards();
      toast(`Stopped sharing ${project.name}`);
    } catch (error) {
      toast(error.message, true);
    }
  }

  // The other side changes state without telling this page: poll while a card
  // is open, but never while the pointer is in the sync section (a refresh
  // would replace the select under the user).
  function startSyncPolling() {
    setInterval(async () => {
      if (document.hidden) return;
      const section = $("#syncSection");
      if (section && section.contains(document.activeElement)) return;
      const filteredDevice = state.device;
      const snapshot = await refreshSync();
      if (!snapshot) return;
      if (filteredDevice && !state.device) {
        renderAll();
        return;
      }
      renderDevices();
      if (state.selected) paintSync(byId(state.selected));
    }, 10000);
  }

  /* ── actions ────────────────────────────────────────────── */

  function syncHash() {
    if (state.selection.length === 1 && state.selected) {
      history.replaceState(null, "", `#${encodeURIComponent(state.selected)}`);
    } else {
      history.replaceState(null, "", location.pathname + location.search);
    }
  }

  function selectProject(id, event = null) {
    if (!id) {
      clearSelection();
      return;
    }

    const ids = visibleProjects().map((project) => project.id);
    if (event?.shiftKey && state.anchor && ids.includes(state.anchor)) {
      const from = ids.indexOf(state.anchor);
      const to = ids.indexOf(id);
      if (to >= 0) {
        const [low, high] = from < to ? [from, to] : [to, from];
        state.selection = ids.slice(low, high + 1);
      }
    } else if (event && (event.metaKey || event.ctrlKey)) {
      state.selection = state.selection.includes(id)
        ? state.selection.filter((candidate) => candidate !== id)
        : [...state.selection, id];
      state.anchor = id;
    } else {
      state.selection = [id];
      state.anchor = id;
    }

    state.selected = state.selection.length === 1 ? state.selection[0] : null;
    if (!state.selection.includes(state.mergeTarget)) {
      state.mergeTarget = state.selection[0] || null;
    }
    state.detailTab = "overview";
    syncHash();
    renderCards();
    renderDetail();
    if (state.selected) {
      $("#detail").scrollTop = 0;
    }
  }

  function clearSelection() {
    state.selection = [];
    state.selected = null;
    state.anchor = null;
    state.mergeTarget = null;
    state.detailTab = "overview";
    syncHash();
    renderCards();
    renderDetail();
  }

  function closeDetail() {
    clearSelection();
  }

  async function saveProject() {
    if (state.busy || !state.selected) return;
    const project = byId(state.selected);
    if (!project) return;
    const detail = $("#detail");
    const overview = state.detailTab === "overview";

    const copies = overview ? $$(".copy-row", detail).map((row) => ({
      path: row.querySelector(".path-input").value.trim(),
      role: row.querySelector(".role-select").value,
      note: row.querySelector(".note-input").value.trim(),
      bundled: row.dataset.bundled || "",
    })).filter((copy) => copy.path) : null;

    const links = overview ? $$(".link-row", detail).map((row) => ({
      kind: row.querySelector(".link-kind").value,
      target: row.querySelector(".link-target").value.trim(),
      note: row.querySelector(".link-note").value.trim(),
    })).filter((link) => link.target) : null;

    const actions = {};
    $$("[data-action]", detail).forEach((input) => {
      actions[input.dataset.action] = input.checked;
    });
    if (overview) {
      actions.backup_to = $("#backupTo", detail).value.trim() || null;
    }

    const unknown = Object.entries(actions).filter(
      ([key, value]) => value === true && !(key in (project.actions || {})),
    );
    if (unknown.length) {
      toast(
        `The running server does not know ${unknown.map(([key]) => key).join(", ")}. `
        + "Relaunch Atlas, then save again.",
        true,
      );
      return;
    }

    const payload = { actions };
    if (overview) {
      payload.review = $("#reviewNote", detail).value;
      payload.notes = $("#uiNotes", detail).value;
      payload.copies = copies;
      payload.links = links;
      payload.github = {
        repo: ($("#ghRepo", detail)?.value || "").trim(),
        visibility: $("#ghVisibility", detail)?.value || "private",
        branch: ($("#ghBranch", detail)?.value || "").trim() || "main",
        create: Boolean($("#ghCreate", detail)?.checked),
      };
      payload.codeberg = {
        repo: ($("#cbPushRepo", detail)?.value || "").trim(),
        visibility: $("#cbPushVisibility", detail)?.value || "private",
        branch: ($("#cbPushBranch", detail)?.value || "").trim() || "main",
        create: Boolean($("#cbPushCreate", detail)?.checked),
      };
    }

    state.busy = true;
    const button = $("#saveBtn", detail);
    const saveState = $("#saveState", detail);
    button.disabled = true;
    saveState.textContent = "Saving…";

    try {
      const result = await api(`/api/project/${encodeURIComponent(project.id)}`, {
        method: "PUT",
        body: JSON.stringify(payload),
      });
      state.data = result.state;
      state.selected = result.project.id;
      state.selection = [result.project.id];
      state.anchor = result.project.id;
      state.mergeTarget = result.project.id;
      syncHash();
      renderAll();
      toast(`Saved ${result.project.name} to project.ui.yml`);
    } catch (error) {
      saveState.textContent = "";
      button.disabled = false;
      toast(error.message, true);
    } finally {
      state.busy = false;
    }
  }

  async function rescan() {
    try {
      const data = await api("/api/rescan", { method: "POST", body: "{}" });
      state.data = data;
      if (state.selected && !data.projects.some((p) => p.id === state.selected)) {
        state.selected = null;
      }
      renderAll();
      toast(`Rescanned ${data.stats.projects} cards`);
    } catch (error) {
      toast(error.message, true);
    }
  }

  async function revealPath(path) {
    try {
      await api("/api/reveal", { method: "POST", body: JSON.stringify({ path }) });
      toast("Opened in the file manager");
    } catch (error) {
      toast(error.message, true);
    }
  }

  async function launchProject(project, index, button) {
    const item = (project.launch || [])[index];
    if (!item) return;
    // Open the tab from the click itself; opening it after the await is
    // blocked by most browsers. It navigates once the process has started.
    const tab = item.url ? window.open("about:blank", "_blank") : null;
    if (tab) tab.opener = null;
    button.disabled = true;
    button.classList.add("busy");
    try {
      const result = await api(`/api/project/${encodeURIComponent(project.id)}/launch`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Atlas-Action": "launch",
        },
        body: JSON.stringify({ index }),
      });
      if (result.url) {
        const target = new URL(result.url, location.href).href;
        if (tab) {
          setTimeout(() => {
            try {
              tab.location.href = target;
            } catch {
              // The user closed the draft tab before the app was ready.
            }
          }, 800);
        } else {
          toast(`Started ${item.label} · ${target}`);
        }
      } else {
        if (tab) tab.close();
        toast(`Launched ${item.label}${result.pid ? ` · pid ${result.pid}` : ""}`);
      }
    } catch (error) {
      if (tab) tab.close();
      toast(error.message, true);
    } finally {
      button.disabled = false;
      button.classList.remove("busy");
    }
  }

  function toast(message, isError = false) {
    const node = $("#toast");
    node.textContent = message;
    node.classList.toggle("error", isError);
    node.classList.remove("hidden");
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => node.classList.add("hidden"), 3200);
  }

  function buildBrief() {
    const items = projects().filter((project) => project.needs_review);
    const lines = [`# Project Atlas review brief — ${state.data.generated_at}`, ""];
    if (!items.length) lines.push("No projects are marked for review.");
    for (const project of items) {
      lines.push(`## ${project.name} (\`${project.id}\`)`);
      const marks = [];
      if (project.actions.rename_ok) marks.push("rename allowed");
      if (project.actions.publish_ok) marks.push("publish allowed");
      if (project.actions.archive_ok) marks.push("archive allowed");
      if (project.actions.consolidate) marks.push("gather variants");
      if (project.actions.cleanup) marks.push("clean up copies");
      if (project.actions.analyze) marks.push("analyze requested");
      if (project.actions.presentation) marks.push("presentation requested");
      if (project.actions.launch) marks.push("launch button requested");
      if (project.actions.import_ok) {
        marks.push(`import from \`${project.import?.from || "source not recorded"}\``);
      }
      if (project.actions.push_ok) {
        marks.push(`push to \`${project.github?.repo || "GitHub (no repository set)"}\``);
      }
      if (project.actions.codeberg_push_ok) {
        marks.push(`push to codeberg \`${project.codeberg?.repo || "Codeberg (no repository set)"}\``);
      }
      if (project.actions.backup_to) marks.push(`back up to \`${project.actions.backup_to}\``);
      lines.push(`- actions: ${marks.join(", ") || "none"}`);
      const offline = project.copies.filter((c) => c.state === "offline").length;
      const absent = project.copies.filter((c) => !c.exists && c.state !== "offline").length;
      const behind = project.copies.filter((c) => ["behind", "source-newer", "differs"].includes((c.freshness || {}).verdict)).length;
      lines.push(`- copies: ${project.copies.length} (${offline} offline, ${absent} not found, ${behind} behind)`);
      if (project.links.length) {
        lines.push(`- links: ${project.links.map((link) => `${link.kind} → ${link.target}`).join(", ")}`);
      }
      if ((project.launch || []).length) {
        lines.push(`- launch: ${project.launch.map((item) => `${item.label} (${item.kind}: ${item.detail})`).join("; ")}`);
      }
      if (project.launch_error) lines.push(`- launch error: ${project.launch_error}`);
      if (project.review) lines.push(`- review: ${project.review.replace(/\s+/g, " ")}`);
      if (project.next) lines.push(`- next: ${project.next}`);
      lines.push("");
    }
    return lines.join("\n");
  }

  async function copyBrief() {
    const text = buildBrief();
    try {
      await navigator.clipboard.writeText(text);
      toast("Review brief copied");
    } catch {
      const area = document.createElement("textarea");
      area.value = text;
      document.body.appendChild(area);
      area.select();
      document.execCommand("copy");
      area.remove();
      toast("Review brief copied");
    }
  }

  /* ── add / import folder ────────────────────────────────── */

  const picker = {
    path: null,
    parent: null,
    crumbs: [],
    entries: [],
    hidden: false,
    filter: "",
    hasCard: false,
    writable: false,
    nameTouched: false,
    folderTouched: false,
    intent: "workspace",
  };

  function basename(path) {
    const clean = String(path).replace(/\/+$/, "");
    return clean.split("/").pop() || clean;
  }

  function slug(value) {
    return String(value ?? "")
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "") || "project";
  }

  function uniqueProjectId(base) {
    const ids = new Set(projects().map((project) => project.id));
    if (!ids.has(base)) return base;
    let suffix = 2;
    while (ids.has(`${base}-${suffix}`)) suffix += 1;
    return `${base}-${suffix}`;
  }

  function workspacePath() {
    return String(state.data?.config?.workspace_root || "").replace(/\/+$/, "");
  }

  function insideWorkspace(path) {
    const root = workspacePath();
    if (!path || !root) return false;
    return path === root || String(path).startsWith(`${root}/`);
  }

  function defaultRemoteRoot() {
    const roots = (state.data.roots || []).filter(
      (root) => root.label !== "workspace" && root.available,
    );
    const remembered = localStorage.getItem("atlas.addRemoteRoot");
    const match = roots.find((root) => root.path === remembered);
    if (match) return match.path;
    if (roots.length) return roots[0].path;
    return state.data.config.home || workspacePath();
  }

  function renderRootChips() {
    const seen = new Set();
    const chips = [{ label: "Workspace", path: workspacePath(), kind: "workspace" }];
    for (const root of state.data.roots || []) {
      if (root.label === "workspace") continue;
      chips.push({
        label: root.label,
        path: root.path,
        kind: "remote",
        offline: !root.available,
      });
    }
    if (state.data.config.home) {
      chips.push({ label: "Home", path: state.data.config.home, kind: "home" });
    }
    $("#pickerRoots").innerHTML = chips.filter((chip) => {
      if (seen.has(chip.path)) return false;
      seen.add(chip.path);
      return true;
    }).map((chip) => `
      <button class="root-chip ${chip.kind}" type="button" data-path="${esc(chip.path)}"
              title="${esc(chip.path)}" ${chip.offline ? "disabled" : ""}>
        ${esc(chip.label)}${chip.kind === "remote" ? " · remote" : ""}${chip.offline ? " · offline" : ""}
      </button>`).join("");
    $$("#pickerRoots .root-chip").forEach((button) => {
      button.addEventListener("click", () => chooseLocation(button.dataset.path));
    });
  }

  async function openAdd() {
    $("#addError").textContent = "";
    $("#addName").value = "";
    $("#addId").value = "";
    $("#addFolder").value = "";
    $("#addPath").value = "";
    $("#pickerFilter").value = "";
    $("#addImport").checked = true;
    picker.filter = "";
    picker.hidden = false;
    picker.nameTouched = false;
    picker.folderTouched = false;
    $("#pickerHidden").classList.remove("on");
    renderRootChips();
    $("#addModal").classList.remove("hidden");
    const saved = localStorage.getItem("atlas.addIntent");
    await setIntent(saved === "import" ? "import" : "workspace", true);
    setTimeout(() => $("#pickerFilter").focus(), 30);
  }

  function closeAdd() {
    $("#addModal").classList.add("hidden");
  }

  function setIntent(intent, navigate = true) {
    picker.intent = intent === "import" ? "import" : "workspace";
    localStorage.setItem("atlas.addIntent", picker.intent);
    $$("#addIntents .intent").forEach((button) => {
      const active = button.dataset.intent === picker.intent;
      button.classList.toggle("active", active);
      button.setAttribute("aria-selected", active ? "true" : "false");
    });
    updatePlan();
    if (navigate) {
      loadPicker(picker.intent === "workspace" ? workspacePath() : defaultRemoteRoot());
    }
  }

  async function chooseLocation(path) {
    setIntent(insideWorkspace(path) ? "workspace" : "import", false);
    await loadPicker(path);
  }

  async function loadPicker(path) {
    try {
      const result = await api(
        `/api/browse?path=${encodeURIComponent(path)}&hidden=${picker.hidden ? 1 : 0}`,
      );
      picker.path = result.path;
      picker.parent = result.parent;
      picker.crumbs = result.crumbs;
      picker.entries = result.entries;
      picker.hasCard = result.has_card;
      picker.writable = result.writable;
      $("#addError").textContent = "";
      if (!insideWorkspace(result.path)) {
        localStorage.setItem("atlas.addRemoteRoot", result.path);
      }

      // Keep the tab in step with where the user actually landed.
      const nextIntent = insideWorkspace(result.path) ? "workspace" : "import";
      if (nextIntent !== picker.intent) {
        setIntent(nextIntent, false);
      }

      if (!picker.nameTouched) {
        $("#addName").value = result.path === workspacePath() ? "" : basename(result.path);
      }
      if (!picker.folderTouched && !insideWorkspace(result.path)) {
        $("#addFolder").value = basename(result.path);
      }
      renderPicker();
    } catch (error) {
      $("#addError").textContent = error.message;
    }
  }

  function renderPicker() {
    $("#pickerCrumbs").innerHTML = picker.crumbs.map((crumb, index) => `
      ${index ? '<span class="crumb-sep">/</span>' : ""}
      <button class="crumb" type="button" data-path="${esc(crumb.path)}">${esc(crumb.name)}</button>`).join("");
    $$("#pickerCrumbs .crumb").forEach((button) => {
      button.addEventListener("click", () => loadPicker(button.dataset.path));
    });
    $("#pickerUp").disabled = !picker.parent;

    const query = picker.filter.trim().toLowerCase();
    const items = picker.entries.filter(
      (entry) => !query || entry.name.toLowerCase().includes(query),
    );
    $("#pickerList").innerHTML = items.length
      ? items.map((entry) => `
          <button class="picker-row" type="button" data-path="${esc(entry.path)}" title="${esc(entry.path)}">
            <span class="folder-glyph">▸</span>
            <span class="name">${esc(entry.name)}</span>
            ${entry.has_card
              ? '<span class="badge">card</span>'
              : entry.looks_like_project
                ? '<span class="hint-dot" title="Looks like a project"></span>'
                : ""}
          </button>`).join("")
      : '<div class="picker-empty">No subfolders here. This folder itself can be selected below.</div>';
    $$("#pickerList .picker-row").forEach((button) => {
      button.addEventListener("click", () => loadPicker(button.dataset.path));
    });

    $("#pickedPath").textContent = picker.path || "…";
    updatePlan();
  }

  function updatePlan() {
    const path = picker.path;
    const workspace = workspacePath();
    const remote = Boolean(path) && !insideWorkspace(path);
    const atWorkspaceRoot = Boolean(path) && path === workspace;
    const sourceName = path ? basename(path) : "";
    const folder = ($("#addFolder").value.trim() || sourceName);
    const name = $("#addName").value.trim();
    const projectId = uniqueProjectId(slug($("#addId").value.trim() || name || folder || sourceName));
    const importWanted = $("#addImport").checked;
    const target = remote ? `${workspace}/${folder}` : (path || "");

    $("#planSource").textContent = path || "Pick a folder above";
    $("#planTarget").textContent = !path ? "—" : target;
    $("#planTargetLabel").textContent = remote ? "Local folder" : "Card goes in";
    $("#planId").textContent = !path || atWorkspaceRoot ? "—" : projectId;
    $("#planNote").textContent = !path
      ? "Choose a folder to see exactly what Atlas will create."
      : remote
        ? "The new local folder starts empty. The remote folder is recorded as the copy source and is never moved."
        : "The card is written beside the files. No folder is created and nothing is copied.";
    $("#planBadge").textContent = !path
      ? ""
      : atWorkspaceRoot
        ? "workspace root"
        : remote
          ? importWanted ? "import requested" : "no import"
          : "in workspace";
    $("#planBadge").className = `badge${remote && importWanted ? " accent" : ""}`;

    $("#addImportRow").classList.toggle("hidden", !remote);
    $("#addFolderField").classList.toggle("hidden", !remote);

    $("#pickedBadge").textContent = picker.hasCard
      ? "already has a card"
      : atWorkspaceRoot
        ? "workspace root"
        : remote ? "remote · import" : "in workspace";

    let hint;
    if (picker.hasCard) {
      hint = "This folder already has a project card. Pick another folder.";
    } else if (atWorkspaceRoot) {
      hint = "The workspace root cannot itself be a project. Pick a folder inside it, or switch to import.";
    } else if (remote) {
      hint = importWanted
        ? "Atlas will create the local folder and a card, and mark it for review."
        : "Atlas will create the local folder and a card. No import will be requested.";
    } else if (path) {
      hint = "The card will be written inside this folder.";
    } else {
      hint = "";
    }
    $("#addHint").textContent = hint;

    const create = $("#addCreate");
    create.textContent = remote
      ? importWanted ? "Create & request import" : "Create local folder"
      : "Create card";
    create.disabled = !path || picker.hasCard || atWorkspaceRoot;
  }

  async function createProject() {
    const path = picker.path;
    const name = $("#addName").value.trim();
    const id = $("#addId").value.trim();
    if (!path) {
      $("#addError").textContent = "Pick a folder first.";
      return;
    }
    const remote = !insideWorkspace(path);
    const payload = { path };
    if (name) payload.name = name;
    if (id) payload.id = id;
    if (remote) {
      payload.folder = $("#addFolder").value.trim() || basename(path);
      payload.import_ok = $("#addImport").checked;
    }

    $("#addCreate").disabled = true;
    $("#addError").textContent = "";
    try {
      const result = await api("/api/add", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      state.data = result.state;
      closeAdd();
      state.filter = "all";
      state.family = null;
      state.query = "";
      $("#search").value = "";
      renderAll();
      selectProject(result.project.id);
      toast(
        remote && payload.import_ok
          ? `Created ${result.project.name} — import requested`
          : `Created ${result.project.name}`,
      );
    } catch (error) {
      $("#addError").textContent = error.message;
      $("#addCreate").disabled = false;
      updatePlan();
    }
  }

  /* ── resizable inspector ────────────────────────────────── */

  function clampDetailWidth(width) {
    const max = Math.min(780, Math.max(420, window.innerWidth - 560));
    return Math.max(380, Math.min(Math.round(width), max));
  }

  function setDetailWidth(width, persist = true) {
    const clamped = clampDetailWidth(width);
    document.documentElement.style.setProperty("--detail-width", `${clamped}px`);
    if (persist) localStorage.setItem("atlas.detailWidth", String(clamped));
  }

  function restoreDetailWidth() {
    const saved = Number.parseInt(localStorage.getItem("atlas.detailWidth") || "", 10);
    setDetailWidth(Number.isFinite(saved) ? saved : 480, false);
  }

  function setupResizer() {
    const resizer = $("#detailResizer");
    let dragging = false;
    let startX = 0;
    let startWidth = 0;
    resizer.addEventListener("pointerdown", (event) => {
      dragging = true;
      startX = event.clientX;
      startWidth = $("#detail").getBoundingClientRect().width;
      resizer.classList.add("dragging");
      resizer.setPointerCapture(event.pointerId);
      event.preventDefault();
    });
    resizer.addEventListener("pointermove", (event) => {
      if (!dragging) return;
      setDetailWidth(startWidth + (startX - event.clientX));
    });
    const stop = () => {
      dragging = false;
      resizer.classList.remove("dragging");
    };
    resizer.addEventListener("pointerup", stop);
    resizer.addEventListener("pointercancel", stop);
    window.addEventListener("resize", () => {
      const current = Number.parseInt(
        getComputedStyle(document.documentElement).getPropertyValue("--detail-width"), 10,
      );
      if (Number.isFinite(current)) setDetailWidth(current, false);
    });
  }

  /* ── wiring ─────────────────────────────────────────────── */

  function wire() {
    $("#addBtn").addEventListener("click", openAdd);
    $("#emptyAdd").addEventListener("click", openAdd);
    $("#addClose").addEventListener("click", closeAdd);
    $("#addCancel").addEventListener("click", closeAdd);
    $("#addCreate").addEventListener("click", createProject);
    $$("#addIntents .intent").forEach((button) => {
      button.addEventListener("click", () => setIntent(button.dataset.intent, true));
    });
    $("#addImport").addEventListener("change", updatePlan);
    $("#addFolder").addEventListener("input", () => {
      picker.folderTouched = true;
      updatePlan();
    });
    $("#pickerUp").addEventListener("click", () => {
      if (picker.parent) loadPicker(picker.parent);
    });
    $("#pickerFilter").addEventListener("input", (event) => {
      picker.filter = event.target.value;
      renderPicker();
    });
    $("#pickerHidden").addEventListener("click", () => {
      picker.hidden = !picker.hidden;
      $("#pickerHidden").classList.toggle("on", picker.hidden);
      if (picker.path) loadPicker(picker.path);
    });
    $("#addGo").addEventListener("click", () => {
      const path = $("#addPath").value.trim();
      if (path) loadPicker(path);
    });
    $("#addPath").addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        const path = $("#addPath").value.trim();
        if (path) loadPicker(path);
      }
    });
    $("#addName").addEventListener("input", () => {
      picker.nameTouched = true;
      updatePlan();
    });
    $("#addId").addEventListener("input", updatePlan);
    $("#addModal").addEventListener("click", (event) => {
      if (event.target === $("#addModal")) closeAdd();
    });

    $("#rescanBtn").addEventListener("click", rescan);
    $("#relaunchBtn").addEventListener("click", relaunchServer);
    $("#relaunchReload").addEventListener("click", () => location.reload());
    $("#githubBtn").addEventListener("click", openGithub);
    $("#ghClose").addEventListener("click", closeGithub);
    $("#ghCancel").addEventListener("click", closeGithub);
    $("#ghSave").addEventListener("click", connectGithub);
    $("#ghDisconnect").addEventListener("click", disconnectGithub);
    $("#ghToken").addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        connectGithub();
      }
    });
    $("#githubModal").addEventListener("click", (event) => {
      if (event.target === $("#githubModal")) closeGithub();
    });
    $("#codebergBtn").addEventListener("click", openCodeberg);
    $("#cbClose").addEventListener("click", closeCodeberg);
    $("#cbCancel").addEventListener("click", closeCodeberg);
    $("#cbSave").addEventListener("click", connectCodeberg);
    $("#cbDisconnect").addEventListener("click", disconnectCodeberg);
    $("#cbToken").addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        connectCodeberg();
      }
    });
    $("#codebergModal").addEventListener("click", (event) => {
      if (event.target === $("#codebergModal")) closeCodeberg();
    });
    $("#reviewBtn").addEventListener("click", () => {
      state.filter = state.filter === "review" ? "all" : "review";
      state.family = null;
      state.device = null;
      renderAll();
    });
    $("#copyBrief").addEventListener("click", copyBrief);
    $("#resetFilter").addEventListener("click", () => {
      state.filter = "all";
      state.family = null;
      state.device = null;
      state.query = "";
      $("#search").value = "";
      renderAll();
    });

    $("#search").addEventListener("input", (event) => {
      state.query = event.target.value;
      renderAll();
    });

    $("#filters").addEventListener("click", (event) => {
      const button = event.target.closest("[data-filter]");
      if (!button) return;
      state.filter = button.dataset.filter;
      state.family = null;
      state.device = null;
      renderAll();
    });

    $("#families").addEventListener("click", (event) => {
      const button = event.target.closest("[data-family]");
      if (!button) return;
      const family = button.dataset.family;
      state.family = state.family === family ? null : family;
      state.filter = "all";
      state.device = null;
      renderAll();
    });

    $("#devices").addEventListener("click", (event) => {
      const button = event.target.closest("[data-device]");
      if (!button) return;
      const device = button.dataset.device;
      state.device = state.device === device ? null : device;
      state.filter = "all";
      state.family = null;
      renderAll();
    });

    $("#detail").addEventListener("click", (event) => {
      const anchor = event.target.closest('a[href^="#"]');
      if (anchor) {
        event.preventDefault();
        const id = decodeURIComponent(anchor.getAttribute("href").slice(1));
        if (id) document.getElementById(id)?.scrollIntoView({ block: "start", behavior: "smooth" });
        return;
      }
      const launchButton = event.target.closest("[data-launch-index]");
      if (launchButton) {
        event.preventDefault();
        event.stopPropagation();
        const project = byId(state.selected);
        if (project && !launchButton.disabled) {
          launchProject(project, Number(launchButton.dataset.launchIndex), launchButton);
        }
        return;
      }
      const reveal = event.target.closest("[data-reveal]");
      if (reveal) {
        event.preventDefault();
        event.stopPropagation();
        if (!reveal.disabled) revealPath(reveal.dataset.reveal);
        return;
      }
      const showcaseProject = event.target.closest("[data-showcase-project]");
      if (showcaseProject) {
        event.preventDefault();
        const target = byId(showcaseProject.dataset.showcaseProject);
        if (target) selectProject(target.id);
        return;
      }
      const remove = event.target.closest(".remove");
      if (!remove) return;
      remove.closest(".row").remove();
      toast("Removed — save to apply");
    });

    $("#cards").addEventListener("click", (event) => {
      const card = event.target.closest(".card");
      if (card) selectProject(card.dataset.id, event);
    });
    $("#cards").addEventListener("keydown", (event) => {
      const card = event.target.closest(".card");
      if (card && (event.key === "Enter" || event.key === " ")) {
        event.preventDefault();
        selectProject(card.dataset.id);
      }
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        if (!$("#githubModal").classList.contains("hidden")) closeGithub();
        else if (!$("#codebergModal").classList.contains("hidden")) closeCodeberg();
        else if (!$("#addModal").classList.contains("hidden")) closeAdd();
        else if (state.selection.length > 1) clearSelection();
        else if (state.selected) closeDetail();
      }
      if (event.key === "/" && document.activeElement !== $("#search")
          && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) {
        event.preventDefault();
        $("#search").focus();
      }
    });

    window.addEventListener("hashchange", () => {
      const id = decodeURIComponent(location.hash.slice(1));
      state.selection = id && byId(id) ? [id] : [];
      state.selected = id && byId(id) ? id : null;
      state.anchor = state.selected;
      state.mergeTarget = state.selected;
      state.detailTab = "overview";
      renderCards();
      renderDetail();
    });

    setupResizer();
  }

  async function boot() {
    try {
      state.data = await api("/api/state");
    } catch (error) {
      $("#cards").innerHTML = `<div class="empty"><h3>Cannot reach the API</h3><p class="muted">${esc(error.message)}</p></div>`;
      return;
    }
    state.github = state.data.github || { connected: false, auth_file: "" };
    const sampleActions = (state.data.projects || [])
      .map((project) => project.actions)
      .find(Boolean);
    state.githubStale = !("github" in state.data)
      || Boolean(sampleActions && !("push_ok" in sampleActions));
    state.codeberg = state.data.codeberg || { connected: false, auth_file: "" };
    state.codebergStale = !("codeberg" in state.data)
      || Boolean(sampleActions && !("codeberg_push_ok" in sampleActions));
    state.presentationStale = Boolean(sampleActions && !("presentation" in sampleActions));
    const hash = decodeURIComponent(location.hash.slice(1));
    const params = new URLSearchParams(location.search);
    const selectedParam = params.get("select");
    if (selectedParam) {
      const ids = selectedParam.split(",").map(decodeURIComponent).filter((id) => byId(id));
      if (ids.length) {
        state.selection = ids;
        state.selected = ids.length === 1 ? ids[0] : null;
        state.anchor = ids[0];
        state.mergeTarget = ids[0];
      }
    } else if (hash && byId(hash)) {
      state.selection = [hash];
      state.selected = hash;
      state.anchor = hash;
      state.mergeTarget = hash;
    }
    wire();
    restoreDetailWidth();
    renderAll();
    startSyncPolling();
    if (state.selected && ["actions", "bundled", "github", "codeberg", "push", "sync"].includes(params.get("section"))) {
      requestAnimationFrame(() => {
        const section = params.get("section");
        const target = section === "bundled"
          ? $("#bundledSection")
          : section === "github" ? $("#githubSection")
            : section === "codeberg" ? $("#codebergSection")
            : section === "push" ? $("#githubSection")
            : section === "sync" ? $("#syncSection") : $("#actionsSection");
        target?.scrollIntoView({ block: "start" });
      });
    }
    if (params.get("modal") === "add") openAdd();
    if (params.get("modal") === "github") openGithub();
    if (params.get("modal") === "codeberg") openCodeberg();
  }

  boot();
})();
