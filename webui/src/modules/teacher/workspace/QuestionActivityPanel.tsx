import { Alert, Avatar, Badge, Button, Card, Divider, Empty, Flex, Grid, Input, Skeleton, Space, Table, Typography } from "antd";
import { ArrowLeft, Bot, ChevronRight, Search } from "lucide-react";
import { useEffect, useState, type FormEvent } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";

import { MarkdownContent } from "@/modules/student/components/MarkdownContent";
import { api } from "@/platform/http/api";
import type { TeacherQuestionActivity } from "@/shared/types";

type Question = TeacherQuestionActivity["items"][number];
type FrequentQuestion = TeacherQuestionActivity["frequent"][number];

function AnswerStatus({ item }: { item: Question }) {
  if (item.error_message || item.status === "failed" || item.status === "error") return <Badge status="error" text="答复异常" />;
  if (item.status === "running" || item.status === "pending") return <Badge status="processing" text="生成中" />;
  if (item.status === "cancelled") return <Badge status="default" text="已取消" />;
  return item.answer ? <Badge status="success" text="已答复" /> : <Badge status="default" text="暂无答复" />;
}

function QuestionDetail({ item, timezone }: { item: Question; timezone: string }) {
  const name = item.display_name || item.username;
  return <Card>
    <Flex align="center" gap={12} wrap>
      <Avatar size={40} style={{ background: "var(--teacher-soft)", color: "var(--teacher-accent)" }}>{name.slice(0, 1)}</Avatar>
      <div className="min-w-0 flex-1 break-words">
        <Typography.Text strong>{name}</Typography.Text> <Typography.Text type="secondary">@{item.username}</Typography.Text>
        <div><Typography.Text type="secondary">{item.created_at.replace("T", " ").slice(0, 19)} · {timezone}</Typography.Text></div>
      </div>
      <AnswerStatus item={item} />
    </Flex>
    <div className="mt-6 whitespace-pre-wrap text-base leading-7 [overflow-wrap:anywhere]">{item.question}</div>
    <Divider />
    <Flex align="center" gap={8} className="mb-3">
      <Bot size={19} aria-hidden /><Typography.Text strong>AI 模型答复</Typography.Text>
    </Flex>
    {item.answer ? <MarkdownContent>{item.answer}</MarkdownContent> :
      <Typography.Text type="secondary">模型未返回内容或暂无答复。</Typography.Text>}
  </Card>;
}

export function initialQuestionPeriod() {
  const end = new Date();
  const start = new Date(end);
  start.setDate(start.getDate() - 29);
  const format = (value: Date) => `${value.getFullYear()}-${String(value.getMonth()+1).padStart(2,"0")}-${String(value.getDate()).padStart(2,"0")}`;
  return { start: format(start), end: format(end), search: "" };
}

type Period = ReturnType<typeof initialQuestionPeriod>;
type Filter = { id: string; name: string };
const listPath = "/teacher/reports/questions";
const pageSize = 10;
const pageCount = (total: number) => Math.max(1, Math.ceil(total / pageSize));

export function QuestionQuery({ period, onApply, loading, submitLabel = "查询" }: {
  period: Period;
  onApply: (value: Period) => void;
  loading?: boolean;
  submitLabel?: string;
}) {
  const [draft, setDraft] = useState(period);
  const [validationError, setValidationError] = useState("");
  const apply = (event: FormEvent) => {
    event.preventDefault();
    const days = (Date.parse(draft.end) - Date.parse(draft.start)) / 86400000;
    if (!Number.isFinite(days) || days < 0 || days >= 365) {
      setValidationError("请选择不超过365天的有效时间段");
      return;
    }
    setValidationError("");
    onApply({ ...draft });
  };
  return <form onSubmit={apply} className="grid min-w-0 grid-cols-1 gap-3 md:grid-cols-[minmax(0,1fr)_auto_auto]">
    <Input prefix={<Search size={16} aria-hidden />} aria-label="搜索提问内容" placeholder="搜索问题关键词"
      maxLength={200} allowClear value={draft.search} onChange={(event) => setDraft({ ...draft, search: event.target.value })} />
    <div className="grid grid-cols-2 gap-2 min-[360px]:grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)] min-[360px]:items-center">
      <Input type="date" aria-label="提问开始日期" required value={draft.start} onChange={(event) => setDraft({ ...draft, start: event.target.value })} />
      <span className="hidden text-slate-500 min-[360px]:block">至</span>
      <Input type="date" aria-label="提问结束日期" required value={draft.end} onChange={(event) => setDraft({ ...draft, end: event.target.value })} />
    </div>
    <Button type="primary" htmlType="submit" disabled={loading} autoInsertSpace={false}>{submitLabel}</Button>
    {validationError && <Alert className="col-span-full" type="error" showIcon title={validationError} />}
  </form>;
}

export function QuestionActivityPanel({ workspaceId, classroomId, initialPeriod, onPeriodApplied }: {
  workspaceId: string;
  classroomId?: string;
  initialPeriod?: Period;
  onPeriodApplied?: (value: Period) => void;
}) {
  const { section, questionId } = useParams();
  const frequent = section === "frequent";
  const navigate = useNavigate();
  const compact = Grid.useBreakpoint().lg === false;
  const [searchParams] = useSearchParams();
  const date = questionId && searchParams.get("date");
  const [period, setPeriod] = useState(initialPeriod ?? initialQuestionPeriod);
  const [page, setPage] = useState(1);
  const [frequentPage, setFrequentPage] = useState(1);
  const [student, setStudent] = useState<Filter | null>(null);
  const [group, setGroup] = useState<Filter | null>(null);
  const [data, setData] = useState<TeacherQuestionActivity | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const params = new URLSearchParams({
      workspace_id: workspaceId, start_date: date || period.start, end_date: date || period.end,
      page_size: String(pageSize),
    });
    if (classroomId) params.set("classroom_id", classroomId);
    if (questionId) {
      params.set("question_id", questionId);
    } else {
      params.set("search", period.search);
      params.set("page", String(page));
      params.set("frequent_page", String(frequentPage));
      if (student) params.set("student_id", student.id);
      if (group) params.set("group_id", group.id);
    }
    const { signal } = controller;
    queueMicrotask(async () => {
      if (signal.aborted) return;
      setLoading(true);
      setError("");
      try {
        const result = await api.getTeacherQuestionActivity(params, signal);
        if (signal.aborted) return;
        if (!questionId && (page > pageCount(result.total) || frequentPage > pageCount(result.frequent_total))) {
          setPage(Math.min(page, pageCount(result.total)));
          setFrequentPage(Math.min(frequentPage, pageCount(result.frequent_total)));
          return;
        }
        setData(result);
      } catch (reason) {
        if (!signal.aborted) setError(reason instanceof Error ? reason.message : "读取提问失败");
      } finally {
        if (!signal.aborted) setLoading(false);
      }
    });
    return () => controller.abort();
  }, [workspaceId, classroomId, period, page, frequentPage, student, group, revision, questionId, date]);

  const clearFilters = () => { setPage(1); setStudent(null); setGroup(null); };
  const status = loading ? <Skeleton active paragraph={{ rows: 4 }} /> : error ?
    <Alert type="error" title={error} showIcon action={<Button onClick={() => setRevision((value) => value + 1)}>重试</Button>} /> : null;

  if (questionId) {
    const item = data?.items.find((record) => record.id === questionId);
    return <section className="mx-auto grid w-full min-w-0 max-w-4xl grid-cols-1 gap-4" aria-label="单条提问">
      <Link className="inline-flex w-fit items-center gap-2 text-sm" to={listPath} replace><ArrowLeft size={16} />返回提问明细</Link>
      {status ?? (item && data ? <QuestionDetail item={item} timezone={data.timezone} /> : <Empty description="当前范围内找不到这条提问。" />)}
    </section>;
  }

  const title = frequent ? "共同高频问题" : "提问明细";
  const pagination = {
    current: frequent ? frequentPage : page,
    total: frequent ? data?.frequent_total : data?.total,
    pageSize, showSizeChanger: false, showLessItems: true, simple: compact ? { readOnly: true } : false,
    showTotal: (total: number) => `共 ${total} 条`,
    onChange: (next: number) => frequent ? setFrequentPage(next) : setPage(next),
  };
  const showStudent = (item: Question) => {
    setStudent({ id: item.user_id, name: item.display_name || item.username });
    setPage(1);
  };
  const studentLink = (item: Question) => <button type="button" className="min-w-0 truncate hover:underline"
    title="查看该用户的提问" onClick={() => showStudent(item)}>{item.display_name || item.username}</button>;
  return <section aria-label={title} className="grid min-w-0 grid-cols-1 gap-4">
    <Flex align="center" gap={16} wrap>
      <h2 className="text-2xl font-semibold">{title}</h2>
      {data && !status && <Space>
        <Typography.Text type="secondary">{data.summary.question_count} 次提问</Typography.Text>
        <Divider orientation="vertical" />
        <Typography.Text type="secondary">{data.summary.user_count} 人参与</Typography.Text>
      </Space>}
    </Flex>
    <Card styles={{ body: { padding: compact ? 12 : 20 } }}>
      <Flex vertical gap={16}>
        <QuestionQuery period={period} loading={loading} onApply={(value) => {
          setPeriod(value);
          onPeriodApplied?.(value);
          clearFilters();
          setFrequentPage(1);
        }} />
        {frequent && <Typography.Text type="secondary">至少两人提问，按涉及人数和提问次数排序。仅合并空白、标点和大小写差异。</Typography.Text>}
        {!frequent && (student || group) && <Flex align="center" gap={8} wrap>
          {student && <Typography.Text>用户：{student.name}{!status && data && "（共提问 " + data.total + " 个问题）"}</Typography.Text>}
          {group && <Typography.Text>问题：{group.name.slice(0, 30)}</Typography.Text>}
          <Button size="small" onClick={clearFilters}>清除明细筛选</Button>
        </Flex>}
        {status ?? (data && (frequent ?
          <Table<FrequentQuestion> rowKey="group_id" dataSource={data.frequent} pagination={pagination} tableLayout="fixed"
            locale={{ emptyText: "当前范围暂无多人重复提问。" }} columns={[
              { title: "代表问题", render: (_, item) => <button type="button" className="line-clamp-2 text-left font-medium hover:underline [overflow-wrap:anywhere]"
                title="查看原始提问" aria-label={`查看原始提问 ${item.question}`} onClick={() => {
                  setGroup({ id: item.group_id, name: item.question });
                  setStudent(null);
                  setPage(1);
                  navigate(listPath);
                }}>{item.question}</button> },
              { title: compact ? "人数" : "涉及人数", width: compact ? 70 : 150, align: "right", dataIndex: "user_count" },
              { title: compact ? "次数" : "提问次数", width: compact ? 70 : 150, align: "right", dataIndex: "question_count" },
            ]} /> :
          <Table<Question> rowKey="id" dataSource={data.items} pagination={pagination} tableLayout="fixed"
            locale={{ emptyText: "当前范围暂无提问。" }} columns={[
              { title: "问题原文", render: (_, item) => <>
                <Link title="查看完整问答" className="report-question-link" to={`${listPath}/${encodeURIComponent(item.id)}?date=${item.created_at.slice(0, 10)}`}>
                  <span className="line-clamp-2 [overflow-wrap:anywhere]">{item.question}</span>
                  <ChevronRight size={15} className="shrink-0 text-slate-400" aria-hidden />
                </Link>
                {compact && <Flex wrap align="center" gap={10} className="mt-2 text-xs text-slate-500">
                  {studentLink(item)}<time dateTime={item.created_at}>{item.created_at.replace("T", " ").slice(5, 16)}</time>
                  <AnswerStatus item={item} />
                </Flex>}
              </> },
              { title: "提问人", hidden: compact, width: 186, render: (_, item) => <Flex align="center" gap={10}>
                <Avatar aria-hidden style={{ background: "var(--teacher-soft)", color: "var(--teacher-accent)" }}>
                  {(item.display_name || item.username).slice(0, 1)}
                </Avatar>
                <div className="grid min-w-0"><div className="truncate">{studentLink(item)}</div>
                  <Typography.Text type="secondary" ellipsis>@{item.username}</Typography.Text>
                </div>
              </Flex> },
              { title: "答复状态", hidden: compact, width: 120, render: (_, item) => <AnswerStatus item={item} /> },
              { title: "提问时间", hidden: compact, width: 176, render: (_, item) =>
                <time title={data.timezone} dateTime={item.created_at}>{item.created_at.replace("T", " ").slice(0, 19)}</time> },
            ]} />))}
      </Flex>
    </Card>
  </section>;
}
