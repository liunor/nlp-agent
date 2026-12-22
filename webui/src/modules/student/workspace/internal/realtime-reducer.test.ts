import type { ChatMessage, LearningPreferences, ServerEvent } from "@/shared/types";

import { createRealtimeEventHandler } from "./realtime-reducer";
import { clearRejectedDrafts, readRejectedDrafts } from "./rejected-drafts";

describe("realtime acknowledgement reconciliation", () => {
  it("requests one network check for a live generic failure and keeps the partial answer", () => {
    let messages: ChatMessage[] = [{
      id: "turn-1:assistant", turnId: "turn-1", role: "assistant",
      content: "已有回答", status: "running", createdAt: "2026-12-08T00:00:00Z",
    }];
    const setRequestError = vi.fn();
    const handler = createRealtimeEventHandler({
      socketRef: { current: null }, activeSessionRef: { current: "session-1" },
      pendingRequests: { current: new Map() },
      inFlightTurnIds: { current: new Set(["turn-1"]) },
      setMessages: (update) => { messages = typeof update === "function" ? update(messages) : update; },
      setActiveSessionId: vi.fn(), setRequestError, persistPreferences: vi.fn(),
      updateSessionMeta: vi.fn(), loadSessions: vi.fn(), loadTurns: vi.fn(),
    });
    const failure: ServerEvent = {
      v: "1", type: "chat.error", turn_id: "turn-1", session_id: "session-1",
      timestamp: "2026-12-08T00:00:10Z", payload: { error_kind: "turn_failed" },
    };

    handler({ ...failure, session_id: "another-session" });
    expect(setRequestError).not.toHaveBeenCalled();
    handler(failure);
    handler(failure);

    expect(setRequestError).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      code: "turn_failed", recoverySessionId: "session-1",
    }));
    expect(messages[0]).toMatchObject({ content: "已有回答", status: "failed" });
  });

  it("keeps a rejected question visible and marks it unsent without changing other drafts", () => {
    let messages: ChatMessage[] = [
      { id: "request-1:user", turnId: "request-1", role: "user", content: "原来的问题", createdAt: "2026-10-29T00:00:00Z" },
      { id: "request-2:user", turnId: "request-2", role: "user", content: "另一个问题", createdAt: "2026-10-29T00:00:00Z" },
    ];
    const setRequestError = vi.fn();
    const handler = createRealtimeEventHandler({
      socketRef: { current: null }, activeSessionRef: { current: "session-1" },
      pendingRequests: { current: new Map([["request-1", "request-1:user"]]) },
      inFlightTurnIds: { current: new Set(["request-1"]) },
      setMessages: (update) => { messages = typeof update === "function" ? update(messages) : update; },
      setActiveSessionId: vi.fn(), setRequestError, persistPreferences: vi.fn(),
      updateSessionMeta: vi.fn(), loadSessions: vi.fn(async () => []), loadTurns: vi.fn(async () => undefined),
    });
    handler({ v: "1", type: "command.error", request_id: "request-1", session_id: "session-1",
      timestamp: new Date().toISOString(), payload: { code: "quota_request_limit" } });
    expect(messages[0]).toMatchObject({ content: "原来的问题", status: "failed" });
    expect(messages[1].content).toBe("另一个问题");
    expect(messages[1].status).toBeUndefined();
    expect(setRequestError).toHaveBeenCalledWith(expect.objectContaining({ message: expect.stringContaining("单次额度限制") }));
    expect(setRequestError.mock.calls[0][0]).not.toHaveProperty("recoverySessionId");
  });

  it.each([
    ["turn_conflict", "old"],
    ["quota_request_limit", undefined],
    ["internal_error", undefined],
    ["not_found", "old"],
  ] as const)("settles a late %s in its original session without disturbing the current one", (code, sessionId) => {
    const owner = "switch-test";
    const message: ChatMessage = {
      id: "request-1:user", turnId: "request-1", role: "user", content: "上个会话的问题", createdAt: "2026-12-08T00:00:00Z",
    };
    const pendingDrafts = { current: new Map([["request-1", { sessionId: "old", owner, message }]]) };
    const pendingRequests = { current: new Map([["request-1", message.id], ["request-2", "request-2:user"]]) };
    const inFlightTurnIds = { current: new Set(["request-1", "request-2"]) };
    const setMessages = vi.fn();
    const setRequestError = vi.fn();
    const setActiveSessionId = vi.fn();
    const loadSessions = vi.fn();
    const handler = createRealtimeEventHandler({
      socketRef: { current: null }, activeSessionRef: { current: "current" },
      pendingRequests, pendingDrafts, inFlightTurnIds, setMessages, setActiveSessionId, setRequestError,
      persistPreferences: vi.fn(), updateSessionMeta: vi.fn(), loadSessions, loadTurns: vi.fn(),
    });
    try {
      handler({ v: "1", type: "command.error", request_id: "request-1", session_id: sessionId,
        timestamp: new Date().toISOString(), payload: { code } });
      expect(readRejectedDrafts(owner, "old")).toEqual(code === "not_found" ? [] : [{ ...message, status: "failed" }]);
      expect(readRejectedDrafts(owner, "current")).toEqual([]);
      expect(pendingDrafts.current.size).toBe(0);
      expect([...pendingRequests.current.keys()]).toEqual(["request-2"]);
      expect([...inFlightTurnIds.current]).toEqual(["request-2"]);
      expect(loadSessions).toHaveBeenCalledTimes(code === "not_found" ? 1 : 0);
      expect(setActiveSessionId).not.toHaveBeenCalled();
      expect(setRequestError).not.toHaveBeenCalled();
      expect(setMessages).not.toHaveBeenCalled();
    } finally {
      clearRejectedDrafts(owner);
    }
  });

  it("keeps live deltas when status changes instead of overwriting them with stale HTTP history", () => {
    let messages: ChatMessage[] = [];
    const loadTurns = vi.fn(async () => undefined);
    const inFlightTurnIds = { current: new Set(["turn-1"]) };
    const handler = createRealtimeEventHandler({
      socketRef: { current: null }, activeSessionRef: { current: "session-1" },
      pendingRequests: { current: new Map() }, inFlightTurnIds,
      setMessages: (update) => { messages = typeof update === "function" ? update(messages) : update; },
      setActiveSessionId: vi.fn(), setRequestError: vi.fn(), persistPreferences: vi.fn(),
      updateSessionMeta: vi.fn(), loadSessions: vi.fn(), loadTurns,
    });
    for (const [type, payload] of [["chat.started", {}], ["chat.delta", { delta: "live text" }], ["chat.completed", { content: "live text" }]] as const) {
      handler({ v: "1", type, payload, turn_id: "turn-1", session_id: "session-1", timestamp: new Date().toISOString() });
    }
    expect(messages[0]).toMatchObject({ content: "live text", status: "completed" });
    expect(loadTurns).not.toHaveBeenCalled();
    expect(inFlightTurnIds.current.size).toBe(0);
  });

  it("reconciles an acknowledgement that arrives after the user switches sessions", () => {
    let messages: ChatMessage[] = [];
    const pendingRequests = { current: new Map([["request-1", "request-1:user"]]) };
    const inFlightTurnIds = { current: new Set(["request-1"]) };
    const handler = createRealtimeEventHandler({
      socketRef: { current: null },
      activeSessionRef: { current: "session-2" },
      pendingRequests,
      inFlightTurnIds,
      setMessages: (update) => {
        messages = typeof update === "function" ? update(messages) : update;
      },
      setActiveSessionId: vi.fn(),
      setRequestError: vi.fn(),
      persistPreferences: vi.fn((update: (value: LearningPreferences) => LearningPreferences) => update({
        version: 2,
        context: { topic_id: null, topic_name: "", level: "beginner", mode: "explain" },
        sessions: {},
        categories: [],
      })),
      updateSessionMeta: vi.fn(),
      loadSessions: vi.fn(async () => []),
      loadTurns: vi.fn(async () => undefined),
    });
    const ack: ServerEvent = {
      v: "1",
      type: "command.ack",
      request_id: "request-1",
      session_id: "session-1",
      turn_id: "turn-1",
      timestamp: new Date().toISOString(),
      payload: { command: "chat.send" },
    };

    handler(ack);

    expect(pendingRequests.current.has("request-1")).toBe(false);
    expect(inFlightTurnIds.current.has("request-1")).toBe(false);
    expect(inFlightTurnIds.current.has("turn-1")).toBe(true);
    expect(messages).toEqual([]);
  });

  it.each(["chat.completed", "chat.message.completed", "chat.cancelled", "chat.error"])(
    "does not reopen or retrack a turn when even the first ACK arrives after %s",
    (terminal) => {
      const timestamp = new Date().toISOString();
      let messages: ChatMessage[] = [
        { id: "request-1:user", turnId: "request-1", role: "user", content: "问题", createdAt: timestamp },
        { id: "request-1:assistant", turnId: "request-1", role: "assistant", content: "", status: "accepted", createdAt: timestamp },
      ];
      const pendingRequests = { current: new Map([["request-1", "request-1:user"]]) };
      const inFlightTurnIds = { current: new Set(["request-1"]) };
      const handler = createRealtimeEventHandler({
        socketRef: { current: null }, activeSessionRef: { current: "session-1" },
        pendingRequests, inFlightTurnIds,
        setMessages: (update) => { messages = typeof update === "function" ? update(messages) : update; },
        setActiveSessionId: vi.fn(), setRequestError: vi.fn(), persistPreferences: vi.fn(),
        updateSessionMeta: vi.fn(), loadSessions: vi.fn(), loadTurns: vi.fn(),
      });
      const event = (type: string, payload = {}): ServerEvent => ({
        v: "1", type, turn_id: "turn-1", session_id: "session-1", payload, timestamp,
      });
      handler(event("chat.delta", { delta: "正文" }));
      handler(event("chat.accepted"));
      // A session stream alone cannot identify the pending local request.
      expect(messages[1]).toMatchObject({ status: "accepted", turnId: "request-1", content: "" });
      handler(event(terminal));
      expect(messages[1].status).toBe("accepted");
      const ack = { ...event("command.ack", { command: "chat.send", status: "accepted" }), request_id: "request-1" };
      handler(ack);
      handler(ack);
      expect(messages).toHaveLength(2);
      expect(messages[0].turnId).toBe("turn-1");
      expect(messages[1]).toMatchObject({
        content: "正文", turnId: "turn-1",
        status: terminal === "chat.error" ? "failed" : terminal === "chat.cancelled" ? "cancelled" : "completed",
      });
      expect(pendingRequests.current.size).toBe(0);
      expect(inFlightTurnIds.current.size).toBe(0);
    },
  );

  it("uses one history read instead of displaying an incomplete stream if an ACK is delayed too long", () => {
    const loadTurns = vi.fn(async () => undefined);
    const setMessages = vi.fn();
    const handler = createRealtimeEventHandler({
      socketRef: { current: null }, activeSessionRef: { current: "s" },
      pendingRequests: { current: new Map([["req", "req:user"]]) },
      inFlightTurnIds: { current: new Set(["req"]) },
      setMessages, setActiveSessionId: vi.fn(), setRequestError: vi.fn(), persistPreferences: vi.fn(),
      updateSessionMeta: vi.fn(), loadSessions: vi.fn(), loadTurns,
    });
    const delta: ServerEvent = {
      v: "1", type: "chat.delta", session_id: "s", turn_id: "turn",
      timestamp: new Date().toISOString(), payload: { delta: "内容" },
    };
    for (let i = 0; i < 200; i++) handler(delta);
    expect(loadTurns).not.toHaveBeenCalled();
    expect(setMessages).not.toHaveBeenCalled();
    const ack = { ...delta, type: "command.ack", request_id: "req", payload: { command: "chat.send" } };
    handler(ack);
    handler(ack);
    expect(loadTurns).toHaveBeenCalledExactlyOnceWith("s");
    expect(setMessages).toHaveBeenCalledOnce();
  });

  it("keeps only the restored pair when reconnect history beats the duplicate send ACK", () => {
    const timestamp = new Date().toISOString();
    const restored: ChatMessage[] = [
      { id: "turn:user", turnId: "turn", role: "user", content: "问题", createdAt: timestamp },
      { id: "turn:assistant", turnId: "turn", role: "assistant", content: "保存的回复", status: "completed", createdAt: timestamp },
    ];
    let messages: ChatMessage[] = [
      ...restored,
      { id: "req:user", turnId: "req", role: "user", content: "问题", createdAt: timestamp },
      { id: "req:assistant", turnId: "req", clientRequestId: "req", role: "assistant", content: "", status: "accepted", createdAt: timestamp },
    ];
    const inFlightTurnIds = { current: new Set(["req"]) };
    const loadTurns = vi.fn(async () => undefined);
    const handler = createRealtimeEventHandler({
      socketRef: { current: null }, activeSessionRef: { current: "s" },
      pendingRequests: { current: new Map([["req", "req:user"]]) }, inFlightTurnIds,
      setMessages: (update) => { messages = typeof update === "function" ? update(messages) : update; },
      setActiveSessionId: vi.fn(), setRequestError: vi.fn(), persistPreferences: vi.fn(),
      updateSessionMeta: vi.fn(), loadSessions: vi.fn(), loadTurns,
    });
    handler({
      v: "1", type: "command.ack", session_id: "s", request_id: "req", turn_id: "turn", timestamp,
      payload: { command: "chat.send", duplicate: true, status: "completed" },
    });
    expect(messages).toEqual(restored);
    expect(loadTurns).toHaveBeenCalledExactlyOnceWith("s");
    expect(inFlightTurnIds.current.size).toBe(0);
  });

  it("keeps a cancelling turn closed against late deltas and completion events", () => {
    let messages: ChatMessage[] = [{
      id: "turn-1:assistant",
      turnId: "turn-1",
      role: "assistant",
      content: "partial",
      status: "cancelling",
      createdAt: "2026-09-09T00:00:00Z",
    }];
    const pendingRequests = { current: new Map<string, string>() };
    const inFlightTurnIds = { current: new Set(["turn-1"]) };
    const cancelledTurnIds = { current: new Set(["turn-1"]) };
    const updateSessionMeta = vi.fn();
    const loadSessions = vi.fn(async () => []);
    const handler = createRealtimeEventHandler({
      socketRef: { current: null },
      activeSessionRef: { current: "session-1" },
      pendingRequests,
      inFlightTurnIds,
      cancelledTurnIds,
      setMessages: (update) => {
        messages = typeof update === "function" ? update(messages) : update;
      },
      setActiveSessionId: vi.fn(),
      setRequestError: vi.fn(),
      persistPreferences: vi.fn(),
      updateSessionMeta,
      loadSessions,
      loadTurns: vi.fn(async () => undefined),
    });
    const event = (type: string, payload: Record<string, unknown> = {}): ServerEvent => ({
      v: "1",
      type,
      session_id: "session-1",
      turn_id: "turn-1",
      timestamp: "2026-09-09T00:00:01Z",
      payload,
    });

    handler(event("chat.delta", { delta: "late" }));
    expect(messages[0].content).toBe("partial");
    handler(event("chat.cancelled"));
    handler(event("chat.completed", { content: "late final" }));

    expect(messages[0].status).toBe("cancelled");
    expect(messages[0].content).toBe("partial");
    expect(inFlightTurnIds.current.has("turn-1")).toBe(false);
    expect(updateSessionMeta).not.toHaveBeenCalled();
    expect(loadSessions).not.toHaveBeenCalled();
  });

  it("keeps streamed content when completion payload is an unrelated fallback", () => {
    let messages: ChatMessage[] = [];
    const handler = createRealtimeEventHandler({
      socketRef: { current: null },
      activeSessionRef: { current: "session-1" },
      pendingRequests: { current: new Map() },
      inFlightTurnIds: { current: new Set(["turn-1"]) },
      setMessages: (update) => {
        messages = typeof update === "function" ? update(messages) : update;
      },
      setActiveSessionId: vi.fn(),
      setRequestError: vi.fn(),
      persistPreferences: vi.fn(),
      updateSessionMeta: vi.fn(),
      loadSessions: vi.fn(async () => []),
      loadTurns: vi.fn(async () => undefined),
    });
    const event = (type: string, payload: Record<string, unknown> = {}): ServerEvent => ({
      v: "1",
      type,
      session_id: "session-1",
      turn_id: "turn-1",
      timestamp: "2026-09-09T00:00:01Z",
      payload,
    });

    handler(event("chat.delta", { delta: "已经生成的答案" }));
    handler(event("chat.message.completed", { content: "模型请求失败，请重试" }));

    expect(messages[0].content).toBe("已经生成的答案");
    expect(messages[0].status).toBe("completed");
  });

  it("accepts a completion payload that extends streamed content", () => {
    let messages: ChatMessage[] = [];
    const handler = createRealtimeEventHandler({
      socketRef: { current: null },
      activeSessionRef: { current: "session-1" },
      pendingRequests: { current: new Map() },
      inFlightTurnIds: { current: new Set(["turn-1"]) },
      setMessages: (update) => {
        messages = typeof update === "function" ? update(messages) : update;
      },
      setActiveSessionId: vi.fn(),
      setRequestError: vi.fn(),
      persistPreferences: vi.fn(),
      updateSessionMeta: vi.fn(),
      loadSessions: vi.fn(async () => []),
      loadTurns: vi.fn(async () => undefined),
    });
    const event = (type: string, payload: Record<string, unknown> = {}): ServerEvent => ({
      v: "1",
      type,
      session_id: "session-1",
      turn_id: "turn-1",
      timestamp: "2026-09-09T00:00:01Z",
      payload,
    });

    handler(event("chat.delta", { delta: "答案前半段" }));
    handler(event("chat.completed", { content: "答案前半段及完整结论" }));

    expect(messages[0].content).toBe("答案前半段及完整结论");
    expect(messages[0].status).toBe("completed");
  });

  it("preserves command error codes so the UI does not mislabel turn conflicts as teaching configuration errors", () => {
    const setRequestError = vi.fn();
    const handler = createRealtimeEventHandler({
      socketRef: { current: null },
      activeSessionRef: { current: "session-1" },
      pendingRequests: { current: new Map([["request-1", "request-1:user"]]) },
      inFlightTurnIds: { current: new Set(["request-1"]) },
      setMessages: vi.fn(),
      setActiveSessionId: vi.fn(),
      setRequestError,
      persistPreferences: vi.fn(),
      updateSessionMeta: vi.fn(),
      loadSessions: vi.fn(async () => []),
      loadTurns: vi.fn(async () => undefined),
    });

    handler({
      v: "1",
      type: "command.error",
      request_id: "request-1",
      timestamp: new Date().toISOString(),
      payload: { code: "turn_conflict", message: "3cee3f82-03fd-4c58-b523-370d21c175c4" },
    });

    expect(setRequestError).toHaveBeenCalledWith({
      code: "turn_conflict",
      message: "3cee3f82-03fd-4c58-b523-370d21c175c4",
    });
  });

  it("accumulates multi-step search progress, updates heartbeats in place, and suppresses spawn_worker", () => {
    let messages: ChatMessage[] = [];
    const handler = createRealtimeEventHandler({
      socketRef: { current: null },
      activeSessionRef: { current: "session-1" },
      pendingRequests: { current: new Map() },
      inFlightTurnIds: { current: new Set(["turn-search"]) },
      setMessages: (update) => {
        messages = typeof update === "function" ? update(messages) : update;
      },
      setActiveSessionId: vi.fn(),
      setRequestError: vi.fn(),
      persistPreferences: vi.fn(),
      updateSessionMeta: vi.fn(),
      loadSessions: vi.fn(async () => []),
      loadTurns: vi.fn(async () => undefined),
    });
    const emit = (type: string, payload: Record<string, unknown>, timestamp = "2026-11-19T03:00:01Z") =>
      handler({
        v: "1",
        type,
        session_id: "session-1",
        turn_id: "turn-search",
        timestamp,
        payload,
      });

    emit("chat.started", {});
    emit("tool.started", { name: "spawn_worker" });
    emit("tool.completed", { name: "spawn_worker" });
    expect(messages[0].activities).toEqual([]);

    emit("worker.progress", {
      phase: "step",
      step_id: "w1:commentary:1",
      step_kind: "commentary",
      step_status: "completed",
      label: "正在检索 2026 深圳 APEC 最新会议议程",
    });
    emit("worker.progress", {
      phase: "step",
      step_id: "w1:call:c1",
      step_kind: "search",
      step_status: "running",
      label: "正在搜索「APEC 2026 深圳」",
    });
    expect(messages[0].activitySummary).toBe("正在搜索「APEC 2026 深圳」");
    expect(messages[0].activities).toHaveLength(2);

    emit("worker.progress", {
      phase: "heartbeat",
      step_id: "w1:call:c1",
      step_kind: "search",
      step_status: "running",
      summary: "正在检索「APEC 2026 深圳」相关来源（已用时 4s）…",
    });
    expect(messages[0].activitySummary).toContain("已用时 4s");
    expect(messages[0].activities).toHaveLength(2);

    emit("worker.progress", {
      phase: "step",
      step_id: "w1:call:c1",
      step_kind: "search",
      step_status: "completed",
      label: "联网搜索：「APEC 2026 深圳」",
      detail: "命中 6 条 · sz.gov.cn, cctv.com",
    });
    emit("worker.progress", {
      phase: "step",
      step_id: "turn-search:coordinator_synthesis",
      step_kind: "synthesis",
      step_status: "running",
      label: "已完成资料检索与核验，正在整理最终回答…",
    });
    expect(messages[0].activities).toHaveLength(3);
    expect(messages[0].activities?.[1]).toMatchObject({
      status: "completed",
      detail: "命中 6 条 · sz.gov.cn, cctv.com",
    });

    emit("chat.delta", { delta: "2026 年 APEC 会议在深圳举行。" }, "2026-11-19T03:00:08Z");
    expect(messages[0].activitySummary).toBeUndefined();
    expect(messages[0].activities?.[2].status).toBe("completed");
  });
});
