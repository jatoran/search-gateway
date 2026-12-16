"use client";
import { Suspense, useEffect, useMemo, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import {
  BarChart,
  Bar,
  XAxis,
  YAxis,
  Tooltip,
  ResponsiveContainer,
  CartesianGrid,
} from "recharts";
import { EgressBadge, EgressPanel, type EgressRange } from "@extensions/egress";

type ProviderCaps = {
  name: string;
  display_name?: string;
  dashboard_url?: string | null;
  ops: string[];
  limits?: Record<string, any>;
  units?: Record<string, string>;
  pricing_usd?: Record<string, number>;
  filters?: string[];
  active_plan?: string;
  pricing_last_refreshed_at?: string | null;
  features?: string[];
  credits_per?: Record<string, any>;
};

type ProvidersResponse = { providers: ProviderCaps[]; schema_version: string };
type EffectiveLimitsResp = {
  providers: Record<string, any>;
  daily_usd_remaining?: number | null;
  budget_reset_at?: string | null;
};
type UsageBucket = {
  ts: string;
  requests: number;
  units_used: number;
  usd_estimate: number;
};
type UsageGroup = { group: Record<string, string>; buckets: UsageBucket[] };
type UsageGroupsResp = { groups: UsageGroup[] };
type CacheMetricsResp = {
  entries: number;
  size_bytes: number;
  hit_rate: number;
  hits: number;
  misses: number;
  stale_served: number;
  by_provider_action: Record<
    string,
    { hits: number; misses: number; hit_rate: number }
  >;
};
type RecentRequest = {
  ts: string;
  request_id: string;
  client_id: string;
  provider: string;
  action: string;
  request: any;
  response_meta: any;
  usd_estimate: number;
  latency_ms: number;
  http_status: number;
  error_code?: string | null;
};
type RecentRequestsResp = {
  requests: RecentRequest[];
  total_count: number;
  limit: number;
  offset: number;
};
type AppRow = {
  client_id: string;
  last_ts: number;
  first_ts: number;
  request_count: number;
  total_cost: number;
  total_units: number;
  avg_latency_ms: number;
  cache_hits: number;
  providers: string[];
};
type AppsResp = { apps: AppRow[] };

type EgressVpnResp = {
  vpn: {
    configured: boolean;
    proxy_url: string | null;
    default_routed_providers: string[];
    control_url: string;
    control_reachable: boolean;
    status: string;
    public_ip: string | null;
    country: string | null;
    city: string | null;
    region?: string;
    error?: string;
    egress: string;
    since: string;
    requests: number;
    active: boolean;
    by_provider: { provider: string; requests: number }[];
  };
  range: string;
};

type TabKey = "overview" | "providers" | "apps" | "egress" | "testing" | "admin";
const TAB_KEYS: TabKey[] = ["overview", "providers", "apps", "egress", "testing", "admin"];

const BASE_URL = "/gateway";

type TimeRange = "day" | "week" | "month" | "all";

function getTimeRangeParams(range: TimeRange): { start: string; end: string; interval: string; tz_offset: number } {
  const now = new Date();
  const end = now.toISOString();
  const tz_offset = now.getTimezoneOffset();
  let start: Date;
  let interval: string;

  switch (range) {
    case "day":
      start = new Date(now.getTime() - 24 * 60 * 60 * 1000);
      interval = "1h";
      break;
    case "week":
      start = new Date(now.getTime() - 7 * 24 * 60 * 60 * 1000);
      interval = "1d";
      break;
    case "month":
      start = new Date(now.getTime() - 30 * 24 * 60 * 60 * 1000);
      interval = "1d";
      break;
    case "all":
      start = new Date(now.getTime() - 365 * 24 * 60 * 60 * 1000);
      interval = "1d";
      break;
  }

  return { start: start.toISOString(), end, interval, tz_offset };
}

export default function DashboardPage() {
  return (
    <Suspense fallback={null}>
      <Dashboard />
    </Suspense>
  );
}

function Dashboard() {
  const [clientId, setClientId] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [providers, setProviders] = useState<ProviderCaps[]>([]);
  const [cacheStats, setCacheStats] = useState<CacheMetricsResp | null>(null);
  const [limits, setLimits] = useState<EffectiveLimitsResp | null>(null);
  const [usage, setUsage] = useState<UsageGroupsResp | null>(null);
  const [recent, setRecent] = useState<RecentRequestsResp | null>(null);
  const [hydrated, setHydrated] = useState(false);
  const [loading, setLoading] = useState(false);
  const [providerTimeRange, setProviderTimeRange] = useState<TimeRange>("day");
  const [providerUsage, setProviderUsage] = useState<UsageGroupsResp | null>(null);
  // Egress (VPN) tracking
  const [egressVpn, setEgressVpn] = useState<EgressVpnResp["vpn"] | null>(null);
  const [egressRange, setEgressRange] = useState<EgressRange>("month");
  const [egressRefresh, setEgressRefresh] = useState(0);
  const router = useRouter();
  const searchParams = useSearchParams();
  const rawTab = searchParams.get("tab");
  const tab: TabKey = (TAB_KEYS as readonly string[]).includes(rawTab ?? "")
    ? (rawTab as TabKey)
    : "overview";
  const selectedApp = searchParams.get("app");
  function navigate(next: { tab?: TabKey; app?: string | null }) {
    const sp = new URLSearchParams(Array.from(searchParams.entries()));
    if (next.tab !== undefined) sp.set("tab", next.tab);
    if (next.tab !== undefined && next.tab !== "apps") sp.delete("app");
    if (next.app === null) sp.delete("app");
    else if (next.app !== undefined) sp.set("app", next.app);
    const qs = sp.toString();
    router.replace(qs ? `/?${qs}` : "/", { scroll: false });
  }
  // Usage table pagination and filters
  const [usageLimit, setUsageLimit] = useState(20);
  const [usageOffset, setUsageOffset] = useState(0);
  const [filterProvider, setFilterProvider] = useState("");
  const [filterAction, setFilterAction] = useState("");
  const [filterStatus, setFilterStatus] = useState("");
  // Overview stacked chart
  const [overviewTimeRange, setOverviewTimeRange] = useState<TimeRange>("week");
  const [overviewUsage, setOverviewUsage] = useState<UsageGroupsResp | null>(null);
  type OverviewGroupBy = "provider" | "project";
  const [overviewGroupBy, setOverviewGroupBy] = useState<OverviewGroupBy>(() => {
    if (typeof window !== "undefined") {
      return (localStorage.getItem("sg_overview_group_by") as OverviewGroupBy) || "provider";
    }
    return "provider";
  });
  // Provider stats (cached vs actual)
  const [providerStats, setProviderStats] = useState<Record<string, { total_requests: number, actual_requests: number, cached_requests: number, cost: number }> | null>(null);
  // Brave tier stats
  const [braveTiers, setBraveTiers] = useState<{
    month: string;
    free_tier: { count: number; monthly_cap: number; remaining: number };
    base_ai_tier: { count: number; free_quota: number; free_remaining: number; billable_requests: number; billable_cost_usd: number };
    total_requests: number;
  } | null>(null);

  // Testing tab state
  type TestHistoryItem = {
    id: string;
    timestamp: Date;
    operation: string;
    provider: string;
    latencyMs: number;
    status: number;
    cached: boolean;
    request: any;
    response: any;
  };
  const [testOperation, setTestOperation] = useState("search:web");
  const [testProvider, setTestProvider] = useState("auto");
  const [testQuery, setTestQuery] = useState("");
  const [testUrls, setTestUrls] = useState("");
  const [testMaxResults, setTestMaxResults] = useState(10);
  const [testCacheMode, setTestCacheMode] = useState("bypass");
  const [testKind, setTestKind] = useState("web");
  const [testFormat, setTestFormat] = useState("markdown");
  const [testRender, setTestRender] = useState("auto");
  const [testIncludeDomains, setTestIncludeDomains] = useState("");
  const [testExcludeDomains, setTestExcludeDomains] = useState("");
  const [testInstructions, setTestInstructions] = useState("");
  const [testExecuting, setTestExecuting] = useState(false);
  const [testResponse, setTestResponse] = useState<any>(null);
  const [testError, setTestError] = useState<string | null>(null);
  const [testHistory, setTestHistory] = useState<TestHistoryItem[]>([]);
  const [testShowAdvanced, setTestShowAdvanced] = useState(false);
  const [operationsMap, setOperationsMap] = useState<Record<string, any>>({});
  // Advanced Extract Options
  const [testHeaders, setTestHeaders] = useState("");
  const [testWaitUntil, setTestWaitUntil] = useState("load");
  const [testWaitForSelector, setTestWaitForSelector] = useState("");
  const [testTimeoutMs, setTestTimeoutMs] = useState(30000);
  const [testIncludeHtml, setTestIncludeHtml] = useState(false);
  const [testShowExtractAdvanced, setTestShowExtractAdvanced] = useState(false);

  const headers = useMemo(() => {
    const h: Record<string, string> = {};
    if (clientId) h["X-Client-Id"] = clientId;
    if (apiKey) h["X-Api-Key"] = apiKey;
    return h;
  }, [clientId, apiKey]);

  useEffect(() => {
    const cid = localStorage.getItem("sg_client_id") || "";
    const ak = localStorage.getItem("sg_api_key") || "";
    setClientId(cid);
    setApiKey(ak);
    setHydrated(true);
  }, []);

  async function fetchJson(path: string, opts?: RequestInit) {
    const res = await fetch(`${BASE_URL}${path}`, {
      ...opts,
      headers: { ...(opts?.headers || {}), ...headers },
    });
    if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
    return res.json();
  }

  async function loadAll() {
    setLoading(true);
    try {
      const now = new Date();
      const end = now.toISOString();
      const start = new Date(now.getTime() - 24 * 60 * 60 * 1000).toISOString();
      const tz_offset = now.getTimezoneOffset();
      const usagePath = clientId
        ? `/v1/metrics/usage?start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}&group_by=provider,action&client_id=${encodeURIComponent(clientId)}&tz_offset=${tz_offset}`
        : `/v1/metrics/usage?start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}&group_by=provider,action&tz_offset=${tz_offset}`;
      const [p, c, l, u, r, ps, bt] = await Promise.all([
        fetchJson("/v1/providers"),
        fetchJson("/v1/metrics/cache").catch(() => null),
        clientId
          ? fetchJson(`/v1/limits/effective?client_id=${encodeURIComponent(clientId)}`)
          : Promise.resolve(null),
        fetchJson(usagePath + `&include_latencies=true`).catch(() => null),
        fetchJson(`/v1/metrics/requests?limit=50${clientId ? `&client_id=${encodeURIComponent(clientId)}` : ''}`).catch(() => null),
        fetchJson("/v1/providers/stats").catch(() => null),
        fetchJson("/v1/providers/brave/tiers").catch(() => null),
      ]);
      setProviders((p as ProvidersResponse).providers || []);
      setCacheStats(c as CacheMetricsResp | null);
      setLimits(l as EffectiveLimitsResp | null);
      setUsage(u as UsageGroupsResp | null);
      setRecent(r as RecentRequestsResp | null);
      setProviderStats(ps as Record<string, { total_requests: number, actual_requests: number, cached_requests: number, cost: number }> | null);
      setBraveTiers(bt as typeof braveTiers);
      // Egress summary (for the always-visible header chip)
      void loadEgress(egressRange);
    } catch (e) {
      console.error(e);
    } finally {
      setLoading(false);
    }
  }

  async function loadUsageTable() {
    try {
      let path = `/v1/metrics/requests?limit=${usageLimit}&offset=${usageOffset}`;
      if (clientId) path += `&client_id=${encodeURIComponent(clientId)}`;
      if (filterProvider) path += `&provider=${encodeURIComponent(filterProvider)}`;
      if (filterAction) path += `&action=${encodeURIComponent(filterAction)}`;
      if (filterStatus) path += `&status=${encodeURIComponent(filterStatus)}`;
      const r = await fetchJson(path);
      setRecent(r as RecentRequestsResp);
      return r;
    } catch (e) {
      console.error(e);
      return null;
    }
  }

  async function loadProviderUsage(range: TimeRange) {
    try {
      const { start, end, interval, tz_offset } = getTimeRangeParams(range);
      const path = clientId
        ? `/v1/metrics/usage?start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}&group_by=provider&interval=${interval}&tz_offset=${tz_offset}&client_id=${encodeURIComponent(clientId)}`
        : `/v1/metrics/usage?start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}&group_by=provider&interval=${interval}&tz_offset=${tz_offset}`;
      const data = await fetchJson(path);
      setProviderUsage(data as UsageGroupsResp);
    } catch (e) {
      console.error(e);
    }
  }

  async function loadOverviewUsage(range: TimeRange, groupBy: OverviewGroupBy = overviewGroupBy) {
    try {
      const { start, end, interval, tz_offset } = getTimeRangeParams(range);
      const gb = groupBy === "project" ? "client_id" : "provider";
      const path = clientId
        ? `/v1/metrics/usage?start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}&group_by=${gb}&interval=${interval}&tz_offset=${tz_offset}&client_id=${encodeURIComponent(clientId)}`
        : `/v1/metrics/usage?start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}&group_by=${gb}&interval=${interval}&tz_offset=${tz_offset}`;
      const data = await fetchJson(path);
      setOverviewUsage(data as UsageGroupsResp);
    } catch (e) {
      console.error(e);
    }
  }

  async function loadEgress(range: EgressRange = egressRange) {
    setEgressRefresh((n) => n + 1);
    const v = await fetchJson(`/v1/egress/vpn?range=${range}`).catch(() => null);
    if (v) setEgressVpn((v as EgressVpnResp).vpn);
  }

  // Apps tab state
  const [appsList, setAppsList] = useState<AppRow[] | null>(null);
  const [appsTimeRange, setAppsTimeRange] = useState<TimeRange>("week");
  const [appDetailTimeRange, setAppDetailTimeRange] = useState<TimeRange>("week");
  const [appDetailUsage, setAppDetailUsage] = useState<UsageGroupsResp | null>(null);
  const [appDetailProviders, setAppDetailProviders] = useState<UsageGroupsResp | null>(null);
  const [appDetailActions, setAppDetailActions] = useState<UsageGroupsResp | null>(null);
  const [appDetailRequests, setAppDetailRequests] = useState<RecentRequestsResp | null>(null);
  const [appDetailLimit, setAppDetailLimit] = useState(20);
  const [appDetailOffset, setAppDetailOffset] = useState(0);

  async function loadAppsList(range: TimeRange) {
    try {
      const { start, end } = getTimeRangeParams(range);
      const data = await fetchJson(
        `/v1/metrics/apps?start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}`,
      );
      setAppsList((data as AppsResp).apps || []);
    } catch (e) {
      console.error(e);
      setAppsList([]);
    }
  }

  async function loadAppDetail(app: string, range: TimeRange) {
    try {
      const { start, end, interval, tz_offset } = getTimeRangeParams(range);
      const qsBase = `start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}&interval=${interval}&tz_offset=${tz_offset}&client_id=${encodeURIComponent(app)}`;
      const [byProvider, byAction] = await Promise.all([
        fetchJson(`/v1/metrics/usage?${qsBase}&group_by=provider`),
        fetchJson(`/v1/metrics/usage?${qsBase}&group_by=action`),
      ]);
      setAppDetailUsage(byProvider as UsageGroupsResp);
      setAppDetailProviders(byProvider as UsageGroupsResp);
      setAppDetailActions(byAction as UsageGroupsResp);
    } catch (e) {
      console.error(e);
    }
  }

  async function loadAppDetailRequests(app: string) {
    try {
      const data = await fetchJson(
        `/v1/metrics/requests?client_id=${encodeURIComponent(app)}&limit=${appDetailLimit}&offset=${appDetailOffset}`,
      );
      setAppDetailRequests(data as RecentRequestsResp);
    } catch (e) {
      console.error(e);
    }
  }

  function saveCreds() {
    localStorage.setItem("sg_client_id", clientId);
    localStorage.setItem("sg_api_key", apiKey);
    loadAll();
  }

  useEffect(() => {
    loadAll();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!hydrated) return;
    if (clientId) {
      loadAll();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [clientId, apiKey, hydrated]);

  useEffect(() => {
    if (tab === "providers") {
      loadProviderUsage(providerTimeRange);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [providerTimeRange, tab]);

  // Reload usage table when filters or pagination change
  useEffect(() => {
    if (hydrated) {
      loadUsageTable();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [usageLimit, usageOffset, filterProvider, filterAction, filterStatus]);

  // Load overview stacked chart when time range or group-by changes or on overview tab
  useEffect(() => {
    if (hydrated && tab === "overview") {
      loadOverviewUsage(overviewTimeRange, overviewGroupBy);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [overviewTimeRange, overviewGroupBy, tab, hydrated]);

  // Egress tab: (re)load usage on entry or when the range changes
  useEffect(() => {
    if (hydrated && tab === "egress") {
      loadEgress(egressRange);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab, egressRange, hydrated]);

  // Apps list: load when entering Apps tab without a selected app, or when range changes
  useEffect(() => {
    if (hydrated && tab === "apps" && !selectedApp) {
      loadAppsList(appsTimeRange);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab, selectedApp, appsTimeRange, hydrated]);

  // App detail aggregates: load when an app is selected or range changes
  useEffect(() => {
    if (hydrated && tab === "apps" && selectedApp) {
      loadAppDetail(selectedApp, appDetailTimeRange);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab, selectedApp, appDetailTimeRange, hydrated]);

  // App detail recent requests: also reacts to pagination
  useEffect(() => {
    if (hydrated && tab === "apps" && selectedApp) {
      loadAppDetailRequests(selectedApp);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab, selectedApp, appDetailLimit, appDetailOffset, hydrated]);

  // Reset app-detail pagination when switching apps
  useEffect(() => {
    setAppDetailOffset(0);
  }, [selectedApp]);

  function summarizeTotals() {
    const out = { requests: 0, usd: 0, avg_ms: 0 };
    if (!usage) return out;
    let totalReq = 0,
      totalUsd = 0,
      sumAvg = 0,
      avgCount = 0;
    for (const g of usage.groups || []) {
      for (const b of g.buckets || []) {
        totalReq += b.requests || 0;
        totalUsd += b.usd_estimate || 0;
        if ((b as any).avg_ms != null) {
          sumAvg += (b as any).avg_ms;
          avgCount++;
        }
      }
    }
    out.requests = totalReq;
    out.usd = totalUsd;
    out.avg_ms = avgCount ? sumAvg / avgCount : 0;
    return out;
  }

  // Load operations map for testing tab
  async function loadOperationsMap() {
    try {
      const data = await fetchJson("/v1/providers/operations");
      setOperationsMap(data.operations || data || {});
    } catch (e) {
      console.error("Failed to load operations:", e);
    }
  }

  useEffect(() => {
    if (tab === "testing" && Object.keys(operationsMap).length === 0) {
      loadOperationsMap();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab]);

  // Get providers for selected operation
  function getProvidersForOperation(op: string): string[] {
    const entry = operationsMap[op];
    if (!entry) return [];
    // API returns {providers: [...], default: string, count: number}
    if (typeof entry === "object" && Array.isArray((entry as any).providers)) {
      return (entry as any).providers;
    }
    // Fallback if it's already an array
    return Array.isArray(entry) ? entry : [];
  }

  // Execute test request
  async function executeTest() {
    setTestExecuting(true);
    setTestError(null);
    setTestResponse(null);
    const startTime = Date.now();

    try {
      let endpoint = "";
      let body: any = {};
      const baseHeaders: Record<string, string> = {
        "Content-Type": "application/json",
        ...headers,
      };
      // Default client ID if not set
      if (!baseHeaders["X-Client-Id"]) {
        baseHeaders["X-Client-Id"] = "testing-ui";
      }

      const opType = testOperation.split(":")[0];

      if (opType === "search") {
        endpoint = "/v1/search";
        body = {
          query: testQuery,
          provider: testProvider === "auto" ? undefined : testProvider,
          operation: testOperation,
          options: {
            max_results: testMaxResults,
            cache_mode: testCacheMode,
            kind: testKind,
          },
          filters: {} as any,
        };
        if (testIncludeDomains.trim()) {
          body.filters.include_domains = testIncludeDomains.split(",").map((d: string) => d.trim());
        }
        if (testExcludeDomains.trim()) {
          body.filters.exclude_domains = testExcludeDomains.split(",").map((d: string) => d.trim());
        }
      } else if (opType === "extract") {
        endpoint = "/v1/extract";
        const urlList = testUrls.split("\n").map((u: string) => u.trim()).filter(Boolean);
        // Parse headers from JSON string
        let parsedHeaders: Record<string, string> | undefined;
        if (testHeaders.trim()) {
          try {
            parsedHeaders = JSON.parse(testHeaders);
          } catch {
            parsedHeaders = undefined; // Invalid JSON, skip headers
          }
        }
        body = {
          urls: urlList,
          provider: testProvider === "auto" ? undefined : testProvider,
          options: {
            format: testFormat,
            render: testRender,
            cache_mode: testCacheMode,
            wait_until: testWaitUntil !== "load" ? testWaitUntil : undefined,
            wait_for_selector: testWaitForSelector.trim() || undefined,
            timeout_ms: testTimeoutMs !== 30000 ? testTimeoutMs : undefined,
            include_html: testIncludeHtml || undefined,
            headers: parsedHeaders,
          },
        };
      } else if (testOperation === "map:site") {
        endpoint = "/v1/map";
        body = {
          url: testUrls.split("\n")[0]?.trim() || "",
          provider: testProvider === "auto" ? "tavily" : testProvider,
        };
      } else if (testOperation === "crawl:site") {
        endpoint = "/v1/crawl";
        const urlList = testUrls.split("\n").map((u: string) => u.trim()).filter(Boolean);
        body = {
          seed_urls: urlList,
          provider: testProvider === "auto" ? "tavily" : testProvider,
          instructions: testInstructions || undefined,
        };
      } else if (testOperation === "suggest") {
        endpoint = "/v1/suggest";
        body = {
          query: testQuery,
          provider: testProvider === "auto" ? "duckduckgo" : testProvider,
        };
      } else if (testOperation === "ai:grounding") {
        endpoint = "/v1/grounding";
        body = {
          query: testQuery,
          provider: testProvider === "auto" ? "duckduckgo" : testProvider,
        };
      }

      const res = await fetch(`${BASE_URL}${endpoint}`, {
        method: "POST",
        headers: baseHeaders,
        body: JSON.stringify(body),
      });

      const latencyMs = Date.now() - startTime;
      const responseData = await res.json();

      setTestResponse({
        status: res.status,
        latencyMs,
        provider: responseData.provider || testProvider,
        cached: responseData.cached || responseData.cache_hit || false,
        data: responseData,
      });

      // Add to history (keep last 10)
      const historyItem: TestHistoryItem = {
        id: crypto.randomUUID(),
        timestamp: new Date(),
        operation: testOperation,
        provider: responseData.provider || testProvider,
        latencyMs,
        status: res.status,
        cached: responseData.cached || responseData.cache_hit || false,
        request: body,
        response: responseData,
      };
      setTestHistory((prev) => [historyItem, ...prev.slice(0, 9)]);

    } catch (e: any) {
      setTestError(e.message || "Request failed");
    } finally {
      setTestExecuting(false);
    }
  }

  // Load history item into form
  function loadHistoryItem(item: TestHistoryItem) {
    setTestOperation(item.operation);
    setTestProvider(item.provider);
    if (item.request.query) setTestQuery(item.request.query);
    if (item.request.urls) setTestUrls(item.request.urls.join("\n"));
    if (item.request.options?.max_results) setTestMaxResults(item.request.options.max_results);
    if (item.request.options?.cache_mode) setTestCacheMode(item.request.options.cache_mode);
    setTestResponse({
      status: item.status,
      latencyMs: item.latencyMs,
      provider: item.provider,
      cached: item.cached,
      data: item.response,
    });
  }

  // Colors for providers in stacked chart
  const PROVIDER_COLORS: Record<string, string> = {
    brave: "#f97316",    // orange
    tavily: "#3b82f6",   // blue
    headless: "#8b5cf6", // purple
    jina: "#10b981",     // emerald
    exa: "#ec4899",      // pink
    searxng: "#6366f1",  // indigo
  };

  const SERIES_PALETTE = [
    "#f97316", "#3b82f6", "#8b5cf6", "#10b981", "#ec4899",
    "#6366f1", "#eab308", "#14b8a6", "#f43f5e", "#a855f7",
    "#22c55e", "#0ea5e9", "#d946ef", "#84cc16", "#f59e0b",
  ];

  function getSeriesColor(name: string, index: number): string {
    if (overviewGroupBy === "provider") {
      return PROVIDER_COLORS[name] || SERIES_PALETTE[index % SERIES_PALETTE.length];
    }
    return SERIES_PALETTE[index % SERIES_PALETTE.length];
  }

  function getStackedChartData() {
    if (!overviewUsage?.groups) return { data: [], series: [] as string[] };

    const { interval } = getTimeRangeParams(overviewTimeRange);
    const isHourly = interval === "1h";

    // Collect all unique series keys (provider names or client/app IDs)
    const groupKey = overviewGroupBy === "project" ? "client_id" : "provider";
    const fallbackLabel = overviewGroupBy === "project" ? "(unknown)" : "unknown";
    const seriesSet = new Set<string>();
    for (const g of overviewUsage.groups) {
      seriesSet.add(g.group?.[groupKey] || fallbackLabel);
    }
    const seriesList = Array.from(seriesSet).sort();

    // Determine date range
    let startDate: Date;
    let endDate = new Date();
    const { start } = getTimeRangeParams(overviewTimeRange);
    startDate = new Date(start);

    // Generate all time labels
    const allLabels: string[] = [];
    const current = new Date(startDate);
    while (current <= endDate) {
      const label = isHourly
        ? current.toLocaleTimeString("en-US", { hour: "numeric" })
        : current.toLocaleDateString("en-US", { month: "short", day: "numeric" });
      allLabels.push(label);
      if (isHourly) {
        current.setHours(current.getHours() + 1);
      } else {
        current.setDate(current.getDate() + 1);
      }
    }

    // Build a map: label -> { series1: count, series2: count, ... }
    const dataMap = new Map<string, Record<string, number>>();
    for (const label of allLabels) {
      dataMap.set(label, {});
    }

    for (const g of overviewUsage.groups) {
      const seriesName = g.group?.[groupKey] || fallbackLabel;
      for (const b of g.buckets) {
        const d = new Date(typeof b.ts === "number" ? b.ts * 1000 : b.ts);
        const label = isHourly
          ? d.toLocaleTimeString("en-US", { hour: "numeric" })
          : d.toLocaleDateString("en-US", { month: "short", day: "numeric" });
        if (dataMap.has(label)) {
          const entry = dataMap.get(label)!;
          entry[seriesName] = (entry[seriesName] || 0) + (b.requests || 0);
        }
      }
    }

    // Convert to array format for Recharts
    const data = allLabels.map((label) => ({
      date: label,
      ...dataMap.get(label),
    }));

    return { data, series: seriesList };
  }

  function getProviderChartData(providerName: string) {
    if (!providerUsage) return [];
    const group = providerUsage.groups?.find((g) => g.group?.provider === providerName);

    const { interval } = getTimeRangeParams(providerTimeRange);
    const isHourly = interval === "1h";

    // For "all time", derive range from actual data; otherwise use fixed range
    let startDate: Date;
    let endDate = new Date();

    if (providerTimeRange === "all" && group && group.buckets.length > 0) {
      // Find min/max timestamps from actual data
      let minTs = Infinity;
      let maxTs = -Infinity;
      for (const b of group.buckets) {
        const ts = typeof b.ts === "number" ? b.ts * 1000 : new Date(b.ts).getTime();
        minTs = Math.min(minTs, ts);
        maxTs = Math.max(maxTs, ts);
      }
      startDate = new Date(minTs);
      endDate = new Date(maxTs);
    } else {
      const { start } = getTimeRangeParams(providerTimeRange);
      startDate = new Date(start);
    }

    // Generate all dates in range
    const allDates: string[] = [];
    const current = new Date(startDate);
    while (current <= endDate) {
      const label = isHourly
        ? current.toLocaleTimeString("en-US", { hour: "numeric" })
        : current.toLocaleDateString("en-US", { month: "short", day: "numeric" });
      allDates.push(label);
      if (isHourly) {
        current.setHours(current.getHours() + 1);
      } else {
        current.setDate(current.getDate() + 1);
      }
    }

    // Create map of existing data
    const dataMap = new Map<string, { requests: number; cost: number }>();
    if (group) {
      for (const b of group.buckets) {
        const d = new Date(typeof b.ts === "number" ? b.ts * 1000 : b.ts);
        const label = isHourly
          ? d.toLocaleTimeString("en-US", { hour: "numeric" })
          : d.toLocaleDateString("en-US", { month: "short", day: "numeric" });
        const existing = dataMap.get(label) || { requests: 0, cost: 0 };
        dataMap.set(label, {
          requests: existing.requests + (b.requests || 0),
          cost: existing.cost + (b.usd_estimate || 0),
        });
      }
    }

    // Fill all dates with data or zeros
    return allDates.map((time) => ({
      time,
      requests: dataMap.get(time)?.requests || 0,
      cost: dataMap.get(time)?.cost || 0,
    }));
  }

  function getProviderTotals(providerName: string) {
    if (!providerUsage) return { requests: 0, cost: 0 };
    const group = providerUsage.groups?.find((g) => g.group?.provider === providerName);
    if (!group) return { requests: 0, cost: 0 };
    let requests = 0, cost = 0;
    for (const b of group.buckets) {
      requests += b.requests || 0;
      cost += b.usd_estimate || 0;
    }
    return { requests, cost };
  }



  return (
    <div className="min-h-screen">
      <header className="sticky top-0 z-10 border-b border-slate-800 bg-slate-900/80 backdrop-blur">
        <div className="mx-auto flex max-w-7xl items-center justify-between px-4 py-3">
          <div className="flex items-center gap-3">
            <h1 className="text-lg font-semibold">Search Gateway Dashboard</h1>
            {egressVpn && (
              <button
                onClick={() => navigate({ tab: "egress" })}
                title="Egress: VPN status"
                className="hidden items-center gap-3 rounded-md border border-slate-700 bg-slate-800/60 px-2.5 py-1 text-xs hover:bg-slate-800 sm:flex"
              >
                <EgressBadge load={fetchJson} range={egressRange} refresh={egressRefresh} />
                <span className="flex items-center gap-1.5">
                  <span className={`h-2 w-2 rounded-full ${!egressVpn.configured ? "bg-slate-600" :
                    !egressVpn.control_reachable ? "bg-amber-400" :
                      egressVpn.active ? "bg-emerald-400" : "bg-slate-500"
                    }`} />
                  <span className="text-slate-300">
                    VPN {!egressVpn.configured ? "off" :
                      !egressVpn.control_reachable ? "?" :
                        egressVpn.active ? "active" : "idle"}
                  </span>
                </span>
              </button>
            )}
          </div>
          <nav className="flex items-center gap-4 text-sm">
            {TAB_KEYS.map((k) => (
              <button
                key={k}
                className={`px-3 py-1.5 rounded-md capitalize ${tab === k ? "bg-slate-700 text-white" : "hover:bg-slate-800 text-slate-300"
                  }`}
                onClick={() => navigate({ tab: k })}
              >
                {k}
              </button>
            ))}
          </nav>
        </div>
      </header>

      <main className="mx-auto max-w-7xl px-4 py-6">
        {/* Overview Tab */}
        {tab === "overview" && (
          <>
            {/* Summary Cards */}
            <section className="mb-6 grid grid-cols-1 gap-4 sm:grid-cols-3">
              {(() => {
                const t = summarizeTotals();
                return (
                  <>
                    <div className="rounded-lg border border-slate-700 bg-slate-800/50 p-4">
                      <div className="text-sm text-slate-400">Providers</div>
                      <div className="text-2xl font-semibold text-slate-100">
                        {providers.length}
                      </div>
                    </div>
                    <div className="rounded-lg border border-slate-700 bg-slate-800/50 p-4">
                      <div className="text-sm text-slate-400">Requests (24h)</div>
                      <div className="text-2xl font-semibold text-slate-100">
                        {t.requests.toLocaleString()}
                      </div>
                    </div>
                    <div className="rounded-lg border border-slate-700 bg-slate-800/50 p-4">
                      <div className="text-sm text-slate-400">Cost (24h)</div>
                      <div className="text-2xl font-semibold text-slate-100">
                        ${t.usd.toFixed(4)}
                      </div>
                    </div>
                  </>
                );
              })()}
            </section>

            {/* Cache Stats - Thin Row */}
            {cacheStats && (
              <section className="mb-4">
                <div className="flex items-center gap-6 rounded-lg border border-slate-700 bg-slate-800/30 px-4 py-2.5 text-sm">
                  <span className="text-slate-400">Cache:</span>
                  <span>
                    <span className="text-slate-300">{cacheStats.entries}</span>{" "}
                    <span className="text-slate-500">entries</span>
                  </span>
                  <span>
                    <span className="text-slate-300">
                      {Math.round(cacheStats.size_bytes / 1024 / 1024)} MB
                    </span>
                  </span>
                  <span>
                    <span className="text-emerald-400">
                      {(cacheStats.hit_rate * 100).toFixed(1)}%
                    </span>{" "}
                    <span className="text-slate-500">hit rate</span>
                  </span>
                  <span>
                    <span className="text-slate-300">{cacheStats.hits}</span>{" "}
                    <span className="text-slate-500">hits</span>
                  </span>
                  <span>
                    <span className="text-slate-300">{cacheStats.misses}</span>{" "}
                    <span className="text-slate-500">misses</span>
                  </span>
                  <span>
                    <span className="text-amber-400">{cacheStats.stale_served}</span>{" "}
                    <span className="text-slate-500">stale</span>
                  </span>
                </div>
              </section>
            )}

            {/* Stacked Bar Chart - Usage by Provider/Project */}
            <section className="mb-6">
              <div className="rounded-lg border border-slate-700 bg-slate-800/50 p-4">
                <div className="mb-3 flex items-center justify-between">
                  <div className="flex items-center gap-3">
                    <div className="text-sm font-medium text-slate-300">Usage by</div>
                    <div className="flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-800/50 p-1">
                      {(["provider", "project"] as OverviewGroupBy[]).map((g) => (
                        <button
                          key={g}
                          className={`px-3 py-1 text-xs rounded capitalize ${overviewGroupBy === g
                            ? "bg-slate-600 text-white"
                            : "text-slate-400 hover:text-slate-200"
                            }`}
                          onClick={() => {
                            setOverviewGroupBy(g);
                            localStorage.setItem("sg_overview_group_by", g);
                          }}
                        >
                          {g}
                        </button>
                      ))}
                    </div>
                  </div>
                  <div className="flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-800/50 p-1">
                    {(["day", "week", "month", "all"] as TimeRange[]).map((r) => (
                      <button
                        key={r}
                        className={`px-3 py-1 text-xs rounded capitalize ${overviewTimeRange === r
                          ? "bg-slate-600 text-white"
                          : "text-slate-400 hover:text-slate-200"
                          }`}
                        onClick={() => setOverviewTimeRange(r)}
                      >
                        {r === "all" ? "All" : r === "day" ? "24h" : r === "week" ? "7d" : "30d"}
                      </button>
                    ))}
                  </div>
                </div>
                {(() => {
                  const { data, series } = getStackedChartData();
                  if (data.length === 0) {
                    return (
                      <div className="h-48 flex items-center justify-center text-slate-500 text-sm">
                        No usage data for this period
                      </div>
                    );
                  }
                  return (
                    <div className="h-48">
                      <ResponsiveContainer width="100%" height="100%">
                        <BarChart data={data}>
                          <CartesianGrid strokeDasharray="3 3" stroke="#334155" />
                          <XAxis
                            dataKey="date"
                            tick={{ fill: "#94a3b8", fontSize: 10 }}
                            axisLine={{ stroke: "#475569" }}
                          />
                          <YAxis
                            tick={{ fill: "#94a3b8", fontSize: 10 }}
                            axisLine={{ stroke: "#475569" }}
                          />
                          <Tooltip
                            contentStyle={{
                              backgroundColor: "#1e293b",
                              border: "1px solid #334155",
                              borderRadius: "8px",
                            }}
                            labelStyle={{ color: "#e2e8f0" }}
                          />
                          {series.map((name, i) => (
                            <Bar
                              key={name}
                              dataKey={name}
                              stackId="a"
                              fill={getSeriesColor(name, i)}
                              name={name}
                            />
                          ))}
                        </BarChart>
                      </ResponsiveContainer>
                    </div>
                  );
                })()}
                {/* Legend */}
                {(() => {
                  const { series } = getStackedChartData();
                  if (series.length === 0) return null;
                  return (
                    <div className="mt-3 flex flex-wrap items-center gap-4 text-xs">
                      {series.map((name, i) => (
                        <div key={name} className="flex items-center gap-1.5">
                          <div
                            className="w-3 h-3 rounded"
                            style={{ backgroundColor: getSeriesColor(name, i) }}
                          />
                          <span className="text-slate-300">{name}</span>
                        </div>
                      ))}
                    </div>
                  );
                })()}
              </div>
            </section>

            {/* Usage - Full Width */}
            <section className="mb-6">
              <div className="rounded-lg border border-slate-700 bg-slate-800/50 p-4">
                {/* Header with filters */}
                <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
                  <div className="text-sm font-medium text-slate-300">Usage</div>
                  <div className="flex flex-wrap items-center gap-2">
                    {/* Provider filter */}
                    <select
                      className="rounded border border-slate-600 bg-slate-700 px-2 py-1 text-xs text-slate-200"
                      value={filterProvider}
                      onChange={(e) => { setFilterProvider(e.target.value); setUsageOffset(0); }}
                    >
                      <option value="">All Providers</option>
                      {providers.map((p) => (
                        <option key={p.name} value={p.name}>{p.name}</option>
                      ))}
                    </select>
                    {/* Action filter */}
                    <select
                      className="rounded border border-slate-600 bg-slate-700 px-2 py-1 text-xs text-slate-200"
                      value={filterAction}
                      onChange={(e) => { setFilterAction(e.target.value); setUsageOffset(0); }}
                    >
                      <option value="">All Actions</option>
                      <option value="search">search</option>
                      <option value="extract">extract</option>
                      <option value="map">map</option>
                      <option value="crawl">crawl</option>
                    </select>
                    {/* Status filter */}
                    <select
                      className="rounded border border-slate-600 bg-slate-700 px-2 py-1 text-xs text-slate-200"
                      value={filterStatus}
                      onChange={(e) => { setFilterStatus(e.target.value); setUsageOffset(0); }}
                    >
                      <option value="">All Status</option>
                      <option value="success">Success</option>
                      <option value="error">Error</option>
                    </select>
                    {/* Page size */}
                    <select
                      className="rounded border border-slate-600 bg-slate-700 px-2 py-1 text-xs text-slate-200"
                      value={usageLimit}
                      onChange={(e) => { setUsageLimit(Number(e.target.value)); setUsageOffset(0); }}
                    >
                      <option value={10}>10</option>
                      <option value={20}>20</option>
                      <option value={50}>50</option>
                      <option value={100}>100</option>
                      <option value={250}>250</option>
                    </select>
                  </div>
                </div>
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-sm">
                    <thead className="text-slate-400 border-b border-slate-700">
                      <tr>
                        <th className="pb-2 pr-4 font-medium">Time</th>
                        <th className="pb-2 pr-4 font-medium">App</th>
                        <th className="pb-2 pr-4 font-medium">Provider</th>
                        <th className="pb-2 pr-4 font-medium">Action</th>
                        <th className="pb-2 pr-4 font-medium">Query / URL</th>
                        <th className="pb-2 pr-4 font-medium text-right">Items</th>
                        <th className="pb-2 pr-4 font-medium text-right">ms</th>
                        <th className="pb-2 pr-4 font-medium text-right">Cost</th>
                        <th className="pb-2 font-medium text-right">Status</th>
                      </tr>
                    </thead>
                    <tbody className="text-slate-200">
                      {(recent?.requests || []).map((r, idx) => {
                        const q =
                          r.request?.query ||
                          (Array.isArray(r.request?.urls) ? r.request.urls[0] : "");
                        const items = r.response_meta?.items_count ?? "";
                        const isError = r.http_status >= 400;
                        return (
                          <tr
                            key={r.request_id + idx}
                            className="border-t border-slate-700/50 hover:bg-slate-700/20"
                          >
                            <td className="py-2 pr-4 whitespace-nowrap text-slate-400">
                              {new Date(r.ts).toLocaleTimeString()}
                            </td>
                            <td className="py-2 pr-4">
                              {r.client_id ? (
                                <button
                                  type="button"
                                  className="inline-flex items-center rounded bg-slate-700 px-2 py-0.5 text-xs font-medium text-sky-300 hover:bg-slate-600 hover:text-sky-200"
                                  onClick={() => navigate({ tab: "apps", app: r.client_id })}
                                  title={`View ${r.client_id} details`}
                                >
                                  {r.client_id}
                                </button>
                              ) : (
                                <span className="inline-flex items-center rounded bg-slate-700 px-2 py-0.5 text-xs font-medium text-slate-200">
                                  —
                                </span>
                              )}
                            </td>
                            <td className="py-2 pr-4 font-medium">{r.provider}</td>
                            <td className="py-2 pr-4 text-slate-400">{r.action}</td>
                            <td
                              className="py-2 pr-4 max-w-xs truncate text-slate-300"
                              title={q}
                            >
                              {q || "—"}
                            </td>
                            <td className="py-2 pr-4 text-right">{items}</td>
                            <td className="py-2 pr-4 text-right text-slate-400">
                              {Math.round(r.latency_ms || 0)}
                            </td>
                            <td className="py-2 pr-4 text-right">
                              ${(r.usd_estimate || 0).toFixed(4)}
                            </td>
                            <td className="py-2 text-right">
                              <span
                                className={`inline-flex items-center rounded px-2 py-0.5 text-xs font-medium ${isError
                                  ? "bg-red-900/50 text-red-300"
                                  : "bg-emerald-900/50 text-emerald-300"
                                  }`}
                              >
                                {r.http_status}
                              </span>
                              {r.response_meta?.cache_hit && (
                                <span className="ml-1 inline-flex items-center rounded bg-blue-900/50 text-blue-300 px-2 py-0.5 text-xs font-medium">
                                  Cached
                                </span>
                              )}
                            </td>
                          </tr>
                        );
                      })}
                      {(!recent?.requests || recent.requests.length === 0) && (
                        <tr>
                          <td colSpan={9} className="py-8 text-center text-slate-500">
                            No usage data
                          </td>
                        </tr>
                      )}
                    </tbody>
                  </table>
                </div>
                {/* Pagination */}
                {recent && (
                  <div className="mt-3 flex items-center justify-between border-t border-slate-700 pt-3 text-xs text-slate-400">
                    <div>
                      Showing {usageOffset + 1}–{Math.min(usageOffset + usageLimit, recent.total_count)} of {recent.total_count}
                    </div>
                    <div className="flex items-center gap-2">
                      <button
                        className="rounded border border-slate-600 bg-slate-700 px-3 py-1 text-slate-200 hover:bg-slate-600 disabled:opacity-50 disabled:cursor-not-allowed"
                        disabled={usageOffset === 0}
                        onClick={() => setUsageOffset(Math.max(0, usageOffset - usageLimit))}
                      >
                        Previous
                      </button>
                      <button
                        className="rounded border border-slate-600 bg-slate-700 px-3 py-1 text-slate-200 hover:bg-slate-600 disabled:opacity-50 disabled:cursor-not-allowed"
                        disabled={usageOffset + usageLimit >= recent.total_count}
                        onClick={() => setUsageOffset(usageOffset + usageLimit)}
                      >
                        Next
                      </button>
                    </div>
                  </div>
                )}
              </div>
            </section>
          </>
        )}

        {/* Providers Tab */}
        {tab === "providers" && (
          <section className="mb-6">
            <div className="mb-4 flex items-center justify-between">
              <div className="text-sm font-medium text-slate-300">Providers</div>
              <div className="flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-800/50 p-1">
                {(["day", "week", "month", "all"] as TimeRange[]).map((r) => (
                  <button
                    key={r}
                    className={`px-3 py-1 text-sm rounded capitalize ${providerTimeRange === r
                      ? "bg-slate-600 text-white"
                      : "text-slate-400 hover:text-slate-200"
                      }`}
                    onClick={() => setProviderTimeRange(r)}
                  >
                    {r === "all" ? "All Time" : r}
                  </button>
                ))}
              </div>
            </div>

            <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
              {providers.map((p) => {
                const chartData = getProviderChartData(p.name);
                const totals = getProviderTotals(p.name);
                const stats = providerStats?.[p.name];
                return (
                  <div
                    key={p.name}
                    className="rounded-lg border border-slate-700 bg-slate-800/50 p-4"
                  >
                    <div className="mb-3 flex items-start justify-between">
                      <div>
                        <div className="flex items-center gap-2">
                          <div className="text-base font-semibold text-slate-100">
                            {p.display_name || p.name}
                          </div>
                          {p.dashboard_url && (
                            <a
                              href={p.dashboard_url}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="inline-flex items-center rounded bg-slate-700 px-2 py-0.5 text-xs text-slate-300 hover:bg-slate-600 hover:text-white transition-colors"
                              title="Open provider dashboard"
                            >
                              Dashboard ↗
                            </a>
                          )}
                        </div>
                        <div className="text-xs text-slate-400">
                          {p.ops.join(" • ")}
                        </div>
                      </div>
                      <div className="text-right">
                        <div className="text-lg font-semibold text-slate-100">
                          {stats ? stats.actual_requests.toLocaleString() : totals.requests.toLocaleString()}
                          <span className="text-sm font-normal text-slate-400"> actual</span>
                        </div>
                        {stats && stats.cached_requests > 0 && (
                          <div className="text-xs text-blue-400">
                            +{stats.cached_requests.toLocaleString()} cached
                          </div>
                        )}
                        <div className="text-xs text-slate-400">
                          ${(stats?.cost ?? totals.cost).toFixed(4)}
                        </div>
                      </div>
                    </div>

                    {/* Usage Chart */}
                    {chartData.length > 0 ? (
                      <div className="h-32">
                        <ResponsiveContainer width="100%" height="100%">
                          <BarChart data={chartData}>
                            <CartesianGrid strokeDasharray="3 3" stroke="#334155" />
                            <XAxis
                              dataKey="time"
                              tick={{ fill: "#94a3b8", fontSize: 10 }}
                              axisLine={{ stroke: "#475569" }}
                            />
                            <YAxis
                              tick={{ fill: "#94a3b8", fontSize: 10 }}
                              axisLine={{ stroke: "#475569" }}
                            />
                            <Tooltip
                              contentStyle={{
                                backgroundColor: "#1e293b",
                                border: "1px solid #334155",
                                borderRadius: "8px",
                              }}
                              labelStyle={{ color: "#e2e8f0" }}
                              formatter={(value: number, name: string) => [
                                name === "cost" ? `$${value.toFixed(4)}` : value,
                                name === "cost" ? "Cost" : "Requests",
                              ]}
                            />
                            <Bar dataKey="requests" fill="#3b82f6" radius={[2, 2, 0, 0]} />
                          </BarChart>
                        </ResponsiveContainer>
                      </div>
                    ) : (
                      <div className="h-32 flex items-center justify-center text-slate-500 text-sm">
                        No usage data
                      </div>
                    )}

                    {/* Brave Tier Breakdown */}
                    {p.name === "brave" && braveTiers && (
                      <div className="mt-3 pt-3 border-t border-slate-700 text-xs space-y-2">
                        <div className="text-slate-300 font-medium">Tier Usage ({braveTiers.month})</div>
                        {/* Free tier */}
                        <div>
                          <div className="flex justify-between text-slate-400 mb-0.5">
                            <span>Free tier</span>
                            <span>{braveTiers.free_tier.count.toLocaleString()} / {braveTiers.free_tier.monthly_cap.toLocaleString()}</span>
                          </div>
                          <div className="w-full bg-slate-700 rounded-full h-1.5">
                            <div
                              className="bg-emerald-500 h-1.5 rounded-full transition-all"
                              style={{ width: `${Math.min(100, (braveTiers.free_tier.count / braveTiers.free_tier.monthly_cap) * 100)}%` }}
                            />
                          </div>
                        </div>
                        {/* Base tier */}
                        <div>
                          <div className="flex justify-between text-slate-400 mb-0.5">
                            <span>Base tier (free quota)</span>
                            <span>{Math.min(braveTiers.base_ai_tier.count, braveTiers.base_ai_tier.free_quota).toLocaleString()} / {braveTiers.base_ai_tier.free_quota.toLocaleString()}</span>
                          </div>
                          <div className="w-full bg-slate-700 rounded-full h-1.5">
                            <div
                              className="bg-blue-500 h-1.5 rounded-full transition-all"
                              style={{ width: `${Math.min(100, (braveTiers.base_ai_tier.count / braveTiers.base_ai_tier.free_quota) * 100)}%` }}
                            />
                          </div>
                        </div>
                        {braveTiers.base_ai_tier.billable_requests > 0 && (
                          <div className="flex justify-between text-slate-400">
                            <span>Base tier (billable)</span>
                            <span className="text-amber-400">
                              {braveTiers.base_ai_tier.billable_requests.toLocaleString()} reqs &middot; ${braveTiers.base_ai_tier.billable_cost_usd.toFixed(4)}
                            </span>
                          </div>
                        )}
                      </div>
                    )}

                    {/* Provider Details */}
                    <div className="mt-3 pt-3 border-t border-slate-700 text-xs text-slate-400 space-y-1">
                      <div>
                        <span className="text-slate-500">Plan:</span>{" "}
                        <span className="text-slate-300">{p.active_plan || "—"}</span>
                        {p.pricing_last_refreshed_at && (
                          <span className="ml-2">
                            • refreshed{" "}
                            {new Date(p.pricing_last_refreshed_at).toLocaleDateString()}
                          </span>
                        )}
                      </div>
                      {p.limits && (
                        <div>
                          <span className="text-slate-500">Limits:</span>{" "}
                          {p.limits.rps && <span>{p.limits.rps} req/s</span>}
                          {p.limits.rpm && <span> • {p.limits.rpm} req/min</span>}
                          {p.limits.monthly_cap && (
                            <span> • {p.limits.monthly_cap.toLocaleString()}/mo</span>
                          )}
                        </div>
                      )}
                      {p.pricing_usd && Object.keys(p.pricing_usd).length > 0 && (
                        <div>
                          <span className="text-slate-500">Pricing:</span>{" "}
                          {Object.entries(p.pricing_usd)
                            .slice(0, 3)
                            .map(([k, v]) => (
                              <span key={k} className="mr-2">
                                {k}: ${v}
                              </span>
                            ))}
                        </div>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          </section>
        )}

        {/* Egress Tab */}
        {tab === "egress" && (
          <section className="mb-6 space-y-6">
            <div className="flex items-center justify-between">
              <div>
                <h2 className="text-base font-semibold text-slate-200">Egress</h2>
                <p className="text-xs text-slate-500">Requests that leave through the optional VPN instead of the gateway&apos;s own connection.</p>
              </div>
              <div className="flex gap-1 text-xs">
                {(["month", "week", "all"] as const).map((r) => (
                  <button
                    key={r}
                    onClick={() => setEgressRange(r)}
                    className={`px-2.5 py-1 rounded-md capitalize ${egressRange === r ? "bg-slate-700 text-white" : "bg-slate-800 text-slate-300 hover:bg-slate-700"}`}
                  >
                    {r === "month" ? "This month" : r === "week" ? "7 days" : "All"}
                  </button>
                ))}
              </div>
            </div>

            <EgressPanel load={fetchJson} range={egressRange} refresh={egressRefresh} />

            {/* VPN (Mullvad via gluetun) status */}
            <div className="rounded-lg border border-slate-700 bg-slate-800/50 p-5">
              <div className="mb-4">
                <div className="text-sm font-semibold text-slate-200">VPN — Mullvad (gluetun)</div>
                <div className="text-xs text-slate-500">Opt-in per request via <code className="rounded bg-slate-800 px-1">use_proxy</code></div>
              </div>
              {egressVpn ? (
                (() => {
                  const v = egressVpn;
                  const dot = !v.configured ? "bg-slate-600" : !v.control_reachable ? "bg-amber-400" : v.active ? "bg-emerald-400" : "bg-slate-500";
                  const label = !v.configured ? "Not configured" : !v.control_reachable ? "Control server unreachable" : v.status === "up" ? "Tunnel up" : v.status;
                  return (
                    <>
                      <div className="grid grid-cols-1 gap-y-3 text-sm sm:grid-cols-2">
                        <div className="flex items-center gap-2">
                          <span className={`h-2.5 w-2.5 rounded-full ${dot}`} />
                          <span className="text-slate-200">{label}</span>
                          {v.configured && v.control_reachable && (
                            <span className="text-xs text-slate-500">· {v.active ? "active" : "idle"}</span>
                          )}
                        </div>
                        <div className="text-slate-400">
                          Exit IP: <span className="font-mono text-slate-300">{v.public_ip ?? "—"}</span>
                          {(v.city || v.country) && <span className="text-slate-500"> ({[v.city, v.country].filter(Boolean).join(", ")})</span>}
                        </div>
                        <div className="text-slate-400">
                          Requests ({egressRange}): <span className="text-slate-200">{v.requests.toLocaleString()}</span>
                        </div>
                        <div className="text-slate-400">
                          Default-routed: <span className="text-slate-300">{v.default_routed_providers.length ? v.default_routed_providers.join(", ") : "none"}</span>
                        </div>
                      </div>
                      {v.by_provider.length > 0 && (
                        <div className="mt-3 flex flex-wrap gap-2 text-xs">
                          {v.by_provider.map((p) => (
                            <span key={p.provider} className="rounded bg-slate-900/50 px-2 py-1 text-slate-300">
                              {p.provider}: {p.requests}
                            </span>
                          ))}
                        </div>
                      )}
                      {!v.configured && (
                        <p className="mt-3 text-xs text-slate-500">Set <code className="rounded bg-slate-800 px-1">GATEWAY_PROXY_URL</code> to enable the VPN egress.</p>
                      )}
                      {v.error && <p className="mt-3 text-xs text-amber-400/70">control server: {v.error}</p>}
                    </>
                  );
                })()
              ) : (
                <div className="text-sm text-slate-500">VPN status unavailable.</div>
              )}
            </div>
          </section>
        )}

        {/* Testing Tab */}
        {tab === "testing" && (
          <section className="mb-6">
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
              {/* Left: Request Form */}
              <div className="rounded-lg border border-slate-700 bg-slate-800/50 p-4">
                <div className="mb-4 text-sm font-medium text-slate-300">Test API Request</div>

                {/* Operation Selector */}
                <div className="mb-4">
                  <label className="block text-xs text-slate-400 mb-1">Operation</label>
                  <select
                    className="w-full rounded border border-slate-600 bg-slate-700 px-3 py-2 text-sm text-slate-200"
                    value={testOperation}
                    onChange={(e) => {
                      setTestOperation(e.target.value);
                      setTestProvider("auto");
                    }}
                  >
                    <optgroup label="Search">
                      <option value="search:web">search:web</option>
                      <option value="search:news">search:news</option>
                      <option value="search:academic">search:academic</option>
                      <option value="search:code">search:code</option>
                      <option value="search:video">search:video</option>
                    </optgroup>
                    <optgroup label="Extract">
                      <option value="extract:web">extract:web</option>
                    </optgroup>
                    <optgroup label="Crawl">
                      <option value="map:site">map:site</option>
                      <option value="crawl:site">crawl:site</option>
                    </optgroup>
                    <optgroup label="AI">
                      <option value="suggest">suggest</option>
                      <option value="ai:grounding">ai:grounding</option>
                    </optgroup>
                  </select>
                </div>

                {/* Provider Selector */}
                <div className="mb-4">
                  <label className="block text-xs text-slate-400 mb-1">Provider</label>
                  <select
                    className="w-full rounded border border-slate-600 bg-slate-700 px-3 py-2 text-sm text-slate-200"
                    value={testProvider}
                    onChange={(e) => setTestProvider(e.target.value)}
                  >
                    <option value="auto">auto (gateway selects)</option>
                    {getProvidersForOperation(testOperation).map((p) => (
                      <option key={p} value={p}>{p}</option>
                    ))}
                    {/* Fallback: show all providers ONLY if operations map not loaded yet */}
                    {Object.keys(operationsMap).length === 0 &&
                      providers.map((p) => (
                        <option key={p.name} value={p.name}>{p.display_name || p.name}</option>
                      ))}
                    {/* Show message if map loaded but no providers support this op */}
                    {Object.keys(operationsMap).length > 0 && getProvidersForOperation(testOperation).length === 0 && (
                      <option disabled>No providers support this operation</option>
                    )}
                  </select>
                </div>

                {/* Query Input (for search operations) */}
                {(testOperation.startsWith("search") || testOperation === "suggest" || testOperation === "ai:grounding") && (
                  <div className="mb-4">
                    <label className="block text-xs text-slate-400 mb-1">Query</label>
                    <input
                      type="text"
                      className="w-full rounded border border-slate-600 bg-slate-700 px-3 py-2 text-sm text-slate-200"
                      placeholder="Enter search query..."
                      value={testQuery}
                      onChange={(e) => setTestQuery(e.target.value)}
                    />
                  </div>
                )}

                {/* URLs Input (for extract, map, crawl operations) */}
                {(testOperation.startsWith("extract") || testOperation === "map:site" || testOperation === "crawl:site") && (
                  <div className="mb-4">
                    <label className="block text-xs text-slate-400 mb-1">
                      {testOperation === "map:site" ? "URL" : "URLs (one per line)"}
                    </label>
                    <textarea
                      className="w-full rounded border border-slate-600 bg-slate-700 px-3 py-2 text-sm text-slate-200"
                      rows={3}
                      placeholder={testOperation === "map:site" ? "https://example.com" : "https://example.com\nhttps://another.com"}
                      value={testUrls}
                      onChange={(e) => setTestUrls(e.target.value)}
                    />
                  </div>
                )}

                {/* Instructions for crawl */}
                {testOperation === "crawl:site" && (
                  <div className="mb-4">
                    <label className="block text-xs text-slate-400 mb-1">Instructions (optional)</label>
                    <textarea
                      className="w-full rounded border border-slate-600 bg-slate-700 px-3 py-2 text-sm text-slate-200"
                      rows={2}
                      placeholder="Optional crawl instructions..."
                      value={testInstructions}
                      onChange={(e) => setTestInstructions(e.target.value)}
                    />
                  </div>
                )}

                {/* Search Options */}
                {testOperation.startsWith("search") && (
                  <div className="mb-4 grid grid-cols-3 gap-3">
                    <div>
                      <label className="block text-xs text-slate-400 mb-1">Max Results</label>
                      <input
                        type="number"
                        className="w-full rounded border border-slate-600 bg-slate-700 px-3 py-2 text-sm text-slate-200"
                        value={testMaxResults}
                        onChange={(e) => setTestMaxResults(Number(e.target.value))}
                        min={1}
                        max={100}
                      />
                    </div>
                    <div>
                      <label className="block text-xs text-slate-400 mb-1">Cache Mode</label>
                      <select
                        className="w-full rounded border border-slate-600 bg-slate-700 px-3 py-2 text-sm text-slate-200"
                        value={testCacheMode}
                        onChange={(e) => setTestCacheMode(e.target.value)}
                      >
                        <option value="bypass">bypass</option>
                        <option value="prefer-cache">prefer-cache</option>
                        <option value="only-cache">only-cache</option>
                      </select>
                    </div>
                    <div>
                      <label className="block text-xs text-slate-400 mb-1">Kind</label>
                      <select
                        className="w-full rounded border border-slate-600 bg-slate-700 px-3 py-2 text-sm text-slate-200"
                        value={testKind}
                        onChange={(e) => setTestKind(e.target.value)}
                      >
                        <option value="web">web</option>
                        <option value="news">news</option>
                      </select>
                    </div>
                  </div>
                )}

                {/* Extract Options */}
                {testOperation.startsWith("extract") && (
                  <div className="mb-4 grid grid-cols-3 gap-3">
                    <div>
                      <label className="block text-xs text-slate-400 mb-1">Format</label>
                      <select
                        className="w-full rounded border border-slate-600 bg-slate-700 px-3 py-2 text-sm text-slate-200"
                        value={testFormat}
                        onChange={(e) => setTestFormat(e.target.value)}
                      >
                        <option value="markdown">markdown</option>
                        <option value="text">text</option>
                      </select>
                    </div>
                    <div>
                      <label className="block text-xs text-slate-400 mb-1">Render</label>
                      <select
                        className="w-full rounded border border-slate-600 bg-slate-700 px-3 py-2 text-sm text-slate-200"
                        value={testRender}
                        onChange={(e) => setTestRender(e.target.value)}
                      >
                        <option value="auto">auto</option>
                        <option value="always">always (JS)</option>
                        <option value="never">never (static)</option>
                      </select>
                    </div>
                    <div>
                      <label className="block text-xs text-slate-400 mb-1">Cache Mode</label>
                      <select
                        className="w-full rounded border border-slate-600 bg-slate-700 px-3 py-2 text-sm text-slate-200"
                        value={testCacheMode}
                        onChange={(e) => setTestCacheMode(e.target.value)}
                      >
                        <option value="bypass">bypass</option>
                        <option value="prefer-cache">prefer-cache</option>
                      </select>
                    </div>
                  </div>
                )}

                {/* Advanced Extract Options */}
                {testOperation.startsWith("extract") && (
                  <div className="mb-4">
                    <button
                      type="button"
                      className="text-xs text-slate-400 hover:text-slate-200"
                      onClick={() => setTestShowExtractAdvanced(!testShowExtractAdvanced)}
                    >
                      {testShowExtractAdvanced ? "▼ Hide" : "▶ Show"} Advanced Options
                    </button>
                    {testShowExtractAdvanced && (
                      <div className="mt-3 space-y-3">
                        <div className="grid grid-cols-2 gap-3">
                          <div>
                            <label className="block text-xs text-slate-400 mb-1">Wait Until</label>
                            <select
                              className="w-full rounded border border-slate-600 bg-slate-700 px-3 py-2 text-sm text-slate-200"
                              value={testWaitUntil}
                              onChange={(e) => setTestWaitUntil(e.target.value)}
                            >
                              <option value="load">load</option>
                              <option value="domcontentloaded">domcontentloaded</option>
                              <option value="networkidle">networkidle</option>
                              <option value="commit">commit</option>
                            </select>
                          </div>
                          <div>
                            <label className="block text-xs text-slate-400 mb-1">Timeout (ms)</label>
                            <input
                              type="number"
                              className="w-full rounded border border-slate-600 bg-slate-700 px-3 py-2 text-sm text-slate-200"
                              value={testTimeoutMs}
                              onChange={(e) => setTestTimeoutMs(Number(e.target.value))}
                              min={1000}
                              max={120000}
                            />
                          </div>
                        </div>
                        <div>
                          <label className="block text-xs text-slate-400 mb-1">Wait for Selector (CSS)</label>
                          <input
                            type="text"
                            className="w-full rounded border border-slate-600 bg-slate-700 px-3 py-2 text-sm text-slate-200"
                            placeholder="#content, .main-article, [data-loaded]"
                            value={testWaitForSelector}
                            onChange={(e) => setTestWaitForSelector(e.target.value)}
                          />
                        </div>
                        <div>
                          <div className="flex items-center justify-between mb-1">
                            <label className="text-xs text-slate-400">Custom Headers (JSON)</label>
                            <button
                              type="button"
                              className="text-xs text-blue-400 hover:text-blue-300"
                              onClick={() => setTestHeaders(JSON.stringify({
                                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
                                "Accept-Language": "en-US,en;q=0.9",
                                "Accept-Encoding": "gzip, deflate, br",
                                "Cache-Control": "no-cache"
                              }, null, 2))}
                            >
                              Use Default
                            </button>
                          </div>
                          <textarea
                            className="w-full rounded border border-slate-600 bg-slate-700 px-3 py-2 text-sm text-slate-200 font-mono"
                            rows={3}
                            placeholder='{"User-Agent": "Mozilla/5.0...", "Accept-Language": "en-US"}'
                            value={testHeaders}
                            onChange={(e) => setTestHeaders(e.target.value)}
                          />
                        </div>
                        <div className="flex items-center gap-2">
                          <input
                            type="checkbox"
                            id="includeHtml"
                            className="rounded border-slate-600 bg-slate-700 text-blue-500"
                            checked={testIncludeHtml}
                            onChange={(e) => setTestIncludeHtml(e.target.checked)}
                          />
                          <label htmlFor="includeHtml" className="text-xs text-slate-400">Include raw HTML in response</label>
                        </div>
                      </div>
                    )}
                  </div>
                )}

                {/* Advanced Filters Toggle */}
                {testOperation.startsWith("search") && (
                  <div className="mb-4">
                    <button
                      type="button"
                      className="text-xs text-slate-400 hover:text-slate-200"
                      onClick={() => setTestShowAdvanced(!testShowAdvanced)}
                    >
                      {testShowAdvanced ? "▼ Hide" : "▶ Show"} Advanced Filters
                    </button>
                    {testShowAdvanced && (
                      <div className="mt-3 grid grid-cols-2 gap-3">
                        <div>
                          <label className="block text-xs text-slate-400 mb-1">Include Domains (comma-sep)</label>
                          <input
                            type="text"
                            className="w-full rounded border border-slate-600 bg-slate-700 px-3 py-2 text-sm text-slate-200"
                            placeholder="example.com, news.com"
                            value={testIncludeDomains}
                            onChange={(e) => setTestIncludeDomains(e.target.value)}
                          />
                        </div>
                        <div>
                          <label className="block text-xs text-slate-400 mb-1">Exclude Domains (comma-sep)</label>
                          <input
                            type="text"
                            className="w-full rounded border border-slate-600 bg-slate-700 px-3 py-2 text-sm text-slate-200"
                            placeholder="spam.com, ads.com"
                            value={testExcludeDomains}
                            onChange={(e) => setTestExcludeDomains(e.target.value)}
                          />
                        </div>
                      </div>
                    )}
                  </div>
                )}

                {/* Execute Button */}
                <button
                  className={`w-full rounded-lg px-4 py-2.5 text-sm font-medium transition-colors ${testExecuting
                    ? "bg-slate-600 text-slate-400 cursor-not-allowed"
                    : "bg-blue-600 hover:bg-blue-500 text-white"
                    }`}
                  onClick={executeTest}
                  disabled={testExecuting}
                >
                  {testExecuting ? "Executing..." : "Execute Request"}
                </button>

                {/* Error Display */}
                {testError && (
                  <div className="mt-4 rounded-lg border border-red-800 bg-red-900/50 p-3 text-sm text-red-300">
                    {testError}
                  </div>
                )}
              </div>

              {/* Right: Response Viewer */}
              <div className="rounded-lg border border-slate-700 bg-slate-800/50 p-4">
                <div className="mb-4 text-sm font-medium text-slate-300">Response</div>

                {testResponse ? (
                  <>
                    {/* Response Summary */}
                    <div className="mb-4 flex flex-wrap items-center gap-3">
                      <span
                        className={`inline-flex items-center rounded px-2.5 py-1 text-xs font-medium ${testResponse.status < 400
                          ? "bg-emerald-900/50 text-emerald-300"
                          : "bg-red-900/50 text-red-300"
                          }`}
                      >
                        {testResponse.status}
                      </span>
                      <span className="text-sm text-slate-300">
                        <span className="text-slate-500">Provider:</span> {testResponse.provider}
                      </span>
                      <span className="text-sm text-slate-300">
                        <span className="text-slate-500">Latency:</span> {testResponse.latencyMs}ms
                      </span>
                      {testResponse.cached && (
                        <span className="inline-flex items-center rounded bg-blue-900/50 px-2.5 py-1 text-xs font-medium text-blue-300">
                          Cached
                        </span>
                      )}
                      {testResponse.data?.cost?.usd_estimate != null && (
                        <span className="text-sm text-slate-300">
                          <span className="text-slate-500">Cost:</span> ${testResponse.data.cost.usd_estimate.toFixed(4)}
                        </span>
                      )}
                      {testResponse.data?.items_count != null && (
                        <span className="text-sm text-slate-300">
                          <span className="text-slate-500">Items:</span> {testResponse.data.items_count}
                        </span>
                      )}
                    </div>

                    {/* JSON Response */}
                    <div className="rounded-lg border border-slate-700 bg-slate-900 p-3 overflow-auto max-h-[500px]">
                      <pre className="text-xs text-slate-300 whitespace-pre-wrap break-words">
                        {JSON.stringify(testResponse.data, null, 2)}
                      </pre>
                    </div>
                  </>
                ) : (
                  <div className="flex h-48 items-center justify-center text-slate-500 text-sm">
                    Execute a request to see the response
                  </div>
                )}
              </div>
            </div>

            {/* Request History */}
            {testHistory.length > 0 && (
              <div className="mt-6 rounded-lg border border-slate-700 bg-slate-800/50 p-4">
                <div className="mb-3 text-sm font-medium text-slate-300">Request History (session)</div>
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-sm">
                    <thead className="text-slate-400 border-b border-slate-700">
                      <tr>
                        <th className="pb-2 pr-4 font-medium">Time</th>
                        <th className="pb-2 pr-4 font-medium">Operation</th>
                        <th className="pb-2 pr-4 font-medium">Provider</th>
                        <th className="pb-2 pr-4 font-medium text-right">Latency</th>
                        <th className="pb-2 pr-4 font-medium text-right">Status</th>
                        <th className="pb-2 font-medium"></th>
                      </tr>
                    </thead>
                    <tbody className="text-slate-200">
                      {testHistory.map((item) => (
                        <tr key={item.id} className="border-t border-slate-700/50 hover:bg-slate-700/20">
                          <td className="py-2 pr-4 whitespace-nowrap text-slate-400">
                            {item.timestamp.toLocaleTimeString()}
                          </td>
                          <td className="py-2 pr-4 font-medium">{item.operation}</td>
                          <td className="py-2 pr-4">{item.provider}</td>
                          <td className="py-2 pr-4 text-right text-slate-400">{item.latencyMs}ms</td>
                          <td className="py-2 pr-4 text-right">
                            <span
                              className={`inline-flex items-center rounded px-2 py-0.5 text-xs font-medium ${item.status < 400
                                ? "bg-emerald-900/50 text-emerald-300"
                                : "bg-red-900/50 text-red-300"
                                }`}
                            >
                              {item.status}
                            </span>
                            {item.cached && (
                              <span className="ml-1 inline-flex items-center rounded bg-blue-900/50 text-blue-300 px-2 py-0.5 text-xs font-medium">
                                Cached
                              </span>
                            )}
                          </td>
                          <td className="py-2">
                            <button
                              className="text-xs text-blue-400 hover:text-blue-300"
                              onClick={() => loadHistoryItem(item)}
                            >
                              Load
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
          </section>
        )}

        {/* Apps Tab */}
        {tab === "apps" && !selectedApp && (
          <section className="mb-6">
            <div className="mb-4 flex items-center justify-between">
              <div className="text-sm font-medium text-slate-300">Apps</div>
              <div className="flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-800/50 p-1">
                {(["day", "week", "month", "all"] as TimeRange[]).map((r) => (
                  <button
                    key={r}
                    className={`px-3 py-1 text-xs rounded ${appsTimeRange === r ? "bg-slate-700 text-white" : "text-slate-400 hover:text-slate-200"}`}
                    onClick={() => setAppsTimeRange(r)}
                  >
                    {r === "day" ? "Day" : r === "week" ? "Week" : r === "month" ? "Month" : "All"}
                  </button>
                ))}
              </div>
            </div>
            <div className="rounded-lg border border-slate-700 bg-slate-800/30">
              <div className="overflow-x-auto">
                <table className="w-full text-left text-sm">
                  <thead className="text-slate-400 border-b border-slate-700">
                    <tr>
                      <th className="pb-2 pr-4 pl-4 pt-2 font-medium">App</th>
                      <th className="pb-2 pr-4 pt-2 font-medium">Last seen</th>
                      <th className="pb-2 pr-4 pt-2 font-medium text-right">Requests</th>
                      <th className="pb-2 pr-4 pt-2 font-medium text-right">Cache hits</th>
                      <th className="pb-2 pr-4 pt-2 font-medium text-right">Cost</th>
                      <th className="pb-2 pr-4 pt-2 font-medium text-right">Avg ms</th>
                      <th className="pb-2 pr-4 pt-2 font-medium">Providers</th>
                    </tr>
                  </thead>
                  <tbody className="text-slate-200">
                    {(appsList || []).map((a) => {
                      const seen = new Date(a.last_ts * 1000);
                      const ageMs = Date.now() - seen.getTime();
                      const ageMin = Math.floor(ageMs / 60000);
                      const ageStr =
                        ageMin < 1
                          ? "just now"
                          : ageMin < 60
                            ? `${ageMin}m ago`
                            : ageMin < 1440
                              ? `${Math.floor(ageMin / 60)}h ago`
                              : `${Math.floor(ageMin / 1440)}d ago`;
                      return (
                        <tr
                          key={a.client_id}
                          className="border-t border-slate-700/50 hover:bg-slate-700/20 cursor-pointer"
                          onClick={() => navigate({ tab: "apps", app: a.client_id })}
                        >
                          <td className="py-2 pr-4 pl-4">
                            <span className="text-sky-300 font-medium hover:text-sky-200">
                              {a.client_id}
                            </span>
                          </td>
                          <td className="py-2 pr-4 text-slate-400" title={seen.toLocaleString()}>
                            {ageStr}
                          </td>
                          <td className="py-2 pr-4 text-right">{a.request_count.toLocaleString()}</td>
                          <td className="py-2 pr-4 text-right text-slate-400">
                            {a.cache_hits.toLocaleString()}
                          </td>
                          <td className="py-2 pr-4 text-right">${a.total_cost.toFixed(4)}</td>
                          <td className="py-2 pr-4 text-right text-slate-400">
                            {Math.round(a.avg_latency_ms || 0)}
                          </td>
                          <td className="py-2 pr-4">
                            <div className="flex flex-wrap gap-1">
                              {a.providers.map((p) => (
                                <span
                                  key={p}
                                  className="inline-flex items-center rounded bg-slate-700 px-2 py-0.5 text-xs text-slate-200"
                                >
                                  {p}
                                </span>
                              ))}
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                    {appsList && appsList.length === 0 && (
                      <tr>
                        <td colSpan={7} className="py-8 text-center text-slate-500">
                          No apps with activity in this range
                        </td>
                      </tr>
                    )}
                    {appsList === null && (
                      <tr>
                        <td colSpan={7} className="py-8 text-center text-slate-500">
                          Loading…
                        </td>
                      </tr>
                    )}
                  </tbody>
                </table>
              </div>
            </div>
          </section>
        )}

        {/* App Detail */}
        {tab === "apps" && selectedApp && (
          <section className="mb-6">
            <div className="mb-4 flex items-center justify-between">
              <div className="flex items-center gap-3">
                <button
                  type="button"
                  className="text-sm text-slate-400 hover:text-slate-200"
                  onClick={() => navigate({ tab: "apps", app: null })}
                >
                  ← Apps
                </button>
                <div className="text-lg font-semibold text-slate-100">{selectedApp}</div>
              </div>
              <div className="flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-800/50 p-1">
                {(["day", "week", "month", "all"] as TimeRange[]).map((r) => (
                  <button
                    key={r}
                    className={`px-3 py-1 text-xs rounded ${appDetailTimeRange === r ? "bg-slate-700 text-white" : "text-slate-400 hover:text-slate-200"}`}
                    onClick={() => setAppDetailTimeRange(r)}
                  >
                    {r === "day" ? "Day" : r === "week" ? "Week" : r === "month" ? "Month" : "All"}
                  </button>
                ))}
              </div>
            </div>

            {/* Summary cards from apps-list row (if present) */}
            {(() => {
              const row = (appsList || []).find((a) => a.client_id === selectedApp);
              const totalRequests =
                row?.request_count ??
                (appDetailUsage?.groups || []).reduce(
                  (s, g) => s + g.buckets.reduce((bs, b) => bs + b.requests, 0),
                  0,
                );
              const totalCost =
                row?.total_cost ??
                (appDetailUsage?.groups || []).reduce(
                  (s, g) => s + g.buckets.reduce((bs, b) => bs + b.usd_estimate, 0),
                  0,
                );
              const cacheHits = row?.cache_hits ?? 0;
              const hitRate = totalRequests ? (cacheHits / totalRequests) * 100 : 0;
              const avgMs = row?.avg_latency_ms ?? 0;
              return (
                <section className="mb-6 grid grid-cols-2 gap-4 sm:grid-cols-4">
                  <div className="rounded-lg border border-slate-700 bg-slate-800/50 p-4">
                    <div className="text-xs text-slate-400">Requests</div>
                    <div className="text-2xl font-semibold text-slate-100">
                      {totalRequests.toLocaleString()}
                    </div>
                  </div>
                  <div className="rounded-lg border border-slate-700 bg-slate-800/50 p-4">
                    <div className="text-xs text-slate-400">Cost</div>
                    <div className="text-2xl font-semibold text-slate-100">
                      ${totalCost.toFixed(4)}
                    </div>
                  </div>
                  <div className="rounded-lg border border-slate-700 bg-slate-800/50 p-4">
                    <div className="text-xs text-slate-400">Cache hit rate</div>
                    <div className="text-2xl font-semibold text-slate-100">
                      {hitRate.toFixed(1)}%
                    </div>
                  </div>
                  <div className="rounded-lg border border-slate-700 bg-slate-800/50 p-4">
                    <div className="text-xs text-slate-400">Avg latency</div>
                    <div className="text-2xl font-semibold text-slate-100">
                      {Math.round(avgMs)} ms
                    </div>
                  </div>
                </section>
              );
            })()}

            {/* By provider */}
            <div className="mb-6 rounded-lg border border-slate-700 bg-slate-800/30 p-4">
              <div className="mb-3 text-sm font-medium text-slate-300">Requests by provider</div>
              {(() => {
                const data = (appDetailProviders?.groups || [])
                  .map((g) => ({
                    name: g.group?.provider || "unknown",
                    requests: g.buckets.reduce((s, b) => s + b.requests, 0),
                    cost: g.buckets.reduce((s, b) => s + b.usd_estimate, 0),
                  }))
                  .sort((a, b) => b.requests - a.requests);
                if (data.length === 0) {
                  return <div className="text-sm text-slate-500">No data</div>;
                }
                return (
                  <ResponsiveContainer width="100%" height={Math.max(120, data.length * 28)}>
                    <BarChart data={data} layout="vertical" margin={{ left: 60 }}>
                      <CartesianGrid stroke="#334155" strokeDasharray="3 3" />
                      <XAxis type="number" stroke="#94a3b8" fontSize={12} />
                      <YAxis dataKey="name" type="category" stroke="#94a3b8" fontSize={12} width={100} />
                      <Tooltip contentStyle={{ background: "#1e293b", border: "1px solid #334155" }} />
                      <Bar dataKey="requests" fill="#38bdf8" />
                    </BarChart>
                  </ResponsiveContainer>
                );
              })()}
            </div>

            {/* By action */}
            <div className="mb-6 rounded-lg border border-slate-700 bg-slate-800/30 p-4">
              <div className="mb-3 text-sm font-medium text-slate-300">Requests by action</div>
              {(() => {
                const data = (appDetailActions?.groups || [])
                  .map((g) => ({
                    name: g.group?.action || "unknown",
                    requests: g.buckets.reduce((s, b) => s + b.requests, 0),
                  }))
                  .sort((a, b) => b.requests - a.requests);
                if (data.length === 0) {
                  return <div className="text-sm text-slate-500">No data</div>;
                }
                return (
                  <ResponsiveContainer width="100%" height={Math.max(120, data.length * 28)}>
                    <BarChart data={data} layout="vertical" margin={{ left: 60 }}>
                      <CartesianGrid stroke="#334155" strokeDasharray="3 3" />
                      <XAxis type="number" stroke="#94a3b8" fontSize={12} />
                      <YAxis dataKey="name" type="category" stroke="#94a3b8" fontSize={12} width={100} />
                      <Tooltip contentStyle={{ background: "#1e293b", border: "1px solid #334155" }} />
                      <Bar dataKey="requests" fill="#a78bfa" />
                    </BarChart>
                  </ResponsiveContainer>
                );
              })()}
            </div>

            {/* Recent requests for this app */}
            <div className="rounded-lg border border-slate-700 bg-slate-800/30 p-4">
              <div className="mb-3 flex items-center justify-between">
                <div className="text-sm font-medium text-slate-300">Recent requests</div>
                <select
                  value={appDetailLimit}
                  onChange={(e) => {
                    setAppDetailLimit(parseInt(e.target.value, 10));
                    setAppDetailOffset(0);
                  }}
                  className="rounded border border-slate-600 bg-slate-700 px-2 py-1 text-xs text-slate-200"
                >
                  <option value={20}>20</option>
                  <option value={50}>50</option>
                  <option value={100}>100</option>
                  <option value={250}>250</option>
                </select>
              </div>
              <div className="overflow-x-auto">
                <table className="w-full text-left text-sm">
                  <thead className="text-slate-400 border-b border-slate-700">
                    <tr>
                      <th className="pb-2 pr-4 font-medium">Time</th>
                      <th className="pb-2 pr-4 font-medium">Provider</th>
                      <th className="pb-2 pr-4 font-medium">Action</th>
                      <th className="pb-2 pr-4 font-medium">Query / URL</th>
                      <th className="pb-2 pr-4 font-medium text-right">Items</th>
                      <th className="pb-2 pr-4 font-medium text-right">ms</th>
                      <th className="pb-2 pr-4 font-medium text-right">Cost</th>
                      <th className="pb-2 font-medium text-right">Status</th>
                    </tr>
                  </thead>
                  <tbody className="text-slate-200">
                    {(appDetailRequests?.requests || []).map((r, idx) => {
                      const q =
                        r.request?.query ||
                        (Array.isArray(r.request?.urls) ? r.request.urls[0] : "");
                      const items = r.response_meta?.items_count ?? "";
                      const isError = r.http_status >= 400;
                      return (
                        <tr
                          key={r.request_id + idx}
                          className="border-t border-slate-700/50 hover:bg-slate-700/20"
                        >
                          <td className="py-2 pr-4 whitespace-nowrap text-slate-400">
                            {new Date(r.ts).toLocaleTimeString()}
                          </td>
                          <td className="py-2 pr-4 font-medium">{r.provider}</td>
                          <td className="py-2 pr-4 text-slate-400">{r.action}</td>
                          <td className="py-2 pr-4 max-w-xs truncate text-slate-300" title={q}>
                            {q || "—"}
                          </td>
                          <td className="py-2 pr-4 text-right">{items}</td>
                          <td className="py-2 pr-4 text-right text-slate-400">
                            {Math.round(r.latency_ms || 0)}
                          </td>
                          <td className="py-2 pr-4 text-right">
                            ${(r.usd_estimate || 0).toFixed(4)}
                          </td>
                          <td className="py-2 text-right">
                            <span
                              className={`inline-flex items-center rounded px-2 py-0.5 text-xs font-medium ${isError
                                ? "bg-red-900/50 text-red-300"
                                : "bg-emerald-900/50 text-emerald-300"
                                }`}
                            >
                              {r.http_status}
                            </span>
                            {r.response_meta?.cache_hit && (
                              <span className="ml-1 inline-flex items-center rounded bg-blue-900/50 text-blue-300 px-2 py-0.5 text-xs font-medium">
                                Cached
                              </span>
                            )}
                          </td>
                        </tr>
                      );
                    })}
                    {(!appDetailRequests?.requests || appDetailRequests.requests.length === 0) && (
                      <tr>
                        <td colSpan={8} className="py-8 text-center text-slate-500">
                          No requests for this app in this range
                        </td>
                      </tr>
                    )}
                  </tbody>
                </table>
              </div>
              {appDetailRequests && (
                <div className="mt-3 flex items-center justify-between border-t border-slate-700 pt-3 text-xs text-slate-400">
                  <div>
                    Showing {appDetailOffset + 1}–
                    {Math.min(appDetailOffset + appDetailLimit, appDetailRequests.total_count)} of{" "}
                    {appDetailRequests.total_count}
                  </div>
                  <div className="flex items-center gap-2">
                    <button
                      className="rounded border border-slate-600 bg-slate-700 px-3 py-1 text-slate-200 hover:bg-slate-600 disabled:opacity-50 disabled:cursor-not-allowed"
                      disabled={appDetailOffset === 0}
                      onClick={() =>
                        setAppDetailOffset(Math.max(0, appDetailOffset - appDetailLimit))
                      }
                    >
                      Previous
                    </button>
                    <button
                      className="rounded border border-slate-600 bg-slate-700 px-3 py-1 text-slate-200 hover:bg-slate-600 disabled:opacity-50 disabled:cursor-not-allowed"
                      disabled={appDetailOffset + appDetailLimit >= appDetailRequests.total_count}
                      onClick={() => setAppDetailOffset(appDetailOffset + appDetailLimit)}
                    >
                      Next
                    </button>
                  </div>
                </div>
              )}
            </div>
          </section>
        )}

        {/* Admin Tab */}
        {tab === "admin" && (
          <section className="mb-6">
            <div className="mb-4 text-sm font-medium text-slate-300">Admin Actions</div>
            <div className="flex flex-wrap gap-3">
              <button
                className="rounded-lg border border-slate-700 bg-slate-800 px-4 py-2 text-sm text-slate-100 hover:bg-slate-700 transition-colors"
                onClick={async () => {
                  try {
                    const res = await fetchJson("/v1/admin/providers/reload", {
                      method: "POST",
                    });
                    alert(`Reload: ${JSON.stringify(res)}`);
                  } catch (e: any) {
                    alert(`Reload failed: ${e.message}`);
                  }
                }}
              >
                Reload Catalog
              </button>
              <button
                className="rounded-lg border border-slate-700 bg-slate-800 px-4 py-2 text-sm text-slate-100 hover:bg-slate-700 transition-colors"
                onClick={async () => {
                  try {
                    const res = await fetchJson("/v1/admin/pricing/refresh", {
                      method: "POST",
                    });
                    alert(`Pricing refresh: ${JSON.stringify(res)}`);
                  } catch (e: any) {
                    alert(`Pricing refresh failed: ${e.message}`);
                  }
                }}
              >
                Pricing Refresh
              </button>
              <button
                className="rounded-lg border border-slate-700 bg-slate-800 px-4 py-2 text-sm text-slate-100 hover:bg-slate-700 transition-colors"
                onClick={async () => {
                  try {
                    const res = await fetchJson("/v1/admin/cache?mode=stale", {
                      method: "DELETE",
                    });
                    alert(`Evicted stale: ${JSON.stringify(res)}`);
                    loadAll();
                  } catch (e: any) {
                    alert(`Cache evict failed: ${e.message}`);
                  }
                }}
              >
                Evict Stale Cache
              </button>
            </div>
          </section>
        )}

        <section className="mt-8 pt-4 border-t border-slate-800">
          <div className="text-xs text-slate-500">Gateway: {BASE_URL}</div>
          {loading && (
            <div className="mt-2 text-sm text-slate-400">Loading…</div>
          )}
        </section>
      </main>
    </div>
  );
}
