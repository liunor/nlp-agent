import { AlertTriangle, BookOpen, CheckCircle2, RefreshCw, School, Search, Share2, X } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { api } from "@/platform/http/api";
import type {
  DistributeBookClassroomTarget,
  DistributeBookSourceTopic,
  DistributeTeacherBookResponse,
  DistributeTeacherBookTargetsResponse,
} from "@/shared/types";
import { ConfirmDialog } from "@/shared/ui/ConfirmDialog";

interface Props {
  open: boolean;
  workspaceId: string;
  hasUnsavedChanges?: boolean;
  onClose: () => void;
}

function isTopicEligible(topic: DistributeBookSourceTopic, includeDrafts: boolean): boolean {
  if (includeDrafts) return topic.total_points > 0 && topic.status === "enabled";
  return topic.published_points > 0 && topic.status === "enabled";
}

export function DistributeBookModal({ open, workspaceId, hasUnsavedChanges = false, onClose }: Props) {
  const [targetsData, setTargetsData] = useState<DistributeTeacherBookTargetsResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<DistributeTeacherBookResponse | null>(null);

  const [selectedTopicIds, setSelectedTopicIds] = useState<string[]>([]);
  const [selectedClassroomIds, setSelectedClassroomIds] = useState<string[]>([]);
  const [classroomQuery, setClassroomQuery] = useState("");
  const [mode, setMode] = useState<"merge" | "replace">("merge");
  const [includeDrafts, setIncludeDrafts] = useState(false);
  const [publishImmediately, setPublishImmediately] = useState(true);
  const [includeBlueprints, setIncludeBlueprints] = useState(false);
  const [replaceConfirmOpen, setReplaceConfirmOpen] = useState(false);

  const requestSeq = useRef(0);

  const loadTargets = useCallback(async () => {
    const seq = ++requestSeq.current;
    setLoading(true);
    setError("");
    try {
      const response = await api.getTeacherBookDistributeTargets(workspaceId);
      if (seq !== requestSeq.current) return;
      setTargetsData(response);
      setSelectedTopicIds(
        response.topics
          .filter((topic) => topic.status === "enabled" && topic.published_points > 0)
          .map((topic) => topic.id),
      );
      setSelectedClassroomIds([]);
      setResult(null);
      setMode("merge");
      setIncludeDrafts(false);
      setPublishImmediately(true);
      setIncludeBlueprints(false);
      setClassroomQuery("");
    } catch (reason) {
      if (seq !== requestSeq.current) return;
      setError(reason instanceof Error ? reason.message : "加载班级与教材分发信息失败");
    } finally {
      if (seq === requestSeq.current) setLoading(false);
    }
  }, [workspaceId]);

  useEffect(() => {
    if (!open) return undefined;
    let cancelled = false;
    queueMicrotask(() => {
      if (!cancelled) void loadTargets();
    });
    return () => {
      cancelled = true;
    };
  }, [loadTargets, open]);

  useEffect(() => {
    if (!open) return undefined;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !replaceConfirmOpen && !submitting) {
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onClose, open, replaceConfirmOpen, submitting]);

  const handleToggleIncludeDrafts = (checked: boolean) => {
    setIncludeDrafts(checked);
    setResult(null);
    if (!targetsData) return;
    setSelectedTopicIds(
      targetsData.topics
        .filter((topic) => isTopicEligible(topic, checked))
        .map((topic) => topic.id),
    );
  };

  const eligibleTopics = useMemo(
    () => (targetsData?.topics ?? []).filter((topic) => isTopicEligible(topic, includeDrafts)),
    [includeDrafts, targetsData],
  );

  const availableClassrooms = useMemo(
    () => (targetsData?.classrooms ?? []).filter((item) => !item.is_same_workspace),
    [targetsData],
  );

  const filteredClassrooms = useMemo(() => {
    const query = classroomQuery.trim().toLocaleLowerCase();
    const all = targetsData?.classrooms ?? [];
    if (!query) return all;
    return all.filter((item) =>
      `${item.classroom_name} ${item.workspace_name} ${item.workspace_id} ${item.teacher_names.join(" ")}`
        .toLocaleLowerCase()
        .includes(query),
    );
  }, [classroomQuery, targetsData]);

  const sharedWorkspaceNotices = useMemo(() => {
    if (!targetsData) return [];
    const selectedSet = new Set(selectedClassroomIds);
    const byWorkspace = new Map<string, DistributeBookClassroomTarget[]>();
    for (const classroom of targetsData.classrooms) {
      if (!selectedSet.has(classroom.classroom_id)) continue;
      const list = byWorkspace.get(classroom.workspace_id) ?? [];
      list.push(classroom);
      byWorkspace.set(classroom.workspace_id, list);
    }
    return Array.from(byWorkspace.entries())
      .filter(([, group]) => group.length > 1)
      .map(([wsId, group]) => `${group.map((item) => item.classroom_name).join("、")}（共用工作区 ${wsId}）`);
  }, [selectedClassroomIds, targetsData]);

  const blueprintTotal = useMemo(() => {
    if (!targetsData) return 0;
    const { exercise, review, guided } = targetsData.blueprint_counts;
    return exercise + review + guided;
  }, [targetsData]);

  const toggleTopic = (topicId: string) => {
    setResult(null);
    setSelectedTopicIds((current) =>
      current.includes(topicId) ? current.filter((id) => id !== topicId) : [...current, topicId],
    );
  };

  const toggleClassroom = (classroomId: string) => {
    setResult(null);
    setSelectedClassroomIds((current) =>
      current.includes(classroomId)
        ? current.filter((id) => id !== classroomId)
        : [...current, classroomId],
    );
  };

  const executeDistribute = async () => {
    setSubmitting(true);
    setError("");
    setResult(null);
    try {
      const response = await api.distributeTeacherBook(workspaceId, {
        classroom_ids: selectedClassroomIds,
        topic_ids: selectedTopicIds,
        mode,
        source_scope: includeDrafts ? "draft" : "published",
        publish_immediately: publishImmediately,
        include_blueprints: includeBlueprints,
      });
      setResult(response);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "下发教材失败，请稍后重试");
    } finally {
      setSubmitting(false);
    }
  };

  const handleSubmitClick = () => {
    if (!selectedTopicIds.length || !selectedClassroomIds.length || submitting) return;
    if (mode === "replace") {
      setReplaceConfirmOpen(true);
      return;
    }
    void executeDistribute();
  };

  if (!open) return null;

  const canSubmit = !loading && !submitting && selectedTopicIds.length > 0 && selectedClassroomIds.length > 0;

  return (
    <>
      <div
        className="teacher-modal-overlay"
        onClick={() => { if (!submitting && !replaceConfirmOpen) onClose(); }}
        role="dialog"
        aria-modal="true"
        aria-label="将工作区教材下发到班级"
      >
        <section className="teacher-distribute-modal" onClick={(event) => event.stopPropagation()}>
          <header className="teacher-student-modal-header">
            <div className="teacher-student-modal-user-info">
              <div className="teacher-student-modal-avatar" aria-hidden="true">
                <Share2 size={18} />
              </div>
              <div>
                <h2>下发教材到班级</h2>
                <p>来源工作区：{workspaceId} · 复制为目标班级独立副本，各班后续修改互不影响</p>
              </div>
            </div>
            <button
              type="button"
              className="teacher-student-modal-close"
              aria-label="关闭教材下发弹窗"
              disabled={submitting}
              onClick={onClose}
            >
              <X size={18} />
            </button>
          </header>

          <div className="teacher-distribute-body">
            {hasUnsavedChanges && (
              <div className="teacher-distribute-banner warning" role="status">
                <AlertTriangle size={16} />
                <span>当前页面有未保存或未发布的修改。下发操作将读取后端已保存数据，建议先保存并发布后再下发。</span>
              </div>
            )}

            {error && (
              <div className="teacher-distribute-banner error" role="alert">
                <AlertTriangle size={16} />
                <span>{error}</span>
              </div>
            )}

            {result && (
              <div className="teacher-distribute-result" role="status" aria-label="教材下发结果">
                <div className="teacher-distribute-result-title">
                  <CheckCircle2 size={16} />
                  <strong>教材下发完成（共更新 {result.targets.length} 个班级工作区）</strong>
                </div>
                <ul>
                  {result.targets.map((target) => (
                    <li key={target.workspace_id}>
                      <strong>{target.classroom_names.join("、")}</strong>
                      <span>
                        新增 {target.topics_created} 个主题 / 更新 {target.topics_updated} 个主题 · 写入 {target.pages_written} 篇正文
                        {target.pages_published > 0 ? `（已发布 ${target.pages_published} 篇）` : "（草稿状态）"}
                        {target.assets_copied > 0 ? ` · 图片 ${target.assets_copied}` : ""}
                        {target.files_copied > 0 ? ` · 附件 ${target.files_copied}` : ""}
                        {target.blueprints_copied > 0 ? ` · 蓝图 ${target.blueprints_copied}` : ""}
                      </span>
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {loading ? (
              <div className="teacher-distribute-loading">
                <RefreshCw size={18} className="spin" />
                <span>正在加载当前教材与全平台班级列表…</span>
              </div>
            ) : targetsData ? (
              <>
                <section className="teacher-distribute-section" aria-label="选择下发主题">
                  <div className="teacher-distribute-section-head">
                    <div>
                      <strong>1. 选择下发主题与内容</strong>
                      <small>已选 {selectedTopicIds.length} / {eligibleTopics.length} 个可用主题</small>
                    </div>
                    <div className="teacher-distribute-quick-actions">
                      <button
                        type="button"
                        onClick={() => setSelectedTopicIds(eligibleTopics.map((item) => item.id))}
                        disabled={eligibleTopics.length === 0}
                      >
                        全选主题
                      </button>
                      <button
                        type="button"
                        onClick={() => setSelectedTopicIds([])}
                        disabled={selectedTopicIds.length === 0}
                      >
                        清空
                      </button>
                    </div>
                  </div>

                  {targetsData.topics.length === 0 ? (
                    <p className="teacher-distribute-empty">当前工作区暂无主题与知识点。</p>
                  ) : (
                    <div className="teacher-distribute-topic-grid">
                      {targetsData.topics.map((topic) => {
                        const eligible = isTopicEligible(topic, includeDrafts);
                        const checked = selectedTopicIds.includes(topic.id);
                        return (
                          <label
                            key={topic.id}
                            className={`teacher-distribute-check-card ${!eligible ? "disabled" : ""} ${checked ? "selected" : ""}`}
                          >
                            <input
                              type="checkbox"
                              checked={checked}
                              disabled={!eligible}
                              onChange={() => toggleTopic(topic.id)}
                            />
                            <div>
                              <strong>{topic.name}</strong>
                              <small>
                                {topic.published_points}/{topic.total_points} 篇已发布
                                {topic.status === "disabled" ? " · 已停用" : !eligible ? " · 暂无可下发正文" : ""}
                              </small>
                            </div>
                          </label>
                        );
                      })}
                    </div>
                  )}

                  {!includeDrafts && eligibleTopics.length === 0 && targetsData.topics.some((t) => t.total_points > 0) && (
                    <p className="teacher-distribute-hint">
                      当前工作区尚无已发布的知识点正文。请先在编辑页点击“发布给学生”，或勾选下方“包含未发布草稿”。
                    </p>
                  )}

                  <div className="teacher-distribute-options-row">
                    <label>
                      <input
                        type="checkbox"
                        checked={includeDrafts}
                        onChange={(event) => handleToggleIncludeDrafts(event.target.checked)}
                      />
                      <span>包含未发布草稿（读取各知识点最新草稿正文）</span>
                    </label>
                    <label>
                      <input
                        type="checkbox"
                        checked={publishImmediately}
                        onChange={(event) => { setPublishImmediately(event.target.checked); setResult(null); }}
                      />
                      <span>下发后直接对学生发布（关闭则仅保存为班级草稿）</span>
                    </label>
                    <label>
                      <input
                        type="checkbox"
                        checked={includeBlueprints}
                        onChange={(event) => { setIncludeBlueprints(event.target.checked); setResult(null); }}
                      />
                      <span>同时下发关联的出题 / 复习 / 引导蓝图（当前共 {blueprintTotal} 个）</span>
                    </label>
                  </div>
                </section>

                <section className="teacher-distribute-section" aria-label="选择写入模式">
                  <div className="teacher-distribute-section-head">
                    <div>
                      <strong>2. 写入方式（如何处理目标班级已有教材）</strong>
                    </div>
                  </div>
                  <div className="teacher-distribute-mode-grid">
                    <label className={`teacher-distribute-mode-card ${mode === "merge" ? "active" : ""}`}>
                      <input
                        type="radio"
                        name="distribute-mode"
                        value="merge"
                        checked={mode === "merge"}
                        onChange={() => { setMode("merge"); setResult(null); }}
                      />
                      <div>
                        <strong>追加并同步更新已下发内容（推荐）</strong>
                        <p>保留目标班级老师自己创建的主题与知识点；若此前从本工作区下发过相同主题，则自动更新同步。</p>
                      </div>
                    </label>
                    <label className={`teacher-distribute-mode-card danger ${mode === "replace" ? "active" : ""}`}>
                      <input
                        type="radio"
                        name="distribute-mode"
                        value="replace"
                        checked={mode === "replace"}
                        onChange={() => { setMode("replace"); setResult(null); }}
                      />
                      <div>
                        <strong>全量覆盖目标班级原有教材（需二次确认）</strong>
                        <p>清空目标班级工作区中所有原有主题、知识点与附件并完全替换为本次选中内容；历史提问与学习记录不受影响。</p>
                      </div>
                    </label>
                  </div>
                </section>

                <section className="teacher-distribute-section" aria-label="选择目标班级">
                  <div className="teacher-distribute-section-head">
                    <div>
                      <strong>3. 选择目标班级</strong>
                      <small>已选 {selectedClassroomIds.length} / {availableClassrooms.length} 个可下发班级</small>
                    </div>
                    <div className="teacher-distribute-quick-actions">
                      <button
                        type="button"
                        onClick={() => setSelectedClassroomIds(availableClassrooms.map((item) => item.classroom_id))}
                        disabled={availableClassrooms.length === 0}
                      >
                        全选可选班级
                      </button>
                      <button
                        type="button"
                        onClick={() => setSelectedClassroomIds([])}
                        disabled={selectedClassroomIds.length === 0}
                      >
                        清空
                      </button>
                    </div>
                  </div>

                  <label className="teacher-distribute-search">
                    <Search size={14} />
                    <input
                      type="search"
                      aria-label="搜索目标班级"
                      placeholder="搜索班级名称、任课教师或工作区"
                      value={classroomQuery}
                      onChange={(event) => setClassroomQuery(event.target.value)}
                    />
                  </label>

                  {filteredClassrooms.length === 0 ? (
                    <p className="teacher-distribute-empty">没有找到匹配的活跃班级。</p>
                  ) : (
                    <div className="teacher-distribute-classroom-list">
                      {filteredClassrooms.map((classroom) => {
                        const checked = selectedClassroomIds.includes(classroom.classroom_id);
                        return (
                          <label
                            key={classroom.classroom_id}
                            className={`teacher-distribute-check-card classroom ${classroom.is_same_workspace ? "disabled" : ""} ${checked ? "selected" : ""}`}
                          >
                            <input
                              type="checkbox"
                              checked={checked}
                              disabled={classroom.is_same_workspace}
                              onChange={() => toggleClassroom(classroom.classroom_id)}
                            />
                            <div className="teacher-distribute-classroom-info">
                              <div className="teacher-distribute-classroom-top">
                                <strong><School size={14} />{classroom.classroom_name}</strong>
                                <span>
                                  {classroom.topic_count > 0
                                    ? `已有 ${classroom.topic_count} 个主题 · ${classroom.published_page_count} 篇已发布`
                                    : "暂无教材"}
                                </span>
                              </div>
                              <small>
                                {classroom.teacher_names.length > 0 ? `教师：${classroom.teacher_names.join("、")} · ` : ""}
                                工作区：{classroom.workspace_id}
                                {classroom.is_same_workspace ? "（当前来源工作区，无需下发）" : ""}
                              </small>
                            </div>
                          </label>
                        );
                      })}
                    </div>
                  )}

                  {sharedWorkspaceNotices.length > 0 && (
                    <div className="teacher-distribute-banner info" role="status">
                      <BookOpen size={15} />
                      <span>检测到共用同一工作区的班级：{sharedWorkspaceNotices.join("；")}。系统会按工作区合并处理，同工作区班级将同时生效。</span>
                    </div>
                  )}
                </section>
              </>
            ) : null}
          </div>

          <footer className="teacher-distribute-footer">
            <button type="button" className="teacher-distribute-cancel" onClick={onClose} disabled={submitting}>
              {result ? "完成关闭" : "取消"}
            </button>
            <button
              type="button"
              className={`teacher-distribute-submit ${mode === "replace" ? "danger" : ""}`}
              disabled={!canSubmit}
              onClick={handleSubmitClick}
            >
              <Share2 size={15} />
              {submitting
                ? "正在下发…"
                : mode === "replace"
                  ? `全量覆盖下发（${selectedClassroomIds.length} 个班级）`
                  : `确认下发到所选班级（${selectedClassroomIds.length}）`}
            </button>
          </footer>
        </section>
      </div>

      <ConfirmDialog
        open={replaceConfirmOpen}
        title="确认全量覆盖目标班级教材？"
        description={`你选择了“全量覆盖”模式，即将清空所选 ${selectedClassroomIds.length} 个班级工作区原有的所有课程主题、知识点、教材正文及附件，并替换为当前选择的 ${selectedTopicIds.length} 个主题（学生历史提问与学习记录不受影响）。此操作不可撤销，确定继续吗？`}
        confirmLabel="确认覆盖并下发"
        cancelLabel="返回重选"
        onClose={() => setReplaceConfirmOpen(false)}
        onConfirm={() => {
          setReplaceConfirmOpen(false);
          void executeDistribute();
        }}
      />
    </>
  );
}
