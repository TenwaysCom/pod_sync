<script setup>
import { computed, onMounted, reactive, ref, watch } from "vue";
import { api } from "./api.js";
import Pager from "./Pager.vue";
import { locale, localeOptions, setLocale, t } from "./i18n.js";
import enConfig from "tdesign-vue-next/es/locale/en_US.mjs";
import zhConfig from "tdesign-vue-next/es/locale/zh_CN.mjs";

const tabTextKeys = {
  connectors: "连接器",
  files: "同步文件",
  reconcile: "对账",
  rules: "识别规则",
  history: "同步记录",
  settings: "系统设置",
};
const tabs = computed(() =>
  Object.entries(tabTextKeys).map(([id, label]) => ({ id, label: t(label) })),
);
const tab = ref("connectors");
const site = ref("eu");
const error = ref("");
const notice = ref("");
const connectors = ref([]);
const selectedId = ref("");
const files = ref([]);
const fileTotal = ref(0);
const filePage = ref(1);
const filePageSize = ref(20);
const supplierPage = ref(1);
const supplierPageSize = ref(20);
const odooPage = ref(1);
const odooPageSize = ref(20);
const runPage = ref(1);
const runPageSize = ref(20);
const logPage = ref(1);
const logPageSize = ref(20);
const pushStatusIds = ["pending", "needs_review", "failed", "pushed"];
const PUSH_STATUS_TEXT = {
  pushed: "已推送",
  pending: "待推送",
  needs_review: "需人工处理",
  failed: "推送失败",
};
const IDENTIFY_STATUS_TEXT = {
  ready: "已提取单号",
  needs_review: "单号待确认",
  pending: "待识别",
};
const KEY_TYPE_TEXT = {
  tracking_number: "运单号",
  picking_name: "出库单号",
};
const PUSH_REASON_TEXT = {
  multiple_tracking_matches: "同一运单号在 Odoo 命中多条跟踪记录，系统不会自动选择",
  multiple_picking_matches: "同一单号在 Odoo 命中多张出库单，系统不会自动选择",
  multiple_tracking_records: "该出库单在 Odoo 下有多条跟踪记录，系统不会自动选择",
  cross_source_conflict: "不同来源对同一单号存在冲突，需要人工确认",
  missing_required: "缺少可回填的单号信息，需要人工确认",
  needs_review: "Odoo 返回需要人工确认，系统不会自动写入",
  not_found: "Odoo 暂时找不到对应单据，稍后自动重试",
  tracking_not_found: "Odoo 暂时找不到对应单据，稍后自动重试",
  picking_not_found: "Odoo 暂时找不到对应单据，稍后自动重试",
  tracking_create_not_allowed: "Odoo 没有可写入的跟踪记录，且该承运商不允许新建",
  missing_local_file: "本地 POD 文件缺失，无法推送",
  failed: "推送请求失败，稍后自动重试",
  lease_expired: "上次处理中断，等待重新排队",
  live_check_required: "需要实时查询 Odoo 确认，等待后续处理",
  tracking_write_required: "待写入 Odoo 跟踪记录",
  tracking_create_required: "待新建 Odoo 跟踪记录",
  cache_exact_complete: "Odoo 缓存显示已完整写入",
  exact_url_already_present: "Odoo 中已存在相同 POD 链接",
  pending_remote_lookup: "等待远程查询 Odoo 匹配",
  ready_create_tracking: "待新建 Odoo 跟踪记录",
  created_tracking: "已在 Odoo 新建跟踪记录",
  pushed_tracking: "已写入 Odoo 跟踪记录",
  skipped_same: "内容已一致，无需写入",
  dry_run_tracking: "演练模式，未实际写入",
};
const STATUS_TEXT = {
  never: "尚未同步",
  running: "同步中",
  ok: "成功",
  partial: "部分完成",
  failed: "失败",
  skipped: "已跳过",
  pushed: "已推送",
  pending: "待推送",
  needs_review: "需人工处理",
  ready: "已提取单号",
  ret: "退回",
  other: "其他出库",
  out: "普通出库",
  tracking: "运单号",
};

function listSeparator() {
  return locale.value === "en" ? ", " : "、";
}
const DEFAULT_PUSH_STATUSES = ["pending", "needs_review", "failed"];
const pushStatuses = ref([...DEFAULT_PUSH_STATUSES]);
const identifyStatus = ref("");
const fileQuery = ref("");
const fileConnector = ref("");
const fileDateRange = ref([]);
const dateFrom = computed(() => fileDateRange.value?.[0] || "");
const dateTo = computed(() => fileDateRange.value?.[1] || "");
const statusCounts = ref({ total: 0, push: {}, identify: {} });
const reconcileConnector = ref("");
const reconcileQuery = ref("");
const reconcileDateRange = ref([]);
const reconcileDateFrom = computed(() => reconcileDateRange.value?.[0] || "");
const reconcileDateTo = computed(() => reconcileDateRange.value?.[1] || "");
const fileEvents = ref(null);
const fileHistoryOpen = ref(false);
const reconcileReport = ref(null);
const exportingReconcile = ref(false);
const history = ref({ sync_runs: [], push_logs: [], sync_total: 0, push_total: 0 });
const settings = reactive({ sync_hour: 3, sync_minute: 0, batch_size: 100, retry_interval_hours: 24, odoo_target: "test" });
const odooTargets = ref([]);
const secrets = ref([]);
const secretOpen = ref(false);
const secretItem = ref(null);
const secretDraft = ref({ fields: {}, environments: {} });
const engineUpdated = ref(false);
const busy = ref(false);
const pageLoading = ref(false);
const identifying = ref(false);
const identifyState = ref({ running: false, processed: 0, total: 0, updated: 0, message: "", site_code: "", connector_id: null });
const syncRun = ref(null);
const syncing = computed(() => Boolean(syncRun.value));
const syncDialogOpen = ref(false);
const pendingSync = ref(null);
const syncStarting = ref(false);
const pickingDrafts = reactive({});
const odooEnv = computed(() => odooTargets.value.find((item) => item.id === settings.odoo_target) || null);
const odooEnvLabel = computed(() => (settings.odoo_target ? envLabel(settings.odoo_target) : t("未选择")));
const isProduction = computed(() => settings.odoo_target === "production");
const actionsBusy = computed(() => busy.value || identifying.value || syncing.value || syncStarting.value);
const localeValue = computed({
  get: () => locale.value,
  set: (value) => setLocale(value),
});
const tdesignLocale = computed(() => (locale.value === "en" ? enConfig : zhConfig));

function sameStatusSet(left, right) {
  return left.length === right.length && left.every((item) => right.includes(item));
}

const pushStatusSelectOptions = computed(() =>
  pushStatusIds.map((value) => ({
    value,
    label: `${pushStatusLabel(value)} (${Number(statusCounts.value.push?.[value] || 0)})`,
  })),
);

const identifyStatusOptions = computed(() =>
  ["pending", "needs_review", "ready"].map((value) => ({
    value,
    label: `${identifyStatusLabel(value)} (${Number(statusCounts.value.identify?.[value] || 0)})`,
  })),
);

function connectorLabel(connectorId) {
  return connectors.value.find((item) => item.id === connectorId)?.name || connectorId;
}

const activeFilterTags = computed(() => {
  const tags = [];
  if (fileQuery.value.trim()) {
    tags.push({
      key: "query",
      text: t("搜索：{query}", { query: fileQuery.value.trim() }),
      clear: () => {
        fileQuery.value = "";
      },
    });
  }
  if (fileConnector.value) {
    tags.push({
      key: "connector",
      text: t("平台：{platform}", { platform: connectorLabel(fileConnector.value) }),
      clear: () => {
        fileConnector.value = "";
      },
    });
  }
  if (identifyStatus.value) {
    tags.push({
      key: "identify",
      text: t("识别：{status}", { status: identifyStatusLabel(identifyStatus.value) }),
      clear: () => {
        identifyStatus.value = "";
      },
    });
  }
  if (dateFrom.value || dateTo.value) {
    tags.push({
      key: "date",
      text: t("下载日期：{from} ~ {to}", {
        from: dateFrom.value || t("不限"),
        to: dateTo.value || t("不限"),
      }),
      clear: () => {
        fileDateRange.value = [];
      },
    });
  }
  if (!sameStatusSet(pushStatuses.value || [], DEFAULT_PUSH_STATUSES)) {
    tags.push({
      key: "push",
      text: pushStatuses.value.length
        ? t("推送：{statuses}", {
            statuses: pushStatuses.value.map(pushStatusLabel).join(listSeparator()),
          })
        : t("推送：全部状态"),
      clear: () => {
        pushStatuses.value = [...DEFAULT_PUSH_STATUSES];
      },
    });
  }
  return tags;
});

const hasActiveFileFilters = computed(
  () =>
    Boolean(fileQuery.value.trim()) ||
    Boolean(fileConnector.value) ||
    Boolean(identifyStatus.value) ||
    Boolean(dateFrom.value || dateTo.value) ||
    !sameStatusSet(pushStatuses.value || [], DEFAULT_PUSH_STATUSES),
);

const hasReconcileFilters = computed(
  () =>
    Boolean(reconcileConnector.value) ||
    Boolean(reconcileQuery.value.trim()) ||
    Boolean(reconcileDateFrom.value || reconcileDateTo.value),
);

const syncScopeText = computed(() => {
  if (site.value === "uk") return t("UK CMC 尚未接通，本轮只会记录一次跳过。");
  const connector = connectors.value.find((item) => item.id === pendingSync.value?.connectorId);
  if (connector) {
    return t("只拉取「{name}」文件，随后仍会刷新本地清单、识别该平台缺失文件，并执行一轮 Odoo 回写。", {
      name: connector.name,
    });
  }
  return t("拉取已启用的 CMC / EMTC / Westerman 新文件，随后刷新本地清单、识别缺失文件，并按当前环境执行即时和批量 Odoo 回写。");
});

function clearFileFilters() {
  fileQuery.value = "";
  fileConnector.value = "";
  identifyStatus.value = "";
  fileDateRange.value = [];
  pushStatuses.value = [...DEFAULT_PUSH_STATUSES];
  filePage.value = 1;
}

function clearReconcileFilters() {
  reconcileConnector.value = "";
  reconcileQuery.value = "";
  reconcileDateRange.value = [];
  supplierPage.value = 1;
  odooPage.value = 1;
}

const titles = computed(() =>
  Object.fromEntries(Object.entries(tabTextKeys).map(([id, label]) => [id, t(label)])),
);
const selected = computed(() => connectors.value.find((item) => item.id === selectedId.value) || null);
const currentOdooUrl = computed(() => odooTargets.value.find((item) => item.id === settings.odoo_target)?.base_url || "");
const selectedSyncHint = computed(() => {
  const connector = selected.value;
  if (!connector) return t("拉取新文件并执行后续识别和 Odoo 回写。");
  if (connector.reserved) return t("尚未连接，点击只会记录一次跳过，不会拉取文件。");
  if (connector.code === "burger") {
    return t("Burger 由 Odoo 推送到收文件接口，这里只刷新本地状态，不拉取文件。");
  }
  return t("只拉取「{name}」的新文件，随后刷新本地清单、识别该平台缺失文件并执行 Odoo 回写。", {
    name: connector.name,
  });
});
const siteSyncHint = computed(() => {
  if (site.value === "uk") return t("UK CMC 尚未接通，点击只记录一次跳过。");
  return t("拉取当前站点 CMC、EMTC、Westerman 的新文件，随后刷新本地清单、识别缺失文件并执行 Odoo 回写。");
});
const identifyHint = computed(() => {
  const connector = connectors.value.find((item) => item.id === fileConnector.value);
  if (connector) {
    return t("按文件名重算「{name}」的已有文件；不下载、不回写 Odoo。", { name: connector.name });
  }
  return t("按文件名重算当前站点已有文件；不下载、不回写 Odoo。");
});
const fileColumns = computed(() => [
  { colKey: "file", title: t("文件与推送状态"), width: 300 },
  { colKey: "connector_name", title: t("平台"), width: 120 },
  { colKey: "identify", title: t("文件名解析"), width: 220 },
  { colKey: "sides", title: t("来源与 Odoo 缓存"), width: 240 },
  { colKey: "links", title: t("链接"), width: 160 },
  { colKey: "picking", title: t("出库单号"), width: 200 },
  { colKey: "actions", title: t("操作"), width: 150 },
]);
const supplierColumns = computed(() => [
  { colKey: "connector_name", title: t("平台"), width: 140 },
  { colKey: "file_name", title: t("文件") },
  { colKey: "identified", title: t("识别结果") },
  { colKey: "kind", title: t("类型"), width: 120 },
]);
const odooColumns = computed(() => [
  { colKey: "connector_name", title: t("平台"), width: 140 },
  { colKey: "name", title: t("出库单"), width: 180 },
  { colKey: "tracking_number", title: t("运单号"), width: 180 },
  { colKey: "kind", title: t("类型"), width: 120 },
  { colKey: "business_date", title: t("日期"), width: 140 },
  { colKey: "link", title: t("链接"), width: 80 },
]);
const runColumns = computed(() => [
  { colKey: "started_at", title: t("时间"), width: 180 },
  { colKey: "trigger", title: t("触发"), width: 100 },
  { colKey: "status", title: t("状态"), width: 120 },
  { colKey: "message", title: t("说明") },
]);
const logColumns = computed(() => [
  { colKey: "created_at", title: t("时间"), width: 180 },
  { colKey: "file_name", title: t("文件") },
  { colKey: "odoo_picking_name", title: t("出库单号"), width: 180 },
  { colKey: "status", title: t("状态"), width: 120 },
  { colKey: "message", title: t("说明") },
]);

function statusLabel(status) {
  const key = STATUS_TEXT[status];
  return key ? t(key) : status || "—";
}

function envLabel(name) {
  if (name === "test") return t("测试");
  if (name === "production") return t("正式");
  return name || t("其他");
}

function pushStatusLabel(status) {
  return t(PUSH_STATUS_TEXT[status] || STATUS_TEXT[status] || status || "—");
}

function identifyStatusLabel(status) {
  const key = status || "pending";
  return t(IDENTIFY_STATUS_TEXT[key] || STATUS_TEXT[key] || key);
}

function pushReasonLabel(reason) {
  if (!reason) return "";
  const key = PUSH_REASON_TEXT[reason];
  return key ? t(key) : t("需要人工确认或等待系统重试");
}

function localizeInstantSuffix(text) {
  if (!text) return "";
  const combined = text.match(
    /^；即时回写 Odoo：成功 (\d+) 条（新写 (\d+)，覆盖 (\d+)，未变 (\d+)）(?:，回退定时 (\d+) 条)?$/,
  );
  if (combined) {
    const deferred = combined[5] ? `, ${combined[5]} deferred to scheduled sync` : "";
    return `; Immediate Odoo write: ${combined[1]} succeeded (created ${combined[2]}, overwritten ${combined[3]}, unchanged ${combined[4]})${deferred}`;
  }
  const deferredOnly = text.match(/^；即时回写 Odoo：回退定时 (\d+) 条$/);
  if (deferredOnly) {
    return `; Immediate Odoo write: ${deferredOnly[1]} deferred to scheduled sync`;
  }
  const progress = text.match(/^正在即时回写 Odoo（(\d+)\/(\d+)）…$/);
  if (progress) return `Immediate Odoo write (${progress[1]}/${progress[2]})…`;
  return text;
}

function localizeStepList(text) {
  return text
    .split("、")
    .map((step) => t(step))
    .join(", ");
}

function localizeServerMessage(text) {
  if (!text) return "";
  const value = String(text);
  if (locale.value !== "en") return value;
  const exact = t(value);
  if (exact !== value) return exact;
  const daily = value.match(/^每天 (\d{2}):(\d{2})（(.+)）拉取一次$/);
  if (daily) {
    return t("每天 {time}（{timezone}）拉取一次", { time: `${daily[1]}:${daily[2]}`, timezone: daily[3] });
  }
  const burger = value.match(/^Burger 由收文件接口写入，已刷新 (\d+) 个本地文件$/);
  if (burger) {
    return `Burger is written by the ingest API; refreshed ${burger[1]} local files`;
  }
  const pulled = value.match(/^下载 (\d+)，跳过 (\d+)，失败 (\d+)(?:，(.+))?$/);
  if (pulled) {
    const extra = (pulled[4] || "")
      .split("，")
      .map((part) => {
        const checked = part.match(/^检查 (\d+)$/);
        if (checked) return `checked ${checked[1]}`;
        const waiting = part.match(/^等待 POD (\d+)$/);
        if (waiting) return `waiting for POD ${waiting[1]}`;
        const retry = part.match(/^重试 (\d+)$/);
        if (retry) return `retry ${retry[1]}`;
        return part;
      })
      .filter(Boolean)
      .join(", ");
    const code = extra ? `, ${extra}` : "";
    return `Downloaded ${pulled[1]}, skipped ${pulled[2]}, failed ${pulled[3]}${code}`;
  }
  const ambiguous = value.match(/^Odoo 缓存命中 (\d+) 条（不唯一）$/);
  if (ambiguous) {
    return t("Odoo 缓存命中 {count} 条（不唯一）", { count: ambiguous[1] });
  }
  const multiKeys = value.match(/^多单：(.+)$/);
  if (multiKeys) {
    return `Multiple orders: ${multiKeys[1].split("、").join(", ")}`;
  }
  const eventStatus = value.match(/^(已推送|已完成|已跳过|失败|需人工处理|待推送|成功|记录)\s+(.+)$/);
  if (eventStatus) {
    return `${t(eventStatus[1])} ${localizeServerMessage(eventStatus[2])}`;
  }
  if (value === "ready") return t("已提取单号");
  if (value === "needs_review") return t("需人工处理");
  if (value === "pending") return t("待推送");
  const instantProgress = value.match(/^正在即时回写 Odoo（(\d+)\/(\d+)）…$/);
  if (instantProgress) return localizeInstantSuffix(value);
  const identified = value.match(/^已识别 (\d+) 个文件，更新 (\d+) 个(（仅本地，不回写 Odoo）)?(；.*)?$/);
  if (identified) {
    const base = t(
      identified[3] ? "已识别 {count} 个文件，更新 {updated} 个（仅本地，不回写 Odoo）" : "已识别 {count} 个文件，更新 {updated} 个",
      { count: identified[1], updated: identified[2] },
    );
    return base + localizeInstantSuffix(identified[4] || "");
  }
  const none = value.match(/^没有需要识别的文件(（仅本地，不回写 Odoo）)?(；.*)?$/);
  if (none) {
    const base = none[1]
      ? t("没有需要识别的文件（仅本地，不回写 Odoo）")
      : t("没有需要识别的文件");
    return base + localizeInstantSuffix(none[2] || "");
  }
  const bound = value.match(/^已绑定为 (.+)（仅更新本系统，不会写入 Odoo）$/);
  if (bound) {
    return t("已绑定为 {picking}（仅更新本系统，不会写入 Odoo）", { picking: bound[1] });
  }
  const pipeline = value.match(/^(同步完成|部分完成(?:：(.+) 失败)?|同步失败(?:：(.+))?)；清单 (\d+) 个文件，识别更新 (\d+) 个$/);
  if (pipeline) {
    let base = t("同步完成");
    if (pipeline[1].startsWith("部分完成")) {
      base = pipeline[2] ? `Partially completed: ${localizeStepList(pipeline[2])} failed` : "Partially completed";
    } else if (pipeline[1].startsWith("同步失败")) {
      base = pipeline[3] ? `Sync failed: ${t(pipeline[3])}` : t("同步失败");
    }
    return `${base}; manifest ${pipeline[4]} files, identified/updated ${pipeline[5]}`;
  }
  const syncFailed = value.match(/^同步失败：(.+)$/);
  if (syncFailed) {
    return `Sync failed: ${t(syncFailed[1])}`;
  }
  const pushSkipped = value.match(/^Odoo 回写跳过：(.+)$/);
  if (pushSkipped) {
    return `Odoo write skipped: ${t(pushSkipped[1])}`;
  }
  const pushFailed = value.match(/^Odoo 回写(?:（(.+)）)?失败：(.+)$/);
  if (pushFailed) {
    const env = pushFailed[1] ? ` (${envLabel(pushFailed[1] === "测试" ? "test" : pushFailed[1] === "正式" ? "production" : pushFailed[1])})` : "";
    return `Odoo write${env} failed: ${pushFailed[2]}`;
  }
  const pushEmpty = value.match(/^Odoo 回写(?:（(.+)）)?：本轮没有需要写入的候选，池内待处理 (\d+)$/);
  if (pushEmpty) {
    const env = pushEmpty[1] ? ` (${envLabel(pushEmpty[1] === "测试" ? "test" : pushEmpty[1] === "正式" ? "production" : pushEmpty[1])})` : "";
    return `Odoo write${env}: no candidates to write this round; ${pushEmpty[2]} pending in pool`;
  }
  const pushBatch = value.match(
    /^Odoo 回写(?:（(.+)）)?：本轮 (\d+) 条，完成 (\d+) 条（新写 (\d+)，无需变更 (\d+)）(?:，失败 (\d+) 条)?(?:，池内待处理 (\d+))?$/,
  );
  if (pushBatch) {
    const env = pushBatch[1] ? ` (${envLabel(pushBatch[1] === "测试" ? "test" : pushBatch[1] === "正式" ? "production" : pushBatch[1])})` : "";
    let detail = `Odoo write${env}: ${pushBatch[2]} claimed, ${pushBatch[3]} completed (created ${pushBatch[4]}, unchanged ${pushBatch[5]})`;
    if (pushBatch[6]) detail += `, ${pushBatch[6]} failed`;
    if (pushBatch[7]) detail += `, ${pushBatch[7]} pending in pool`;
    return detail;
  }
  const pushFailureSuffix = value.match(/^(.*)；Odoo 回写失败：(.+)$/);
  if (pushFailureSuffix) {
    const base = localizeServerMessage(pushFailureSuffix[1]);
    return `${base}; Odoo write failed: ${pushFailureSuffix[2]}`;
  }
  return value;
}

function identifySummary(row) {
  const keys = row.identified_keys || row.identified_key || "";
  if (!keys) {
    if (row.identify_message) return localizeServerMessage(row.identify_message);
    return row.identify_status ? t("尚未解析出单号") : t("待识别");
  }
  const type = t(KEY_TYPE_TEXT[row.identified_key_type] || "出库单号");
  return `${type} ${keys.split("|").join(listSeparator())}`;
}

function tagTheme(status) {
  if (["ok", "pushed", "ready"].includes(status)) return "success";
  if (status === "failed") return "danger";
  if (["partial", "needs_review", "skipped", "running"].includes(status)) return "warning";
  return "default";
}

function pushStatusTheme(status) {
  if (status === "pushed") return "success";
  if (status === "failed") return "danger";
  if (status === "needs_review") return "warning";
  return "default";
}

function identifyStatusTheme(status) {
  if (status === "ready") return "success";
  if (status === "needs_review") return "warning";
  return "default";
}

function platformStats(item) {
  return [
    { label: t("供应商 Drive"), value: item.drive_count },
    { label: t("本系统 POD"), value: item.pod_count },
    { label: t("已解析单号"), value: item.identified_count },
    { label: t("单号待确认"), value: item.review_count },
    { label: t("Odoo 已完成出库"), value: item.odoo_count ?? "—" },
    { label: t("Odoo 已有 POD"), value: item.odoo_with_pod },
    { label: t("供应商有、Odoo 没有"), value: item.supplier_only },
    { label: t("Odoo 有、供应商没有"), value: item.odoo_only },
  ];
}

function connectorScheduleLabel(item) {
  return localizeServerMessage(item.schedule || "");
}

function connectorMethodLabel(item) {
  return localizeServerMessage(item.method || "");
}

function lastPullLabel(item) {
  return t(item.code === "burger" ? "上次接收" : "上次拉取");
}

async function loadConnectors() {
  const payload = await api.connectors(site.value);
  connectors.value = payload.connectors;
  if (!connectors.value.some((item) => item.id === selectedId.value)) {
    selectedId.value = connectors.value[0]?.id || "";
  }
}

async function loadFiles() {
  const payload = await api.files(
    site.value,
    pushStatuses.value,
    fileConnector.value,
    fileQuery.value,
    dateFrom.value,
    dateTo.value,
    filePage.value,
    filePageSize.value,
    identifyStatus.value,
  );
  files.value = payload.files;
  fileTotal.value = payload.total;
  filePage.value = payload.page;
  filePageSize.value = payload.page_size;
  statusCounts.value = payload.status_counts || { total: 0, push: {}, identify: {} };
  for (const file of files.value) {
    if (!(file.id in pickingDrafts)) pickingDrafts[file.id] = file.odoo_picking_name || "";
  }
}

async function loadReconcile() {
  reconcileReport.value = await api.reconcile(
    site.value,
    reconcileConnector.value,
    reconcileQuery.value,
    reconcileDateFrom.value,
    reconcileDateTo.value,
    supplierPage.value,
    supplierPageSize.value,
    odooPage.value,
    odooPageSize.value,
  );
}

async function loadHistory() {
  history.value = await api.history(site.value, runPage.value, runPageSize.value, logPage.value, logPageSize.value);
}

async function exportReconcile() {
  if (exportingReconcile.value) return;
  exportingReconcile.value = true;
  error.value = "";
  try {
    const { blob, filename } = await api.reconcileExport(
      site.value,
      reconcileConnector.value,
      reconcileQuery.value,
      reconcileDateFrom.value,
      reconcileDateTo.value,
    );
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  } catch (exc) {
    error.value = exc.message || t("导出失败");
  } finally {
    exportingReconcile.value = false;
  }
}

async function guardedReload(loader) {
  pageLoading.value = true;
  error.value = "";
  try {
    await loader();
  } catch (exc) {
    error.value = exc.message;
  } finally {
    pageLoading.value = false;
  }
}

function showFilePage(page) {
  filePage.value = page;
  guardedReload(loadFiles);
}

function showFilePageSize(size) {
  filePageSize.value = size;
  filePage.value = 1;
  guardedReload(loadFiles);
}

function showSupplierPage(page) {
  supplierPage.value = page;
  guardedReload(loadReconcile);
}

function showSupplierPageSize(size) {
  supplierPageSize.value = size;
  supplierPage.value = 1;
  guardedReload(loadReconcile);
}

function showOdooPage(page) {
  odooPage.value = page;
  guardedReload(loadReconcile);
}

function showOdooPageSize(size) {
  odooPageSize.value = size;
  odooPage.value = 1;
  guardedReload(loadReconcile);
}

function showRunPage(page) {
  runPage.value = page;
  guardedReload(loadHistory);
}

function showRunPageSize(size) {
  runPageSize.value = size;
  runPage.value = 1;
  guardedReload(loadHistory);
}

function showLogPage(page) {
  logPage.value = page;
  guardedReload(loadHistory);
}

function showLogPageSize(size) {
  logPageSize.value = size;
  logPage.value = 1;
  guardedReload(loadHistory);
}

async function loadSettings() {
  const payload = await api.settings(site.value);
  Object.assign(settings, payload.settings);
  odooTargets.value = payload.settings.odoo_targets || [];
  secrets.value = payload.secrets;
  engineUpdated.value = false;
}

async function refresh() {
  pageLoading.value = true;
  error.value = "";
  try {
    if (tab.value === "connectors") {
      await loadConnectors();
    } else if (tab.value === "files") {
      await Promise.all([loadConnectors(), loadFiles()]);
    } else if (tab.value === "reconcile") {
      await Promise.all([loadConnectors(), loadReconcile()]);
    } else if (tab.value === "history") {
      await loadHistory();
    } else if (tab.value === "settings") {
      await loadSettings();
    }
  } catch (exc) {
    error.value = exc.message;
  } finally {
    pageLoading.value = false;
  }
}

let syncTimer = null;

function stopSyncPolling() {
  if (syncTimer) {
    clearTimeout(syncTimer);
    syncTimer = null;
  }
}

async function pollSync() {
  try {
    const state = await api.activeSync(site.value);
    syncRun.value = state.run || null;
    if (syncRun.value) {
      syncTimer = setTimeout(pollSync, 2500);
      return;
    }
    notice.value = t("同步结束，数据已刷新");
    await refresh();
  } catch (exc) {
    syncTimer = setTimeout(pollSync, 5000);
  }
}

async function loadActiveSync() {
  try {
    const state = await api.activeSync(site.value);
    if (state.run) {
      syncRun.value = state.run;
      stopSyncPolling();
      syncTimer = setTimeout(pollSync, 2500);
    } else {
      syncRun.value = null;
    }
  } catch (exc) {
    // 状态轮询失败不影响页面主流程
  }
}

function runSync(connectorId = null) {
  notice.value = "";
  error.value = "";
  if (syncing.value || syncStarting.value || identifying.value) return;
  pendingSync.value = { connectorId: connectorId || null };
  syncDialogOpen.value = true;
}

async function confirmSync() {
  if (syncing.value || syncStarting.value) return;
  syncStarting.value = true;
  error.value = "";
  notice.value = "";
  try {
    const result = await api.sync(site.value, pendingSync.value?.connectorId || null);
    notice.value = localizeServerMessage(result.message);
    syncDialogOpen.value = false;
    pendingSync.value = null;
    await loadActiveSync();
    if (!syncRun.value) await refresh();
  } catch (exc) {
    error.value = exc.message;
    syncDialogOpen.value = false;
  } finally {
    syncStarting.value = false;
  }
}

function identifyProgress() {
  const state = identifyState.value || {};
  if (!state.running) return "";
  const scope = state.site_code ? ` ${state.site_code.toUpperCase()}` : "";
  if (state.total) {
    return t("正在按文件名识别{scope}：{processed} / {total}", {
      scope,
      processed: state.processed || 0,
      total: state.total,
    });
  }
  return localizeServerMessage(state.message) || t("正在按文件名识别{scope}", { scope });
}

let identifyTimer = null;

function scheduleIdentifyPoll(delay = 1500) {
  if (identifyTimer) clearTimeout(identifyTimer);
  identifyTimer = setTimeout(pollIdentify, delay);
}

async function reloadAfterIdentify() {
  if (tab.value === "files") await guardedReload(loadFiles);
  else if (tab.value === "reconcile") await guardedReload(loadReconcile);
}

async function pollIdentify() {
  identifyTimer = null;
  try {
    const state = await api.reidentifyStatus();
    identifyState.value = state;
    identifying.value = Boolean(state.running);
    if (state.running) {
      scheduleIdentifyPoll(1500);
      return;
    }
    notice.value = localizeServerMessage(state.message) || t("文件名识别完成");
    await reloadAfterIdentify();
  } catch (exc) {
    error.value = exc.message;
    identifying.value = false;
  }
}

async function loadIdentifyState() {
  try {
    const state = await api.reidentifyStatus();
    identifyState.value = state;
    identifying.value = Boolean(state.running);
    if (state.running && !identifyTimer) scheduleIdentifyPoll(1200);
  } catch (exc) {
    // 状态恢复失败不阻塞页面主流程
  }
}

async function runIdentify(connectorId = "") {
  notice.value = "";
  error.value = "";
  if (identifying.value || syncing.value || syncStarting.value || busy.value) return;
  identifying.value = true;
  identifyState.value = {
    running: true,
    processed: 0,
    total: 0,
    updated: 0,
    message: t("正在按文件名重新识别"),
    site_code: site.value,
    connector_id: connectorId || null,
  };
  try {
    await api.reidentify(site.value, connectorId || "");
    await pollIdentify();
  } catch (exc) {
    error.value = exc.message;
    identifying.value = false;
    await loadIdentifyState();
  }
}

async function openHistory(file) {
  error.value = "";
  try {
    fileEvents.value = await api.fileHistory(file.id);
    fileHistoryOpen.value = true;
  } catch (exc) {
    error.value = exc.message;
  }
}

async function refreshLocal() {
  busy.value = true;
  error.value = "";
  notice.value = "";
  try {
    const result = await api.refreshFiles();
    if (!result.files) {
      notice.value = t("没有可导入的本地文件");
    } else if ((result.changed || 0) > 0) {
      notice.value = t("已刷新本地文件状态，更新 {count} 个文件；如出现新文件可点「重新识别文件名」", {
        count: result.changed,
      });
    } else {
      notice.value = t("本地文件状态没有变化（共 {count} 个文件）", { count: result.files });
    }
    await loadFiles();
  } catch (exc) {
    error.value = exc.message;
  } finally {
    busy.value = false;
  }
}

function canSaveRebind(file) {
  const draft = (pickingDrafts[file.id] || "").trim();
  return Boolean(
    !actionsBusy.value &&
      file.can_rebind &&
      draft &&
      draft !== (file.odoo_picking_name || "").trim(),
  );
}

async function rebind(file) {
  const draft = (pickingDrafts[file.id] || "").trim();
  if (!file.can_rebind || !draft) return;
  if (draft === (file.odoo_picking_name || "").trim()) return;
  error.value = "";
  notice.value = "";
  busy.value = true;
  try {
    const result = await api.rebind(file.id, draft);
    if (result.ok) {
      notice.value = t("已绑定为 {picking}（仅更新本系统，不会写入 Odoo）", {
        picking: result.odoo_picking_name || draft,
      });
    } else {
      notice.value = localizeServerMessage(result.message) || t("改绑失败");
      error.value = localizeServerMessage(result.message) || t("改绑失败");
    }
    if (result.ok) pickingDrafts[file.id] = result.odoo_picking_name || draft;
    await loadFiles();
  } catch (exc) {
    error.value = exc.message;
  } finally {
    busy.value = false;
  }
}

function blankSecretDraft(item) {
  const fields = {};
  for (const field of item.fields || []) fields[field.key] = field.secret ? "" : field.value || "";
  const environments = {};
  for (const env of item.environments || []) {
    const values = { base_url: env.base_url || "" };
    for (const field of env.fields || []) values[field.key] = field.secret ? "" : field.value || "";
    environments[env.id] = values;
  }
  return { fields, environments };
}

function secretSummary(item) {
  if (item.environments?.length) {
    return item.environments
      .map((env) => {
        const label = envLabel(env.id);
        const status = env.fields.every((field) => field.configured) ? t("已配置") : t("未配置");
        return locale.value === "en" ? `${label}: ${status}` : `${label}${status}`;
      })
      .join(" · ");
  }
  const missing = (item.fields || []).filter((field) => !field.configured).map((field) => t(field.label));
  return missing.length
    ? t("未配置 {fields}", { fields: missing.join(listSeparator()) })
    : t("各项都已配置");
}

function openSecret(item) {
  secretItem.value = item;
  secretDraft.value = blankSecretDraft(item);
  secretOpen.value = true;
}

async function saveSecret() {
  if (!secretItem.value) return;
  error.value = "";
  notice.value = "";
  busy.value = true;
  try {
    const payload = await api.saveSecret(secretItem.value.id, secretDraft.value);
    secrets.value = payload.secrets;
    notice.value = t("凭据已保存。已有的令牌不会显示出来。");
    secretOpen.value = false;
  } catch (exc) {
    error.value = exc.message;
  } finally {
    busy.value = false;
  }
}

async function saveSettings() {
  error.value = "";
  notice.value = "";
  busy.value = true;
  try {
    const payload = await api.saveSettings(site.value, {
      sync_hour: Number(settings.sync_hour),
      sync_minute: Number(settings.sync_minute),
      batch_size: Number(settings.batch_size),
      retry_interval_hours: Number(settings.retry_interval_hours),
      odoo_target: settings.odoo_target,
    });
    odooTargets.value = payload.settings.odoo_targets || odooTargets.value;
    Object.assign(settings, payload.settings);
    secrets.value = payload.secrets;
    engineUpdated.value = payload.engine_updated;
    notice.value = payload.engine_updated
      ? t("已保存，并写回同步批次和重试间隔")
      : t("已保存。config.local.json 不存在，引擎参数还未写回");
  } catch (exc) {
    error.value = exc.message;
  } finally {
    busy.value = false;
  }
}

watch(locale, () => {
  notice.value = "";
  error.value = "";
});

watch(site, () => {
  filePage.value = 1;
  supplierPage.value = 1;
  odooPage.value = 1;
  runPage.value = 1;
  logPage.value = 1;
  fileEvents.value = null;
  fileHistoryOpen.value = false;
  stopSyncPolling();
  syncRun.value = null;
  loadActiveSync();
  loadIdentifyState();
  loadSettings().catch(() => {});
});
watch([tab, site], refresh);
let fileFilterTimer = null;
watch(
  [pushStatuses, fileQuery, fileConnector, identifyStatus, fileDateRange],
  () => {
    filePage.value = 1;
    if (fileFilterTimer) clearTimeout(fileFilterTimer);
    fileFilterTimer = setTimeout(() => {
      if (tab.value === "files") guardedReload(loadFiles);
    }, 300);
  },
  { deep: true },
);
let reconcileFilterTimer = null;
watch(
  [reconcileConnector, reconcileQuery, reconcileDateRange],
  () => {
    supplierPage.value = 1;
    odooPage.value = 1;
    if (reconcileFilterTimer) clearTimeout(reconcileFilterTimer);
    reconcileFilterTimer = setTimeout(() => {
      if (tab.value === "reconcile") guardedReload(loadReconcile);
    }, 300);
  },
  { deep: true },
);
onMounted(async () => {
  await Promise.all([refresh(), loadSettings().catch(() => {}), loadActiveSync()]);
  await loadIdentifyState();
});
</script>

<template>
  <t-config-provider :global-config="tdesignLocale">
  <t-layout class="shell">
    <t-aside width="232px">
      <div class="brand">
        <strong>POD Sync</strong>
        <span>{{ t("签收单同步") }}</span>
      </div>
      <t-menu v-model="tab">
        <t-menu-item v-for="item in tabs" :key="item.id" :value="item.id">{{ item.label }}</t-menu-item>
      </t-menu>
    </t-aside>
    <t-layout class="workspace">
      <t-header class="topbar">
        <h1>{{ titles[tab] }}</h1>
        <div class="topbar-right">
          <t-tag :theme="isProduction ? 'warning' : 'default'" variant="light" :title="currentOdooUrl || t('未配置 Odoo 地址')">
            Odoo: {{ odooEnvLabel }}
          </t-tag>
          <t-select v-model="localeValue" :options="localeOptions" size="small" style="width: 112px" />
          <t-radio-group v-model="site" variant="default-filled">
            <t-radio-button value="eu">EU</t-radio-button>
            <t-radio-button value="uk">UK</t-radio-button>
          </t-radio-group>
        </div>
      </t-header>
      <t-content class="content">
        <div class="stack">
          <t-alert v-if="error" theme="error" :message="localizeServerMessage(error)" close @close="error = ''" />
          <t-alert v-if="notice" theme="success" :message="localizeServerMessage(notice)" close @close="notice = ''" />
          <t-alert v-if="syncing" theme="info" :message="t('同步运行中：{message}', { message: localizeServerMessage(syncRun?.message) || t('正在同步') })" />
          <t-alert v-if="identifying" theme="info" :message="identifyProgress()" />

          <template v-if="tab === 'connectors'">
            <t-row :gutter="[16, 16]">
              <t-col v-for="item in connectors" :key="item.id" :xs="12" :sm="6" :md="4" :xl="3">
                <t-card
                  :title="item.name"
                  hover-shadow
                  :class="{ 'connector-selected': item.id === selectedId }"
                  @click="selectedId = item.id"
                >
                  <div class="muted">{{ item.connected ? t("已接入") : t("预留，尚未连接") }}</div>
                  <div class="muted">{{ connectorScheduleLabel(item) }}</div>
                  <div class="muted">{{ lastPullLabel(item) }} {{ item.last_sync_at || t("还没有") }}</div>
                </t-card>
              </t-col>
            </t-row>
            <t-card v-if="selected" :title="selected.name">
              <t-descriptions :column="1" item-layout="horizontal">
                <t-descriptions-item :label="t('对接方式')">{{ connectorMethodLabel(selected) }}</t-descriptions-item>
                <t-descriptions-item :label="t('拉取周期')">{{ connectorScheduleLabel(selected) }}</t-descriptions-item>
                <t-descriptions-item :label="lastPullLabel(selected)">{{ selected.last_sync_at || t("还没有") }}</t-descriptions-item>
                <t-descriptions-item :label="t('仓库目录')">{{ selected.warehouse }}</t-descriptions-item>
              </t-descriptions>
              <p v-if="selected.last_sync_message" class="muted">{{ localizeServerMessage(selected.last_sync_message) }}</p>
              <t-tooltip :content="selectedSyncHint" placement="top" :overlay-inner-style="{ maxWidth: '360px' }">
                <span class="tooltip-anchor">
                  <t-button theme="primary" :loading="syncing || syncStarting" :disabled="selected.reserved || actionsBusy || syncing" @click="runSync(selected.id)">
                    {{ selected.reserved ? t("尚未连接") : t("同步该平台") }}
                  </t-button>
                </span>
              </t-tooltip>
            </t-card>
          </template>

          <template v-else-if="tab === 'files'">
            <t-alert v-if="site === 'uk'" theme="warning" :message="t('UK CMC 还没有接通。接通后，文件会出现在这个列表里。')" />
            <t-card :bordered="true" class="toolbar-card">
              <div class="toolbar-top">
                <t-space size="small">
                  <t-tooltip :content="t('只刷新本地清单和推送状态；不下载、不重新识别、不回写 Odoo。')" placement="top" :overlay-inner-style="{ maxWidth: '360px' }">
                    <span class="tooltip-anchor">
                      <t-button variant="text" :loading="busy" :disabled="actionsBusy" @click="refreshLocal">{{ t("刷新本地状态") }}</t-button>
                    </span>
                  </t-tooltip>
                  <t-tooltip :content="identifyHint" placement="top" :overlay-inner-style="{ maxWidth: '360px' }">
                    <span class="tooltip-anchor">
                      <t-button
                        variant="outline"
                        :loading="identifying"
                        :disabled="actionsBusy"
                        @click="runIdentify(fileConnector)"
                      >
                        {{ t("重新识别文件名") }}
                      </t-button>
                    </span>
                  </t-tooltip>
                  <t-tooltip :content="siteSyncHint" placement="top" :overlay-inner-style="{ maxWidth: '360px' }">
                    <span class="tooltip-anchor">
                      <t-button
                        theme="primary"
                        :loading="syncing || syncStarting"
                        :disabled="actionsBusy || syncing"
                        @click="runSync(null)"
                      >
                        {{ t("同步当前站点") }}
                      </t-button>
                    </span>
                  </t-tooltip>
                </t-space>
              </div>
              <div class="toolbar-row">
                <t-input v-model="fileQuery" clearable :placeholder="t('文件名 / 出库单 / 运单号 / 路径')" style="width: 280px" />
                <t-select v-model="fileConnector" clearable :placeholder="t('全部平台')" style="width: 160px">
                  <t-option v-for="item in connectors" :key="item.id" :value="item.id" :label="item.name" />
                </t-select>
                <t-select
                  v-model="identifyStatus"
                  clearable
                  :placeholder="t('全部识别状态')"
                  :options="identifyStatusOptions"
                  style="width: 190px"
                />
                <t-select
                  v-model="pushStatuses"
                  :options="pushStatusSelectOptions"
                  multiple
                  :min-collapsed-num="2"
                  clearable
                  :placeholder="t('全部推送状态')"
                  :label="t('推送状态')"
                  style="width: 280px"
                />
                <t-date-range-picker v-model="fileDateRange" value-type="YYYY-MM-DD" clearable style="width: 260px" />
                <t-button variant="text" :disabled="!hasActiveFileFilters" @click="clearFileFilters">{{ t("清空筛选") }}</t-button>
              </div>
              <div v-if="activeFilterTags.length" class="filter-tags">
                <span class="muted">{{ t("已选条件") }}</span>
                <t-tag v-for="tag in activeFilterTags" :key="tag.key" variant="light" closable @close="tag.clear()">
                  {{ tag.text }}
                </t-tag>
              </div>
              <p class="muted toolbar-hint">
                {{ t("默认显示待处理文件（待推送 / 需人工处理 / 推送失败）；在“推送状态”中改选或清空即可查看已推送等状态。支持多关键词空格分隔，也支持 WCB2B-OUT-22114 与 WCB2B/OUT/22114 互通搜索。") }}
              </p>
            </t-card>
            <t-card :bordered="true">
              <t-table row-key="id" size="small" hover :loading="pageLoading" :data="files" :columns="fileColumns" :empty="t('这个筛选下没有文件。')">
                <template #file="{ row }">
                  <div class="cell-stack">
                    <span>{{ row.file_name }}</span>
                    <span class="muted">{{ row.downloaded_at || t("没有下载时间") }}</span>
                    <t-tag size="small" variant="light" :theme="pushStatusTheme(row.push_status)">{{ pushStatusLabel(row.push_status) }}</t-tag>
                    <span v-if="row.push_reason && row.push_status !== 'pushed'" class="warn-text" :title="row.push_reason">{{ pushReasonLabel(row.push_reason) }}</span>
                  </div>
                </template>
                <template #identify="{ row }">
                  <div class="cell-stack">
                    <t-tag size="small" variant="light" :theme="identifyStatusTheme(row.identify_status)">{{ identifyStatusLabel(row.identify_status) }}</t-tag>
                    <span class="muted">{{ identifySummary(row) }}</span>
                  </div>
                </template>
                <template #sides="{ row }">
                  <div class="cell-stack muted">
                    <span>{{ localizeServerMessage(row.supplier_status) }}</span>
                    <span>{{ localizeServerMessage(row.local_status) }}</span>
                    <span :class="{ 'warn-text': row.odoo_match_count > 1 }">{{ localizeServerMessage(row.odoo_status) }}</span>
                  </div>
                </template>
                <template #links="{ row }">
                  <div class="links">
                    <t-link v-if="row.pod_url" theme="primary" :href="row.pod_url" target="_blank">POD</t-link>
                    <t-link v-if="row.source_url" theme="primary" :href="row.source_url" target="_blank">Drive</t-link>
                    <t-link v-if="row.odoo_url" theme="primary" :href="row.odoo_url" target="_blank">Odoo</t-link>
                  </div>
                </template>
                <template #picking="{ row }">
                  <t-input v-model="pickingDrafts[row.id]" :disabled="!row.can_rebind || actionsBusy" @enter="rebind(row)" />
                </template>
                <template #actions="{ row }">
                  <t-space size="small">
                    <t-button size="small" variant="outline" :disabled="busy" @click="openHistory(row)">{{ t("历史") }}</t-button>
                    <t-button
                      size="small"
                      variant="outline"
                      :title="t('仅更新本系统出库单绑定，不会写入 Odoo；修改后按回车或点改绑保存')"
                      :disabled="!canSaveRebind(row)"
                      @click="rebind(row)"
                    >
                      {{ t("改绑") }}
                    </t-button>
                  </t-space>
                </template>
              </t-table>
              <Pager
                :page="filePage"
                :page-size="filePageSize"
                :total="fileTotal"
                @update:page="showFilePage"
                @update:page-size="showFilePageSize"
              />
            </t-card>
          </template>

          <template v-else-if="tab === 'reconcile'">
            <t-card :bordered="true" class="toolbar-card">
              <div class="toolbar-row">
                <t-input v-model="reconcileQuery" clearable :placeholder="t('出库单 / 运单号 / 文件名')" style="width: 260px" />
                <t-select v-model="reconcileConnector" clearable :placeholder="t('全部平台')" style="width: 160px">
                  <t-option v-for="item in connectors" :key="item.id" :value="item.id" :label="item.name" />
                </t-select>
                <t-date-range-picker v-model="reconcileDateRange" value-type="YYYY-MM-DD" clearable style="width: 260px" />
                <t-button variant="text" :disabled="!hasReconcileFilters" @click="clearReconcileFilters">{{ t("清空筛选") }}</t-button>
                <t-space size="small" style="margin-left: auto">
                  <t-button
                    variant="outline"
                    :loading="exportingReconcile"
                    :disabled="actionsBusy || pageLoading || !reconcileReport"
                    :title="t('按当前筛选条件导出平台汇总和两个差异表，共三个工作表')"
                    @click="exportReconcile"
                  >
                    {{ t("导出当前筛选结果") }}
                  </t-button>
                </t-space>
              </div>
              <p class="muted toolbar-hint">{{ t("筛选只作用于两张差异表；上方平台统计保持当前站点范围的总览。") }}</p>
            </t-card>
            <t-alert v-if="site === 'uk'" theme="warning" :message="t('UK 站点暂未接入 Odoo 对账缓存，这里只统计本系统文件。')" />
            <p v-if="pageLoading" class="muted">{{ t("正在加载对账数据…") }}</p>
            <t-alert v-if="reconcileReport" theme="info" :message="localizeServerMessage(reconcileReport.odoo_definition)" />
            <p v-if="reconcileReport" class="muted">
              {{ localizeServerMessage(reconcileReport.kind_note) }} {{ localizeServerMessage(reconcileReport.date_note) }}
              {{ t("缓存时间 {time}（当前 Odoo：{environment}）。", {
                time: reconcileReport.cache_as_of || t("没有"),
                environment: reconcileReport.odoo_environment?.name
                  ? envLabel(reconcileReport.odoo_environment.name)
                  : (reconcileReport.odoo_environment?.label || t("未选择")),
              }) }}
            </p>
            <t-alert
              v-if="reconcileReport?.odoo_environment && !reconcileReport.odoo_environment.cache_matches"
              theme="warning"
              :message="t('对账缓存来自 {environment} 环境，与当前选中的 Odoo 不一致；同步或切换环境后会自动按当前环境重建。', { environment: envLabel(reconcileReport.odoo_environment.cache_environment) })"
            />
            <t-card v-for="item in reconcileReport?.platforms || []" :key="item.connector_id" :title="item.name">
              <div class="stats">
                <t-card v-for="stat in platformStats(item)" :key="stat.label">
                  <div class="muted">{{ stat.label }}</div>
                  <div class="stat-value">{{ stat.value }}</div>
                </t-card>
              </div>
              <p class="muted">
                {{ t("本系统 {out} {out_count}，{ret} {ret_count}，{other} {other_count}，运单号 {tracking}。", {
                  out: statusLabel("out"),
                  out_count: item.pod_kinds.out,
                  ret: statusLabel("ret"),
                  ret_count: item.pod_kinds.ret,
                  other: statusLabel("other"),
                  other_count: item.pod_kinds.other,
                  tracking: item.pod_kinds.tracking || 0,
                }) }}
                {{ t("Odoo {out} {out_count}，{ret} {ret_count}，{other} {other_count}。", {
                  out: statusLabel("out"),
                  out_count: item.odoo_kinds.out,
                  ret: statusLabel("ret"),
                  ret_count: item.odoo_kinds.ret,
                  other: statusLabel("other"),
                  other_count: item.odoo_kinds.other,
                }) }}
                {{ t("{supplier}，{local}，{odoo}。", {
                  supplier: localizeServerMessage(item.supplier_status),
                  local: localizeServerMessage(item.local_status),
                  odoo: localizeServerMessage(item.odoo_status),
                }) }}
              </p>
            </t-card>
            <t-card :title="t('供应商有，Odoo 没有')">
              <t-table
                row-key="id"
                size="small"
                hover
                :loading="pageLoading"
                :data="reconcileReport?.supplier_only || []"
                :columns="supplierColumns"
                :empty="t('这个筛选下没有差异，或还没有识别结果。')"
              >
                <template #identified="{ row }">{{ identifySummary(row) }}</template>
                <template #kind="{ row }">{{ statusLabel(row.kind) }}</template>
              </t-table>
              <Pager
                :page="supplierPage"
                :page-size="supplierPageSize"
                :total="reconcileReport?.supplier_total || 0"
                @update:page="showSupplierPage"
                @update:page-size="showSupplierPageSize"
              />
            </t-card>
            <t-card :title="t('Odoo 有，供应商 Drive 没有')">
              <t-table
                row-key="id"
                size="small"
                hover
                :loading="pageLoading"
                :data="reconcileReport?.odoo_only || []"
                :columns="odooColumns"
                :empty="t('这个筛选下没有差异。')"
              >
                <template #tracking_number="{ row }">{{ row.tracking_number || "—" }}</template>
                <template #kind="{ row }">{{ statusLabel(row.kind) }}</template>
                <template #link="{ row }">
                  <t-link v-if="row.odoo_url" theme="primary" :href="row.odoo_url" target="_blank">Odoo</t-link>
                </template>
              </t-table>
              <Pager
                :page="odooPage"
                :page-size="odooPageSize"
                :total="reconcileReport?.odoo_total || 0"
                @update:page="showOdooPage"
                @update:page-size="showOdooPageSize"
              />
            </t-card>
          </template>

          <template v-else-if="tab === 'rules'">
            <t-card>
              <article class="rules">
                <h3>{{ t("什么时候同步到 Odoo") }}</h3>
                <p>{{ t("每天按系统设置的香港时间自动拉取，手动点「同步该平台」或「同步当前站点」也会拉取（会先弹窗确认环境和范围）。「同步该平台」只下载所选平台的新文件（Burger 只刷新本地状态）；「同步当前站点」下载 CMC、EMTC、Westerman 的新文件。两者都会刷新本地清单、识别缺失文件，并按当前选中的 Odoo 环境回写一批 POD。回写和查询都使用系统设置里选中的 Odoo 地址，可以在测试和正式之间切换。页面上改出库单号只更新本系统绑定，不会写入 Odoo。") }}</p>
                <p>{{ t("Burger 由 Odoo 把文件推到收文件接口，文件会先保存下来，并按下面的规则写入。CMC、EMTC、Westerman 的回写在每次拉取和识别之后执行，每轮最多处理系统设置里的「批次大小」条。") }}</p>
                <h3>{{ t("写入 Odoo 的逻辑") }}</h3>
                <ul>
                  <li>{{ t("只写文件名解析出单号的文件。有唯一出库单号就用出库单号；没有唯一出库单号时，才用唯一运单号。单号待确认的文件不写。") }}</li>
                  <li>{{ t("写入位置是对应的 stock.tracking，内容是 POD 链接和签收时间。") }}</li>
                  <li>{{ t("带运单号时，先按运单号找跟踪记录。找到多条就不自动选，记为需人工处理。找到一条时，链接、签收时间、pod 状态和完成状态都已经是这份文件，就跳过；链接不同或字段不齐，就覆盖这一条。找不到运单，再按出库单号找出库单。") }}</li>
                  <li>{{ t("只有出库单号时，先找出库单。这张单下没有跟踪记录：Burger 会新建一条，运单号留空；CMC、EMTC、Westerman 不新建，记为需人工处理。正好一条时，写完整就跳过，否则覆盖。多于一条时不自动选，记为需人工处理。") }}</li>
                  <li>{{ t("同一张出库单、同一份 PDF，只要这条跟踪记录已经写完整，就不会再写一遍。") }}</li>
                  <li>{{ t("Odoo 里暂时找不到这张单时，按系统设置的重试间隔再试。需人工处理默认 7 天后再看一次。") }}</li>
                </ul>
                <h3>{{ t("当前默认模式") }}</h3>
                <p>{{ t("从 POD 文件信息里识别可回填主键。文本来自 file_name、source_path、local_path。默认 parse_only：不先查 Odoo。有唯一出库单号就用出库单号；没有唯一出库单号时，才用唯一运单号。定不下来的文件进入单号待确认，不进入 Odoo 回传清单。多单文件会拆成多条。手动点同步文件页的「重新识别文件名」只重算已有文件（选择平台时只处理该平台），不下载，也不回写 Odoo。") }}</p>
                <h3>{{ t("CMC OneDrive") }}</h3>
                <ul>
                  <li>{{ t("EU22114.pdf 识别为 WCB2B/OUT/22114。HK23898.pdf 识别为 WCB2C/OUT/23898。") }}</li>
                  <li>{{ t("支持 EU-22114、EU_22114、EU 22114 这类分隔符。") }}</li>
                  <li>{{ t("多单会拆开，例如 EU22080-82-83.pdf 识别为三张 WCB2B/OUT 出库单。") }}</li>
                  <li>{{ t("页码后缀不拆单，例如 EU22114-1.pdf、23735-2.pdf 仍是同一张 POD。") }}</li>
                  <li>{{ t("纯数字文件按 CMC B2B 出库，例如 23735.pdf 识别为 WCB2B/OUT/23735。") }}</li>
                  <li>{{ t("完整出库单号直接使用，例如 WHOUT15504、WCB2B/OUT/20655、WCB2C-OUT-23898。") }}</li>
                  <li>{{ t("退货和其他类型也会识别，例如 WBB2BRET01301、WCB2BRET01301、WRB2BRET01301、Other07400。") }}</li>
                </ul>
                <h3>{{ t("通用清洗") }}</h3>
                <ul>
                  <li>{{ t("候选值转大写，并去掉非字母数字字符。WCB2B/OUT/22114 规范成 WCB2BOUT22114。") }}</li>
                  <li>{{ t("同一个候选只保留一次。类似 20260430 的日期数字不会当作运单号。") }}</li>
                  <li>{{ t("出库单后面的噪声字母会去掉，例如 WCB2BOUT19782A 识别为 WCB2BOUT19782。") }}</li>
                  <li>{{ t("邮政运单的尾部字母会保留，例如 LA857793468NL、CF438625735NL。") }}</li>
                </ul>
                <h3>{{ t("EMTC Google Drive") }}</h3>
                <p>{{ t("主要识别运单号。2026-03-19_3SYZXG8293874.png 识别为 3SYZXG8293874。支持 3SHOHR 开头、邮政运单、字母数字运单，以及 8 到 24 位纯数字。") }}</p>
                <h3>{{ t("出库类型怎么计") }}</h3>
                <p>{{ t("单号里含 RET 计为退回，以 OTHER 开头计为其他出库，其余计为普通出库。当前数据里没有 other2ret 这一类，所以对账不单独计算它。") }}</p>
              </article>
            </t-card>
          </template>

          <template v-else-if="tab === 'history'">
            <t-card :title="t('同步记录')">
              <t-table row-key="id" size="small" hover :loading="pageLoading" :data="history.sync_runs" :columns="runColumns" :empty="t('还没有同步记录')">
                <template #trigger="{ row }">{{ row.trigger === "schedule" ? t("每天自动") : t("手动") }}</template>
                <template #status="{ row }">
                  <t-tag size="small" variant="light" :theme="tagTheme(row.status)">{{ statusLabel(row.status) }}</t-tag>
                </template>
                <template #message="{ row }">{{ localizeServerMessage(row.message) }}</template>
              </t-table>
              <Pager
                :page="runPage"
                :page-size="runPageSize"
                :total="history.sync_total || 0"
                @update:page="showRunPage"
                @update:page-size="showRunPageSize"
              />
            </t-card>
            <t-card :title="t('写入 Odoo')">
              <p class="muted">{{ t("这里是已经发生过的写入记录。每天自动拉取和手动同步都会按当前选中的 Odoo 环境回写。") }}</p>
              <t-table row-key="id" size="small" hover :loading="pageLoading" :data="history.push_logs" :columns="logColumns" :empty="t('还没有推送记录')">
                <template #odoo_picking_name="{ row }">{{ row.odoo_picking_name || "—" }}</template>
                <template #status="{ row }">
                  <t-tag size="small" variant="light" :theme="tagTheme(row.status)">{{ statusLabel(row.status) }}</t-tag>
                </template>
                <template #message="{ row }">{{ localizeServerMessage(row.message) }}</template>
              </t-table>
              <Pager
                :page="logPage"
                :page-size="logPageSize"
                :total="history.push_total || 0"
                @update:page="showLogPage"
                @update:page-size="showLogPageSize"
              />
            </t-card>
          </template>

          <template v-else>
            <t-card>
              <t-form :data="settings" label-align="top" layout="inline" @submit="saveSettings">
                <t-form-item :label="t('每天同步（香港时间，时）')" name="sync_hour">
                  <t-input-number v-model="settings.sync_hour" :min="0" :max="23" theme="normal" />
                </t-form-item>
                <t-form-item :label="t('分钟')" name="sync_minute">
                  <t-input-number v-model="settings.sync_minute" :min="0" :max="59" theme="normal" />
                </t-form-item>
                <t-form-item :label="t('批次大小')" name="batch_size">
                  <t-input-number v-model="settings.batch_size" :min="1" :max="5000" theme="normal" />
                </t-form-item>
                <t-form-item :label="t('重试间隔（小时）')" name="retry_interval_hours">
                  <t-input-number v-model="settings.retry_interval_hours" :min="1" :max="168" theme="normal" />
                </t-form-item>
                <t-form-item :label="t('Odoo 环境')" name="odoo_target">
                  <t-radio-group v-model="settings.odoo_target" variant="default-filled">
                    <t-radio-button v-for="item in odooTargets" :key="item.id" :value="item.id">{{ envLabel(item.id) }}</t-radio-button>
                  </t-radio-group>
                </t-form-item>
                <t-form-item label=" ">
                  <t-button theme="primary" type="submit" :loading="busy">{{ t("保存") }}</t-button>
                </t-form-item>
              </t-form>
              <p class="muted">
                {{ t("时区 {timezone}。回写和查询都使用当前 Odoo：{url}。保存后才会切换测试或正式，切换后会按新环境重建对账缓存。每次同步按「批次大小」回写一批。令牌不在这里修改。", {
                  timezone: settings.timezone,
                  url: currentOdooUrl || t("还没有网址"),
                }) }}
              </p>
            </t-card>
            <t-card :title="t('凭据状态')">
              <p class="muted">{{ t("点一行进入，可以查看是否已配置，并替换凭据。已经保存的令牌不会显示出来。") }}</p>
              <t-list split>
                <t-list-item v-for="item in secrets" :key="item.id" class="secret-row" @click="openSecret(item)">
                  <div class="cell-stack">
                    <span>{{ localizeServerMessage(item.name) }}</span>
                    <span class="muted">{{ secretSummary(item) }}</span>
                  </div>
                  <template #action>
                    <t-tag size="small" variant="light" :theme="item.configured ? 'success' : 'default'">
                      {{ item.configured ? t("已配置") : t("未配置") }}
                    </t-tag>
                    <span class="enter">{{ t("进入") }}</span>
                  </template>
                </t-list-item>
              </t-list>
            </t-card>
            <t-drawer v-model:visible="secretOpen" :header="localizeServerMessage(secretItem?.name) || t('凭据')" size="480px" :close-on-overlay-click="!busy">
              <p v-if="secretItem" class="muted">{{ localizeServerMessage(secretItem.hint) }}</p>
              <div v-if="secretItem?.environments?.length" class="secret-form">
                <section v-for="env in secretItem.environments" :key="env.id">
                  <h3>{{ envLabel(env.id) }}</h3>
                  <label>{{ t("网址") }}</label>
                  <t-input v-model="secretDraft.environments[env.id].base_url" />
                  <template v-for="field in env.fields" :key="field.key">
                    <label>{{ t(field.label) }}</label>
                    <t-input
                      v-model="secretDraft.environments[env.id][field.key]"
                      :type="field.secret ? 'password' : 'text'"
                      :placeholder="field.configured ? t('已配置，留空不修改') : t('未配置')"
                    />
                  </template>
                </section>
              </div>
              <div v-else-if="secretItem" class="secret-form">
                <template v-for="field in secretItem.fields" :key="field.key">
                  <label>{{ t(field.label) }}</label>
                  <t-input
                    v-model="secretDraft.fields[field.key]"
                    :type="field.secret ? 'password' : 'text'"
                    :placeholder="field.secret ? (field.configured ? t('已配置，留空不修改') : t('未配置')) : ''"
                  />
                </template>
              </div>
              <template #footer>
                <t-space>
                  <t-button variant="outline" :disabled="busy" @click="secretOpen = false">{{ t("取消") }}</t-button>
                  <t-button theme="primary" :loading="busy" @click="saveSecret">{{ t("保存") }}</t-button>
                </t-space>
              </template>
            </t-drawer>
          </template>
        </div>
      </t-content>
      <t-dialog
        v-model:visible="syncDialogOpen"
        :header="t('确认同步')"
        width="560px"
        :confirm-btn="{ content: t('开始同步'), loading: syncStarting }"
        :cancel-btn="{ content: t('取消'), disabled: syncStarting }"
        :close-on-overlay-click="!syncStarting"
        @confirm="confirmSync"
      >
        <div class="dialog-body">
          <p>{{ t("站点：") }}<strong>{{ site.toUpperCase() }}</strong></p>
          <p>{{ t("执行范围：") }}{{ syncScopeText }}</p>
          <p>
            {{ t("目标 Odoo 环境：") }}<strong>{{ odooEnvLabel }}</strong>
            <span class="muted">{{ currentOdooUrl }}</span>
          </p>
          <t-alert
            v-if="isProduction"
            theme="warning"
            :message="t('当前选择的是正式环境，本轮会写入正式 Odoo，请确认无误后再继续。')"
          />
          <t-alert
            v-else-if="site !== 'uk'"
            theme="info"
            :message="t('同步会下载新文件、导入清单、识别缺失文件，并尝试即时和批量回写 Odoo。')"
          />
        </div>
      </t-dialog>
      <t-dialog
        v-model:visible="fileHistoryOpen"
        :header="fileEvents ? t('{file_name} 的记录', { file_name: fileEvents.file_name }) : t('历史')"
        width="640px"
        :footer="false"
      >
        <div class="history-dialog-body">
          <p v-if="!fileEvents || fileEvents.events.length === 0" class="muted">{{ t("还没有下载、识别或推送记录。") }}</p>
          <t-list v-else split>
            <t-list-item v-for="(event, index) in fileEvents.events" :key="index">
              <div class="history-event">
                <div class="history-event-head">
                  <span>{{ event.at }}</span>
                  <t-tag size="small" variant="light">{{ t(event.kind) }}</t-tag>
                </div>
                <div class="history-event-message">{{ localizeServerMessage(event.message) }}</div>
              </div>
            </t-list-item>
          </t-list>
        </div>
      </t-dialog>
    </t-layout>
  </t-layout>
  </t-config-provider>
</template>
