import { t } from "./i18n.js";

async function request(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const text = await response.text();
  const payload = text ? JSON.parse(text) : {};
  if (!response.ok) {
    const detail = payload.detail || payload.error || response.statusText;
    throw new Error(typeof detail === "string" ? detail : t("请求失败"));
  }
  return payload;
}

export const api = {
  sites: () => request("/api/sites"),
  connectors: (site) => request(`/api/connectors?site=${site}`),
  files: (site, statuses, connectorId, q, dateFrom, dateTo, page, pageSize, identifyStatus) => {
    const params = new URLSearchParams({
      site,
      page: String(page || 1),
      page_size: String(pageSize || 20),
    });
    const selected = statuses || [];
    if (selected.length === 0) params.append("statuses", "");
    for (const status of selected) params.append("statuses", status);
    if (identifyStatus) params.set("identify_statuses", identifyStatus);
    if (connectorId) params.set("connector_id", connectorId);
    if (q) params.set("q", q);
    if (dateFrom) params.set("date_from", dateFrom);
    if (dateTo) params.set("date_to", dateTo);
    return request(`/api/files?${params}`);
  },
  refreshFiles: () => request("/api/files/refresh", { method: "POST" }),
  reidentify: (site, connectorId) =>
    request(`/api/files/reidentify?site=${site}`, {
      method: "POST",
      body: JSON.stringify({ connector_id: connectorId || null }),
    }),
  reidentifyStatus: () => request("/api/files/reidentify"),
  fileHistory: (id) => request(`/api/files/${id}/history`),
  reconcile: (site, connectorId, query, dateFrom, dateTo, supplierPage, supplierPageSize, odooPage, odooPageSize) => {
    const params = new URLSearchParams({
      site,
      supplier_page: String(supplierPage || 1),
      supplier_page_size: String(supplierPageSize || 20),
      odoo_page: String(odooPage || 1),
      odoo_page_size: String(odooPageSize || 20),
    });
    if (connectorId) params.set("connector_id", connectorId);
    if (query) params.set("query", query);
    if (dateFrom) params.set("date_from", dateFrom);
    if (dateTo) params.set("date_to", dateTo);
    return request(`/api/reconcile?${params}`);
  },
  reconcileExport: async (site, connectorId, query, dateFrom, dateTo) => {
    const params = new URLSearchParams({ site });
    if (connectorId) params.set("connector_id", connectorId);
    if (query) params.set("query", query);
    if (dateFrom) params.set("date_from", dateFrom);
    if (dateTo) params.set("date_to", dateTo);
    const response = await fetch(`/api/reconcile/export?${params}`);
    if (!response.ok) {
      let detail = response.statusText;
      try {
        const payload = await response.json();
        detail = payload.detail || payload.error || detail;
      } catch (exc) {
        // Keep the HTTP status text when the body is not JSON.
      }
      throw new Error(typeof detail === "string" ? detail : t("导出失败"));
    }
    const blob = await response.blob();
    const disposition = response.headers.get("Content-Disposition") || "";
    const matched = disposition.match(/filename\*=UTF-8''([^;]+)/i);
    let filename = `reconcile-${site}.xlsx`;
    if (matched) {
      try {
        filename = decodeURIComponent(matched[1].trim().replace(/^"|"$/g, ""));
      } catch (exc) {
        // Keep the fallback filename when the header cannot be decoded.
      }
    }
    return { blob, filename };
  },
  rebind: (id, pickingName) =>
    request(`/api/files/${id}/rebind`, {
      method: "POST",
      body: JSON.stringify({ picking_name: pickingName }),
    }),
  sync: (site, connectorId) =>
    request(`/api/sync?site=${site}`, {
      method: "POST",
      body: JSON.stringify({ connector_id: connectorId || null }),
    }),
  activeSync: (site) => request(`/api/sync/active?site=${site}`),
  history: (site, runsPage, runsPageSize, logsPage, logsPageSize) => {
    const params = new URLSearchParams({
      site,
      runs_page: String(runsPage || 1),
      runs_page_size: String(runsPageSize || 20),
      logs_page: String(logsPage || 1),
      logs_page_size: String(logsPageSize || 20),
    });
    return request(`/api/history?${params}`);
  },
  settings: (site) => request(`/api/settings?site=${site}`),
  saveSettings: (site, body) =>
    request(`/api/settings?site=${site}`, { method: "PUT", body: JSON.stringify(body) }),
  saveSecret: (id, body) =>
    request(`/api/secrets/${encodeURIComponent(id)}`, { method: "PUT", body: JSON.stringify(body) }),
};
