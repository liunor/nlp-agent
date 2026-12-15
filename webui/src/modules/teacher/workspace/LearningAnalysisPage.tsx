import { Alert, Badge, Button, Card, ConfigProvider, Descriptions, Empty, Flex, Grid, Input, Menu, Progress, Select, Skeleton, Space, Table, Tag, Typography } from "antd";
import zhCN from "antd/locale/zh_CN";
import { NavLink, useNavigate, useParams } from "react-router-dom";
import { NotFoundPage } from "@/app/NotFoundPage";
import { initialQuestionPeriod, QuestionActivityPanel, QuestionQuery } from "./QuestionActivityPanel";
import type { ReactNode } from "react";
import { ArrowUpRight, Check, ChevronDown, Flag, MessageSquare, Sparkles } from "lucide-react";
import { useEffect, useRef, useState } from "react";

import { api } from "@/platform/http/api";
import type { LearningAnalysisDiagnosis, TeacherAIDiagnosis, TeacherAIAnalysisResult, TeacherLearningAnalysis, TeacherOverview } from "@/shared/types";

const PROBLEM_COLORS = ["#6758c9", "#4d8fd9", "#e2913d", "#d36a91", "#3ca579", "#929aaa"];
const MAX_NOTE_LENGTH = 2000;
const EMPTY_ANALYSIS: TeacherLearningAnalysis = {
  scope: { period_days: 30, period_label: "近 30 天", role_label: "学生", student_count: 0, attempt_count: 0 },
  conclusions: { weak: null, declining: null, good: null },
  diagnoses: [],
  problem_distribution: [],
  mastery_trend: { months: [], series: [] },
};
type AIState = "not-generated" | "loading" | "completed" | "failed" | "expired";
type SaveState = "idle" | "saving" | "saved" | "error";

function rateText(value: number | null) {
  return value == null ? "—" : `${value}%`;
}

function deltaText(current: number | null, previous: number | null) {
  if (current == null || previous == null) return "暂无对比";
  const delta = Math.round((current - previous) * 100) / 100;
  return `${delta > 0 ? "+" : ""}${delta}%`;
}

function TrendBadge({ item }: { item: LearningAnalysisDiagnosis }) {
  if (item.trend === "down") return <Tag color="error">下降</Tag>;
  if (item.trend === "up") return <Tag color="success">上升</Tag>;
  return <Tag>{item.previous_mastery_rate == null ? "暂无对比" : item.mastery_rate != null && item.mastery_rate >= 80 ? "稳定" : "稳定偏低"}</Tag>;
}

function ConclusionCard({ label, item, tone, onView, personLabel = "学生" }: { label: string; personLabel?: string; item: LearningAnalysisDiagnosis | null; tone: "error" | "warning" | "success"; onView: (id: string) => void }) {
  return <Card>
    <Flex vertical gap={12}>
      <Flex align="center" justify="space-between">
        <Badge status={tone} text={label} />
        {item && <Button type="text" size="small" aria-label={`查看详情 ${item.knowledge_point_name}`}
          icon={<ArrowUpRight size={16} />} onClick={() => onView(item.knowledge_point_id)} />}
      </Flex>
      {item ? <>
        <Flex align="center" justify="space-between" gap={12}>
          <Typography.Text strong ellipsis={{ tooltip: item.knowledge_point_name }} style={{ fontSize: 18 }}>{item.knowledge_point_name}</Typography.Text>
          <Typography.Text strong style={{ fontSize: 22 }}>{rateText(item.mastery_rate)}</Typography.Text>
        </Flex>
        <Typography.Text type="secondary" ellipsis>{item.content_name} · {item.student_count} 名{personLabel} · 较上期 {deltaText(item.mastery_rate, item.previous_mastery_rate)}</Typography.Text>
      </> : <Typography.Text type="secondary">暂无足够数据</Typography.Text>}
    </Flex>
  </Card>;
}

function buildPath(values: Array<number | null>, x: (index: number) => number, y: (value: number) => number) {
  let path = "";
  values.forEach((value, index) => {
    if (value == null) return;
    const previous = index > 0 ? values[index - 1] : null;
    path += previous == null ? `M ${x(index)} ${y(value)}` : ` L ${x(index)} ${y(value)}`;
  });
  return path;
}

function MasteryTrendChart({ analysis }: { analysis: TeacherLearningAnalysis }) {
  const [hoverIndex, setHoverIndex] = useState<number | null>(null);
  const months = analysis.mastery_trend.months;
  const series = analysis.mastery_trend.series;
  const values = series.flatMap((item) => item.values).filter((value): value is number => value != null);
  const compact = Grid.useBreakpoint().md === false;
  if (!months.length || !values.length) return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="当前范围暂无掌握率记录" />;
  const rawMax = Math.max(...values);
  const axisMax = rawMax === 0 ? 100 : Math.min(100, Math.max(10, Math.ceil((rawMax + 5) / 10) * 10));
  const chartHeight = Math.min(480, Math.max(300, 270 + series.length * 22));
  const left = 58;
  const right = 22;
  const top = 20;
  const bottom = 42;
  const chartWidth = compact ? 360 : 900;
  const plotWidth = chartWidth - left - right;
  const plotHeight = chartHeight - top - bottom;
  const x = (index: number) => months.length <= 1 ? left + plotWidth / 2 : left + (index / (months.length - 1)) * plotWidth;
  const y = (value: number) => top + plotHeight - (value / axisMax) * plotHeight;
  const yTicks = [0, axisMax / 4, axisMax / 2, axisMax * 0.75, axisMax];
  return <div className="teacher-analysis-chart-wrap">
    <Typography.Text type="secondary">展示最需要关注的 5 个知识点，选择月份查看掌握率。</Typography.Text>
    <div className="teacher-analysis-chart-scroll">
      <svg className="teacher-analysis-line-chart" role="img" aria-label="内容掌握趋势折线图" viewBox={`0 0 ${chartWidth} ${chartHeight}`} data-raw-max={rawMax} data-axis-max={axisMax}>
        <title>最近五个月知识点掌握率趋势</title>
        {yTicks.map((tick) => <g key={tick}><line className="teacher-analysis-grid" x1={left} x2={chartWidth - right} y1={y(tick)} y2={y(tick)} /><text className="teacher-analysis-axis-label" x={left - 10} y={y(tick) + 4} textAnchor="end">{Math.round(tick)}%</text></g>)}
        {months.map((month, index) => <text key={month.month} className="teacher-analysis-axis-label" x={x(index)} y={chartHeight - 13} textAnchor="middle">{month.label.slice(5)}</text>)}
        {series.map((item, index) => <path key={item.knowledge_point_id} className={`teacher-analysis-line-series ${index === 0 ? "primary" : ""}`} stroke={PROBLEM_COLORS[index % PROBLEM_COLORS.length]} d={buildPath(item.values, x, y)} />)}
        {months.map((month, index) => <rect key={month.month} className="teacher-analysis-hover-target" x={x(index) - Math.max(24, plotWidth / Math.max(months.length, 1) / 2)} y={top} width={Math.max(48, plotWidth / Math.max(months.length, 1))} height={plotHeight} tabIndex={0} role="button" aria-label={`查看${month.label}掌握率`} onMouseEnter={() => setHoverIndex(index)} onFocus={() => setHoverIndex(index)} onMouseLeave={() => setHoverIndex(null)} onBlur={() => setHoverIndex(null)} />)}
        {hoverIndex != null && <line className="teacher-analysis-hover-line" x1={x(hoverIndex)} x2={x(hoverIndex)} y1={top} y2={top + plotHeight} />}
      </svg>
    </div>
    <div className="teacher-analysis-line-legend">{series.map((item, index) => <span key={item.knowledge_point_id}><i style={{ background: PROBLEM_COLORS[index % PROBLEM_COLORS.length] }} />{item.name}</span>)}</div>
    {hoverIndex != null && <div className="teacher-analysis-chart-tooltip" role="tooltip"><strong>{months[hoverIndex]?.label}</strong>{series.map((item, index) => <span key={item.knowledge_point_id}><i style={{ background: PROBLEM_COLORS[index % PROBLEM_COLORS.length] }} />{item.name} <b>{item.values[hoverIndex] == null ? "暂无数据" : `${item.values[hoverIndex]}%`}</b></span>)}</div>}
  </div>;
}

function ProblemDistributionChart({ items }: { items: TeacherLearningAnalysis["problem_distribution"] }) {
  if (!items.some((item) => item.count > 0)) return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="当前范围暂无问题分类数据" />;
  return <Flex vertical gap={16} role="group" aria-label="内容问题类型分布">
    {items.map((item) => <div key={item.name}>
      <Flex align="center" justify="space-between" gap={8} wrap>
        <Typography.Text>{item.name}</Typography.Text>
        <Typography.Text type="secondary">{item.count} 个 · {item.percentage}%</Typography.Text>
      </Flex>
      <Progress percent={item.percentage} showInfo={false} status="normal" aria-label={item.name} />
    </div>)}
  </Flex>;
}

function DiagnosisDetail({ item, focused, onFocus, onIgnore, note, onNote, onNoteCommit }: {
  item: LearningAnalysisDiagnosis;
  focused: boolean;
  onFocus: () => void;
  onIgnore: () => void;
  note: string;
  onNote: (value: string) => void;
  onNoteCommit: () => void;
}) {
  const [noteOpen, setNoteOpen] = useState(false);
  return <Flex vertical gap={14}>
    <Descriptions column={1} size="small" items={[
      { key: "finding", label: "分析结论", children: item.recommendation.conclusion },
      { key: "evidence", label: "统计证据", children: `${item.correct_count} / ${item.attempt_count} 次作答正确，错误 ${item.error_count ?? item.attempt_count - item.correct_count} 次，重复错误人数 ${item.repeated_error_student_count ?? 0} 人，平均得分 ${item.average_score == null ? "暂无" : item.average_score + " 分"}，上期掌握率 ${rateText(item.previous_mastery_rate)}。` },
      { key: "action", label: "建议动作", children: item.recommendation.action },
      ...(item.weak_criteria.length ? [{ key: "criteria", label: "重复错误评分点", children: item.weak_criteria.map((criterion) =>
        <Tag key={criterion.criterion}>{criterion.criterion} · 错误率 {criterion.error_rate}%</Tag>) }] : []),
      ...(item.question_examples?.length ? [{ key: "examples", label: "题目示例", children: <div>{item.question_examples.map((example) =>
        <p key={example.question_id}>{example.question}</p>)}</div> }] : []),
    ]} />
    <Space wrap>
      <Button size="small" icon={focused ? <Check size={14} /> : <Flag size={14} />} onClick={onFocus}
        aria-label={`${focused ? "取消关注" : "标记关注"} ${item.knowledge_point_name}`}>{focused ? "取消关注" : "标记关注"}</Button>
      <Button size="small" icon={<MessageSquare size={14} />} aria-label={`添加备注 ${item.knowledge_point_name}`}
        aria-expanded={noteOpen} onClick={() => setNoteOpen(!noteOpen)}>{note ? "编辑备注" : "添加备注"}</Button>
      <Button type="text" size="small" aria-label={`忽略 ${item.knowledge_point_name}`} onClick={onIgnore}>忽略</Button>
    </Space>
    {noteOpen && <Input.TextArea aria-label={`${item.knowledge_point_name}备注`} value={note} maxLength={MAX_NOTE_LENGTH}
      showCount={{ formatter: ({ count, maxLength }) => count + "/" + maxLength }} autoSize={{ minRows: 3, maxRows: 10 }} onChange={(event) => onNote(event.target.value)}
      onBlur={onNoteCommit} placeholder="记录课堂观察或后续跟进计划…" />}
  </Flex>;
}

function priorityLabel(level: TeacherAIDiagnosis["level"]) {
  return level === "high" ? "高关注" : level === "medium" ? "建议关注" : "持续观察";
}

function AIDiagnosisCard({ item, base, focused, onFocus, onIgnore }: { item: TeacherAIDiagnosis; base: LearningAnalysisDiagnosis; focused: boolean; onFocus: () => void; onIgnore: () => void }) {
  const [showEvidence, setShowEvidence] = useState(false);
  const examples = item.question_examples ?? [];
  return <Card type="inner" title={item.knowledge_point_name} extra={<Tag color={item.level === "high" ? "error" : "processing"}>{priorityLabel(item.level)}</Tag>}>
    <Flex vertical gap={12}>
      <Typography.Text type="secondary">{item.error_type} · 置信度 {item.confidence === "high" ? "高" : item.confidence === "low" ? "低" : "中"}</Typography.Text>
      <Space wrap>
        <Tag>掌握率 {rateText(base.mastery_rate)}</Tag><Tag>较上期 {deltaText(base.mastery_rate, base.previous_mastery_rate)}</Tag>
        <Tag>{base.student_count} 人</Tag><Tag>{base.attempt_count} 次作答</Tag>
      </Space>
      <Descriptions size="small" column={1} items={[
        { key: "problem", label: "问题表现", children: item.problem },
        { key: "cause", label: "可能原因", children: item.cause || item.problem },
        { key: "suggestions", label: "参考做法", children: <ol className="list-decimal pl-4">{item.suggestions.map((suggestion) => <li key={suggestion}>{suggestion}</li>)}</ol> },
      ]} />
      {showEvidence && <div>
        <Typography.Text strong>判断依据</Typography.Text>{item.evidence.map((evidence) => <p key={evidence}>{evidence}</p>)}
        {examples.length > 0 && <><Typography.Text strong>对应题目</Typography.Text>{examples.map((example) => <p key={example.question_id}>{example.question}</p>)}</>}
      </div>}
      <Space wrap>
        <Button size="small" aria-expanded={showEvidence} onClick={() => setShowEvidence(!showEvidence)}>{showEvidence ? "收起证据" : "查看证据"}</Button>
        <Button size="small" onClick={onFocus}>{focused ? "取消关注" : "标记关注"}</Button>
        <Button size="small" onClick={onIgnore}>忽略</Button>
      </Space>
    </Flex>
  </Card>;
}

function generatedTime(value: string | undefined) {
  if (!value) return "—";
  const parsed = new Date(value);
  return Number.isNaN(parsed.valueOf()) ? value : parsed.toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
}

function scopedConclusions(items: LearningAnalysisDiagnosis[]) {
  return {
    weak: items.find((item) => item.data_sufficiency === "sufficient" && item.mastery_rate != null && item.mastery_rate < 60) ?? null,
    declining: items.find((item) => item.trend === "down") ?? null,
    good: [...items].reverse().find((item) => item.data_sufficiency === "sufficient" && item.mastery_rate != null && item.mastery_rate >= 80 && item.trend !== "down") ?? null,
  };
}

function scopeAnalysis(analysis: TeacherLearningAnalysis, items: LearningAnalysisDiagnosis[]): TeacherLearningAnalysis {
  const counts = new Map<string, number>(items.map((item) => [item.problem_type, 0]));
  const pointIds = new Set(items.map((item) => item.knowledge_point_id));
  const pointNames = new Set(items.map((item) => item.knowledge_point_name));
  items.forEach((item) => counts.set(item.problem_type, (counts.get(item.problem_type) ?? 0) + 1));
  const total = [...counts.values()].reduce((sum, count) => sum + (count > 0 ? count : 0), 0);
  return {
    ...analysis,
    diagnoses: items,
    conclusions: scopedConclusions(items),
    problem_distribution: analysis.problem_distribution.map((item) => {
      const count = counts.get(item.name) ?? 0;
      return { ...item, count, percentage: total ? Math.round((count / total) * 10000) / 100 : 0 };
    }),
    mastery_trend: {
      ...analysis.mastery_trend,
      series: analysis.mastery_trend.series.filter((item) => pointIds.has(item.knowledge_point_id) || pointNames.has(item.name)),
    },
  };
}

function AIAnalysisPanel({ state, result, error, onGenerate, analysis, ignored, focused, onFocus, onIgnore }: { state: AIState; result: TeacherAIAnalysisResult | null; error: string; onGenerate: () => void; analysis: TeacherLearningAnalysis; ignored: Set<string>; focused: Set<string>; onFocus: (id: string) => void; onIgnore: (id: string) => void }) {
  const aiDiagnoses = (result?.diagnoses ?? []).filter((item) => !ignored.has(item.knowledge_point_id)).slice(0, 5);
  const baseById = new Map(analysis.diagnoses.map((item) => [item.knowledge_point_id, item]));
  const questionInsights = result?.question_insights ?? [];
  const statusText = state === "loading" ? "正在分析" : state === "completed" ? "分析完成" : state === "failed" ? !result ? "分析失败，请重试" : questionInsights.length ? "基础摘要 · AI 暂不可用" : aiDiagnoses.length ? "分析失败 · 已展示规则版诊断" : "暂无可分析数据" : state === "expired" ? "已过期" : "未生成";
  return <section aria-label="AI 内容分析"><Card><Flex vertical gap={16} className="break-words">
    <Flex wrap align="center" gap={12}>
      <h2 className="text-xl font-semibold">AI 内容分析</h2>
      <Tag>{statusText}</Tag>
      <Button type="primary" className="ml-auto" icon={<Sparkles size={16} />} onClick={onGenerate} loading={state === "loading"}>
        {state === "not-generated" ? "生成 AI 内容分析" : "重新生成分析"}
      </Button>
    </Flex>
    {state === "not-generated" && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="点击生成后，结合所选班级的提问和练习记录分析。提问次数不代表掌握程度。" />}
    {state === "loading" && <Skeleton active />}
    {state === "expired" && <Alert type="warning" showIcon title="当前筛选条件已变化，请重新生成分析" />}
    {(state === "completed" || state === "failed") && result && <>
      <Typography.Text strong>{result.summary}</Typography.Text>
      <Space wrap>
        <span>练习范围：{analysis.scope.period_label}</span><span>参与人数：{analysis.scope.student_count} 人</span>
        <span>作答：{analysis.scope.attempt_count} 次</span><span>生成：{generatedTime(result.generated_at)}</span>
        <span>模型：{result.source === "deepseek" ? result.model : `${result.model} · 规则兜底`}</span>
      </Space>
      {result.message && <Alert title={result.message} showIcon />}
      {questionInsights.length > 0 && <section aria-label="提问内容解读">
        <Typography.Title level={4}>提问内容解读</Typography.Title>
        <Typography.Text type="secondary">{result.question_scope?.start_date} 至 {result.question_scope?.end_date} · {result.question_scope?.question_count ?? 0} 次提问 · {result.question_scope?.user_count ?? 0} 人。{result.question_scope?.search && `关键词：${result.question_scope.search}。`}仅说明提问关注点，不判断掌握程度。{result.question_scope?.sampled && "基于高频问题与部分提问样例。"}</Typography.Text>
        {questionInsights.map((item, index) => <Card key={index} className="mt-3" type="inner" title={item.title}>
          <Typography.Paragraph>{item.observation}</Typography.Paragraph>
          {item.sources.map((source) => <p key={source.ref}><q>{source.question}</q>{source.kind === "frequent" ? ` · ${source.question_count} 次提问 / ${source.user_count} 人` : " · 提问样例"}</p>)}
          <Typography.Text strong>答疑建议</Typography.Text>
          <ul className="list-disc pl-5">{item.suggestions.map((value, i) => <li key={i}>{value}</li>)}</ul>
        </Card>)}
      </section>}
      {aiDiagnoses.length ? aiDiagnoses.map((item) => {
        const base = baseById.get(item.knowledge_point_id);
        return base && <AIDiagnosisCard key={item.knowledge_point_id} item={item} base={base} focused={focused.has(item.knowledge_point_id)}
          onFocus={() => onFocus(item.knowledge_point_id)} onIgnore={() => onIgnore(item.knowledge_point_id)} />;
      }) : <Typography.Text type="secondary">{questionInsights.length ? "暂无足够练习证据判断知识掌握程度，以上已展示提问内容解读。" : "当前范围暂无可分析的提问或足够的练习证据。"}</Typography.Text>}
    </>}
    {state === "failed" && error && <Alert type="error" showIcon title={error} />}
  </Flex></Card></section>;
}

const reportPages = [
  ["", "知识点诊断"], ["questions", "提问明细"], ["frequent", "共同高频问题"],
  ["trends", "掌握趋势"], ["ai", "AI 分析"],
].map(([path, label]) => ({ path, label, value: path ? "/teacher/reports/" + path : "/teacher/reports" }));

export function LearningAnalysisPage({ data, workspaceId = "default", classroomId, headerControls, onPeriodChange }: { data: TeacherOverview; workspaceId?: string; classroomId?: string; headerControls?: ReactNode; onPeriodChange?: (days: number) => void }) {
  const compact = Grid.useBreakpoint().md === false;
  const navigate = useNavigate();
  const { section = "", questionId } = useParams();
  useEffect(() => {
    window.scrollTo(0, 0);
    const container = document.querySelector(".teacher-content");
    if (container) {
      container.scrollTop = 0;
    }
  }, [section, questionId]);
  const aiGeneration = useRef(0);
  const [questionPeriod, setQuestionPeriod] = useState(initialQuestionPeriod);
  const everyone = data.data_scope?.mode === "all_users";
  const personLabel = everyone ? "用户" : "学生";
  const analysis = data.learning_analysis ?? EMPTY_ANALYSIS;
  const truncated = data.truncated ?? data.data_completeness?.complete === false;
  const completenessMessage = data.data_completeness?.message ?? "统计达到数据读取上限，更早的历史记录未能全部纳入分析；当前周期的数据完整，但上期对比与历史趋势可能不完整。";
  const [focused, setFocused] = useState<Set<string>>(() => new Set(data.annotations?.focused ?? []));
  const [ignored, setIgnored] = useState<Set<string>>(() => new Set(data.annotations?.ignored ?? []));
  const [notes, setNotes] = useState<Record<string, string>>(() => data.annotations?.notes ?? {});
  const [expandedDiagnosis, setExpandedDiagnosis] = useState<string | null>(null);
  const [selectedCourse, setSelectedCourse] = useState("all");
  const [selectedPoint, setSelectedPoint] = useState("all");
  const [aiState, setAIState] = useState<AIState>("not-generated");
  const [aiResult, setAIResult] = useState<TeacherAIAnalysisResult | null>(null);
  const [aiError, setAIError] = useState("");
  const [showInsufficient, setShowInsufficient] = useState(false);
  const [showIgnored, setShowIgnored] = useState(false);
  const [saveState, setSaveState] = useState<SaveState>("idle");
  const [saveError, setSaveError] = useState("");
  const courseOptions = Array.from(new Set(analysis.diagnoses.map((item) => item.content_name)));
  const pointOptions = Array.from(new Set(analysis.diagnoses.map((item) => item.knowledge_point_name)));
  const visibleDiagnoses = analysis.diagnoses.filter((item) => !ignored.has(item.knowledge_point_id) && (selectedCourse === "all" || item.content_name === selectedCourse) && (selectedPoint === "all" || item.knowledge_point_name === selectedPoint));
  const ignoredDiagnoses = analysis.diagnoses.filter((item) => ignored.has(item.knowledge_point_id));
  const scopedAnalysis = scopeAnalysis(analysis, visibleDiagnoses);
  const evidenceDiagnoses = scopedAnalysis.diagnoses.filter((item) => item.data_sufficiency === "sufficient");
  const insufficientDiagnoses = scopedAnalysis.diagnoses.filter((item) => item.data_sufficiency !== "sufficient");
  const expireAI = () => { aiGeneration.current += 1; setAIState((current) => current === "not-generated" ? current : "expired"); };
  const persistAnnotations = async (nextFocused: string[], nextIgnored: string[], nextNotes: Record<string, string>) => {
    setSaveState("saving");
    setSaveError("");
    try {
      await api.updateTeacherAnalysisAnnotations(workspaceId, { focused: nextFocused, ignored: nextIgnored, notes: nextNotes });
      setSaveState("saved");
    } catch (reason) {
      setSaveState("error");
      setSaveError(reason instanceof Error ? reason.message : String(reason));
    }
  };
  const focus = (id: string) => {
    const next = new Set(focused);
    if (next.has(id)) next.delete(id); else next.add(id);
    setFocused(next);
    void persistAnnotations([...next], [...ignored], notes);
  };
  const ignore = (id: string) => {
    const next = new Set(ignored);
    if (next.has(id)) next.delete(id); else next.add(id);
    setIgnored(next);
    void persistAnnotations([...focused], [...next], notes);
  };
  const handleNote = (id: string, value: string) => setNotes((current) => ({ ...current, [id]: value }));
  const commitNotes = () => void persistAnnotations([...focused], [...ignored], notes);
  const retrySave = () => void persistAnnotations([...focused], [...ignored], notes);
  const viewDiagnosis = (id: string) => { setSelectedCourse("all"); setSelectedPoint("all"); setExpandedDiagnosis(id); window.requestAnimationFrame(() => document.getElementById(`teacher-analysis-diagnosis-${id}`)?.scrollIntoView({ behavior: "smooth", block: "center" })); };
  const generate = async () => {
    const generation = ++aiGeneration.current;
    setAIResult(null);
    setAIState("loading");
    setAIError("");
    try {
      const result = await api.generateTeacherAIAnalysis(workspaceId, { question_start_date: questionPeriod.start, question_end_date: questionPeriod.end, question_search: questionPeriod.search, ...(classroomId ? { classroom_id: classroomId } : {}), course_id: selectedCourse, content_scope: selectedPoint, period_days: analysis.scope.period_days, force_refresh: aiResult != null });
      if (generation !== aiGeneration.current) return;
      setAIResult(result);
      setAIState(result.status === "completed" ? "completed" : "failed");
    } catch (reason) {
      if (generation !== aiGeneration.current) return;
      setAIState("failed");
      setAIError(reason instanceof Error ? reason.message : String(reason));
    }
  };
  const current = reportPages.find(({ path }) => path === section);
  if (!current || (questionId && section !== "questions")) {
    return <NotFoundPage />;
  }
  const applyQuestionPeriod = (value: typeof questionPeriod) => {
    setQuestionPeriod(value);
    expireAI();
  };
  const questions = section === "questions" || section === "frequent";
  const toggleDiagnosis = (id: string) => setExpandedDiagnosis((current) => current === id ? null : id);
  const toggleButton = (item: LearningAnalysisDiagnosis) => {
    const open = expandedDiagnosis === item.knowledge_point_id;
    return <Button type="link" size="small" aria-expanded={open}
      aria-label={`${open ? "收起建议" : "查看建议"} ${item.knowledge_point_name}`}
      onClick={() => toggleDiagnosis(item.knowledge_point_id)}>{open ? "收起" : "查看建议"}</Button>;
  };
  const choose = (options: string[], all: string) => [
    { label: all, value: "all" }, ...options.map((value) => ({ value, label: value })),
  ];
  return <ConfigProvider locale={zhCN} button={{ autoInsertSpace: false }}
    theme={{ token: { colorPrimary: "#6254c9", borderRadius: 8, controlHeight: 36 }, components: {
      Menu: { itemBg: "transparent", horizontalLineHeight: "48px" },
      Table: { headerBg: "#f7f8fb" },
    } }}>
    <div className="teacher-analysis-stack">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <nav className="min-w-0 flex-1" aria-label="学习分析">
          {compact ? <Select aria-label="分析页面" className="w-full" value={current.value}
            options={reportPages} onChange={(value) => navigate(value)} /> :
            <Menu mode="horizontal" selectedKeys={[current.value]} items={reportPages.map(({ path, label, value }) => ({
              key: value, label: <NavLink end={!path} to={value}>{label}</NavLink>,
            }))} />}
        </nav>
        {headerControls}
      </div>
      {questions ? <QuestionActivityPanel workspaceId={workspaceId} classroomId={classroomId}
        initialPeriod={questionPeriod} onPeriodApplied={applyQuestionPeriod} /> : <>
        {truncated && <Alert showIcon type="warning" title="分析数据可能不完整" description={completenessMessage} />}
        {saveState === "error" && <Alert showIcon type="error" title="保存失败" description={saveError || "关注、忽略或备注未能保存，刷新后可能丢失。"}
          action={<Button onClick={retrySave}>重试</Button>} />}
        {saveState === "saving" && <span role="status">正在保存关注、忽略和备注…</span>}
        {saveState === "saved" && <span role="status"><Badge status="success" text="已保存" /></span>}
        <section aria-label="学习分析筛选条件">
          <Flex align="center" gap={12} wrap>
            <Select aria-label="教材/课程" value={selectedCourse} className="min-w-0 flex-1 basis-48" options={choose(courseOptions, "全部教材内容")}
              onChange={(value) => { setSelectedCourse(value); expireAI(); }} />
            <Select aria-label="内容范围" value={selectedPoint} className="min-w-0 flex-1 basis-48" options={choose(pointOptions, "全部主题与知识点")}
              onChange={(value) => { setSelectedPoint(value); expireAI(); }} />
            <Select aria-label="时间范围" value={analysis.scope.period_days} className="w-32" options={[30, 60, 90].map((value) => ({ value, label: `近 ${value} 天` }))}
              onChange={(value) => { expireAI(); onPeriodChange?.(value); }} />
            <Space><Tag>{everyone ? "所有有效用户" : "学生角色"}</Tag>
              <Typography.Text type="secondary">{analysis.scope.student_count} 名{personLabel} · {analysis.scope.attempt_count} 次作答</Typography.Text>
            </Space>
          </Flex>
        </section>
        {section === "ai" ? <>
          <Card title="提问范围">
            <QuestionQuery period={questionPeriod} onApply={applyQuestionPeriod} submitLabel="应用提问范围" />
            <div className="mt-3 break-words"><Typography.Text type="secondary">已应用 {questionPeriod.start} 至 {questionPeriod.end}{questionPeriod.search && " · " + questionPeriod.search}</Typography.Text></div>
          </Card>
          <AIAnalysisPanel state={aiState} result={aiResult} error={aiError} onGenerate={() => void generate()} analysis={scopedAnalysis} ignored={ignored} focused={focused} onFocus={focus} onIgnore={ignore} />
        </> : section === "trends" ? <>
          <Card title="内容掌握趋势">
            <MasteryTrendChart analysis={scopedAnalysis} />
          </Card>
          <Card title="内容问题分布"><ProblemDistributionChart items={scopedAnalysis.problem_distribution} /></Card>
        </> : <>
          <section className="grid min-w-0 grid-cols-1 gap-4 lg:grid-cols-3" aria-label="内容分析结论">
            <ConclusionCard personLabel={personLabel} label="重点薄弱内容" item={scopedAnalysis.conclusions.weak} tone="error" onView={viewDiagnosis} />
            <ConclusionCard personLabel={personLabel} label="近期下降内容" item={scopedAnalysis.conclusions.declining} tone="warning" onView={viewDiagnosis} />
            <ConclusionCard personLabel={personLabel} label="掌握较好内容" item={scopedAnalysis.conclusions.good} tone="success" onView={viewDiagnosis} />
          </section>
          <Card styles={{ body: { padding: compact ? 12 : 20 } }}>
            <Flex wrap align="center" gap={12} className="mb-4">
              <h2 className="text-xl font-semibold">知识点诊断</h2>
              <Typography.Text type="secondary">{evidenceDiagnoses.length} 个有证据知识点{insufficientDiagnoses.length ? ` · ${insufficientDiagnoses.length} 个数据不足` : ""}</Typography.Text>
            </Flex>
            <Table<LearningAnalysisDiagnosis> rowKey="knowledge_point_id" dataSource={evidenceDiagnoses} pagination={false}
              tableLayout="fixed" locale={{ emptyText: "暂无足够的练习证据生成诊断。" }}
              expandable={{
                showExpandColumn: false,
                expandedRowKeys: expandedDiagnosis ? [expandedDiagnosis] : [],
                expandedRowRender: (item) => <DiagnosisDetail item={item} focused={focused.has(item.knowledge_point_id)}
                  onFocus={() => focus(item.knowledge_point_id)} onIgnore={() => ignore(item.knowledge_point_id)}
                  note={notes[item.knowledge_point_id] ?? ""} onNote={(value) => handleNote(item.knowledge_point_id, value)} onNoteCommit={commitNotes} />,
              }}
              columns={[
                { title: "知识点", render: (_, item) => <Flex id={`teacher-analysis-diagnosis-${item.knowledge_point_id}`} vertical gap={4}>
                  <Typography.Text strong>{focused.has(item.knowledge_point_id) && <Flag size={13} className="mr-1 inline" />}{item.knowledge_point_name}</Typography.Text>
                  <Typography.Text type="secondary">{item.content_name}</Typography.Text>
                  {compact && <><span>{item.problem_type}</span><span><TrendBadge item={item} /></span></>}
                </Flex> },
                { title: "掌握情况", width: compact ? "52%" : "30%", render: (_, item) => <Flex vertical gap={4}>
                  <div><Typography.Text strong>{rateText(item.mastery_rate)}</Typography.Text> {item.mastery_basis === "exercise" && <Tag title="掌握率按整题归因">整题级</Tag>}</div>
                  <Typography.Text type="secondary">{item.student_count} 人 · 问题 {item.question_count}</Typography.Text>
                  <Typography.Text type="secondary">作答 {item.attempt_count} · 正确 {item.correct_count} · 上期 {rateText(item.previous_mastery_rate)}</Typography.Text>
                  {compact && <div>{toggleButton(item)}</div>}
                </Flex> },
                { title: "趋势", hidden: compact, width: "13%", render: (_, item) => <TrendBadge item={item} /> },
                { title: "问题类型", hidden: compact, render: (_, item) => <Flex vertical gap={4}>
                  <span>{item.problem_type}</span><Typography.Text type="secondary">样本充足</Typography.Text>
                </Flex> },
                { title: "操作", hidden: compact, width: 112, render: (_, item) => toggleButton(item) },
              ]} />
            {insufficientDiagnoses.length > 0 && <>
              <Button className="mt-3" type="text" aria-expanded={showInsufficient} onClick={() => setShowInsufficient(!showInsufficient)}>
                {showInsufficient ? "收起" : "展开"} {insufficientDiagnoses.length} 个数据不足知识点<ChevronDown size={14} />
              </Button>
              {showInsufficient && <div className="mt-2 space-y-2 text-slate-600">
                {insufficientDiagnoses.map((item) => <p key={item.knowledge_point_id}>{item.content_name} · {item.knowledge_point_name} · 暂无练习证据</p>)}
              </div>}
            </>}
            {ignoredDiagnoses.length > 0 && <>
              <Button className="mt-3" type="text" aria-expanded={showIgnored} onClick={() => setShowIgnored(!showIgnored)}>
                {showIgnored ? "收起" : "展开"} {ignoredDiagnoses.length} 个已忽略知识点<ChevronDown size={14} />
              </Button>
              {showIgnored && ignoredDiagnoses.map((item) => <Flex key={item.knowledge_point_id} justify="space-between" align="center">
                <span>{item.content_name} · {item.knowledge_point_name}</span>
                <Button type="link" onClick={() => ignore(item.knowledge_point_id)}>恢复</Button>
              </Flex>)}
            </>}
          </Card>
        </>}
      </>}
    </div>
  </ConfigProvider>;
}
