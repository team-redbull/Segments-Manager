// ============================================================================
// Segments Manager — front-end (vanilla JS, no external dependencies)
// Read-only dashboard: view segments, per-site stats, search, filter, export;
// plus a Layer 2 view (storage systems and their VLAN/subnet pairs).
// ============================================================================

// ---- Global state ----------------------------------------------------------
let currentFilter = "all";
let currentSite = "";
let currentSearchQuery = "";
let isOnline = true;
let allSites = [];

// A UPI segment may be shared, so its cluster_name is a list; every other
// segment has a single name (or null while Available).
function clusterLabel(segment) {
    const clusters = segment.cluster_name;
    return Array.isArray(clusters) ? clusters.join(", ") : clusters || "";
}

function quickSearchMatches(segment, needle) {
    const hay = (value) => String(value ?? "").toLowerCase();
    return (
        hay(segment.site).includes(needle) ||
        hay(segment.vlan_id).includes(needle) ||
        hay(segment.epg_name).includes(needle) ||
        hay(segment.segment).includes(needle) ||
        hay(clusterLabel(segment)).includes(needle)
    );
}

// ---- Table column tools: show/hide picker + Excel-style header filters ------
// One context per table (Segments, Layer 2), so each keeps its own hidden
// columns (remembered per table), header filters and filter options.
//   valueOf(row, col) -> string, or an array of strings for a multi-valued
//   cell (a row passes a column filter if ANY of its values is selected).
function createTableContext({ rootId, storageKey, columns, labels, valueOf, reload }) {
    return {
        rootId, storageKey, columns, labels, valueOf, reload,
        hidden: new Set(),
        filters: {}, // { [col]: Set<string> } — a Set present means that column is actively filtered
        baseRows: [], // rows after search/toolbar filters, before column filters — source for dropdown options
        root() {
            return document.getElementById(this.rootId) || document;
        },
    };
}

function loadHiddenColumns(ctx) {
    try {
        const saved = JSON.parse(localStorage.getItem(ctx.storageKey) || "[]");
        ctx.hidden = new Set(saved.filter((c) => ctx.columns.includes(c)));
    } catch (e) {
        ctx.hidden = new Set();
    }
}

function saveHiddenColumns(ctx) {
    try {
        localStorage.setItem(ctx.storageKey, JSON.stringify([...ctx.hidden]));
    } catch (e) {}
}

function applyColumnVisibility(ctx) {
    ctx.root().querySelectorAll("[data-col]").forEach((el) => {
        el.style.display = ctx.hidden.has(el.getAttribute("data-col")) ? "none" : "";
    });
}

function toggleColumn(ctx, col, visible) {
    if (visible) ctx.hidden.delete(col);
    else ctx.hidden.add(col);
    saveHiddenColumns(ctx);
    applyColumnVisibility(ctx);
}

function columnFilterValues(ctx, row, col) {
    const v = ctx.valueOf(row, col);
    if (Array.isArray(v)) return v.length ? v.map((x) => String(x ?? "")) : [""];
    return [v === null || v === undefined ? "" : String(v)];
}

function rowPassesColumnFilters(ctx, row) {
    return Object.entries(ctx.filters).every(([col, set]) =>
        columnFilterValues(ctx, row, col).some((v) => set.has(v))
    );
}

function hasColumnFilters(ctx) {
    return Object.keys(ctx.filters).length > 0;
}

function columnOptions(ctx, col) {
    const values = new Set();
    ctx.baseRows.forEach((r) => columnFilterValues(ctx, r, col).forEach((v) => values.add(v)));
    return [...values].sort((a, b) => a.localeCompare(b, undefined, { numeric: true, sensitivity: "base" }));
}

function updateColumnFilterButtonStates(ctx) {
    ctx.root().querySelectorAll(".col-filter-btn").forEach((btn) => {
        const col = btn.getAttribute("data-filter-col");
        btn.classList.toggle("is-active", !!ctx.filters[col]);
    });
}

let openFilter = null; // { ctx, col } — at most one header-filter popover is open
let filterDraftSelected = null; // Set<string>, uncommitted until OK
let filterDraftSearch = "";

function closeColumnFilterPopover() {
    const popover = document.getElementById("colFilterPopover");
    if (popover) popover.remove();
    if (openFilter) {
        const btn = openFilter.ctx.root().querySelector(`.col-filter-btn[data-filter-col="${openFilter.col}"]`);
        if (btn) btn.setAttribute("aria-expanded", "false");
    }
    openFilter = null;
    filterDraftSelected = null;
    filterDraftSearch = "";
}

function visibleFilterOptions() {
    const options = columnOptions(openFilter.ctx, openFilter.col);
    const needle = filterDraftSearch.trim().toLowerCase();
    return needle ? options.filter((v) => (v === "" ? "(blank)" : v.toLowerCase()).includes(needle)) : options;
}

function renderColumnFilterPopover() {
    const popover = document.getElementById("colFilterPopover");
    if (!popover || !openFilter) return;

    const visible = visibleFilterOptions();
    const allVisibleSelected = visible.length > 0 && visible.every((v) => filterDraftSelected.has(v));

    const rows = visible
        .map((v) => {
            const checked = filterDraftSelected.has(v) ? "checked" : "";
            const label = v === "" ? "(Blank)" : v;
            return `<label class="col-filter__item"><input type="checkbox" data-value="${escapeHTML(
                v
            )}" ${checked}> ${escapeHTML(label)}</label>`;
        })
        .join("");

    const focusSearch = document.activeElement && document.activeElement.id === "colFilterSearchInput";

    popover.innerHTML = `
        <input type="text" class="col-filter__search" id="colFilterSearchInput" placeholder="Search…" value="${escapeHTML(
            filterDraftSearch
        )}">
        <label class="col-filter__item col-filter__selectall"><input type="checkbox" id="colFilterSelectAll" ${
            allVisibleSelected ? "checked" : ""
        }> (Select All)</label>
        <div class="col-filter__list">${rows || '<div class="col-filter__empty">No values</div>'}</div>
        <div class="col-filter__footer">
            <button type="button" class="btn btn-ghost" id="colFilterClearBtn">Clear</button>
            <button type="button" class="btn btn-primary" id="colFilterOkBtn">OK</button>
        </div>`;

    const searchInput = document.getElementById("colFilterSearchInput");
    if (focusSearch) {
        searchInput.focus();
        const pos = searchInput.value.length;
        searchInput.setSelectionRange(pos, pos);
    }
}

function openColumnFilterPopover(ctx, col, btn) {
    if (openFilter && openFilter.ctx === ctx && openFilter.col === col) {
        closeColumnFilterPopover();
        return;
    }
    closeColumnFilterPopover();

    openFilter = { ctx, col };
    filterDraftSearch = "";
    const options = columnOptions(ctx, col);
    filterDraftSelected = ctx.filters[col] ? new Set(ctx.filters[col]) : new Set(options);

    const popover = document.createElement("div");
    popover.id = "colFilterPopover";
    popover.className = "col-filter-popover";
    popover.setAttribute("role", "dialog");
    popover.setAttribute("aria-label", `Filter ${ctx.labels[col] || col}`);
    document.body.appendChild(popover);
    renderColumnFilterPopover();

    const rect = btn.getBoundingClientRect();
    popover.style.top = Math.min(rect.bottom + 6, window.innerHeight - popover.offsetHeight - 8) + "px";
    popover.style.left = Math.min(rect.left, window.innerWidth - popover.offsetWidth - 8) + "px";
    btn.setAttribute("aria-expanded", "true");
}

function applyColumnFilterDraft() {
    const { ctx, col } = openFilter;
    if (filterDraftSelected.size >= columnOptions(ctx, col).length) {
        delete ctx.filters[col];
    } else {
        ctx.filters[col] = new Set(filterDraftSelected);
    }
    closeColumnFilterPopover();
    updateColumnFilterButtonStates(ctx);
    ctx.reload();
}

function clearColumnFilter() {
    const { ctx, col } = openFilter;
    delete ctx.filters[col];
    closeColumnFilterPopover();
    updateColumnFilterButtonStates(ctx);
    ctx.reload();
}

document.addEventListener("input", (e) => {
    if (e.target.id === "colFilterSearchInput") {
        filterDraftSearch = e.target.value;
        renderColumnFilterPopover();
    }
});

document.addEventListener("change", (e) => {
    if (!openFilter) return;
    if (e.target.id === "colFilterSelectAll") {
        const visible = visibleFilterOptions();
        if (e.target.checked) visible.forEach((v) => filterDraftSelected.add(v));
        else visible.forEach((v) => filterDraftSelected.delete(v));
        renderColumnFilterPopover();
    } else if (e.target.matches(".col-filter__list input[type='checkbox']")) {
        const value = e.target.getAttribute("data-value");
        if (e.target.checked) filterDraftSelected.add(value);
        else filterDraftSelected.delete(value);
        renderColumnFilterPopover();
    }
});

document.addEventListener("click", (e) => {
    if (!openFilter) return;
    if (e.target.id === "colFilterOkBtn") applyColumnFilterDraft();
    else if (e.target.id === "colFilterClearBtn") clearColumnFilter();
});

// Wire a table's header filter buttons and its "Show/hide columns" picker.
const columnPickers = []; // [{ picker, button, popover }] — closed on outside click / Escape

function closeColumnPickers() {
    columnPickers.forEach(({ button, popover }) => {
        popover.hidden = true;
        button.setAttribute("aria-expanded", "false");
    });
}

function bindTableTools(ctx, { pickerId, buttonId, popoverId }) {
    loadHiddenColumns(ctx);
    const popover = document.getElementById(popoverId);
    const button = document.getElementById(buttonId);
    popover.querySelectorAll('input[type="checkbox"]').forEach((cb) => {
        cb.checked = !ctx.hidden.has(cb.dataset.col);
        cb.addEventListener("change", (e) => toggleColumn(ctx, e.target.dataset.col, e.target.checked));
    });
    applyColumnVisibility(ctx);

    ctx.root().querySelectorAll(".col-filter-btn").forEach((btn) => {
        btn.addEventListener("click", (e) => {
            e.stopPropagation();
            openColumnFilterPopover(ctx, btn.getAttribute("data-filter-col"), btn);
        });
    });

    button.addEventListener("click", (e) => {
        e.stopPropagation();
        closeColumnFilterPopover();
        const wasHidden = popover.hidden;
        closeColumnPickers();
        popover.hidden = !wasHidden;
        button.setAttribute("aria-expanded", String(!popover.hidden));
    });
    columnPickers.push({ picker: document.getElementById(pickerId), button, popover });
}

document.addEventListener("click", (e) => {
    if (openFilter && !e.target.closest(".col-filter-btn") && !e.target.closest(".col-filter-popover")) {
        closeColumnFilterPopover();
    }
    columnPickers.forEach(({ picker, button, popover }) => {
        if (!popover.hidden && picker && !picker.contains(e.target)) {
            popover.hidden = true;
            button.setAttribute("aria-expanded", "false");
        }
    });
});

document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
        closeColumnFilterPopover();
        closeColumnPickers();
    }
});

// The Segments (layer 3) table.
const SEGMENTS_TABLE = createTableContext({
    rootId: "viewSegments",
    storageKey: "sm-hidden-columns",
    columns: ["type", "site", "vlan_id", "epg_name", "segment", "dhcp", "cluster", "status"],
    labels: {
        type: "Type",
        site: "Site",
        vlan_id: "VLAN ID",
        epg_name: "EPG Name",
        segment: "Network Segment",
        dhcp: "DHCP",
        cluster: "Cluster",
        status: "Status",
    },
    valueOf(segment, col) {
        switch (col) {
            case "dhcp":
                return segment.dhcp ? "On" : "Off";
            case "status":
                return segmentStatusLabel(segment);
            case "cluster":
                return clusterLabel(segment);
            default:
                return segment[col];
        }
    },
    reload: () => loadSegments(true),
});

// ---- Inline SVG icons (kept in one place) ----------------------------------
const ICONS = {
    server:
        '<svg viewBox="0 0 24 24" class="icon icon-sm"><rect x="2" y="2" width="20" height="8" rx="2"/><rect x="2" y="14" width="20" height="8" rx="2"/><line x1="6" y1="6" x2="6.01" y2="6"/><line x1="6" y1="18" x2="6.01" y2="18"/></svg>',
    inbox:
        '<svg viewBox="0 0 24 24" class="icon"><polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/></svg>',
    alert:
        '<svg viewBox="0 0 24 24" class="icon"><path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>',
    check:
        '<svg viewBox="0 0 24 24" class="icon icon-sm toast__icon"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>',
    xCircle:
        '<svg viewBox="0 0 24 24" class="icon icon-sm toast__icon"><circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/></svg>',
    copy:
        '<svg viewBox="0 0 24 24" class="icon icon-sm copyable__icon" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
};

// ---- Copy to clipboard ------------------------------------------------------
const COPY_LABELS = {
    vlan_id: "VLAN ID",
    epg_name: "EPG name",
    segment: "Segment",
};

async function copyToClipboard(text) {
    if (navigator.clipboard && window.isSecureContext) {
        try {
            await navigator.clipboard.writeText(text);
            return true;
        } catch (e) {
            // fall through to legacy method
        }
    }
    try {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.focus();
        ta.select();
        const ok = document.execCommand("copy");
        document.body.removeChild(ta);
        return ok;
    } catch (e) {
        return false;
    }
}

async function handleCopyableActivate(cell) {
    const value = cell.getAttribute("data-copy");
    if (!value) return;
    const ok = await copyToClipboard(value);
    const label =
        COPY_LABELS[cell.getAttribute("data-col")] || cell.getAttribute("data-copy-label") || "Value";
    if (ok) showSuccess(`${label} copied to clipboard`);
    else showError("Copy failed. Please copy manually.");
}

// ---- Utilities -------------------------------------------------------------
function escapeHTML(value) {
    if (value === null || value === undefined) return "";
    return String(value)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
}

// ---- Toast notifications ---------------------------------------------------
function showToast(message, type) {
    const region = document.getElementById("toastRegion");
    if (!region) return;

    const toast = document.createElement("div");
    toast.className = "toast toast--" + (type === "error" ? "error" : "success");
    toast.setAttribute("role", type === "error" ? "alert" : "status");
    toast.innerHTML =
        (type === "error" ? ICONS.xCircle : ICONS.check) +
        '<div class="toast__body">' +
        escapeHTML(message) +
        "</div>";
    region.appendChild(toast);

    const remove = () => {
        toast.classList.add("leaving");
        toast.addEventListener("animationend", () => toast.remove(), { once: true });
        setTimeout(() => toast.remove(), 300);
    };
    setTimeout(remove, type === "error" ? 6000 : 4000);
}

function showError(message) {
    showToast(message, "error");
}

function showSuccess(message) {
    showToast(message, "success");
}

// ---- Connection status (tracked silently; gates auto-refresh) --------------
function updateConnectionStatus(online) {
    isOnline = online;
}

// ---- API helpers -----------------------------------------------------------
async function fetchAPI(endpoint, options = {}) {
    try {
        const response = await fetch(`/api${endpoint}`, {
            ...options,
            headers: { "Content-Type": "application/json", ...options.headers },
        });

        updateConnectionStatus(true);

        if (!response.ok) {
            const error = await response
                .json()
                .catch(() => ({ detail: "Unknown error" }));

            if (Array.isArray(error.detail)) {
                const messages = error.detail
                    .map((err) => err.msg || err.message || "Validation error")
                    .join("; ");
                throw new Error(messages);
            }
            throw new Error(error.detail || `HTTP ${response.status}`);
        }

        return await response.json();
    } catch (error) {
        if (
            error.message.includes("Failed to fetch") ||
            error.message.includes("NetworkError")
        ) {
            updateConnectionStatus(false);
            throw new Error("Connection lost. Please check your network.");
        }
        throw error;
    }
}

// ---- Export ----------------------------------------------------------------
function triggerDownload(blob, filename) {
    const url = window.URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.style.display = "none";
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    window.URL.revokeObjectURL(url);
    document.body.removeChild(a);
}

window.exportData = async function exportData(format) {
    try {
        let endpoint = "";
        let filename = "";

        if (format === "csv") {
            endpoint = "/export/segments/csv";
            filename = "segments.csv";
        } else if (format === "excel") {
            endpoint = "/export/segments/excel";
            filename = "segments.xlsx";
        }

        const params = new URLSearchParams();
        if (currentFilter === "available") params.append("status", "Available");
        else if (currentFilter === "allocated") params.append("status", "Allocated");
        if (currentSite) params.append("site", currentSite);

        const queryString = params.toString();
        const fullEndpoint = queryString ? `${endpoint}?${queryString}` : endpoint;

        const response = await fetch(`/api${fullEndpoint}`);
        if (response.ok) {
            triggerDownload(await response.blob(), filename);
            showSuccess(`${format.toUpperCase()} export completed`);
        } else {
            const error = await response.json().catch(() => ({}));
            showError(error.detail || "Export failed");
        }
    } catch (error) {
        showError("Export failed. Please try again.");
    }
};

// ---- Sites -----------------------------------------------------------------
async function loadSites() {
    try {
        const data = await fetchAPI("/sites");
        allSites = data.sites || [];

        ["siteFilter", "l2SiteFilter"].forEach((id) => {
            const select = document.getElementById(id);
            if (!select) return;
            const current = select.value;
            select.innerHTML = '<option value="">All sites</option>';
            allSites.forEach((site) => {
                const opt = document.createElement("option");
                opt.value = site;
                opt.textContent = site;
                select.appendChild(opt);
            });
            select.value = current;
        });
    } catch (error) {
        showError("Failed to load sites: " + error.message);
    }
}

// ---- Stats -----------------------------------------------------------------
function statSkeleton() {
    const cell = `
        <div class="type-count">
            <span class="skeleton" style="width:56px;height:12px"></span>
            <span class="skeleton" style="width:14px;height:14px"></span>
        </div>`;
    return `
        <div class="stat-card">
            <div class="stat-card__head">
                <span class="skeleton" style="width:90px;height:16px"></span>
                <span class="skeleton" style="width:72px;height:18px;border-radius:999px"></span>
            </div>
            <div class="type-counts">${cell.repeat(4)}</div>
        </div>`;
}

// Maps a segment type to its accent class, which sets --type-c in CSS
// (used by the table type badge and the site cards' type dots).
function typeClass(type) {
    return type ? "type-" + String(type).toLowerCase() : "";
}

// The site card's header badge: segments in use out of the site's total.
function renderUsedBadge(stat) {
    const allocated = Number(stat.allocated) || 0;
    const total = Number(stat.total_segments) || 0;
    const full = total > 0 && allocated >= total;
    return `<span class="panel__count stat-card__used ${full ? "is-full" : ""}" title="${allocated} of ${total} segments allocated">${allocated} / ${total} used</span>`;
}

// One site's allocated segments per type — plain counts, never "x of y": an
// Available segment has no type, so a type has no total of its own. Only types
// with at least one allocation are listed; /api/stats still returns every type.
function renderTypeCounts(stat) {
    const cells = (stat.by_type || [])
        .map((t) => ({ type: t.type, count: Number(t.allocated) || 0 }))
        .filter((t) => t.count > 0)
        .map(
            (t) => `
                <div class="type-count ${typeClass(t.type)}">
                    <span class="type-count__name"><span class="type-dot" aria-hidden="true"></span>${escapeHTML(t.type)}</span>
                    <span class="type-count__value">${t.count}</span>
                </div>`
        )
        .join("");
    if (!cells) return '<p class="type-counts__empty">No allocated segments</p>';
    return `<div class="type-counts" aria-label="Allocated segments per type">${cells}</div>`;
}

async function loadStats(showSkeleton = false) {
    const container = document.getElementById("statsGrid");
    if (showSkeleton && container) {
        container.setAttribute("aria-busy", "true");
        container.innerHTML = statSkeleton().repeat(3);
    }

    try {
        const stats = await fetchAPI("/stats");
        if (!container) return;
        container.removeAttribute("aria-busy");

        if (!stats || stats.length === 0) {
            container.innerHTML =
                '<div class="stat-card"><div class="stat-card__site">No sites configured</div></div>';
            return;
        }

        container.innerHTML = stats
            .map((stat) => {
                return `
                <article class="stat-card">
                    <div class="stat-card__head">
                        <div class="stat-card__site">${ICONS.server}<span>${escapeHTML(
                    stat.site
                )}</span></div>
                        ${renderUsedBadge(stat)}
                    </div>
                    ${renderTypeCounts(stat)}
                </article>`;
            })
            .join("");
    } catch (error) {
        if (container) {
            container.removeAttribute("aria-busy");
            if (showSkeleton) {
                container.innerHTML =
                    '<div class="stat-card"><div class="stat-card__site">Failed to load statistics</div></div>';
            }
        }
    }
}

// ---- Segments --------------------------------------------------------------
function rowSkeleton() {
    const cell = (col, w) =>
        `<td data-col="${col}"><span class="skeleton" style="width:${w}"></span></td>`;
    return (
        "<tr>" +
        cell("type", "70px") +
        cell("site", "60px") +
        cell("vlan_id", "50px") +
        cell("epg_name", "70%") +
        cell("segment", "120px") +
        cell("dhcp", "36px") +
        cell("cluster", "80px") +
        cell("status", "80px") +
        "</tr>"
    );
}

function emptyState(icon, title, desc, colspan = 8) {
    return `
        <tr>
            <td colspan="${colspan}" class="state-cell">
                <div class="state">
                    ${icon}
                    <span class="state__title">${escapeHTML(title)}</span>
                    <span class="state__desc">${escapeHTML(desc)}</span>
                </div>
            </td>
        </tr>`;
}

function formatSegmentCount(n) {
    n = Number(n) || 0;
    return n + (n === 1 ? " segment" : " segments");
}

function updateSegmentCount(n) {
    const el = document.getElementById("segmentCount");
    if (el) el.textContent = formatSegmentCount(n);
}

// ---- Column sorting ----------------------------------------------------------
let sortColumn = null;
let sortDirection = "asc";

function segmentStatusLabel(segment) {
    return segment.status || "Available";
}

function compareSegments(a, b, column, direction) {
    let av, bv;
    switch (column) {
        case "vlan_id":
            av = Number(a.vlan_id) || 0;
            bv = Number(b.vlan_id) || 0;
            break;
        case "dhcp":
            av = a.dhcp ? 1 : 0;
            bv = b.dhcp ? 1 : 0;
            break;
        case "cluster":
            av = clusterLabel(a).toLowerCase();
            bv = clusterLabel(b).toLowerCase();
            break;
        case "status":
            av = segmentStatusLabel(a).toLowerCase();
            bv = segmentStatusLabel(b).toLowerCase();
            break;
        default:
            av = String(a[column] ?? "").toLowerCase();
            bv = String(b[column] ?? "").toLowerCase();
    }
    const cmp = typeof av === "number" ? av - bv : av < bv ? -1 : av > bv ? 1 : 0;
    return direction === "desc" ? -cmp : cmp;
}

function sortSegments(segments) {
    if (!sortColumn) return segments;
    return segments.slice().sort((a, b) => compareSegments(a, b, sortColumn, sortDirection));
}

function updateSortHeaders() {
    document.querySelectorAll("th[data-sort]").forEach((th) => {
        const col = th.getAttribute("data-sort");
        th.classList.remove("sort-active", "sort-desc");
        th.removeAttribute("aria-sort");
        if (col === sortColumn) {
            th.classList.add("sort-active");
            if (sortDirection === "desc") th.classList.add("sort-desc");
            th.setAttribute("aria-sort", sortDirection === "desc" ? "descending" : "ascending");
        }
    });
}

// fresh=true asks the server to bypass its segments cache (Refresh button).
// Returns true on success, false if the load failed.
async function loadSegments(showSkeleton = false, fresh = false) {
    const container = document.getElementById("segmentsList");
    if (showSkeleton && container) {
        container.innerHTML = rowSkeleton().repeat(8);
        applyColumnVisibility(SEGMENTS_TABLE);
    }

    try {
        const params = new URLSearchParams();
        if (currentFilter === "available") params.append("status", "Available");
        else if (currentFilter === "allocated") params.append("status", "Allocated");
        if (currentSite) params.append("site", currentSite);
        if (fresh) params.append("fresh", "true");

        const queryString = params.toString();
        const endpoint = "/segments" + (queryString ? "?" + queryString : "");

        let segments = await fetchAPI(endpoint);
        if (!container) return;

        const needle = currentSearchQuery.trim().toLowerCase();
        if (needle) {
            segments = segments.filter((s) => quickSearchMatches(s, needle));
        }

        SEGMENTS_TABLE.baseRows = segments;

        const columnFiltered = hasColumnFilters(SEGMENTS_TABLE);
        if (columnFiltered) {
            segments = segments.filter((s) => rowPassesColumnFilters(SEGMENTS_TABLE, s));
        }
        segments = sortSegments(segments);

        const isFiltering = needle.length > 0 || columnFiltered;

        if (!segments || segments.length === 0) {
            updateSegmentCount(0);
            container.innerHTML = emptyState(
                ICONS.inbox,
                isFiltering ? "No matches found" : "No segments",
                isFiltering
                    ? "Try a different search term or filter, or clear the current filters."
                    : "No segments match the current filters."
            );
            return true;
        }

        updateSegmentCount(segments.length);

        container.innerHTML = segments
            .map((segment) => {
                const statusLabel = segmentStatusLabel(segment);
                const statusClass = statusLabel.toLowerCase();
                const dhcp = segment.dhcp;
                return `
                <tr>
                    <td data-col="type">${
                        segment.type
                            ? `<span class="badge-type ${typeClass(segment.type)}">${escapeHTML(segment.type)}</span>`
                            : '<span class="cell-muted">—</span>'
                    }</td>
                    <td data-col="site"><span class="site-chip">${escapeHTML(segment.site)}</span></td>
                    <td data-col="vlan_id" class="cell-strong copyable" tabindex="0" data-copy="${escapeHTML(segment.vlan_id)}">${escapeHTML(segment.vlan_id)}${ICONS.copy}</td>
                    <td data-col="epg_name" class="col-epg cell-mono copyable" tabindex="0" data-copy="${escapeHTML(segment.epg_name)}">${escapeHTML(segment.epg_name)}${ICONS.copy}</td>
                    <td data-col="segment" class="cell-mono copyable" tabindex="0" data-copy="${escapeHTML(segment.segment)}">${escapeHTML(segment.segment)}${ICONS.copy}</td>
                    <td data-col="dhcp"><span class="badge-soft ${
                        dhcp ? "dhcp-on" : ""
                    }">${dhcp ? "On" : "Off"}</span></td>
                    <td data-col="cluster">${
                        clusterLabel(segment)
                            ? escapeHTML(clusterLabel(segment))
                            : '<span class="cell-muted">—</span>'
                    }</td>
                    <td data-col="status"><span class="badge ${statusClass}">${statusLabel}</span></td>
                </tr>`;
            })
            .join("");
        applyColumnVisibility(SEGMENTS_TABLE);
        return true;
    } catch (error) {
        if (container) {
            updateSegmentCount(0);
            container.innerHTML = emptyState(
                ICONS.alert,
                "Failed to load segments",
                error.message || "Please refresh the page to try again."
            );
        }
        return false;
    }
}

// ---- Layer 2 view ------------------------------------------------------------
// The API serves one entry per STORAGE ARRAY, with its networks (VLAN -> /16)
// and the clusters attached to it (each with its own VLAN -> /24 pairs). The
// table shows one row per (array, cluster) — an array with no clusters is one
// Available row — and the Vendor, Site and Storage Name cells span all of an
// array's rows. Pair lists render as one aligned VLAN -> subnet grid, sized for
// the widest case so every grid in the table lines up. Nothing here assumes 4.
const L2_COLSPAN = 7;
let l2Status = "";
let l2Owner = "";
let l2Site = "";
let l2SearchQuery = "";

const LAYER2_TABLE = createTableContext({
    rootId: "viewLayer2",
    storageKey: "sm-l2-hidden-columns",
    columns: ["vendor", "site", "cluster", "segments", "storage", "owner", "status"],
    labels: {
        vendor: "Vendor",
        site: "Site",
        cluster: "Cluster",
        segments: "Segments (VLAN)",
        storage: "Storage Name",
        owner: "Owner",
        status: "Status",
    },
    valueOf(row, col) {
        switch (col) {
            case "vendor":
                return row.array.vendor;
            case "site":
                return row.array.site;
            case "cluster":
                return row.cluster ? row.cluster.cluster_name : "";
            case "segments": // filter by VLAN: a row matches if it carries any selected VLAN
                return (row.cluster ? row.cluster.segments : []).map((p) => p.vlan_id);
            case "storage":
                return row.array.storage_name;
            case "owner":
                return row.cluster ? row.cluster.owner : "";
            case "status":
                return l2RowStatus(row);
            default:
                return "";
        }
    },
    reload: () => loadLayer2(true),
});

function l2RowStatus(row) {
    return row.cluster ? "Allocated" : "Available";
}

function l2Rows(arrays) {
    return arrays.flatMap((array) =>
        array.clusters && array.clusters.length
            ? array.clusters.map((cluster) => ({ array, cluster }))
            : [{ array, cluster: null }]
    );
}

function l2SearchMatches(row, needle) {
    const { array, cluster } = row;
    const hay = [
        array.vendor,
        array.site,
        array.storage_name,
        ...(array.networks || []).flatMap((p) => [p.vlan_id, p.segment]),
    ];
    if (cluster) {
        hay.push(cluster.cluster_name, cluster.owner, ...(cluster.segments || []).flatMap((p) => [p.vlan_id, p.segment]));
    }
    return hay.some((v) => String(v ?? "").toLowerCase().includes(needle));
}

function l2RowSkeleton() {
    const cell = (col, w) => `<td data-col="${col}"><span class="skeleton" style="width:${w}"></span></td>`;
    return (
        "<tr>" +
        cell("vendor", "70px") +
        cell("site", "60px") +
        cell("cluster", "90px") +
        cell("segments", "200px") +
        cell("storage", "110px") +
        cell("owner", "60px") +
        cell("status", "80px") +
        "</tr>"
    );
}

function updateLayer2Count(arrays, clusters) {
    const el = document.getElementById("l2Count");
    if (!el) return;
    const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
    el.textContent = `${plural(arrays, "array")} · ${plural(clusters, "cluster")}`;
}

// A VLAN -> subnet grid. Each half is its own copy target.
function renderLayer2Pairs(pairs, { subnetLabel = "Segment", extraClass = "" } = {}) {
    if (!pairs || pairs.length === 0) return '<span class="cell-muted">—</span>';
    const rows = pairs
        .map(
            (p) => `<div class="l2-pair">
                <span class="l2-vlan" tabindex="0" role="button" title="Copy VLAN ID" data-copy="${escapeHTML(p.vlan_id)}" data-copy-label="VLAN ID">${escapeHTML(p.vlan_id)}</span><span class="l2-cidr" tabindex="0" role="button" title="Copy ${escapeHTML(subnetLabel.toLowerCase())}" data-copy="${escapeHTML(p.segment)}" data-copy-label="${escapeHTML(subnetLabel)}">${escapeHTML(p.segment)}</span>
            </div>`
        )
        .join("");
    return `<div class="l2-pairs ${extraClass}">${rows}</div>`;
}

function renderStorageCell(array) {
    const attached = (array.clusters || []).length;
    const capacity =
        array.capacity !== undefined
            ? `<span class="l2-capacity">${attached} attached · ${escapeHTML(array.free)} free</span>`
            : "";
    return `<div class="l2-storage">
            <span class="storage-name">${escapeHTML(array.storage_name)}</span>
            ${capacity}
            ${renderLayer2Pairs(array.networks, { subnetLabel: "Network", extraClass: "l2-pairs--networks" })}
        </div>`;
}

function ownerClass(owner) {
    return "owner-" + String(owner || "").toLowerCase().replace(/[^a-z0-9]+/g, "-");
}

// Returns true on success, false if the load failed.
async function loadLayer2(showSkeleton = false) {
    const container = document.getElementById("l2List");
    if (!container) return false;
    if (showSkeleton) {
        container.innerHTML = l2RowSkeleton().repeat(6);
        applyColumnVisibility(LAYER2_TABLE);
    }

    try {
        const qs = l2Site ? "?" + new URLSearchParams({ site: l2Site }).toString() : "";
        const arrays = await fetchAPI("/layer2-segments" + qs);

        // Toolbar filters apply to ROWS: a row is one attached cluster, or an
        // array with none (Available).
        const needle = l2SearchQuery.trim().toLowerCase();
        let rows = l2Rows(arrays).filter(
            (r) =>
                (!l2Status || l2RowStatus(r) === l2Status) &&
                (!l2Owner || (r.cluster && r.cluster.owner === l2Owner)) &&
                (!needle || l2SearchMatches(r, needle))
        );
        LAYER2_TABLE.baseRows = rows;
        const columnFiltered = hasColumnFilters(LAYER2_TABLE);
        if (columnFiltered) rows = rows.filter((r) => rowPassesColumnFilters(LAYER2_TABLE, r));

        const shownArrays = new Set(rows.map((r) => r.array.storage_name)).size;
        updateLayer2Count(shownArrays, rows.filter((r) => r.cluster).length);

        if (rows.length === 0) {
            const filtering = needle || l2Status || l2Owner || l2Site || columnFiltered;
            container.innerHTML = emptyState(
                ICONS.inbox,
                filtering ? "No matches found" : "No storage arrays",
                filtering
                    ? "Try a different search term or filter, or clear the current filters."
                    : "Storage arrays created through the API appear here.",
                L2_COLSPAN
            );
            return true;
        }

        // Group consecutive rows of the same array, so its shared cells can span them.
        const groups = [];
        rows.forEach((r) => {
            const last = groups[groups.length - 1];
            if (last && last.array === r.array) last.rows.push(r);
            else groups.push({ array: r.array, rows: [r] });
        });

        container.innerHTML = groups
            .map(({ array, rows: groupRows }) => {
                const span = groupRows.length;
                return groupRows
                    .map((r, i) => {
                        const status = l2RowStatus(r);
                        const shared = (col, html, cls = "") =>
                            i === 0
                                ? `<td data-col="${col}" rowspan="${span}" class="l2-span ${cls}">${html}</td>`
                                : "";
                        return `
                <tr class="${i === 0 ? "l2-group-start" : ""}">
                    ${shared("vendor", `<span class="badge-soft">${escapeHTML(array.vendor)}</span>`)}
                    ${shared("site", `<span class="site-chip">${escapeHTML(array.site)}</span>`)}
                    <td data-col="cluster">${
                        r.cluster ? escapeHTML(r.cluster.cluster_name) : '<span class="cell-muted">—</span>'
                    }</td>
                    <td data-col="segments" class="col-l2">${renderLayer2Pairs(r.cluster ? r.cluster.segments : [])}</td>
                    ${shared("storage", renderStorageCell(array), "col-l2")}
                    <td data-col="owner">${
                        r.cluster && r.cluster.owner
                            ? `<span class="badge-type ${ownerClass(r.cluster.owner)}">${escapeHTML(r.cluster.owner)}</span>`
                            : '<span class="cell-muted">—</span>'
                    }</td>
                    <td data-col="status"><span class="badge ${status.toLowerCase()}">${escapeHTML(status)}</span></td>
                </tr>`;
                    })
                    .join("");
            })
            .join("");
        applyColumnVisibility(LAYER2_TABLE);
        return true;
    } catch (error) {
        updateLayer2Count(0, 0);
        container.innerHTML = emptyState(
            ICONS.alert,
            "Failed to load layer 2 segments",
            error.message || "Please refresh the page to try again.",
            L2_COLSPAN
        );
        return false;
    }
}

async function exportLayer2() {
    try {
        const params = new URLSearchParams();
        if (l2Status) params.append("status", l2Status);
        if (l2Owner) params.append("owner", l2Owner);
        if (l2Site) params.append("site", l2Site);
        const qs = params.toString();
        const response = await fetch("/api/export/layer2-segments/csv" + (qs ? "?" + qs : ""));
        if (response.ok) {
            triggerDownload(await response.blob(), "layer2_segments.csv");
            showSuccess("CSV export completed");
        } else {
            const error = await response.json().catch(() => ({}));
            showError(error.detail || "Export failed");
        }
    } catch (error) {
        showError("Export failed. Please try again.");
    }
}

// Wire a .segmented tablist whose buttons carry data-value; onChange(value).
function bindSegmentedFilter(id, onChange) {
    const group = document.getElementById(id);
    if (!group) return;
    group.querySelectorAll(".segmented__tab").forEach((tab) => {
        tab.addEventListener("click", () => {
            group.querySelectorAll(".segmented__tab").forEach((t) => {
                t.classList.toggle("active", t === tab);
                t.setAttribute("aria-selected", String(t === tab));
            });
            onChange(tab.getAttribute("data-value") || "");
        });
    });
}

function initLayer2View() {
    bindTableTools(LAYER2_TABLE, { pickerId: "l2ColumnsPicker", buttonId: "l2ColumnsBtn", popoverId: "l2ColumnsPopover" });
    bindSegmentedFilter("l2StatusTabs", (v) => {
        l2Status = v;
        loadLayer2(true);
    });
    bindSegmentedFilter("l2OwnerTabs", (v) => {
        l2Owner = v;
        loadLayer2(true);
    });
    document.getElementById("l2SiteFilter").addEventListener("change", (e) => {
        l2Site = e.target.value;
        loadLayer2(true);
    });

    const input = document.getElementById("l2SearchInput");
    const clear = document.getElementById("l2ClearSearch");
    let timeout;
    input.addEventListener("input", (e) => {
        clear.classList.toggle("visible", e.target.value.trim().length > 0);
        clearTimeout(timeout);
        timeout = setTimeout(() => {
            l2SearchQuery = e.target.value;
            loadLayer2(false);
        }, 300);
    });
    clear.addEventListener("click", () => {
        input.value = "";
        l2SearchQuery = "";
        clear.classList.remove("visible");
        input.focus();
        loadLayer2(false);
    });

    document.getElementById("l2ExportBtn").addEventListener("click", exportLayer2);

    // VLAN and subnet copy separately — each half is its own target.
    const list = document.getElementById("l2List");
    list.addEventListener("click", (e) => {
        const target = e.target.closest("[data-copy]");
        if (target) handleCopyableActivate(target);
    });
    list.addEventListener("keydown", (e) => {
        if (e.key !== "Enter" && e.key !== " ") return;
        const target = e.target.closest("[data-copy]");
        if (!target) return;
        e.preventDefault();
        handleCopyableActivate(target);
    });
}

// ---- Views (header tabs) ------------------------------------------------------
// Each view has its own URL path; the server returns this same page for each.
const VIEWS = { segments: "viewSegments", layer2: "viewLayer2" };
const VIEW_PATHS = { segments: "/", layer2: "/layer2" };
let currentView = "segments";

function viewFromPath() {
    const path = location.pathname.replace(/\/+$/, "") || "/";
    return Object.keys(VIEW_PATHS).find((v) => VIEW_PATHS[v] === path) || "segments";
}

// push=true records a history entry (a tab click), so Back returns to the
// previous view; false only aligns the URL (first load, Back/Forward).
function setView(view, { load = true, push = false } = {}) {
    if (!VIEWS[view]) view = "segments";
    currentView = view;
    Object.entries(VIEWS).forEach(([name, id]) => {
        document.getElementById(id).hidden = name !== view;
    });
    document.querySelectorAll(".view-tab").forEach((tab) => {
        const active = tab.getAttribute("data-view") === view;
        tab.classList.toggle("active", active);
        tab.setAttribute("aria-selected", String(active));
    });
    const path = VIEW_PATHS[view];
    if (location.pathname !== path) {
        history[push ? "pushState" : "replaceState"](null, "", path + location.search);
    }
    if (!load) return;
    if (view === "layer2") loadLayer2(true);
    else {
        loadStats(false);
        loadSegments(false);
    }
}

// ---- Init ------------------------------------------------------------------
document.addEventListener("DOMContentLoaded", function () {
    // Views: header tabs switch between the segments and layer 2 views; the
    // active one is the URL path (/ or /layer2), so it survives a reload.
    initLayer2View();
    document.querySelectorAll(".view-tab").forEach((tab) => {
        tab.addEventListener("click", () => setView(tab.getAttribute("data-view"), { push: true }));
    });
    window.addEventListener("popstate", () => setView(viewFromPath()));
    setView(viewFromPath(), { load: false });

    // Sortable column headers
    document.querySelectorAll("th[data-sort]").forEach((th) => {
        const activateSort = () => {
            const col = th.getAttribute("data-sort");
            if (sortColumn === col) {
                sortDirection = sortDirection === "asc" ? "desc" : "asc";
            } else {
                sortColumn = col;
                sortDirection = "asc";
            }
            updateSortHeaders();
            loadSegments(false);
        };
        th.addEventListener("click", (e) => {
            if (e.target.closest(".col-filter-btn")) return;
            activateSort();
        });
        th.addEventListener("keydown", (e) => {
            if (e.target.closest(".col-filter-btn")) return;
            if (e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                activateSort();
            }
        });
    });

    // Per-column header filters (Excel-style) + "Show/hide columns" picker
    bindTableTools(SEGMENTS_TABLE, { pickerId: "columnsPicker", buttonId: "columnsBtn", popoverId: "columnsPopover" });

    // Status tabs
    document.querySelectorAll("#statusTabs .segmented__tab").forEach((tab) => {
        tab.addEventListener("click", (e) => {
            currentFilter = e.currentTarget.getAttribute("data-filter");
            document.querySelectorAll("#statusTabs .segmented__tab").forEach((t) => {
                t.classList.remove("active");
                t.setAttribute("aria-selected", "false");
            });
            e.currentTarget.classList.add("active");
            e.currentTarget.setAttribute("aria-selected", "true");
            loadSegments(true);
        });
    });

    // Site filter
    document.getElementById("siteFilter").addEventListener("change", (e) => {
        currentSite = e.target.value;
        loadSegments(true);
    });

    // Search
    const searchInput = document.getElementById("searchInput");
    const clearSearch = document.getElementById("clearSearch");
    let searchTimeout;

    searchInput.addEventListener("input", (e) => {
        const query = e.target.value;
        clearSearch.classList.toggle("visible", query.trim().length > 0);

        clearTimeout(searchTimeout);
        searchTimeout = setTimeout(() => {
            currentSearchQuery = query;
            loadSegments(true);
        }, 300);
    });

    searchInput.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
            e.preventDefault();
            clearTimeout(searchTimeout);
            currentSearchQuery = e.target.value;
            loadSegments(true);
        }
    });

    clearSearch.addEventListener("click", () => {
        searchInput.value = "";
        currentSearchQuery = "";
        clearSearch.classList.remove("visible");
        searchInput.focus();
        loadSegments(true);
    });

    // Click-to-copy (VLAN ID, EPG name, network segment cells)
    const segmentsList = document.getElementById("segmentsList");
    segmentsList.addEventListener("click", (e) => {
        const cell = e.target.closest(".copyable");
        if (cell) handleCopyableActivate(cell);
    });
    segmentsList.addEventListener("keydown", (e) => {
        if (e.key !== "Enter" && e.key !== " ") return;
        const cell = e.target.closest(".copyable");
        if (!cell) return;
        e.preventDefault();
        handleCopyableActivate(cell);
    });

    // Manual refresh: re-read everything straight from the database
    const refreshBtn = document.getElementById("refreshBtn");
    refreshBtn.addEventListener("click", async () => {
        if (refreshBtn.disabled) return;
        refreshBtn.disabled = true;
        refreshBtn.classList.add("is-loading");
        try {
            let ok;
            if (currentView === "layer2") {
                // Layer 2 reads are never cached server-side.
                ok = await loadLayer2(false);
            } else {
                // Segments first: its fresh=true drops the server cache that stats reads too.
                ok = await loadSegments(false, true);
                await loadStats(false);
            }
            if (ok) showSuccess("Data refreshed from the database");
            else showError("Refresh failed");
        } finally {
            refreshBtn.disabled = false;
            refreshBtn.classList.remove("is-loading");
        }
    });

    // First load
    (async function init() {
        await loadSites();
        await Promise.all([
            loadStats(true),
            loadSegments(true),
            currentView === "layer2" ? loadLayer2(true) : null,
        ]);
    })().catch(() => {
        showError("Failed to load initial data. Please refresh the page.");
    });

    // Auto-refresh (silent, no skeleton)
    setInterval(() => {
        if (!isOnline) return;
        if (currentView === "layer2") {
            loadLayer2(false);
        } else {
            loadStats(false);
            loadSegments(false);
        }
    }, 30000);

    // Connection heartbeat
    setInterval(async () => {
        try {
            await fetchAPI("/health");
            updateConnectionStatus(true);
        } catch {
            updateConnectionStatus(false);
        }
    }, 10000);
});
