import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";

const stream = vi.hoisted(() => {
  type MockSandboxLease = {
    phase: number;
    runtime_available: boolean;
    runtime: { id: string; generation: number; ticket: string | null } | { kind: "inmemory"; ticket: null } | null;
    environment: { id: string; status: string; generation: number; profile: string } | null;
    lease: { id: string; state: string; generation: number; expires_at: string } | null;
    runtime_profile: {
      id: string;
      runtime: string;
      isolation: string;
      python_version: string;
      kernel_version: string;
      pytorch_version: string;
      pytorch_device: string;
    };
  };
  let onEvent: ((event: Record<string, unknown>) => void) | undefined;
  let onReconnect: (() => Promise<void>) | undefined;
  let lastRequestId = "";
  let lastModelProfile = "";
  let lastMessage = "";
  const sent = vi.fn();
  const getTurn = vi.fn();
  const listSessions = vi.fn().mockResolvedValue({ items: [] });
  const listTurns = vi.fn().mockResolvedValue({ items: [] });
  const uploadAttachment = vi.fn(async (sessionId: string, file: File) => ({
    file_name: "safe-image.png",
    url: `/api/v1/uploads/${sessionId}/safe-image.png`,
    media_type: file.type,
    size_bytes: file.size,
    width: 120,
    height: 80,
    sha256: "a".repeat(64),
  }));
  const updateSettings = vi.fn(async (patch: Record<string, unknown>) => ({ settings: {
    locale: "zh-CN", theme: "system",content_font_size: "medium", reduce_motion: false, show_reasoning: false,
    stream_render_interval_ms: 30, model_profile: "deepseek", ...patch,
  } }));
  const ensureSandboxLease = vi.fn<() => Promise<MockSandboxLease>>(async () => ({
    phase: 0,
    runtime_available: true,
    runtime: { kind: "inmemory" as const, ticket: null },
    environment: { id: "sandbox-user", status: "ready", generation: 1, profile: "python-base" },
    lease: { id: "lease-session", state: "active", generation: 1, expires_at: "2026-08-25T10:00:00" },
    runtime_profile: {
      id: "python-base", runtime: "runsc", isolation: "runsc 隔离",
      python_version: "3.11", kernel_version: "6.29.5", pytorch_version: "2.7.1", pytorch_device: "CPU",
    },
  }));
  const getSandboxUsage = vi.fn<() => Promise<{ cpu_percent: number | null; memory_percent: number | null; sampled_at: string | null }>>(async () => ({ cpu_percent: null, memory_percent: null, sampled_at: null }));
  const executeSandbox = vi.fn(async () => ({ status: "completed", stdout: "2\n", stderr: "", execution_metrics: { duration_ms: 12, output_bytes: 2 } }));
  const getLearningBookNavigation = vi.fn().mockResolvedValue({ workspace_id: "default", items: [] });
  const getLearningBookPage = vi.fn().mockResolvedValue({ page: null });
  return {
    lastRequestId: () => lastRequestId,
    lastModelProfile: () => lastModelProfile,
    lastMessage: () => lastMessage,
    sent,
    getTurn,
    listSessions,
    listTurns,
    uploadAttachment,
    updateSettings,
    ensureSandboxLease,
    getSandboxUsage,
    executeSandbox,
    getLearningBookNavigation,
    getLearningBookPage,
    emit(event: Record<string, unknown>) { onEvent?.(event); },
    reconnect: () => onReconnect?.(),
    StudentSocket: class {
      constructor(
        event: (value: Record<string, unknown>) => void,
        private readonly onStatus: (status: "connected") => void,
        _options: unknown,
        reconnect: () => Promise<void>,
      ) {
        onEvent = event;
        onReconnect = reconnect;
      }
      connect() { this.onStatus("connected"); }
      close() {}
      setSession() {}
      sendChat(sessionId: string, content: string, requestId: string, _learningContext?: object, modelProfile?: string) {
        lastRequestId = requestId;
        lastModelProfile = modelProfile ?? "";
        lastMessage = content;
        sent(sessionId, content, requestId);
      }
      resume() {}
      cancel() {}
    },
  };
});

vi.mock("@/platform/realtime/client", () => ({ StudentSocket: stream.StudentSocket }));
vi.mock("@/platform/http/api", () => ({
  AUTH_EXPIRED_EVENT: "nova:auth-expired",
  AuthStateChangedError: class extends Error {},
  getAuthGeneration: () => 0,
  subscribeAuthChanges: () => () => undefined,
  ensureAuth: vi.fn().mockResolvedValue({ user_id: "user", workspace_ids: ["default"], roles: ["student"] }),
  uploadAttachment: stream.uploadAttachment,
  api: {
    listSessions: stream.listSessions,
    getSettings: vi.fn().mockResolvedValue({
      preferences: { settings: {} },
      runtime: {
        default_model_profile: "deepseek",
        model_profiles: {
          deepseek: { label: "DeepSeek", provider: "deepseek", available: true },
          qwen: { label: "Qwen", provider: "dashscope", available: true },
        },
      },
    }),
    getLearningCatalog: vi.fn().mockResolvedValue({ catalog: { topics: [] } }),
    createSession: vi.fn().mockResolvedValue({ session_id: "session_1", user_id: "user", workspace_id: "default", channel: "web" }),
    listTurns: stream.listTurns,
    getTurn: stream.getTurn,
    deleteSession: vi.fn(), updateSettings: stream.updateSettings,
    getClassroomMode: vi.fn().mockResolvedValue({ enabled: false, accepting_tasks: false }),
    ensureSandboxLease: stream.ensureSandboxLease,
    getSandboxUsage: stream.getSandboxUsage,
    executeSandbox: stream.executeSandbox,
    getLearningBookNavigation: stream.getLearningBookNavigation,
    getLearningBookPage: stream.getLearningBookPage,
    getStorageUsage: vi.fn().mockResolvedValue({
      role: "student",
      core: { used_bytes: 0, quota_bytes: 128 * 1024 * 1024, used_ratio: 0, state: "normal" },
      files: { used_bytes: 0, quota_bytes: 128 * 1024 * 1024, used_ratio: 0, state: "normal" },
      files_count: 0,
      max_file_bytes: 10 * 1024 * 1024,
      max_items: 500,
    }),
    listStorageFiles: vi.fn().mockResolvedValue({ items: [] }),
    listStorageTrash: vi.fn().mockResolvedValue({ items: [] }),
    getFileTransferSummary: vi.fn().mockResolvedValue({ pending_count: 0, notification_version: 0 }),
    getUnreadReleaseNote: vi.fn().mockResolvedValue({ item: null }),
    markReleaseNoteRead: vi.fn().mockResolvedValue({ ok: true }),
    createStorageFolder: vi.fn(),
    uploadStorageFile: vi.fn(),
    renameStorageFile: vi.fn(),
    deleteStorageFile: vi.fn(),
    restoreStorageFile: vi.fn(),
    permanentlyDeleteStorageFile: vi.fn(),
  },
}));

import { App } from "./App";

const event = (type: string, payload: Record<string, unknown> = {}, timestamp = "2026-07-19T00:00:00Z") => ({ v: "1", type, timestamp, session_id: "session_1", turn_id: "turn_1", payload });

describe("student stream rendering", () => {
  async function startQuestion() {
    stream.sent.mockClear();
    render(<App />);
    fireEvent.change(await screen.findByRole("textbox", { name: "学习问题" }), { target: { value: "你好" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => expect(stream.sent).toHaveBeenCalledOnce());
    return { ...event("command.ack", { command: "chat.send", status: "accepted" }), request_id: stream.lastRequestId() };
  }

  async function renderPendingAnswer() {
    const ack = await startQuestion();
    act(() => {
      stream.emit(ack);
      stream.emit(event("chat.started"));
      stream.emit(event("chat.delta", { delta: "欢迎开始学习。" }));
    });
    await screen.findByText("欢迎开始学习。");
    return ack;
  }

  it("keeps a follow-up queued through turn ID assignment and ignores other sessions", async () => {
    const ack = await startQuestion();
    const input = screen.getByRole("textbox", { name: "学习问题" });
    fireEvent.change(input, { target: { value: "下一句" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByRole("button", { name: "取消排队" })).toBeEnabled();
    act(() => {
      stream.emit({ ...ack, session_id: "other" });
      stream.emit({ ...event("chat.completed"), session_id: "other" });
      stream.emit({ ...event("command.error", { code: "not_found" }), session_id: "other", request_id: "old_subscription" });
      stream.emit({ ...event("command.error", { code: "turn_conflict" }), session_id: "other", request_id: ack.request_id });
      stream.emit(event("chat.started"));
      stream.emit(ack);
    });
    expect(screen.getByRole("button", { name: "取消排队" })).toBeEnabled();
    expect(stream.sent).toHaveBeenCalledOnce();
    act(() => stream.emit(event("chat.completed", { content: "你好。" })));
    await waitFor(() => expect(stream.sent).toHaveBeenCalledTimes(2));
    expect(stream.sent).toHaveBeenLastCalledWith("session_1", "下一句", expect.any(String));
  });

  it("does not let an unrelated completion in the same session release a queued question before ACK", async () => {
    const ack = await startQuestion();
    const input = screen.getByRole("textbox", { name: "学习问题" });
    fireEvent.change(input, { target: { value: "再讲一遍" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await act(async () => {
      stream.emit({ ...event("chat.completed", { content: "另一轮的回复" }), turn_id: "earlier_turn" });
    });
    expect(stream.sent).toHaveBeenCalledOnce();
    expect(screen.getByRole("button", { name: "取消排队" })).toBeEnabled();
    act(() => {
      stream.emit(event("chat.delta", { delta: "当前回答" }));
      stream.emit(ack);
    });
    expect(await screen.findByText("当前回答")).toBeVisible();
    expect(stream.sent).toHaveBeenCalledOnce();
    act(() => stream.emit(event("chat.completed", { content: "当前回答" })));
    await waitFor(() => expect(stream.sent).toHaveBeenCalledTimes(2));
    expect(stream.sent).toHaveBeenLastCalledWith("session_1", "再讲一遍", expect.any(String));
  });

  it("unlocks the composer when an early stream event is followed by a rejected send", async () => {
    const ack = await startQuestion();
    const input = screen.getByRole("textbox", { name: "学习问题" });
    fireEvent.change(input, { target: { value: "等会再问" } });
    fireEvent.keyDown(input, { key: "Enter" });
    act(() => stream.emit(event("chat.started")));
    await act(async () => {
      stream.emit({ ...event("command.error", { code: "turn_conflict", message: "已有请求" }), request_id: ack.request_id });
    });
    expect(screen.queryByRole("button", { name: "停止生成" })).toBeNull();
    expect(screen.queryByRole("button", { name: "取消排队" })).toBeNull();
    expect(screen.getByRole("button", { name: "发送" })).toBeEnabled();
    expect(input).toHaveValue("等会再问");
    expect(stream.sent).toHaveBeenCalledOnce();
  });

  it.each(["completed", "running", "cancelled", "wrong session", "wrong turn", "unavailable"])(
    "checks a stalled text stream once and requires a matching completion to send (%s)", async (result) => {
      await renderPendingAnswer();
      const input = screen.getByRole("textbox", { name: "学习问题" });
      fireEvent.change(input, { target: { value: "排队的追问" } });
      fireEvent.keyDown(input, { key: "Enter" });
      stream.getTurn.mockReset();
      if (result === "unavailable") stream.getTurn.mockRejectedValueOnce(new Error("offline"));
      else stream.getTurn.mockResolvedValueOnce({
        turn_id: result === "wrong turn" ? "other" : "turn_1",
        session_id: result === "wrong session" ? "other" : "session_1",
        status: result.startsWith("wrong") ? "completed" : result,
        final_text: "欢迎开始学习。还有一段。", completed_at: "2026-07-19T00:00:03Z",
      });
      vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
      try {
        act(() => stream.emit(event("chat.delta", { delta: "还有" })));
        await act(async () => { await vi.advanceTimersByTimeAsync(7000); });
        expect(stream.getTurn).not.toHaveBeenCalled();
        act(() => stream.emit(event("chat.delta", { delta: "一段。" })));
        await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
        expect(stream.getTurn).not.toHaveBeenCalled();
        await act(async () => { await vi.advanceTimersByTimeAsync(6500); });
        expect(stream.getTurn).toHaveBeenCalledExactlyOnceWith("turn_1", expect.any(AbortSignal));
        expect(stream.sent).toHaveBeenCalledTimes(result === "completed" ? 2 : 1);
        if (result !== "completed") expect(input).toHaveValue("排队的追问");
        if (result === "cancelled") expect(screen.getByRole("button", { name: "发送" })).toBeEnabled();
        if (result === "completed") {
          act(() => stream.emit(event("chat.completed", { content: "欢迎开始学习。还有一段。" })));
          expect(stream.sent).toHaveBeenCalledTimes(2);
        }
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it.each(["running", "offline", "timeout"])(
    "recovers a queued follow-up when the first status check is %s", async (first) => {
      await renderPendingAnswer();
      const input = screen.getByRole("textbox", { name: "学习问题" });
      fireEvent.change(input, { target: { value: "只发一次" } });
      fireEvent.keyDown(input, { key: "Enter" });
      const record = { session_id: "session_1", turn_id: "turn_1" };
      stream.getTurn.mockReset();
      if (first === "running") stream.getTurn.mockResolvedValueOnce({ ...record, status: "running" });
      if (first === "offline") stream.getTurn.mockRejectedValueOnce(new TypeError("offline"));
      if (first === "timeout") stream.getTurn.mockImplementationOnce((_id, signal: AbortSignal) =>
        new Promise((_, reject) => signal.addEventListener("abort", () => reject(new Error("aborted")))));
      stream.getTurn.mockResolvedValueOnce({ ...record, status: "completed", final_text: "欢迎开始学习。继续。" });
      vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
      try {
        act(() => stream.emit(event("chat.delta", { delta: "继续。" })));
        await act(async () => { await vi.advanceTimersByTimeAsync(8100); });
        expect(stream.getTurn).toHaveBeenCalledOnce();
        expect(stream.sent).toHaveBeenCalledOnce();
        expect(input).toHaveValue("只发一次");
        await act(async () => { await vi.advanceTimersByTimeAsync(14000); });
        expect(stream.getTurn).toHaveBeenCalledTimes(2);
        expect(stream.sent).toHaveBeenCalledTimes(2);
        expect(stream.sent).toHaveBeenLastCalledWith("session_1", "只发一次", expect.any(String));
        act(() => stream.emit(event("chat.completed", { content: "欢迎开始学习。继续。" })));
        await act(async () => { await vi.advanceTimersByTimeAsync(60000); });
        expect(stream.getTurn).toHaveBeenCalledTimes(2);
        expect(stream.sent).toHaveBeenCalledTimes(2);
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it.each(["accepted", "running"])("recovers a confirmed %s turn even when no text arrived", async (status) => {
    const ack = await startQuestion();
    stream.getTurn.mockReset().mockResolvedValueOnce({
      session_id: "session_1", turn_id: "turn_1", status: "completed", final_text: "从服务器恢复的回答。",
    });
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
      expect(stream.getTurn).not.toHaveBeenCalled();
      act(() => stream.emit({ ...ack, payload: { command: "chat.send", status } }));
      await act(async () => { await vi.advanceTimersByTimeAsync(20100); });
      expect(stream.getTurn).toHaveBeenCalledExactlyOnceWith("turn_1", expect.any(AbortSignal));
      expect(screen.getByText("从服务器恢复的回答。")).toBeVisible();
      expect(screen.queryByRole("button", { name: "停止生成" })).toBeNull();
      expect(stream.sent).toHaveBeenCalledOnce();
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps earlier follow-up buttons from sending a duplicate turn or losing a queued draft", async () => {
    await renderPendingAnswer();
    act(() => stream.emit(event("chat.completed", { content: "欢迎开始学习。" })));
    const again = await screen.findByRole("button", { name: "换种讲法" });
    fireEvent.click(again);
    await waitFor(() => expect(stream.sent).toHaveBeenCalledTimes(2));
    const requestId = stream.lastRequestId();
    const input = screen.getByRole("textbox", { name: "学习问题" });
    fireEvent.change(input, { target: { value: "后续问题" } });
    fireEvent.keyDown(input, { key: "Enter" });
    fireEvent.click(again);
    expect(stream.sent).toHaveBeenCalledTimes(2);
    expect(again).toBeDisabled();
    expect(screen.getByRole("button", { name: "取消排队" })).toBeEnabled();
    act(() => {
      stream.emit({ ...event("command.ack", { command: "chat.send" }), request_id: requestId, turn_id: "turn_2" });
      stream.emit({ ...event("chat.completed", { content: "另一种讲法。" }), turn_id: "turn_2" });
    });
    await waitFor(() => expect(stream.sent).toHaveBeenCalledTimes(3));
    expect(stream.sent).toHaveBeenLastCalledWith("session_1", "后续问题", expect.any(String));
  });

  it("keeps the same draft in an empty session while reconnecting and restoring history", async () => {
    stream.listSessions.mockResolvedValueOnce({ items: [{
      session_id: "session_1", title: "空白对话", title_is_manual: true, workspace_id: "default",
    }] });
    stream.listTurns.mockClear();
    stream.sent.mockClear();
    render(<App />);
    const expandSidebar = screen.queryByRole("button", { name: "展开侧栏" })
      ?? await screen.findByRole("button", { name: "展开侧栏" });
    fireEvent.click(expandSidebar);
    fireEvent.click(await screen.findByText("空白对话"));
    await waitFor(() => expect(stream.listTurns).toHaveBeenCalledWith("session_1"));
    const input = screen.getByRole("textbox", { name: "学习问题" });
    fireEvent.change(input, { target: { value: "重连前" } });
    await waitFor(() => expect(screen.getByRole("button", { name: "发送" })).toBeEnabled());
    let finishHistory!: (result: { items: [] }) => void;
    stream.listTurns.mockImplementationOnce(() => new Promise((resolve) => { finishHistory = resolve; }));
    let reconnection: Promise<void> | undefined;
    await act(async () => { reconnection = stream.reconnect(); });
    expect(screen.getByRole("textbox", { name: "学习问题" })).toBe(input);
    expect(input).toHaveValue("重连前");
    fireEvent.change(input, { target: { value: "重连前草稿以及刚输入的内容" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(stream.sent).not.toHaveBeenCalled();
    await act(async () => { finishHistory({ items: [] }); await reconnection; });
    expect(input).toHaveValue("重连前草稿以及刚输入的内容");
    fireEvent.keyDown(input, { key: "Enter" });
    expect(stream.sent).toHaveBeenCalledExactlyOnceWith("session_1", "重连前草稿以及刚输入的内容", expect.any(String));
  });

  it("discards a late HTTP confirmation after the student changes chats", async () => {
    await renderPendingAnswer();
    const input = screen.getByRole("textbox", { name: "学习问题" });
    fireEvent.change(input, { target: { value: "只属于原对话" } });
    fireEvent.keyDown(input, { key: "Enter" });
    let resolveCheck!: (value: unknown) => void;
    stream.getTurn.mockReset().mockReturnValueOnce(new Promise((resolve) => { resolveCheck = resolve; }));
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      act(() => stream.emit(event("chat.delta", { delta: "继续。" })));
      await act(async () => { await vi.advanceTimersByTimeAsync(8100); });
      const signal = stream.getTurn.mock.calls[0][1] as AbortSignal;
      expect(signal.aborted).toBe(false);
      fireEvent.click(screen.getByRole("button", { name: /新建对话|newChat/ }));
      expect(signal.aborted).toBe(true);
      await act(async () => resolveCheck({
        session_id: "session_1", turn_id: "turn_1", status: "completed", final_text: "原来的回答",
      }));
      expect(screen.queryByText("原来的回答")).toBeNull();
      expect(stream.sent).toHaveBeenCalledOnce();
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not deliver a queued question after the student starts another chat", async () => {
    await renderPendingAnswer();
    const input = screen.getByRole("textbox", { name: "学习问题" });
    fireEvent.change(input, { target: { value: "原对话的问题" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByRole("button", { name: "取消排队" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: /新建对话|newChat/ }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "取消排队" })).toBeNull());
    await act(async () => stream.emit(event("chat.completed", { content: "旧的回复" })));
    expect(stream.sent).toHaveBeenCalledOnce();
    expect(screen.queryByText("旧的回复")).toBeNull();
    expect(screen.getByRole("textbox", { name: "学习问题" })).toHaveValue("");
  });

  it.each(["chat.message.completed", "chat.completed"])("queues Enter until %s and sends once across duplicate events", async (end) => {
    const ack = await renderPendingAnswer();
    const input = screen.getByRole("textbox", { name: "学习问题" });
    expect(document.querySelector("button svg.animate-spin.text-blue-500")).toBeNull();
    expect(screen.queryByRole("button", { name: "回到底部" })).toBeNull();
    expect(screen.queryByRole("dialog", { name: "网络正在加载…" })).toBeNull();
    fireEvent.change(input, { target: { value: "  再举个例子  " } });
    fireEvent.keyDown(input, { key: "Enter" });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByRole("button", { name: "取消排队" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "停止生成" })).toBeEnabled();
    act(() => stream.emit(event("chat.delta", { delta: "还有一句。" })));
    expect(stream.sent).toHaveBeenCalledOnce();
    act(() => stream.emit(event(end, { content: "欢迎开始学习。还有一句。" })));
    await waitFor(() => expect(stream.sent).toHaveBeenCalledTimes(2));
    expect(stream.sent).toHaveBeenLastCalledWith("session_1", "再举个例子", expect.any(String));
    expect(stream.lastRequestId()).not.toBe(ack.request_id);
    expect(input).toHaveValue("");
    const secondRequest = stream.lastRequestId();
    act(() => {
      stream.emit(event("chat.completed", { content: "欢迎开始学习。还有一句。" }));
      stream.emit(ack);
      stream.emit({ ...ack, request_id: secondRequest, turn_id: "turn_2" });
      stream.emit({ ...event("chat.completed", { content: "这是例子。" }), turn_id: "turn_2" });
      stream.emit(ack);
    });
    expect(await screen.findByText("这是例子。")).toBeVisible();
    expect(screen.queryByRole("button", { name: "停止生成" })).toBeNull();
    expect(stream.sent).toHaveBeenCalledTimes(2);
  });

  it("shows a scroll arrow only away from the bottom, and keeps a withdrawn draft", async () => {
    const ack = await renderPendingAnswer();
    const thread = document.querySelector(".thread-scroll")!;
    Object.defineProperties(thread, { scrollHeight: { value: 1000 }, clientHeight: { value: 500 } });
    fireEvent.scroll(thread, { target: { scrollTop: 50 } });
    expect(screen.getByRole("button", { name: "回到底部" })).toBeVisible();
    fireEvent.scroll(thread, { target: { scrollTop: 500 } });
    expect(screen.queryByRole("button", { name: "回到底部" })).toBeNull();
    const input = screen.getByRole("textbox", { name: "学习问题" });
    fireEvent.change(input, { target: { value: "先别发送" } });
    fireEvent.click(screen.getByRole("button", { name: "排队发送" }));
    fireEvent.click(screen.getByRole("button", { name: "取消排队" }));
    act(() => stream.emit(event("chat.completed", { content: "欢迎开始学习。" })));
    act(() => stream.emit(ack));
    expect(screen.getByRole("button", { name: "发送" })).toBeEnabled();
    expect(input).toHaveValue("先别发送");
    expect(stream.sent).toHaveBeenCalledOnce();
  });

  it("opens the network spinner for a current failed explanation and preserves the answer", async () => {
    const health = vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise(() => {}));
    try {
      render(<App />);
      fireEvent.change(await screen.findByRole("textbox", { name: "学习问题" }), { target: { value: "测试讲解" } });
      fireEvent.click(screen.getByRole("button", { name: "发送" }));
      await waitFor(() => expect(stream.lastMessage()).toBe("测试讲解"));
      const requestId = stream.lastRequestId();

      act(() => {
        stream.emit({ ...event("command.ack", { command: "chat.send" }), request_id: requestId });
        stream.emit(event("chat.delta", { delta: "已生成的回答" }));
        stream.emit(event("chat.error", { error_kind: "turn_failed" }));
      });

      const dialog = await screen.findByRole("dialog", { name: "网络正在加载…" });
      expect(health).toHaveBeenCalledWith("/health/ready", expect.objectContaining({ cache: "no-store" }));
      fireEvent.click(within(dialog).getByRole("button", { name: "关闭" }));
      expect(screen.queryByRole("dialog", { name: "网络正在加载…" })).not.toBeInTheDocument();
      expect(screen.getByText("已生成的回答")).toBeVisible();
      expect(stream.lastRequestId()).toBe(requestId);
    } finally {
      health.mockRestore();
    }
  });

  it("keeps the tools dock and theme controls with the restored school logo", async () => {
    render(<App />);

    expect(await screen.findByRole("button", { name: "切换主题" })).toBeVisible();
    const logo = await screen.findByAltText("学校校徽");
    expect(logo.closest(".student-school-logo")).toBeVisible();
    expect(logo.closest(".thread-header")).toBeNull();
    expect(document.querySelector(".student-app-shell")).toHaveClass("sidebar-is-collapsed");
    expect(screen.getByRole("button", { name: "切换主题" }).closest(".thread-header-actions")).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "打开工具侧栏" }));
    expect(screen.getByRole("button", { name: "打开学习记录工具" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "显示工具列表" })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "打开学习记录工具" }));
    expect(screen.getByRole("tab", { name: "学习记录" })).toBeVisible();
    expect(document.querySelector(".tool-dock .learning-panel")).toBeInTheDocument();
  });

  it("uses decorative tool marks instead of shortcut labels on the dock home", async () => {
    render(<App />);

    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));

    const home = document.querySelector(".tool-dock-home");
    expect(home).toBeInTheDocument();
    expect(home?.querySelectorAll("kbd")).toHaveLength(0);
    expect(home?.querySelectorAll('[data-testid="tool-dock-decoration"]')).toHaveLength(5);
    expect([...home?.querySelectorAll<HTMLElement>('[data-testid="tool-dock-decoration"]') ?? []].every((mark) => mark.textContent === "·")).toBe(true);
    expect(home).not.toHaveTextContent("Ctrl+Alt");
  });

  it("does not reserve global keyboard shortcuts for dock tools", async () => {
    render(<App />);

    fireEvent.keyDown(window, { key: "f", ctrlKey: true, altKey: true });

    expect(screen.queryByRole("tab", { name: "文件" })).not.toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "打开工具侧栏" })).toBeInTheDocument();
  });

  it("selects and saves Qwen for subsequent chat sends", async () => {
    stream.updateSettings.mockClear();
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "学习设置" }));
    fireEvent.click(screen.getByRole("button", { name: "对话模型" }));

    fireEvent.click(screen.getByRole("option", { name: "Qwen" }));
    await waitFor(() => expect(stream.updateSettings).toHaveBeenCalledWith({ model_profile: "qwen" }, expect.any(AbortSignal), "user"));

    const input = screen.getByRole("textbox", { name: "学习问题" });
    fireEvent.change(input, { target: { value: "解释 Qwen" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => expect(stream.lastModelProfile()).toBe("qwen"));
  });

  it("creates the deferred session when the first action is an image paste", async () => {
    stream.listTurns.mockClear();
    stream.uploadAttachment.mockClear();
    Object.defineProperty(URL, "createObjectURL", {
      configurable: true,
      value: vi.fn(() => "blob:first-image-preview"),
    });
    Object.defineProperty(URL, "revokeObjectURL", {
      configurable: true,
      value: vi.fn(),
    });
    render(<App />);
    const uploadButton = await screen.findByRole("button", { name: "上传附件" });
    const file = new File(["image"], "first-image.png", { type: "image/png" });
    const paste = new Event("paste", { bubbles: true, cancelable: true });
    Object.defineProperty(paste, "clipboardData", {
      value: {
        items: [{ kind: "file", type: file.type, getAsFile: () => file }],
        files: [file],
      },
    });

    await waitFor(() => expect(uploadButton).toBeEnabled());
    fireEvent(screen.getByRole("textbox", { name: "学习问题" }), paste);

    expect(paste.defaultPrevented).toBe(true);
    await waitFor(() => expect(stream.uploadAttachment).toHaveBeenCalledWith("session_1", file));
    expect(screen.getByRole("img", { name: "first-image.png" })).toBeVisible();
    expect(stream.listTurns).not.toHaveBeenCalled();
  });

  it("keeps every available tool as a closable tab in the right workbench dock", async () => {
    render(<App />);

    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));
    fireEvent.click(screen.getByRole("button", { name: "打开文件工具" }));
    expect(screen.getByRole("tab", { name: "文件" })).toBeVisible();

    for (const tool of ["打开学习记录工具", "打开代码沙箱工具"]) {
      fireEvent.click(screen.getByRole("button", { name: "显示工具列表" }));
      fireEvent.click(screen.getByRole("menuitem", { name: tool }));
    }

    expect(screen.getByRole("tab", { name: "文件" })).toBeVisible();
    expect(screen.getByRole("tab", { name: "学习记录" })).toBeVisible();
    expect(screen.getByRole("tab", { name: "代码沙箱" })).toBeVisible();
    const panels = [...document.querySelectorAll<HTMLElement>(".tool-dock-panel")];
    expect(panels).toHaveLength(3);
    expect(panels.every((panel) => !panel.hasAttribute("hidden"))).toBe(true);
    expect(document.querySelector(".tool-dock-panels")?.getAttribute("style")).toContain("--tool-dock-panel-count: 3");
    const panelSeparators = screen.getAllByRole("separator").filter((separator) => separator.getAttribute("aria-orientation") === "vertical" && separator.getAttribute("aria-label") !== "调整工具侧栏宽度");
    expect(panelSeparators).toHaveLength(2);
  });

  it("reorders open tool tabs by dragging them horizontally", async () => {
    render(<App />);

    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));
    fireEvent.click(screen.getByRole("button", { name: "打开文件工具" }));
    for (const tool of ["打开学习记录工具", "打开代码沙箱工具"]) {
      fireEvent.click(screen.getByRole("button", { name: "显示工具列表" }));
      fireEvent.click(screen.getByRole("menuitem", { name: tool }));
    }

    const order = () => [...document.querySelectorAll<HTMLElement>(".tool-dock-tab")].map((tab) => tab.querySelector('[role="tab"]')?.textContent?.trim());
    const draggedTab = screen.getByRole("tab", { name: "代码沙箱" }).closest(".tool-dock-tab") as HTMLElement;
    const targetTab = screen.getByRole("tab", { name: "文件" }).closest(".tool-dock-tab") as HTMLElement;
    const dataTransfer = { dropEffect: "move", effectAllowed: "move", setData: vi.fn(), getData: vi.fn() };

    expect(order()).toEqual(["文件", "学习记录", "代码沙箱"]);
    fireEvent.dragStart(draggedTab, { dataTransfer });
    fireEvent.dragOver(targetTab, { dataTransfer });
    expect(order()).toEqual(["代码沙箱", "文件", "学习记录"]);
    fireEvent.drop(targetTab, { dataTransfer });
    fireEvent.dragEnd(draggedTab, { dataTransfer });

    expect(order()).toEqual(["代码沙箱", "文件", "学习记录"]);

    const rightDraggedTab = screen.getByRole("tab", { name: "代码沙箱" }).closest(".tool-dock-tab") as HTMLElement;
    const rightTargetTab = screen.getByRole("tab", { name: "学习记录" }).closest(".tool-dock-tab") as HTMLElement;
    vi.spyOn(rightTargetTab, "getBoundingClientRect").mockReturnValue({ width: 100, height: 32, top: 0, right: 200, bottom: 32, left: 100, x: 100, y: 0, toJSON: () => ({}) });
    fireEvent.dragStart(rightDraggedTab, { dataTransfer });
    fireEvent.dragOver(rightTargetTab, { dataTransfer, clientX: 190 });
    expect(order()).toEqual(["文件", "学习记录", "代码沙箱"]);
    fireEvent.drop(rightTargetTab, { dataTransfer, clientX: 190 });
    fireEvent.dragEnd(rightDraggedTab, { dataTransfer });
  });

  it("keeps the docked layout when opening a second tool page", async () => {
    render(<App />);

    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "打开代码沙箱工具" })); });
    fireEvent.click(screen.getByRole("button", { name: "显示工具列表" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "打开知识教材工具" }));

    expect(screen.getByRole("button", { name: "展开工具面板" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "还原工具面板" })).not.toBeInTheDocument();
    const panelSeparator = screen.getByRole("separator", { name: "调整代码沙箱与知识教材面板宽度" });
    fireEvent.pointerDown(panelSeparator, { clientX: 500 });
    fireEvent.pointerMove(window, { clientX: 560, buttons: 1 });
    fireEvent.pointerUp(window);
    expect(Number(panelSeparator.getAttribute("aria-valuenow"))).toBeGreaterThan(50);

    fireEvent.click(screen.getByRole("button", { name: "关闭工具侧栏" }));
    fireEvent.click(screen.getByRole("button", { name: "打开工具侧栏" }));
    expect(screen.getByRole("button", { name: "展开工具面板" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "还原工具面板" })).not.toBeInTheDocument();
  });

  it("opens the Phase 0 code sandbox as a first-class right-workbench page", async () => {
    stream.ensureSandboxLease.mockClear();
    render(<App />);

    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "打开代码沙箱工具" })); });

    expect(screen.getByRole("tab", { name: "代码沙箱" })).toBeVisible();
    expect(screen.getByText("Code Runner")).toBeVisible();
    expect(await screen.findByText(/当前会话使用隔离运行环境/)).toBeVisible();
    await waitFor(() => expect(stream.ensureSandboxLease).toHaveBeenCalledTimes(1));
  });

  it("keeps the sandbox execution controls disabled while the main chat is generating", async () => {
    render(<App />);

    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "打开代码沙箱工具" })); });
    const runButton = screen.getByRole("button", { name: "运行代码" });
    expect(runButton).not.toBeDisabled();

    const input = screen.getByRole("textbox", { name: "学习问题" });
    fireEvent.change(input, { target: { value: "生成一段说明" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => expect(screen.getAllByText("生成一段说明").some((node) => node.classList.contains("user-message"))).toBe(true));
    act(() => {
      stream.emit(event("command.ack", { accepted: true }));
      stream.emit(event("chat.started"));
    });

    await waitFor(() => expect(screen.getByRole("button", { name: "主对话生成中" })).toBeDisabled());
    expect(screen.getByRole("button", { name: "解释此代码" })).toBeDisabled();

    act(() => stream.emit(event("chat.completed", { content: "完成" })));
    await waitFor(() => expect(screen.getByRole("button", { name: "运行代码" })).not.toBeDisabled());
    expect(screen.getByRole("button", { name: "解释此代码" })).toBeEnabled();
  });

  it("opens lesson Python code in the real sandbox while retaining the book tab", async () => {
    stream.ensureSandboxLease.mockClear();
    stream.getLearningBookNavigation.mockResolvedValue({
      workspace_id: "default",
      items: [{ topic_id: "topic-1", topic_name: "基础", knowledge_point_id: "point-1", title: "词法分析", sort_order: 1, revision: 1 }],
    });
    stream.getLearningBookPage.mockResolvedValue({
      page: {
        workspace_id: "default",
        topic_id: "topic-1",
        topic_name: "基础",
        knowledge_point_id: "point-1",
        title: "词法分析",
        content_markdown: "## 示例\n\n```python\nimport torch\nprint(torch.__version__)\n```",
        revision: 1,
      },
    });
    render(<App />);

    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));
    fireEvent.click(screen.getByRole("button", { name: "打开知识教材工具" }));
    fireEvent.click(await screen.findByRole("button", { name: "在沙箱中打开" }));

    expect(screen.getByRole("tab", { name: "知识教材" })).toBeVisible();
    expect(screen.getByRole("tab", { name: "代码沙箱" })).toBeVisible();
    const openPanels = [...document.querySelectorAll<HTMLElement>(".tool-dock-panel")];
    expect(openPanels).toHaveLength(2);
    expect(openPanels.every((panel) => !panel.hasAttribute("hidden"))).toBe(true);
    expect(screen.getByRole("region", { name: "代码工作台" })).toBeVisible();
    expect(screen.getByRole("region", { name: "知识教材" })).toBeVisible();
    expect(screen.getByRole("button", { name: "展开工具面板" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "还原工具面板" })).not.toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "沙箱代码" })).toHaveValue("import torch\nprint(torch.__version__)");
    await waitFor(() => expect(stream.ensureSandboxLease).toHaveBeenCalledTimes(1));

    fireEvent.click(screen.getByRole("button", { name: "关闭工具侧栏" }));
    fireEvent.click(screen.getByRole("button", { name: "打开工具侧栏" }));
    expect(screen.getByRole("button", { name: "展开工具面板" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "还原工具面板" })).not.toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "沙箱代码" })).toHaveValue("import torch\nprint(torch.__version__)");

    fireEvent.click(screen.getByRole("button", { name: "清空代码" }));
    expect(screen.getByRole("textbox", { name: "沙箱代码" })).toHaveValue("");
    fireEvent.click(screen.getByRole("button", { name: "在沙箱中打开" }));
    await waitFor(() => expect(screen.getByRole("textbox", { name: "沙箱代码" })).toHaveValue("import torch\nprint(torch.__version__)"));
  }, 10000);

  it("keeps the kernel status in the environment strip when the workbench is expanded", async () => {
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "打开代码沙箱工具" })); });
    const editor = screen.getByRole("region", { name: "代码工作台" });
    const status = editor.querySelector(".sandbox-runtime-status");
    expect(status).not.toBeNull();
    expect(status!.closest(".sandbox-environment-bar")).not.toBeNull();
    expect(status!.closest(".sandbox-workbench-titlebar")).toBeNull();
  });

  it("shows live sandbox usage and recent execution consumption on the right side of the environment strip", async () => {
    stream.ensureSandboxLease.mockClear();
    stream.getSandboxUsage.mockClear();
    stream.ensureSandboxLease.mockResolvedValueOnce({
      phase: 0,
      runtime_available: true,
      runtime: { id: "runtime-1", generation: 1, ticket: "ticket-1" },
      environment: { id: "sandbox-user", status: "ready", generation: 1, profile: "python-base" },
      lease: { id: "lease-session", state: "active", generation: 1, expires_at: "2026-08-25T10:00:00" },
      runtime_profile: {
        id: "python-base", runtime: "runsc", isolation: "runsc 隔离",
        python_version: "3.11", kernel_version: "6.29.5", pytorch_version: "2.7.1", pytorch_device: "CPU",
      },
    });
    stream.getSandboxUsage.mockResolvedValueOnce({ cpu_percent: 37.5, memory_percent: 12.25, sampled_at: "2026-08-28T00:00:00Z" });
    stream.executeSandbox.mockResolvedValueOnce({ status: "completed", stdout: "ok\n", stderr: "", execution_metrics: { duration_ms: 48, output_bytes: 12 } });
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "打开代码沙箱工具" })); });
    await waitFor(() => expect(stream.ensureSandboxLease).toHaveBeenCalledTimes(1));

    const editor = screen.getByRole("region", { name: "代码工作台" });
    const usage = editor.querySelector('[aria-label="当前沙箱资源使用率"]');
    await waitFor(() => expect(stream.getSandboxUsage).toHaveBeenCalledWith("ticket-1"));
    expect(usage).not.toBeNull();
    expect(usage).toHaveTextContent("CPU");
    expect(usage).toHaveTextContent("37.5%");
    expect(usage).toHaveTextContent("内存");
    expect(usage).toHaveTextContent("12.3%");
    expect(usage).not.toHaveTextContent("vCPU");
    expect(usage).not.toHaveTextContent("MiB");
    expect(usage!.closest(".sandbox-environment-bar")).not.toBeNull();
    expect(usage!.closest(".sandbox-workbench-titlebar")).toBeNull();
    expect(editor).toHaveTextContent("PyTorch 2.7.1 CPU");

    fireEvent.click(screen.getByRole("button", { name: "运行代码" }));
    await waitFor(() => expect(editor).toHaveTextContent("48 ms"));
    expect(editor).toHaveTextContent("12 B");
  });

  it("runs code from the sandbox workbench and renders stdout", async () => {
    stream.executeSandbox.mockClear();
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "打开代码沙箱工具" })); });
    fireEvent.change(screen.getByRole("textbox", { name: "沙箱代码" }), { target: { value: "x = 1\nx + 1" } });
    fireEvent.click(screen.getByRole("button", { name: "运行代码" }));
    await waitFor(() => expect(stream.executeSandbox).toHaveBeenCalledWith("x = 1\nx + 1", null));
    await waitFor(() => expect(screen.getByRole("region", { name: "运行输出" })).toHaveTextContent("2"));
  });

  it("opens the sandbox as a normally sized light editor with concise theme labels", async () => {
    window.localStorage.removeItem("nova.sandbox.editor-theme");
    render(<App />);

    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "打开代码沙箱工具" })); });

    const editor = screen.getByRole("region", { name: "代码工作台" });
    expect(editor).toHaveAttribute("data-editor-theme", "light");
    expect(screen.getByRole("list", { name: "代码行号" })).toHaveTextContent("1");
    expect(screen.getByRole("separator", { name: "调整输出面板高度" })).toBeVisible();
    expect(screen.getByRole("button", { name: "浅色" })).toBeVisible();
    expect(screen.getByRole("button", { name: "深色" })).toBeVisible();
    expect(document.querySelector(".app-shell")).not.toHaveClass("tool-dock-expanded");
    expect(screen.getByRole("button", { name: "展开工具面板" })).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "深色" }));
    expect(editor).toHaveAttribute("data-editor-theme", "dark");
  });

  it("retains the editor theme after the sandbox page is replaced", async () => {
    window.localStorage.removeItem("nova.sandbox.editor-theme");
    const first = render(<App />);

    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "打开代码沙箱工具" })); });
    fireEvent.click(screen.getByRole("button", { name: "深色" }));
    expect(screen.getByRole("region", { name: "代码工作台" })).toHaveAttribute("data-editor-theme", "dark");
    first.unmount();

    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "打开代码沙箱工具" })); });
    expect(screen.getByRole("region", { name: "代码工作台" })).toHaveAttribute("data-editor-theme", "dark");
  });

  it("supports editor-only font zoom, syntax tokens, reset and keyboard shortcuts", async () => {
    stream.executeSandbox.mockClear();
    render(<App />);

    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "打开代码沙箱工具" })); });
    const editor = screen.getByRole("region", { name: "代码工作台" });
    const input = screen.getByRole("textbox", { name: "沙箱代码" }) as HTMLTextAreaElement;

    fireEvent.change(input, { target: { value: "def hello(name):\n    return f'Hi {name}'" } });
    expect(editor.querySelector(".sandbox-syntax-keyword")).toHaveTextContent("def");
    fireEvent.click(screen.getByRole("button", { name: "放大代码字体" }));
    expect(editor.style.getPropertyValue("--sandbox-editor-font-size")).toBe("16px");

    input.setSelectionRange(0, input.value.length);
    fireEvent.keyDown(input, { key: "/", ctrlKey: true });
    expect(input).toHaveValue("# def hello(name):\n    # return f'Hi {name}'");
    fireEvent.keyDown(input, { key: "Enter", ctrlKey: true });
    await waitFor(() => expect(stream.executeSandbox).toHaveBeenCalledWith("# def hello(name):\n    # return f'Hi {name}'", null));

    fireEvent.click(screen.getByRole("button", { name: "清空代码" }));
    expect(input).toHaveValue("");
  });

  it("routes download through a destination picker", async () => {
    const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
    render(<App />);

    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "打开代码沙箱工具" })); });
    fireEvent.change(screen.getByRole("textbox", { name: "沙箱代码" }), { target: { value: "print('download')" } });
    fireEvent.click(screen.getByRole("button", { name: "下载代码" }));

    expect(screen.getByRole("dialog",{name:"保存到…"})).toBeInTheDocument();
    expect(anchorClick).not.toHaveBeenCalled();
    anchorClick.mockRestore();
  });

  it("copies the editor source and sends it to the main agent for explanation", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    render(<App />);

    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "打开代码沙箱工具" })); });
    fireEvent.change(screen.getByRole("textbox", { name: "沙箱代码" }), { target: { value: "total = sum(range(5))" } });
    fireEvent.click(screen.getByRole("button", { name: "复制代码" }));
    expect(writeText).toHaveBeenCalledWith("total = sum(range(5))");

    fireEvent.click(screen.getByRole("button", { name: "解释此代码" }));
    await waitFor(() => expect(stream.lastMessage()).toBe("请解释以下 Python 代码：\n\n```python\ntotal = sum(range(5))\n```"));
  });

  it("opens the tool picker from the plus trigger and closes it with the dock", async () => {
    render(<App />);

    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));
    fireEvent.click(screen.getByRole("button", { name: "打开文件工具" }));
    fireEvent.click(screen.getByRole("button", { name: "显示工具列表" }));

    const menu = screen.getByRole("menu", { name: "工具列表" });
    expect(menu).toBeVisible();
    expect(document.querySelector(".tool-dock-tab-strip")).toBeInTheDocument();
    expect(menu.closest(".tool-dock-tab-strip")).toBeNull();
    expect(screen.queryByRole("menuitem", { name: "打开浏览器工具" })).not.toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "打开终端工具" })).not.toBeInTheDocument();
    expect(menu.querySelectorAll("kbd")).toHaveLength(0);
    expect(menu.querySelectorAll('[data-testid="tool-dock-decoration"]')).toHaveLength(5);
    expect([...menu.querySelectorAll<HTMLElement>('[data-testid="tool-dock-decoration"]')].every((mark) => mark.textContent === "·")).toBe(true);
    expect(menu).not.toHaveTextContent("Ctrl+Alt+F");
    expect(screen.getByRole("menuitem", { name: "打开白板工具" })).toBeVisible();
    expect(screen.getByRole("tab", { name: "文件" })).toBeVisible();
    expect(screen.getByRole("button", { name: "显示工具列表" }).parentElement).toContainElement(menu);

    fireEvent.click(screen.getByRole("menuitem", { name: "打开白板工具" }));
    expect(await screen.findByRole("tab", { name: "白板" })).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "关闭工具侧栏" }));
    expect(screen.queryByRole("menu", { name: "工具列表" })).not.toBeInTheDocument();
  });

  it("closes the tool picker when clicking outside the tab row", async () => {
    render(<App />);

    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));
    fireEvent.click(screen.getByRole("button", { name: "打开文件工具" }));
    fireEvent.click(screen.getByRole("button", { name: "显示工具列表" }));
    expect(screen.getByRole("menu", { name: "工具列表" })).toBeVisible();

    fireEvent.pointerDown(document.body);

    expect(screen.queryByRole("menu", { name: "工具列表" })).not.toBeInTheDocument();
  });

  it("lets the output panel reach the editor boundary in both directions", async () => {
    render(<App />);

    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "打开代码沙箱工具" })); });

    const workbench = screen.getByRole("region", { name: "代码工作台" });
    const titlebar = workbench.querySelector(".sandbox-workbench-titlebar") as HTMLElement;
    const environmentBar = workbench.querySelector(".sandbox-environment-bar") as HTMLElement;
    const statusbar = workbench.querySelector(".sandbox-editor-statusbar") as HTMLElement;
    const outputResizer = screen.getByRole("separator", { name: "调整输出面板高度" });
    const outputHeader = workbench.querySelector(".sandbox-output-panel > header") as HTMLElement;
    vi.spyOn(workbench, "getBoundingClientRect").mockReturnValue({ width: 640, height: 600, top: 0, right: 640, bottom: 600, left: 0, x: 0, y: 0, toJSON: () => ({}) });
    for (const [element, height] of [[titlebar, 50], [environmentBar, 36], [statusbar, 27], [outputResizer, 9], [outputHeader, 46]] as const) {
      vi.spyOn(element, "getBoundingClientRect").mockReturnValue({ width: 640, height, top: 0, right: 640, bottom: height, left: 0, x: 0, y: 0, toJSON: () => ({}) });
    }

    fireEvent.pointerDown(outputResizer, { clientY: 300 });
    fireEvent.pointerMove(window, { clientY: -500 });
    fireEvent.pointerUp(window);
    expect(outputResizer).toHaveAttribute("aria-valuemax", "478");
    expect(outputResizer).toHaveAttribute("aria-valuenow", "478");

    fireEvent.pointerDown(outputResizer, { clientY: 300 });
    fireEvent.pointerMove(window, { clientY: 1_000 });
    fireEvent.pointerUp(window);
    expect(outputResizer).toHaveAttribute("aria-valuemin", "0");
    expect(outputResizer).toHaveAttribute("aria-valuenow", "0");
    expect(workbench.querySelector(".sandbox-output-panel")).toHaveStyle({ height: "0px" });
  });

  it("exposes a wide draggable dock separator and a full workbench mode", async () => {
    render(<App />);

    fireEvent.click(await screen.findByRole("button", { name: "打开工具侧栏" }));
    fireEvent.click(screen.getByRole("button", { name: "打开文件工具" }));

    const separator = screen.getByRole("separator", { name: "调整工具侧栏宽度" });
    expect(separator).toHaveAttribute("aria-valuenow", "420");
    const maxWidth = Number(separator.getAttribute("aria-valuemax"));
    expect(maxWidth).toBe(window.innerWidth - 320);
    fireEvent.pointerDown(separator, { clientX: 480 });
    fireEvent.pointerMove(window, { clientX: 180, buttons: 1 });
    fireEvent.pointerUp(window);
    expect(Number(separator.getAttribute("aria-valuenow"))).toBe(maxWidth);

    fireEvent.click(screen.getByRole("button", { name: "展开工具面板" }));
    expect(document.querySelector(".app-shell")).toHaveClass("tool-dock-expanded");
    expect(screen.getByRole("button", { name: "还原工具面板" })).toBeVisible();
  });

  it("shows a teaching configuration error returned by the Gateway", async () => {
    stream.sent.mockClear();
    render(<App />);
    const input = await screen.findByRole("textbox", { name: "学习问题" });
    fireEvent.change(input, { target: { value: "开始练习" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => expect(stream.sent).toHaveBeenCalledOnce());

    act(() => stream.emit({ ...event("command.error", { code: "teaching_configuration_error", message: "该主题尚未配置练习蓝图。" }), request_id: stream.lastRequestId() }));

    expect(await screen.findByRole("alert")).toHaveTextContent("该主题尚未配置练习蓝图。");
  });

  it("keeps the chat page mounted through real tool, worker and text stream events", async () => {
    render(<App />);
    expect(await screen.findByRole("button", { name: "学习设置" })).toBeVisible();
    const input = await screen.findByRole("textbox", { name: "学习问题" });
    fireEvent.change(input, { target: { value: "解释 Attention" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => expect(screen.getAllByText("解释 Attention").some((node) => node.classList.contains("user-message"))).toBe(true));

    act(() => {
      stream.emit(event("command.ack", { accepted: true }));
      stream.emit(event("chat.started"));
      stream.emit(event("tool.started", { name: "search" }, "2026-07-19T00:00:01Z"));
      stream.emit(event("tool.progress", { name: "search", detail: "query" }, "2026-07-19T00:00:02Z"));
      stream.emit(event("worker.progress", { status: "running" }));
      stream.emit(event("chat.delta", { delta: "Attention 会计算相关性。" }));
      stream.emit(event("tool.completed", { name: "search" }, "2026-07-19T00:00:03Z"));
      stream.emit(event("worker.completed", { status: "completed" }));
      stream.emit(event("chat.completed", { content: "Attention 会计算相关性。" }, "2026-07-19T00:00:05Z"));
    });

    expect((await screen.findAllByText("Attention 会计算相关性。")).length).toBeGreaterThan(0);
    const activityTrigger = screen.getByRole("button", { name: /已处理 5s/ });
    expect(activityTrigger).toBeVisible();
    fireEvent.click(activityTrigger);
    expect(await screen.findByText("工具调用完成")).toBeVisible();
    expect(screen.getByText("search")).toBeVisible();
    expect(screen.queryByText("页面未能正常显示")).not.toBeInTheDocument();
  });

  it("renders each text delta before the terminal event arrives", async () => {
    render(<App />);
    const input = await screen.findByRole("textbox", { name: "学习问题" });
    fireEvent.change(input, { target: { value: "逐段输出" } });
    fireEvent.click(screen.getByRole("button", { name: "发送" }));
    await waitFor(() => expect(screen.getAllByText("逐段输出").some((node) => node.classList.contains("user-message"))).toBe(true));

    act(() => {
      stream.emit(event("command.ack", { accepted: true }));
      stream.emit(event("chat.started"));
      stream.emit(event("chat.delta", { delta: "第一段" }));
    });
    expect(await screen.findByText("第一段")).toBeVisible();
    expect(screen.queryByText("第二段")).not.toBeInTheDocument();

    await act(async () => {
      await new Promise((resolve) => window.setTimeout(resolve, 40));
    });
    act(() => stream.emit(event("chat.delta", { delta: "第二段" })));
    expect(await screen.findByText("第一段第二段")).toBeVisible();
    expect(screen.queryByText("已复制")).not.toBeInTheDocument();

    act(() => stream.emit(event("chat.completed", { content: "第一段第二段" })));
    expect(await screen.findByText("第一段第二段")).toBeVisible();
  });
});
