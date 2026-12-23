import type { Dispatch, MutableRefObject, SetStateAction } from "react";

import { extractConcepts } from "@/platform/storage/learning-preferences";
import { StudentSocket } from "@/platform/realtime/client";
import { saveRejectedDraft } from "./rejected-drafts";
import type {
  ActivityItem,
  ActivityKind,
  ChatMessage,
  LearningPreferences,
  RealtimeRequestError,
  ServerEvent,
  SessionLearningMeta,
} from "@/shared/types";

const INTERNAL_ORCHESTRATION_TOOLS = new Set([
  "spawn_worker",
  "send_message",
  "TaskStop",
  "SnipTool",
]);

const TERMINAL_STATUSES = new Set(["cancelled", "completed", "failed", "interrupted"]);
const TERMINAL_EVENTS = new Set(["chat.completed", "chat.message.completed", "chat.error", "chat.cancelled"]);
const MAX_EARLY_EVENTS = 128;

const READABLE_TOOL_LABELS: Record<string, { running: string; completed: string }> = {
  academic_search: { running: "正在检索学术文献", completed: "已完成学术文献检索" },
  get_knowledge_book_context: { running: "正在查阅课程知识库", completed: "已查阅课程知识库" },
  read_local_file: { running: "正在读取课程资料", completed: "已读取课程资料" },
  web_search: { running: "正在联网检索公开资料", completed: "已完成联网检索" },
  web_fetch: { running: "正在阅读网页内容", completed: "已读取网页内容" },
};

const VALID_ACTIVITY_KINDS = new Set<ActivityKind>([
  "thinking",
  "tool",
  "worker",
  "recovery",
  "search",
  "fetch",
  "commentary",
  "synthesis",
]);

function normalizeActivityKind(raw: unknown): ActivityKind {
  return typeof raw === "string" && VALID_ACTIVITY_KINDS.has(raw as ActivityKind)
    ? (raw as ActivityKind)
    : "worker";
}

function normalizeStepStatus(raw: unknown): ActivityItem["status"] {
  if (raw === "completed" || raw === "error" || raw === "running") return raw;
  return "running";
}

function eventDetail(event: ServerEvent): string | undefined {
  for (const key of ["name", "tool", "node", "detail", "message", "status"]) {
    const value = event.payload[key];
    if (typeof value === "string" && value.trim()) return value.trim();
  }
  return undefined;
}

function toolDetail(event: ServerEvent): string | undefined {
  const detail = eventDetail(event);
  if (!detail || ["tool", "tools"].includes(detail.toLowerCase())) return undefined;
  if (INTERNAL_ORCHESTRATION_TOOLS.has(detail)) return undefined;
  return detail;
}

function userRequestErrorMessage(code: string): string | undefined {
  const messages: Record<string, string> = {
    quota_daily_exhausted: "今日额度已用尽",
    quota_weekly_exhausted: "本周额度已用尽",
    quota_workspace_exhausted: "工作区额度已用尽",
    quota_request_limit: "本次请求超过单次额度限制，请选择更低的思考程度，或联系开发者调整额度。",
    quota_concurrency_limit: "当前并发请求已达上限，请稍后重试",
    quota_model_not_allowed: "当前模型不在可用额度范围内",
    quota_policy_not_found: "暂未配置可用额度策略，请联系开发者",
    admission_denied: "额度校验暂时无法完成，请稍后重试",
    storage_quota_exceeded: "账户存储空间已达上限，请清理后重试。",
    model_quota_exceeded: "模型额度不足，暂时无法提交任务。",
    forbidden: "当前账号没有权限完成此请求。",
    session_expired: "登录已失效，请重新登录。",
  };
  return Object.hasOwn(messages, code) ? messages[code] : undefined;
}

function reconcileCompletedContent(streamed: string, final: string): string {
  if (!final || !streamed || final === streamed) return final || streamed;
  // A completion event may carry the authoritative full response after only
  // part of it was streamed. Accept that monotonic extension. If the payload
  // is unrelated (for example a late fallback error), keep what the learner
  // has already seen instead of replacing it with a surprising jump.
  if (final.startsWith(streamed)) return final;
  return streamed;
}

function activityLabel(event: ServerEvent): (Pick<ActivityItem, "kind" | "label" | "status" | "detail"> & { customId?: string }) | null {
  const rawToolName = typeof event.payload.name === "string" ? event.payload.name.trim() : "";
  if (rawToolName && INTERNAL_ORCHESTRATION_TOOLS.has(rawToolName)) return null;

  const stepId = typeof event.payload.step_id === "string" ? event.payload.step_id.trim() : "";
  const phase = typeof event.payload.phase === "string" ? event.payload.phase.trim() : "";
  if (event.type.startsWith("worker.") && phase === "heartbeat") {
    return null;
  }
  if (event.type.startsWith("worker.") && stepId) {
    const label = typeof event.payload.label === "string" ? event.payload.label.trim() : "";
    if (!label) return null;
    const detail = typeof event.payload.detail === "string" && event.payload.detail.trim()
      ? event.payload.detail.trim()
      : undefined;
    return {
      customId: `step:${stepId}`,
      kind: normalizeActivityKind(event.payload.step_kind),
      label,
      status: normalizeStepStatus(event.payload.step_status),
      detail,
    };
  }
  if (event.type.startsWith("worker.") && phase === "coordinator_resume") {
    return null;
  }

  const detail = eventDetail(event);
  const readableTool = toolDetail(event);
  const mappedTool = readableTool ? READABLE_TOOL_LABELS[readableTool] : undefined;
  if (event.type === "tool.started") {
    return {
      kind: "tool",
      label: mappedTool ? mappedTool.running : "正在使用工具",
      status: "running",
      detail: mappedTool ? undefined : readableTool,
      customId: readableTool ? `tool:${readableTool}` : undefined,
    };
  }
  if (event.type === "tool.progress") {
    return {
      kind: "tool",
      label: mappedTool ? mappedTool.running : "工具正在处理",
      status: "running",
      detail: mappedTool ? undefined : readableTool,
      customId: readableTool ? `tool:${readableTool}` : undefined,
    };
  }
  if (event.type === "tool.completed") {
    return {
      kind: "tool",
      label: mappedTool ? mappedTool.completed : "工具调用完成",
      status: "completed",
      detail: mappedTool ? undefined : readableTool,
      customId: readableTool ? `tool:${readableTool}` : undefined,
    };
  }
  if (event.type === "tool.error") {
    return {
      kind: "tool",
      label: "工具执行失败",
      status: "error",
      detail: mappedTool ? undefined : readableTool,
      customId: readableTool ? `tool:${readableTool}` : undefined,
    };
  }
  if (event.type === "worker.started") return { kind: "worker", label: "教学助手正在分解问题", status: "running", detail };
  if (event.type === "worker.progress") return { kind: "worker", label: "教学助手正在协作", status: "running", detail };
  if (event.type === "worker.completed") return { kind: "worker", label: "教学助手已完成分析", status: "completed", detail };
  if (event.type === "worker.error") return { kind: "worker", label: "教学助手未能完成任务", status: "error", detail };
  if (event.type === "stream.gap") return { kind: "recovery", label: "部分实时过程已过期，已从最终记录恢复", status: "completed" };
  return null;
}

interface RealtimeHandlerOptions {
  socketRef: MutableRefObject<StudentSocket | null>;
  activeSessionRef: MutableRefObject<string | null>;
  pendingRequests: MutableRefObject<Map<string, string>>;
  pendingDrafts?: MutableRefObject<Map<string, { sessionId: string; owner: string | null; message: ChatMessage }>>;
  inFlightTurnIds: MutableRefObject<Set<string>>;
  cancelledTurnIds?: MutableRefObject<Set<string>>;
  setMessages: Dispatch<SetStateAction<ChatMessage[]>>;
  setActiveSessionId: Dispatch<SetStateAction<string | null>>;
  setRequestError: Dispatch<SetStateAction<RealtimeRequestError | null>>;
  persistPreferences: (update: (current: LearningPreferences) => LearningPreferences) => void;
  updateSessionMeta: (sessionId: string, patch: Partial<SessionLearningMeta>) => void;
  loadSessions: () => Promise<unknown>;
  loadTurns: (sessionId: string) => Promise<void>;
}

export function createRealtimeEventHandler({
  socketRef,
  activeSessionRef,
  pendingRequests,
  pendingDrafts,
  inFlightTurnIds,
  cancelledTurnIds,
  setMessages,
  setActiveSessionId,
  setRequestError,
  persistPreferences,
  updateSessionMeta,
  loadSessions,
  loadTurns,
}: RealtimeHandlerOptions) {
  // The socket subscribes to the entire session before submitting a turn.
  // Only the send ACK ties a turn ID to our draft. Never let an unrelated
  // completion release a follow-up, or an early delta orphan a rejected draft.
  // null means that we need the persisted history instead of a partial stream.
  const beforeAck = new Map<string, ServerEvent[] | null>();
  return (rawEvent: ServerEvent) => {
    let event = rawEvent;
    if (!event || typeof event.type !== "string" || !event.type) return;
    if (!event.payload || typeof event.payload !== "object" || Array.isArray(event.payload)) event = { ...event, payload: {} };
    if (event.type === "classroom.task.updated") {
      if (typeof event.payload.task_id === "string") {
        window.dispatchEvent(new CustomEvent("classroom.task.updated", { detail: event.payload.task_id }));
      }
      return;
    }
    if (event.type === "connection.ready") {
      window.dispatchEvent(new Event("classroom.task.refresh"));
    }
    if (event.type === "command.error") {
      const requestId = event.request_id ?? (pendingRequests.current.size === 1 ? pendingRequests.current.keys().next().value : undefined);
      const draft = requestId ? pendingDrafts?.current.get(requestId) : undefined;
      if (draft && event.session_id && draft.sessionId !== event.session_id) return;
      // Settle a late rejection in the original chat, even when the error
      // omits its session ID. Only the active chat owns the visible UI.
      const errorSessionId = event.session_id ?? draft?.sessionId;
      const affectsActiveSession = !errorSessionId || errorSessionId === activeSessionRef.current;
      if (requestId) {
        beforeAck.delete(requestId);
        cancelledTurnIds?.current.delete(requestId);
        if (draft && event.payload.code !== "not_found") {
          saveRejectedDraft(draft.owner, draft.sessionId, { ...draft.message, status: "failed" });
        }
        pendingDrafts?.current.delete(requestId);
        const optimisticId = pendingRequests.current.get(requestId);
        if (optimisticId && affectsActiveSession) setMessages((current) => current
          .filter((message) => message.id !== `${requestId}:assistant`)
          .map((message) => message.id === optimisticId
            ? { ...message, status: "failed" }
            : message));
        pendingRequests.current.delete(requestId);
        inFlightTurnIds.current.delete(requestId);
      }
      if (event.payload.code === "not_found" && event.session_id) {
        const sessionId = event.session_id;
        if (activeSessionRef.current === sessionId) {
          socketRef.current?.setSession(null);
          for (const [id, draft] of pendingDrafts?.current ?? []) {
            if (draft.sessionId !== sessionId) continue;
            pendingRequests.current.delete(id);
            pendingDrafts?.current.delete(id);
            inFlightTurnIds.current.delete(id);
            beforeAck.delete(id);
          }
          setActiveSessionId(null);
          setMessages([]);
        }
        persistPreferences((current) => {
          const sessions = { ...current.sessions };
          delete sessions[sessionId];
          return { ...current, sessions };
        });
        void loadSessions();
        return;
      }
      if (!affectsActiveSession) return;
      const code = typeof event.payload.code === "string" && event.payload.code.trim() ? event.payload.code : "request_failed";
      const message = typeof event.payload.message === "string" && event.payload.message.trim() ? event.payload.message : "";
      const recover = code === "internal_error" || code === "gateway_unavailable" || (code === "request_failed" && !message);
      setRequestError({
        code,
        message: userRequestErrorMessage(code) ?? (message || "请求未能提交，请稍后重试。"),
        ...(recover ? { recoverySessionId: activeSessionRef.current } : {}),
      });
      return;
    }
    if (["session.created", "session.deleted", "session.updated"].includes(event.type)) void loadSessions();
    if (event.type === "command.ack") {
      const turnId = event.turn_id;
      if (!turnId || (event.payload.command && event.payload.command !== "chat.send")) return;
      // Only an outstanding send can be acknowledged. A replayed ACK must
      // never create a new assistant or reopen a finished turn.
      const requestId = event.request_id ?? (!event.payload.command && pendingRequests.current.size === 1
        ? pendingRequests.current.keys().next().value : undefined);
      if (!requestId) return;
      const optimisticId = pendingRequests.current.get(requestId);
      if (!optimisticId) return;
      const sessionId = pendingDrafts?.current.get(requestId)?.sessionId;
      if (sessionId && event.session_id && sessionId !== event.session_id) return;
      pendingDrafts?.current.delete(requestId);
      pendingRequests.current.delete(requestId);
      inFlightTurnIds.current.delete(requestId);
      const buffered = beforeAck.get(requestId);
      beforeAck.delete(requestId);
      const early = buffered?.filter((frame) => frame.turn_id === turnId && frame.session_id === (event.session_id ?? sessionId));
      const hasFinalFrame = early?.some((frame) => TERMINAL_EVENTS.has(frame.type));
      const finished = typeof event.payload.status === "string" && TERMINAL_STATUSES.has(event.payload.status);
      if (cancelledTurnIds?.current.delete(requestId)) {
        cancelledTurnIds.current.add(turnId);
        if (!finished && !hasFinalFrame) socketRef.current?.cancel(turnId);
      } else if (!finished) {
        inFlightTurnIds.current.add(turnId);
      }
      if ((event.session_id ?? sessionId) !== activeSessionRef.current) return;

      setMessages((current) => {
        // Reconnect may have restored the server pair alongside the local
        // request. Only the ACK can tell us which pending pair it replaces.
        if (requestId !== turnId && current.some((m) => m.id === `${turnId}:user`)) {
          return current.filter((m) => m.id !== optimisticId && m.id !== `${requestId}:assistant`);
        }
        return current.map((message) => {
          if (message.id === optimisticId) return { ...message, turnId };
          if (message.id !== `${requestId}:assistant` && message.id !== `${turnId}:assistant`) return message;
          const bound = { ...message, id: `${turnId}:assistant`, turnId };
          // Stopping while the ACK is pending must not reopen this reply.
          if (message.status !== "accepted") return bound;
          return {
            ...bound,
            status: event.payload.status === "running" ? "running" : "accepted",
            queuePosition: typeof event.payload.queue_position === "number" ? event.payload.queue_position : message.queuePosition,
            queueWaitedS: typeof event.payload.waited_s === "number" ? event.payload.waited_s : message.queueWaitedS,
            queueObservedAt: event.timestamp,
          };
        });
      });
      const confirmedSession = event.session_id ?? sessionId;
      early?.forEach(applyStream);
      // On reconnect a duplicate send can already be terminal without any
      // replayable final frame. Recover the saved answer, not an empty ACK.
      if (confirmedSession && (buffered === null || (finished && !hasFinalFrame))) {
        void loadTurns(confirmedSession).catch(() => {
          if (activeSessionRef.current !== confirmedSession) return;
          setMessages((current) => current.map((m) => m.role === "assistant" && m.turnId === turnId
            && (m.status === "accepted" || m.status === "running") ? { ...m, status: "interrupted" } : m));
          setRequestError({ code: "history_unavailable", message: "暂时无法读取学习记录。", recoverySessionId: confirmedSession });
        });
      }
      return;
    }
    if (!event.session_id || event.session_id !== activeSessionRef.current || !event.turn_id) return;
    if (!event.type.startsWith("chat.") && !event.type.startsWith("tool.") && !event.type.startsWith("worker.") && event.type !== "stream.gap") return;
    if (pendingRequests.current.size && !inFlightTurnIds.current.has(event.turn_id)) {
      let waiting = false;
      for (const id of pendingRequests.current.keys()) {
        if (pendingDrafts && pendingDrafts.current.get(id)?.sessionId !== event.session_id) continue;
        waiting = true;
        const frames = beforeAck.get(id);
        if (frames === null) continue;
        if (!frames) beforeAck.set(id, [event]);
        else if (frames.length < MAX_EARLY_EVENTS) frames.push(event);
        else beforeAck.set(id, null);
      }
      if (waiting) return;
    }
    applyStream(event);
  };

  function applyStream(event: ServerEvent) {
    if (!event.session_id || event.session_id !== activeSessionRef.current || !event.turn_id) return;
    if (event.type === "stream.gap") void loadTurns(event.session_id);
    if (event.type === "chat.cancelled") cancelledTurnIds?.current.add(event.turn_id);
    const wasInFlight = inFlightTurnIds.current.has(event.turn_id);
    if (TERMINAL_EVENTS.has(event.type)) {
      inFlightTurnIds.current.delete(event.turn_id);
    }
    const cancellationRequested = cancelledTurnIds?.current.has(event.turn_id) ?? false;
    if (event.type === "chat.error" && wasInFlight && !cancellationRequested) {
      const code = String(event.payload.code ?? event.payload.error_kind ?? "chat_failed");
      const knownMessage = userRequestErrorMessage(code);
      setRequestError({
        code,
        message: knownMessage ?? "讲解已中断，请稍后重试。",
        ...(!knownMessage && !code.startsWith("quota_") ? { recoverySessionId: event.session_id } : {}),
      });
    }
    if ((event.type === "chat.completed" || event.type === "chat.message.completed") && cancellationRequested) return;
    if (event.type === "chat.completed" && typeof event.payload.content === "string") {
      updateSessionMeta(event.session_id, {
        summary: event.payload.content.replace(/[#*_`]/g, "").slice(0, 180),
        concepts: extractConcepts(event.payload.content),
      });
      // Refresh the sidebar so the backend-generated title is picked up. The
      // summary is generated asynchronously after turn completion, so the
      // immediate refresh races it; a delayed refresh surfaces the title once
      // the background write has landed.
      void loadSessions();
      window.setTimeout(() => void loadSessions(), 2500);
    }
    setMessages((current) => {
      const next = [...current];
      const assistantId = `${event.turn_id}:assistant`;
      let index = next.findIndex((message) => message.id === assistantId);
      if (index < 0) {
        const status = event.type === "chat.accepted" ? "accepted" : "running";
        next.push({ id: assistantId, turnId: event.turn_id!, role: "assistant", content: "", status, activities: [], createdAt: event.timestamp, startedAt: event.type === "chat.started" ? event.timestamp : undefined });
        index = next.length - 1;
      }
      const message = { ...next[index], activities: [...(next[index].activities ?? [])] };
      if (TERMINAL_STATUSES.has(message.status ?? "")) return current;
      if (message.status === "cancelling" && !["chat.cancelled", "chat.error"].includes(event.type)) return next;
      if (event.type === "chat.accepted") {
        if (message.status === "running") return current;
        message.status = "accepted";
        message.queuePosition = typeof event.payload.queue_position === "number" ? event.payload.queue_position : undefined;
        message.queueWaitedS = typeof event.payload.waited_s === "number" ? event.payload.waited_s : undefined;
        message.queueObservedAt = event.timestamp;
      }
      const delta = typeof event.payload.delta === "string" ? event.payload.delta : "";
      if (event.type === "chat.delta" || event.type === "chat.reasoning.delta") message.status = "running";
      if (event.type === "chat.delta") {
        message.content += delta;
        if (delta.trim()) {
          message.activitySummary = undefined;
          message.activities = message.activities.map((item) =>
            item.status === "running" && (item.kind === "synthesis" || item.kind === "worker")
              ? { ...item, status: "completed", completedAt: event.timestamp }
              : item,
          );
        }
      }
      if (event.type === "chat.reasoning.delta") message.reasoning = `${message.reasoning ?? ""}${delta}`;
      if (event.type === "chat.started") { message.status = "running"; message.startedAt ??= event.timestamp; }
      if (event.type === "chat.message.completed" || event.type === "chat.completed") {
        const final = typeof event.payload.content === "string" ? event.payload.content : "";
        message.content = reconcileCompletedContent(message.content, final);
        message.status = "completed";
        message.completedAt = event.timestamp;
        message.activitySummary = undefined;
        message.activities = message.activities.map((item) =>
          item.status === "running" ? { ...item, status: "completed", completedAt: event.timestamp } : item,
        );
      }
      if (event.type === "chat.cancelled") {
        message.status = "cancelled";
        message.completedAt = event.timestamp;
        message.activitySummary = undefined;
        message.activities = message.activities.map((item) =>
          item.status === "running" ? { ...item, status: "completed", completedAt: event.timestamp } : item,
        );
      }
      if (event.type === "chat.error") {
        message.status = event.payload.status === "interrupted" ? "interrupted" : "failed";
        message.completedAt = event.timestamp;
        message.activitySummary = undefined;
        message.activities = message.activities.map((item) =>
          item.status === "running" ? { ...item, status: "error", completedAt: event.timestamp } : item,
        );
      }
      if (event.type.startsWith("worker.") && event.payload.phase === "heartbeat") {
        const summary = typeof event.payload.summary === "string" ? event.payload.summary.trim() : "";
        if (summary) message.activitySummary = summary;
        const stepId = typeof event.payload.step_id === "string" ? event.payload.step_id.trim() : "";
        if (stepId && summary) {
          const targetKey = `step:${stepId}`;
          const targetIdx = message.activities.findIndex((item) => item.id === targetKey);
          if (targetIdx >= 0 && message.activities[targetIdx].status === "running") {
            message.activities[targetIdx] = { ...message.activities[targetIdx], label: summary };
          }
        }
        message.startedAt ??= event.timestamp;
      }
      const activity = activityLabel(event);
      if (activity) {
        const { customId, ...restActivity } = activity;
        const key = customId ?? (restActivity.kind === "tool" && restActivity.detail ? `tool:${restActivity.detail}` : restActivity.kind);
        const existing = message.activities.findIndex((item) => item.id === key);
        const previous = existing >= 0 ? message.activities[existing] : undefined;
        const item: ActivityItem = {
          id: key,
          ...restActivity,
          startedAt: previous?.startedAt ?? event.timestamp,
          ...(restActivity.status === "running" ? {} : { completedAt: event.timestamp }),
        };
        if (existing >= 0) message.activities[existing] = item;
        else message.activities.push(item);
        if (restActivity.status === "running" || restActivity.kind === "commentary") {
          message.activitySummary = restActivity.label;
        } else if (message.activitySummary === previous?.label) {
          const stillRunning = [...message.activities].reverse().find((entry) => entry.status === "running");
          message.activitySummary = stillRunning?.label;
        }
        message.startedAt ??= event.timestamp;
      }
      next[index] = message;
      return next;
    });
  }
}
