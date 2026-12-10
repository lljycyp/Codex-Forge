import { useEffect, useState } from "react";
import { Alert, Button, Input, Select, Table } from "antd";
import { invokeLauncher } from "../api/launcher";
import { useI18n } from "../i18n";

type RequestRow = {
  id: string; at: number; owner: string; account: string; model: string;
  protocol: string; result: string; errorCode: string | null; ms: number;
  inputTokens: number | null; cachedTokens: number | null; outputTokens: number | null;
  continuations: number;
};
type History = { records: RequestRow[]; total: number; page: number; snapshot: number; writeFailed: boolean };
const emptyFilters = { start: "", end: "", owner: "", account: "", model: "", protocol: "", result: "" };
const PAGE_SIZE = 8;

function localDateBoundary(value: string, end = false) {
  if (!value) return undefined;
  const date = new Date(`${value}T00:00:00`);
  if (end) date.setDate(date.getDate() + 1);
  return date.getTime();
}

export function GatewayRequestHistory() {
  const { t } = useI18n();
  const [draft, setDraft] = useState(emptyFilters);
  const [query, setQuery] = useState<{ filters: typeof emptyFilters; page: number; snapshot?: number }>(
    { filters: emptyFilters, page: 1 },
  );
  const [history, setHistory] = useState<History>();
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let active = true;
    let timer: number;
    const poll = async (first: boolean) => {
      if (first || !document.hidden) {
        try {
          const next = await invokeLauncher<History>("gateway_request_history", {
            ...query.filters,
            start: localDateBoundary(query.filters.start),
            end: localDateBoundary(query.filters.end, true),
            page: query.page,
            snapshot: query.snapshot,
          });
          if (active) {
            setHistory(next);
            setError("");
            if (next.page !== query.page) {
              setQuery({ ...query, page: next.page, snapshot: next.page === 1 ? undefined : query.snapshot });
              return;
            }
          }
        } catch (err) {
          if (active) setError(err instanceof Error ? err.message : String(err));
        } finally {
          if (active) setLoading(false);
        }
      }
      if (active && query.page === 1) timer = window.setTimeout(() => void poll(false), 3000);
    };
    void poll(true);
    return () => { active = false; window.clearTimeout(timer); };
  }, [query]);

  function applyFilters(filters: typeof emptyFilters) {
    setLoading(true);
    setQuery({ filters, page: 1 });
  }

  const formatCount = (count: number | null) => count == null ? t("未知") : count.toLocaleString();
  const invalidDates = !!(draft.start && draft.end && draft.start > draft.end);
  return <>
    <form className="flex flex-wrap items-end gap-2" onSubmit={event => {
      event.preventDefault();
      if (!invalidDates) applyFilters(draft);
    }}>
      <label className="grid gap-1">{t("开始日期")}
        <Input type="date" value={draft.start} onChange={event => setDraft({ ...draft, start: event.target.value })} />
      </label>
      <label className="grid gap-1">{t("结束日期")}
        <Input type="date" value={draft.end} onChange={event => setDraft({ ...draft, end: event.target.value })} />
      </label>
      {([["owner", "来源"], ["account", "账号"], ["model", "模型"], ["result", "结果"]] as const).map(([field, label]) => (
        <label key={field} className="grid w-32 gap-1">{t(label)}
          <Input value={draft[field]} maxLength={100}
            onChange={event => setDraft({ ...draft, [field]: event.target.value })} />
        </label>
      ))}
      <div className="grid gap-1">
        <label htmlFor="request-history-protocol">{t("协议")}</label>
        <Select id="request-history-protocol" value={draft.protocol}
          options={[{ value: "", label: t("全部协议") }, { value: "HTTP" }, { value: "WS" }]}
          onChange={protocol => setDraft({ ...draft, protocol })} />
      </div>
      <Button type="primary" htmlType="submit" disabled={invalidDates}>{t("筛选")}</Button>
      <Button onClick={() => { setDraft(emptyFilters); applyFilters(emptyFilters); }}>{t("清除筛选")}</Button>
    </form>
    {invalidDates && <Alert type="warning" message={t("结束日期不能早于开始日期")} />}
    {error && <Alert type="error" message={error} />}
    {history?.writeFailed && <Alert type="warning" message={t("部分请求历史写入失败，列表可能缺少记录")} />}
    <Table<RequestRow> rowKey="id" size="small" loading={loading} scroll={{ x: 1100 }} dataSource={history?.records || []}
      pagination={{
        current: history?.page ?? 1, total: history?.total ?? 0, pageSize: PAGE_SIZE,
        showSizeChanger: false, hideOnSinglePage: true, disabled: loading,
        onChange: page => {
          setLoading(true);
          setQuery({ filters: query.filters, page, snapshot: page === 1 ? undefined : history?.snapshot });
        },
      }}
      columns={[
        { title: t("时间"), dataIndex: "at", render: (at: number) => new Date(at).toLocaleString() },
        { title: t("来源"), dataIndex: "owner" },
        { title: t("账号"), dataIndex: "account" },
        { title: t("模型"), dataIndex: "model" },
        { title: t("协议"), dataIndex: "protocol" },
        { title: t("结果"), dataIndex: "result", render: (result: string, row) => (
          row.errorCode && !result.includes(row.errorCode) ? `${result} (${row.errorCode})` : result
        ) },
        { title: t("输入 Token"), dataIndex: "inputTokens", align: "right", render: formatCount },
        { title: t("缓存命中 Token"), dataIndex: "cachedTokens", align: "right", render: formatCount },
        { title: t("输出 Token"), dataIndex: "outputTokens", align: "right", render: formatCount },
        { title: t("续写次数"), dataIndex: "continuations", align: "right", render: formatCount },
        { title: t("耗时"), dataIndex: "ms", render: (ms: number) => `${(ms / 1000).toFixed(1)} s` },
      ]} />
  </>;
}
