/* Metis Quest -- Zero-CDN Vanilla JS Client */
(function () {
  "use strict";

  const state = {
    cartridgeId: "ada_sidewalk_curb_v1",
    walkerId: "walker_alpha",
    selectedTileId: null,
    board: null,
  };

  const STATE_STYLE = {
    UNCHECKED: { glyph: "[ ]", pillClass: "pill-blind", fillVar: "--blind-bg", strokeVar: "--border", fgVar: "--blind-fg" },
    IN_AUDIT: { glyph: "[?]", pillClass: "pill-in-audit", fillVar: "--audit-bg", strokeVar: "--audit-fg", fgVar: "--audit-fg" },
    VERIFIED_SEAM: { glyph: "[!]", pillClass: "pill-killed", fillVar: "--killed-bg", strokeVar: "--killed-fg", fgVar: "--killed-fg" },
    VERIFIED_COMPLIANT: { glyph: "[+]", pillClass: "pill-survived", fillVar: "--survived-bg", strokeVar: "--survived-fg", fgVar: "--survived-fg" },
    BRINE_CONTESTED: { glyph: "[~]", pillClass: "pill-mixed", fillVar: "--mixed-bg", strokeVar: "--mixed-fg", fgVar: "--mixed-fg" },
    COLLUSION_FLAGGED: { glyph: "[X]", pillClass: "pill-quarantine", fillVar: "--quarantine-bg", strokeVar: "--quarantine-fg", fgVar: "--quarantine-fg" },
  };

  function el(id) {
    return document.getElementById(id);
  }

  function cssVar(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }

  function setBanner(text, isError) {
    const b = el("status-banner");
    b.textContent = text;
    b.className = isError ? "alert-banner" : "inline-note";
  }

  async function apiGet(url) {
    const res = await fetch(url, { headers: { Accept: "application/json" } });
    const data = await res.json();
    if (!res.ok) {
      throw new Error(data.message || "Request failed");
    }
    return data;
  }

  async function apiPost(url, payload) {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) {
      throw new Error(data.message || "POST failed");
    }
    return data;
  }

  function renderSvgGrid() {
    const svg = el("tile-map-svg");
    const SVG_NS = svg.namespaceURI;
    while (svg.firstChild) {
      svg.removeChild(svg.firstChild);
    }
    if (!state.board) {
      return;
    }

    const cart = state.board.cartridge;
    const cols = cart.grid_cols;
    const rows = cart.grid_rows;
    const padX = 24;
    const padY = 28;
    const cellW = 142;
    const cellH = 102;
    const gapX = 6;
    const gapY = 6;

    // Draw background street grid lines
    for (let r = 0; r <= rows; r += 1) {
      const y = padY + r * cellH - 3;
      const line = document.createElementNS(SVG_NS, "line");
      line.setAttribute("x1", String(padX - 8));
      line.setAttribute("y1", String(y));
      line.setAttribute("x2", String(padX + cols * cellW + 4));
      line.setAttribute("y2", String(y));
      line.setAttribute("stroke", cssVar("--rule"));
      line.setAttribute("stroke-width", "1.5");
      svg.appendChild(line);
    }
    for (let c = 0; c <= cols; c += 1) {
      const x = padX + c * cellW - 3;
      const line = document.createElementNS(SVG_NS, "line");
      line.setAttribute("x1", String(x));
      line.setAttribute("y1", String(padY - 8));
      line.setAttribute("x2", String(x));
      line.setAttribute("y2", String(padY + rows * cellH + 4));
      line.setAttribute("stroke", cssVar("--rule"));
      line.setAttribute("stroke-width", "1.5");
      svg.appendChild(line);
    }

    state.board.tiles.forEach((tile) => {
      const meta = STATE_STYLE[tile.state] || STATE_STYLE.UNCHECKED;
      const x = padX + tile.grid_x * cellW;
      const y = padY + tile.grid_y * cellH;
      const w = cellW - gapX;
      const h = cellH - gapY;
      const selected = tile.tile_id === state.selectedTileId;

      const g = document.createElementNS(SVG_NS, "g");
      g.setAttribute("class", "svg-tile-group");
      g.setAttribute("role", "button");
      g.setAttribute("tabindex", "0");
      g.setAttribute(
        "aria-label",
        `${tile.tile_id}, ${tile.zone}, state ${tile.state}, official claim ${tile.official_map_claim}`
      );

      const rect = document.createElementNS(SVG_NS, "rect");
      rect.setAttribute("class", "tile-box");
      rect.setAttribute("x", String(x));
      rect.setAttribute("y", String(y));
      rect.setAttribute("width", String(w));
      rect.setAttribute("height", String(h));
      rect.setAttribute("rx", "6");
      rect.setAttribute("fill", cssVar(meta.fillVar));
      rect.setAttribute("stroke", selected ? cssVar("--focus") : cssVar(meta.strokeVar));
      rect.setAttribute("stroke-width", selected ? "3.5" : "1.8");
      g.appendChild(rect);

      const tId = document.createElementNS(SVG_NS, "text");
      tId.setAttribute("x", String(x + 8));
      tId.setAttribute("y", String(y + 20));
      tId.setAttribute("fill", cssVar(meta.fgVar));
      tId.setAttribute("font-size", "11");
      tId.setAttribute("font-weight", "700");
      tId.setAttribute("font-family", "monospace");
      tId.textContent = `${meta.glyph} ${tile.tile_id}`;
      g.appendChild(tId);

      const tZone = document.createElementNS(SVG_NS, "text");
      tZone.setAttribute("x", String(x + 8));
      tZone.setAttribute("y", String(y + 39));
      tZone.setAttribute("fill", cssVar("--ink"));
      tZone.setAttribute("font-size", "10.5");
      tZone.textContent = tile.zone;
      g.appendChild(tZone);

      const tState = document.createElementNS(SVG_NS, "text");
      tState.setAttribute("x", String(x + 8));
      tState.setAttribute("y", String(y + 58));
      tState.setAttribute("fill", cssVar(meta.fgVar));
      tState.setAttribute("font-size", "10.5");
      tState.setAttribute("font-weight", "700");
      tState.textContent = tile.state;
      g.appendChild(tState);

      const tSub = document.createElementNS(SVG_NS, "text");
      tSub.setAttribute("x", String(x + 8));
      tSub.setAttribute("y", String(y + 77));
      tSub.setAttribute("fill", cssVar("--ink-muted"));
      tSub.setAttribute("font-size", "10");
      tSub.setAttribute("font-family", "monospace");
      if (tile.verified_label) {
        tSub.textContent = tile.stale_repair_risk ? `STALE: ${tile.verified_label.slice(0, 14)}` : tile.verified_label.slice(0, 19);
      } else if (tile.blind_sealed) {
        tSub.textContent = `BLIND SEALED (${tile.observation_count} obs)`;
      } else {
        tSub.textContent = `CLAIM: ${tile.official_map_claim}`;
      }
      g.appendChild(tSub);

      const selectHandler = () => {
        state.selectedTileId = tile.tile_id;
        renderSvgGrid();
        renderAuditPanel();
      };
      g.addEventListener("click", selectHandler);
      g.addEventListener("keydown", (evt) => {
        if (evt.key === "Enter" || evt.key === " ") {
          evt.preventDefault();
          selectHandler();
        }
      });

      svg.appendChild(g);
    });
  }

  function renderAuditPanel() {
    if (!state.board) {
      return;
    }
    const tile = state.board.tiles.find((t) => t.tile_id === state.selectedTileId);
    const badge = el("selected-tile-state");
    if (!tile) {
      el("tile-detail-empty").hidden = false;
      el("tile-detail-body").hidden = true;
      badge.textContent = "NO TILE SELECTED";
      badge.className = "pill pill-blind";
      return;
    }

    el("tile-detail-empty").hidden = true;
    el("tile-detail-body").hidden = false;
    const styleMeta = STATE_STYLE[tile.state] || STATE_STYLE.UNCHECKED;
    badge.textContent = `${styleMeta.glyph} ${tile.state}`;
    badge.className = `pill ${styleMeta.pillClass}`;

    el("tile-zone-text").textContent = tile.zone;
    el("tile-id-heading").textContent = tile.tile_id;
    el("tile-corridor-text").textContent = tile.corridor_label;
    el("tile-claim-text").textContent = `Official Map Claim: ${tile.official_map_claim} | Observations recorded: ${tile.observation_count}`;

    el("blind-seal-notice").hidden = !tile.blind_sealed;
    el("self-verify-warning").hidden = !tile.viewer_already_observed;

    const consensusBox = el("verified-consensus-box");
    const isTerminal = tile.state === "VERIFIED_SEAM" || tile.state === "VERIFIED_COMPLIANT";
    if (isTerminal) {
      consensusBox.hidden = false;
      const staleMsg = tile.stale_repair_risk ? " | STALE TTL EXCEEDED: Blind re-audit recommended." : "";
      consensusBox.textContent = `Monotonic Consensus (${tile.state}): ${tile.verified_label} (Epoch ${tile.verified_epoch})${staleMsg}`;
    } else if (tile.escalated_rubric_ambiguity) {
      consensusBox.hidden = false;
      consensusBox.textContent = "3-way disagreement: Escalated for municipal rubric review (State-Rubric Ambiguity Counter incremented).";
    } else {
      consensusBox.hidden = true;
    }

    const choicesWrap = el("label-choices");
    while (choicesWrap.firstChild) {
      choicesWrap.removeChild(choicesWrap.firstChild);
    }

    const cart = state.board.cartridge;
    const options = [
      {
        code: cart.pass_label,
        title: `Map Accurate (${cart.pass_label})`,
        desc: cart.pass_description,
      },
      ...cart.defect_labels.map((d) => ({
        code: d.code,
        title: `Seam Defect: ${d.short_label} (${d.code})`,
        desc: d.description,
      })),
    ];

    const disabled = isTerminal || tile.viewer_already_observed || tile.escalated_rubric_ambiguity;
    options.forEach((opt, idx) => {
      const lbl = document.createElement("label");
      lbl.className = "choice-option";
      const radio = document.createElement("input");
      radio.type = "radio";
      radio.name = "obs-label";
      radio.value = opt.code;
      radio.disabled = disabled;
      if (idx === 0) {
        radio.checked = true;
      }
      const textWrap = document.createElement("span");
      const titleSpan = document.createElement("span");
      titleSpan.className = "choice-title";
      titleSpan.textContent = opt.title;
      const descSpan = document.createElement("span");
      descSpan.className = "choice-desc";
      descSpan.textContent = opt.desc;
      textWrap.appendChild(titleSpan);
      textWrap.appendChild(descSpan);
      lbl.appendChild(radio);
      lbl.appendChild(textWrap);
      choicesWrap.appendChild(lbl);
    });

    el("submit-obs-btn").disabled = disabled;
  }

  function renderStatsAndScoreboard() {
    if (!state.board) {
      return;
    }
    const st = state.board.stats;
    el("r-to-w-badge").textContent = `r_to_w: ${st.r_to_w}`;

    const statsGrid = el("stats-grid");
    while (statsGrid.firstChild) {
      statsGrid.removeChild(statsGrid.firstChild);
    }
    const items = [
      ["Verified Seams", String(st.verified_seam)],
      ["Verified Compliant", String(st.verified_compliant)],
      ["In Blind Audit", String(st.in_audit)],
      ["Brine Contested", String(st.brine_contested)],
      ["Rubric Ambiguity", String(st.state_rubric_ambiguity_count)],
      ["Collusion Flags", String(st.collusion_flags_raised)],
      ["Stale TTL Seams", String(st.stale_verified_seams)],
      ["Current Epoch", String(st.current_epoch)],
    ];
    items.forEach(([k, v]) => {
      const box = document.createElement("div");
      box.className = "stat-box";
      const sLbl = document.createElement("span");
      sLbl.className = "stat-label";
      sLbl.textContent = k;
      const sVal = document.createElement("span");
      sVal.className = "stat-value";
      sVal.textContent = v;
      box.appendChild(sLbl);
      box.appendChild(sVal);
      statsGrid.appendChild(box);
    });

    const tbody = el("scoreboard-tbody");
    while (tbody.firstChild) {
      tbody.removeChild(tbody.firstChild);
    }
    if (!state.board.scoreboard.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 2;
      td.textContent = "No consensus points awarded yet.";
      tr.appendChild(td);
      tbody.appendChild(tr);
    } else {
      state.board.scoreboard.forEach((row) => {
        const tr = document.createElement("tr");
        const td1 = document.createElement("td");
        td1.textContent = row.walker_hash;
        const td2 = document.createElement("td");
        td2.textContent = String(row.points);
        tr.appendChild(td1);
        tr.appendChild(td2);
        tbody.appendChild(tr);
      });
    }
  }

  async function refreshInspector() {
    const cid = encodeURIComponent(state.cartridgeId);
    const [digest, recent, verify] = await Promise.all([
      apiGet(`/api/digest?cartridge=${cid}`),
      apiGet(`/api/ledger/recent?cartridge=${cid}&limit=25`),
      apiGet("/api/ledger/verify"),
    ]);

    el("digest-preview").textContent = digest.markdown;
    el("digest-word-meta").textContent = `${digest.word_count} / ${digest.max_words} words`;
    el("download-geojson").href = `/api/export.geojson?cartridge=${cid}`;
    el("download-csv").href = `/api/export.csv?cartridge=${cid}`;

    const vBadge = el("ledger-verify-badge");
    vBadge.textContent = verify.ok ? "HASH CHAIN VERIFIED" : "INTEGRITY FAILURE";
    vBadge.className = verify.ok ? "pill pill-survived" : "pill pill-killed";
    const maxRcptText =
      verify.max_receipt_bytes === null
        ? `< ${verify.receipt_byte_cap} B (blind-sealed)`
        : `${verify.max_receipt_bytes}/${verify.receipt_byte_cap} B`;
    el("ledger-verify-summary").textContent =
      `entries=${verify.total_entries} | promoted_seams=${verify.promoted_seam_count} | ` +
      `max_receipt=${maxRcptText} | ` +
      `triggers=${verify.immutability_triggers_present} | r_to_w=${verify.r_to_w_violations}`;

    const tbody = el("ledger-tbody");
    while (tbody.firstChild) {
      tbody.removeChild(tbody.firstChild);
    }
    if (!recent.entries.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 7;
      td.textContent = "Ledger is empty. Submit a blind observation to append seq 1.";
      tr.appendChild(td);
      tbody.appendChild(tr);
    } else {
      recent.entries.forEach((e) => {
        const tr = document.createElement("tr");
        const bytesCell = e.receipt_bytes_len === null ? "< 400 B (sealed)" : `${e.receipt_bytes_len} B`;
        const hashCell = e.entry_hash.startsWith("[") ? e.entry_hash : e.entry_hash.slice(0, 14);
        const cells = [
          String(e.seq),
          e.tile_id,
          e.walker_hash,
          e.resulting_state,
          e.label,
          bytesCell,
          hashCell,
        ];
        cells.forEach((val) => {
          const td = document.createElement("td");
          td.textContent = val;
          tr.appendChild(td);
        });
        tbody.appendChild(tr);
      });
    }
  }

  async function refreshAll() {
    const cid = encodeURIComponent(state.cartridgeId);
    const wid = encodeURIComponent(state.walkerId);
    state.board = await apiGet(`/api/state?cartridge=${cid}&walker=${wid}`);

    const cart = state.board.cartridge;
    el("cartridge-title").textContent = cart.title;
    el("cartridge-claim-meta").textContent = `Official claim: ${cart.official_claim_label}`;
    el("cartridge-subtitle").textContent = `${cart.authority_reference} -- ${cart.synthetic_crs_note}`;
    el("walker-hash-badge").textContent = `walker_hash: ${state.board.viewer_walker_hash}`;
    el("quota-badge").textContent =
      `Epoch ${state.board.stats.current_epoch} | Remaining quota: ${state.board.viewer_epoch_remaining}/${state.board.viewer_epoch_cap}`;
    const headDisplay = state.board.ledger_head_hash.startsWith("[")
      ? state.board.ledger_head_hash
      : state.board.ledger_head_hash.slice(0, 16);
    el("ledger-head-pill").textContent = `head: ${headDisplay}`;

    renderSvgGrid();
    renderAuditPanel();
    renderStatsAndScoreboard();
    await refreshInspector();
  }

  function wireEvents() {
    el("theme-toggle").addEventListener("click", () => {
      const root = document.documentElement;
      const isDark = root.getAttribute("data-theme") === "soft-dark";
      root.setAttribute("data-theme", isDark ? "paper-day" : "soft-dark");
      el("theme-toggle").setAttribute("aria-pressed", String(!isDark));
      el("theme-toggle").textContent = isDark ? "Soft Dark" : "Paper Day";
      renderSvgGrid();
    });

    el("verify-btn").addEventListener("click", async () => {
      try {
        const rep = await apiGet("/api/ledger/verify");
        const rcptInfo =
          rep.max_receipt_bytes === null
            ? `< ${rep.receipt_byte_cap} B (exact length blind-sealed)`
            : `${rep.max_receipt_bytes} B (< ${rep.receipt_byte_cap} B)`;
        setBanner(
          `Ledger verification ${rep.ok ? "PASSED" : "FAILED"}: ${rep.total_entries} entries, ` +
            `receipts ${rcptInfo}, r_to_w=${rep.r_to_w_violations}.`,
          !rep.ok
        );
        await refreshInspector();
      } catch (err) {
        setBanner(String(err.message || err), true);
      }
    });

    ["cart-ada", "cart-bead"].forEach((btnId) => {
      el(btnId).addEventListener("click", async () => {
        const nextCid = el(btnId).getAttribute("data-cartridge");
        state.cartridgeId = nextCid;
        state.selectedTileId = null;
        ["cart-ada", "cart-bead"].forEach((id) => {
          el(id).setAttribute("aria-pressed", String(id === btnId));
        });
        await refreshAll();
        setBanner(`Switched cartridge to ${nextCid}.`, false);
      });
    });

    document.querySelectorAll(".walker-preset").forEach((btn) => {
      btn.addEventListener("click", async () => {
        state.walkerId = btn.getAttribute("data-walker");
        document.querySelectorAll(".walker-preset").forEach((b) => {
          b.setAttribute("aria-pressed", String(b === btn));
        });
        el("custom-walker-input").value = "";
        await refreshAll();
        setBanner(`Active blind walker switched to salted ID ${state.board.viewer_walker_hash}.`, false);
      });
    });

    el("apply-walker-btn").addEventListener("click", async () => {
      const raw = el("custom-walker-input").value.trim();
      if (!raw || raw.length > 64 || /[^\x20-\x7E]/.test(raw)) {
        setBanner("Enter 1..64 printable ASCII characters to switch walkers.", true);
        return;
      }
      const prevWalker = state.walkerId;
      state.walkerId = raw;
      try {
        await refreshAll();
        document.querySelectorAll(".walker-preset").forEach((b) => b.setAttribute("aria-pressed", "false"));
        setBanner(`Active blind walker switched to salted ID ${state.board.viewer_walker_hash}.`, false);
      } catch (err) {
        state.walkerId = prevWalker;
        setBanner(String(err.message || err), true);
      }
    });

    el("advance-epoch-btn").addEventListener("click", async () => {
      try {
        const res = await apiPost("/api/epoch/advance", { cartridge_id: state.cartridgeId, steps: 1 });
        await refreshAll();
        setBanner(`Advanced ${state.cartridgeId} to Epoch ${res.current_epoch}. Seams older than TTL=3 epochs are flagged stale.`, false);
      } catch (err) {
        setBanner(String(err.message || err), true);
      }
    });

    el("observe-form").addEventListener("submit", async (evt) => {
      evt.preventDefault();
      if (!state.selectedTileId) {
        setBanner("Select a tile first.", true);
        return;
      }
      const checked = document.querySelector('input[name="obs-label"]:checked');
      if (!checked) {
        setBanner("Select an observation label first.", true);
        return;
      }
      try {
        const res = await apiPost("/api/observe", {
          cartridge_id: state.cartridgeId,
          tile_id: state.selectedTileId,
          walker_id: state.walkerId,
          label: checked.value,
        });
        await refreshAll();
        const extra = res.promoted_to_work_order
          ? " Promoted monotonically into work-order pack."
          : res.resulting_state === "VERIFIED_COMPLIANT"
          ? " Confirmed official map accurate (VERIFIED_COMPLIANT)."
          : res.collusion_flagged
          ? " Quarantined by repeated-pair collusion guard; requires independent Walker C."
          : res.ambiguity_incremented
          ? " Disagreement recorded (BRINE_CONTESTED); blind tie-breaker Walker C queued."
          : " Blind sealed in ledger; switch to Walker B for independent verification.";
        const szText = res.receipt_bytes_len === null ? "< 400 B, sealed" : `${res.receipt_bytes_len} B`;
        setBanner(`Recorded seq #${res.seq} (${szText}) -> ${res.resulting_state}.${extra}`, false);
      } catch (err) {
        setBanner(String(err.message || err), true);
      }
    });

    const tabs = [
      ["tab-digest", "panel-digest"],
      ["tab-ledger", "panel-ledger"],
      ["tab-guards", "panel-guards"],
      ["tab-limits", "panel-limits"],
    ];
    tabs.forEach(([tabId, panelId]) => {
      el(tabId).addEventListener("click", () => {
        tabs.forEach(([tId, pId]) => {
          const active = tId === tabId;
          el(tId).setAttribute("aria-selected", String(active));
          el(pId).hidden = !active;
        });
      });
    });
  }

  document.addEventListener("DOMContentLoaded", async () => {
    wireEvents();
    try {
      await refreshAll();
    } catch (err) {
      setBanner(String(err.message || err), true);
    }
  });
})();
