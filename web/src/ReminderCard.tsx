import { Alert, Button, Card, Input, Space, Tag, Typography } from "antd";
import { useCallback, useEffect, useRef, useState } from "react";
import { APIError, createReminder, getReminderRuns, listReminders, runReminderNow, setReminderEnabled, type ReminderCreateRequest, type ReminderMode, type ReminderResponse, type ReminderRunResponse } from "./api";

const { Title, Text, Paragraph } = Typography;
const runStatus = { PENDING: "待執行", SUCCEEDED: "執行完成", FAILED: "執行失敗" };
const modeName = { ONCE: "單次", DAILY: "每日", WEEKLY: "每週", MONTHLY: "每月", CRON: "Cron" };
const zonedDate = (value: string | null | undefined, zone = "Asia/Taipei") => {
  if (!value) return "—";
  try {
    return new Intl.DateTimeFormat("zh-TW", {
      timeZone: zone, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
    }).format(new Date(value));
  } catch {
    // Display the server UTC timestamp honestly if this browser lacks the zone.
    return `${value}（原始時間；瀏覽器不支援此時區顯示）`;
  }
};

export default function ReminderCard({ accessToken }: { accessToken: string }) {
  const [reminders, setReminders] = useState<ReminderResponse[]>([]);
  const [runs, setRuns] = useState<Record<string, ReminderRunResponse[]>>({});
  const [text, setText] = useState("");
  const [when, setWhen] = useState("");
  const [mode, setMode] = useState<ReminderMode>("ONCE");
  const [zone, setZone] = useState("Asia/Taipei");
  const [localTime, setLocalTime] = useState("09:00");
  const [weekday, setWeekday] = useState("0");
  const [monthday, setMonthday] = useState("1");
  const [cron, setCron] = useState("");
  const [loading, setLoading] = useState(true);
  const [creating, setCreating] = useState(false);
  const [pending, setPending] = useState<Record<string, boolean>>({});
  const [uncertain, setUncertain] = useState<Record<string, string>>({});
  const [error, setError] = useState<string | null>(null);
  const [listReadWarning, setListReadWarning] = useState<string | null>(null);
  const [historyReadWarnings, setHistoryReadWarnings] = useState<Record<string, boolean>>({});
  const epoch = useRef(0);
  const readSequence = useRef(0);
  const sequence = useRef(0);
  const historySequence = useRef(new Map<string, number>());
  const latestHistory = useRef<Record<string, ReminderRunResponse[]>>({});
  const createLock = useRef(false);
  const runLocks = useRef(new Set<string>());

  const refresh = useCallback(async () => {
    const current = epoch.current;
    const read = ++sequence.current;
    readSequence.current = read;
    for (const id of historySequence.current.keys()) historySequence.current.set(id, read);
    setLoading(true);
    try {
      const result = await listReminders(accessToken);
      if (current !== epoch.current || read !== readSequence.current) return;
      setListReadWarning(null);
      setReminders(result);
      await Promise.all(result.map(async item => {
        const id = item.reminder_id;
        if ((historySequence.current.get(id) ?? 0) > read) return;
        historySequence.current.set(id, read);
        try {
          const history = await getReminderRuns(id, accessToken);
          if (current === epoch.current && historySequence.current.get(id) === read) {
            latestHistory.current[id] = history;
            setRuns(previous => ({ ...previous, [id]: history }));
            setHistoryReadWarnings(previous => { const next = { ...previous }; delete next[id]; return next; });
          }
        } catch {
          if (current === epoch.current && historySequence.current.get(id) === read) setHistoryReadWarnings(previous => ({ ...previous, [id]: true }));
        }
      }));
    } catch {
      if (current === epoch.current && read === readSequence.current) setListReadWarning("無法取得提醒紀錄，請稍後刷新或重新登入。");
    } finally {
      if (current === epoch.current && read === readSequence.current) setLoading(false);
    }
  }, [accessToken]);

  // App's user/tenant/membership key remounts on identity change. Token renewal
  // is the same identity: retain drafts and in-flight/uncertain operation locks.
  useEffect(() => () => { epoch.current++; }, []);
  useEffect(() => { void refresh(); }, [refresh]);

  async function create() {
    if (createLock.current) return;
    if (!text.trim()) return;
    if (mode === "ONCE" && !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(when)) return;
    if (mode !== "ONCE" && (!zone.trim() || (mode === "CRON" ? !cron.trim() : !localTime))) return;
    createLock.current = true;
    setCreating(true); setError(null);
    const current = epoch.current;
    try {
      // ONCE keeps its original Taipei wall-clock wire contract. Recurrence is
      // input only: the server alone computes next occurrence and DST rules.
      const base = { reminder_text: text.trim(), timezone: zone.trim() };
      const request: ReminderCreateRequest = mode === "ONCE"
        ? { reminder_text: text.trim(), timezone: "Asia/Taipei", scheduled_for: `${when}:00+08:00` }
        : mode === "DAILY" ? { ...base, mode, local_time: localTime }
        : mode === "WEEKLY" ? { ...base, mode, local_time: localTime, weekday: Number(weekday) }
        : mode === "MONTHLY" ? { ...base, mode, local_time: localTime, monthday: Number(monthday) }
        : { ...base, mode, cron_expression: cron.trim() };
      await createReminder(request, accessToken);
      if (current !== epoch.current) return;
      setText(""); setWhen("");
      await refresh();
    } catch (cause) {
      if (current !== epoch.current) return;
      setError(cause instanceof APIError && cause.status === 422
        ? mode === "ONCE" ? "請確認提醒內容與未來的台北時間，再自行送出。" : "請確認提醒內容、時區與週期設定，再自行送出。"
        : "建立結果尚未確認，請先刷新提醒紀錄，不要重複建立。");
    } finally {
      if (current === epoch.current) { createLock.current = false; setCreating(false); }
    }
  }

  async function toggle(item: ReminderResponse) {
    const id = item.reminder_id;
    if (runLocks.current.has(id) || uncertain[id]) return;
    runLocks.current.add(id);
    setPending(previous => ({ ...previous, [id]: true }));
    const current = epoch.current;
    try {
      const result = await setReminderEnabled(id, item.enabled === false, accessToken);
      if (current !== epoch.current) return;
      // Invalidate a pre-mutation collection read before displaying the durable
      // response; refresh then uses the existing history freshness protections.
      readSequence.current = ++sequence.current;
      setReminders(previous => previous.map(value => value.reminder_id === id ? result : value));
      setError(null);
      await refresh();
    } catch (cause) {
      if (current !== epoch.current) return;
      setError(cause instanceof APIError && [403, 404, 409, 422].includes(cause.status)
        ? "無法變更此提醒，請刷新紀錄並確認目前權限與設定。"
        : "啟停結果尚未確認，請先刷新提醒紀錄，不會自動重送。");
    } finally {
      if (current === epoch.current) {
        runLocks.current.delete(id); setPending(previous => ({ ...previous, [id]: false }));
      }
    }
  }

  async function runNow(id: string, retainedKey?: string) {
    if (runLocks.current.has(id) || (uncertain[id] && retainedKey !== uncertain[id])) return;
    runLocks.current.add(id);
    setPending(previous => ({ ...previous, [id]: true }));
    const current = epoch.current;
    const key = retainedKey ?? crypto.randomUUID();
    try {
      const durable = await runReminderNow(id, key, accessToken);
      if (current !== epoch.current) return;
      // History freshness belongs to this reminder, not to another reminder's
      // independent mutation or the list. Keep the last durable history visible.
      const ticket = ++sequence.current;
      historySequence.current.set(id, ticket);
      const result = await getReminderRuns(id, accessToken);
      if (current === epoch.current) {
        if (historySequence.current.get(id) === ticket) {
          latestHistory.current[id] = result;
          setRuns(previous => ({ ...previous, [id]: result }));
          setHistoryReadWarnings(previous => { const next = { ...previous }; delete next[id]; return next; });
        }
        // Confirmation of this UUID is independent of UI read freshness.
        if (!(latestHistory.current[id] ?? []).some(run => run.run_id === durable.run_id)) throw new Error("Durable run not visible yet");
        setUncertain(previous => { const next = { ...previous }; delete next[id]; return next; });
        setError(null);
      }
    } catch {
      if (current === epoch.current) {
        setUncertain(previous => ({ ...previous, [id]: key }));
        setError("執行結果尚未確認，請刷新執行紀錄。");
      }
    } finally {
      if (current === epoch.current) {
        runLocks.current.delete(id); setPending(previous => ({ ...previous, [id]: false }));
      }
    }
  }

  return (
    <Card title={<Title level={3} style={{ margin: 0 }}>個人提醒</Title>}>
      <Space direction="vertical" size="middle" style={{ width: "100%" }}>
        <Paragraph style={{ marginBottom: 0 }}>安排單次或週期工作提醒，查看自己的執行紀錄。此階段只記錄執行結果，尚未發送外部通知。</Paragraph>
        <Text type="secondary">{mode === "ONCE" ? "時區：Asia/Taipei（台北，UTC+08:00）" : `週期時區：${zone.trim()}（IANA）`}</Text>
        {error && <Alert type="warning" showIcon message={error} />}
        {listReadWarning && <Alert type="warning" showIcon message={listReadWarning} />}
        <form onSubmit={event => { event.preventDefault(); void create(); }}>
          <Space direction="vertical" style={{ width: "100%" }}>
            <label htmlFor="reminder-text">提醒內容</label>
            <Input.TextArea id="reminder-text" value={text} maxLength={2000} rows={2} onChange={event => setText(event.target.value)} disabled={creating} />
            <label htmlFor="reminder-mode">排程模式</label>
            <select id="reminder-mode" value={mode} onChange={event => setMode(event.target.value as ReminderMode)} disabled={creating}>
              {(Object.keys(modeName) as ReminderMode[]).map(value => <option key={value} value={value}>{modeName[value]}</option>)}
            </select>
            {mode === "ONCE" ? <>
              <label htmlFor="reminder-time">一次執行時間（台北）</label>
              <Input id="reminder-time" type="datetime-local" value={when} onChange={event => setWhen(event.target.value)} disabled={creating} />
            </> : <>
              <label htmlFor="reminder-zone">時區（IANA）</label>
              <Input id="reminder-zone" value={zone} onChange={event => setZone(event.target.value)} disabled={creating} />
              {mode === "CRON" ? <>
                <label htmlFor="reminder-cron">Cron（五欄位）</label>
                <Input id="reminder-cron" placeholder="例如：30 9 * * MON" value={cron} onChange={event => setCron(event.target.value)} disabled={creating} />
              </> : <>
                <label htmlFor="reminder-local-time">當地執行時間</label>
                <Input id="reminder-local-time" type="time" value={localTime} onChange={event => setLocalTime(event.target.value)} disabled={creating} />
              </>}
              {mode === "WEEKLY" && <>
                <label htmlFor="reminder-weekday">每週執行日</label>
                <select id="reminder-weekday" value={weekday} onChange={event => setWeekday(event.target.value)} disabled={creating}>
                  {["週一", "週二", "週三", "週四", "週五", "週六", "週日"].map((value, index) => <option key={value} value={index}>{value}</option>)}
                </select>
              </>}
              {mode === "MONTHLY" && <>
                <label htmlFor="reminder-monthday">每月執行日</label>
                <Input id="reminder-monthday" type="number" min={1} max={31} value={monthday} onChange={event => setMonthday(event.target.value)} disabled={creating} />
                <Text type="secondary">當月沒有指定日期時，略過該月；下次執行時間由伺服器決定。</Text>
              </>}
            </>}
            <Button type="primary" htmlType="submit" loading={creating} disabled={!text.trim() || creating || (mode === "ONCE" ? !when : !zone.trim() || (mode === "CRON" ? !cron.trim() : !localTime))}>建立提醒</Button>
          </Space>
        </form>
        <Button loading={loading} onClick={() => void refresh()}>刷新執行紀錄</Button>
        <Text type="secondary">立即執行不會取消原定的一次提醒。</Text>
        {!loading && !reminders.length && <Text type="secondary">尚無個人提醒</Text>}
        {reminders.map(item => (
          <section key={item.reminder_id} aria-label={item.reminder_text} style={{ borderTop: "1px solid #e7eceb", paddingTop: 16 }}>
            <Space direction="vertical" style={{ width: "100%" }}>
              <Text strong>{item.reminder_text}</Text>
              {historyReadWarnings[item.reminder_id] && <Alert type="warning" showIcon message="部分執行紀錄無法取得，已保留先前紀錄，請稍後刷新。" />}
              {(item.mode ?? "ONCE") === "ONCE" ? <>
                <Text>原定時間：{zonedDate(item.scheduled_for)}（台北） · 儲存時區：{item.timezone}</Text>
                <Tag>{item.status === "SCHEDULED" ? "已排程" : "原定執行完成"}</Tag>
              </> : <>
                <Text>模式：{modeName[item.mode!]} · 儲存時區：{item.timezone}</Text>
                <Text>下次執行：{zonedDate(item.next_run_at, item.timezone)}</Text>
                <Tag>{item.enabled === false ? "已停用" : "已啟用"}</Tag>
                <Button onClick={() => void toggle(item)} disabled={pending[item.reminder_id] || Boolean(uncertain[item.reminder_id])}>{item.enabled === false ? "重新啟用週期" : "停用週期"}</Button>
              </>}
              <Button onClick={() => void runNow(item.reminder_id)} loading={pending[item.reminder_id]} disabled={pending[item.reminder_id] || Boolean(uncertain[item.reminder_id]) || ((item.mode ?? "ONCE") !== "ONCE" && item.enabled === false)}>立即執行</Button>
              {uncertain[item.reminder_id] && <>
                <Text type="secondary">確認會沿用原識別碼，可能完成原先尚未建立的執行，不會建立第二筆。</Text>
                <Button disabled={pending[item.reminder_id]} onClick={() => void runNow(item.reminder_id, uncertain[item.reminder_id])}>以原識別碼確認執行</Button>
              </>}
              {(runs[item.reminder_id] ?? []).map(run => (
                <div key={run.run_id}>
                  <Text>{run.trigger === "SCHEDULED" ? "原定執行" : "立即執行紀錄"}</Text>{" "}<Tag>{run.error_code === "REMINDER:SCHEDULE_DISABLED" ? "已因停用取消" : runStatus[run.status]}</Tag>
                  <Paragraph type="secondary" style={{ marginBottom: 4 }}>開始：{zonedDate(run.started_at, item.timezone)} · 完成：{zonedDate(run.finished_at, item.timezone)} · 執行次數：{run.execution_attempt}</Paragraph>
                </div>
              ))}
            </Space>
          </section>
        ))}
      </Space>
    </Card>
  );
}
