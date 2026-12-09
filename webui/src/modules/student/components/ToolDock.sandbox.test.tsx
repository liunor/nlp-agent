import { act, fireEvent, render, screen } from "@testing-library/react";
import { ToolDock } from "./ToolDock";

const mocks = vi.hoisted(() => ({ mode: vi.fn(), submit: vi.fn(), task: vi.fn(), cancel: vi.fn(), lease: vi.fn(), usage: vi.fn(), execute: vi.fn(), restart: vi.fn() }));
vi.mock("@/platform/http/api", () => ({ api: { classroomMode: mocks.mode, submitClassroomTask: mocks.submit, getClassroomTask: mocks.task, cancelClassroomTask: mocks.cancel, ensureSandboxLease: mocks.lease, getSandboxUsage: mocks.usage, executeSandbox: mocks.execute, restartSandbox: mocks.restart } }));
vi.mock("./FilesPanel", () => ({ FilesPanel: () => null }));
vi.mock("./SandboxArtifactFrame", () => ({ SandboxArtifactFrame: () => null }));

const ready = { runtime_available: true, runtime: { kind: "inmemory", ticket: null } };
const warming = { runtime_available: false, runtime: null, pool_status: "warming" };

it("shows stdout and a readable traceback together without terminal escape codes", async () => {
  mocks.lease.mockResolvedValue(ready);
  mocks.execute.mockResolvedValue({ status: "failed", stdout: "中文输出 😀", stderr: "\u001b[31mValueError: 中文错误\u001b[0m" });
  showSandbox();
  await act(async () => {});
  fireEvent.change(screen.getByRole("textbox", { name: "沙箱代码" }), { target: { value: "print('中文输出 😀'); raise ValueError('中文错误')" } });
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  await act(async () => {});
  const output = screen.getByText((_, element) => element?.tagName === "PRE" && Boolean(element.textContent?.includes("ValueError: 中文错误")));
  expect(output.textContent).toBe("中文输出 😀\nValueError: 中文错误");
});

function showSandbox() {
  return render(<ToolDock open expanded={false} openTools={["sandbox"]} activeTool="sandbox" toolMenuOpen={false}
    onToolMenuOpenChange={vi.fn()} onOpenTool={vi.fn()} onReorderTools={vi.fn()} onCloseTool={vi.fn()}
    onActiveToolChange={vi.fn()} onExplainCode={vi.fn()} learningPanel={null} knowledgeBookPanel={null}
    whiteboardPanel={null} filesUserId={null} filesWorkspaceId="default" />);
}

beforeEach(() => {
  vi.useFakeTimers();
  sessionStorage.clear();
  mocks.mode.mockReset().mockResolvedValue({ enabled: false });
  mocks.submit.mockReset();
  mocks.task.mockReset();
  mocks.cancel.mockReset();
  mocks.lease.mockReset();
  mocks.usage.mockReset();
  mocks.execute.mockReset().mockResolvedValue({ stdout: "", stderr: "" });
  mocks.restart.mockReset();
});
afterEach(() => { vi.useRealTimers(); });

it("claims only on run and submits the clicked source exactly once", async () => {
  let finish!: (value: typeof ready) => void;
  mocks.lease.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
  showSandbox();
  const editor = screen.getByRole("textbox", { name: "沙箱代码" });
  fireEvent.change(editor, { target: { value: "print(1)" } });
  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(mocks.lease).not.toHaveBeenCalled();
  expect(mocks.usage).not.toHaveBeenCalled();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  fireEvent.keyDown(editor, { ctrlKey: true, key: "Enter" });
  fireEvent.change(editor, { target: { value: "print(2)" } });
  await act(async () => { finish(ready); });
  expect(mocks.lease).toHaveBeenCalledTimes(1);
  expect(mocks.execute).toHaveBeenCalledExactlyOnceWith("print(1)", null);
});

it("drops the pending submission when the workspace changes", async () => {
  let finish!: (value: typeof ready) => void;
  mocks.lease.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
  const panel = showSandbox();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  panel.rerender(<ToolDock open expanded={false} openTools={["sandbox"]} activeTool="sandbox" toolMenuOpen={false}
    onToolMenuOpenChange={vi.fn()} onOpenTool={vi.fn()} onReorderTools={vi.fn()} onCloseTool={vi.fn()}
    onActiveToolChange={vi.fn()} onExplainCode={vi.fn()} learningPanel={null} knowledgeBookPanel={null}
    whiteboardPanel={null} filesUserId={null} filesWorkspaceId="another" />);
  await act(async () => { finish(ready); });
  expect(mocks.execute).not.toHaveBeenCalled();
  expect(mocks.lease).toHaveBeenCalledTimes(1);
});

it("streams classroom output, resumes after reopening, and explicitly cancels the task", async () => {
  mocks.mode.mockResolvedValue({ enabled: true });
  mocks.submit.mockResolvedValue({ task_id: "task-a", status: "queued" });
  const event = { event_id: "1-0", type: "execution.output", payload: { text: "first output" } };
  mocks.task.mockResolvedValue({ status: "running", events: [event] });
  const panel = showSandbox();
  await act(async () => {});
  expect(mocks.lease).not.toHaveBeenCalled();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  expect(mocks.submit).toHaveBeenCalledTimes(1);
  expect(screen.getByText("first output")).toBeVisible();
  expect(screen.getByRole("button", { name: "运行代码" })).toBeDisabled();
  panel.unmount();
  expect(mocks.cancel).not.toHaveBeenCalled();
  showSandbox();
  await act(async () => {});
  expect(screen.getByText("first output")).toBeVisible();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "取消任务" })); });
  expect(mocks.cancel).toHaveBeenCalledWith("task-a");
  mocks.task.mockResolvedValue({ status: "cancelled", events: [] });
  await act(async () => { await vi.advanceTimersByTimeAsync(450); });
  expect(screen.getByText("已取消")).toBeVisible();
  expect(mocks.task).toHaveBeenLastCalledWith("task-a", "1-0");
  expect(mocks.lease).not.toHaveBeenCalled();
});

it.each([400, 401, 403, 404])("stops automatically retrying terminal HTTP %i", async (status) => {
  mocks.lease.mockRejectedValue(Object.assign(new Error("rejected"), { status }));
  showSandbox();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(mocks.lease).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("button", { name: "重试连接" })).toBeVisible();
  expect(screen.getByRole("button", { name: "运行代码" })).toBeDisabled();
});

it("lets an explicit retry recover without clearing the editor", async () => {
  mocks.lease.mockRejectedValueOnce(Object.assign(new Error("forbidden"), { status: 403 })).mockResolvedValue(ready);
  showSandbox();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  await act(async () => {});
  fireEvent.change(screen.getByRole("textbox", { name: "沙箱代码" }), { target: { value: "my_variable = 42" } });
  fireEvent.click(screen.getByRole("button", { name: "重试连接" }));
  await act(async () => {});
  expect(mocks.lease).toHaveBeenCalledTimes(2);
  expect(screen.getByRole("textbox", { name: "沙箱代码" })).toHaveValue("my_variable = 42");
  expect(screen.getByRole("button", { name: "运行代码" })).toBeEnabled();
});

it("bounds waiting for an unavailable pool instead of polling forever", async () => {
  mocks.lease.mockResolvedValue(warming);
  showSandbox();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  await act(async () => { await vi.advanceTimersByTimeAsync(61_000); });
  const count = mocks.lease.mock.calls.length;
  expect(screen.getByRole("status")).toHaveTextContent("已停止自动等待");
  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(mocks.lease).toHaveBeenCalledTimes(count);
  expect(screen.getByRole("button", { name: "运行代码" })).toBeDisabled();
});

it("waits for a free slot and enables execution once the next claim succeeds", async () => {
  mocks.lease.mockResolvedValueOnce({
    ...warming, pool_status: "busy", pool_reason: "sandbox_pool_runtime_limit",
  }).mockResolvedValue(ready);
  showSandbox();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  await act(async () => { await vi.advanceTimersByTimeAsync(1_500); });
  expect(screen.getByRole("status")).toHaveTextContent("沙箱名额已满");
  expect(mocks.lease).toHaveBeenCalledTimes(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(1_501); });
  expect(screen.getByRole("button", { name: "运行代码" })).toBeEnabled();
});

it("stops retrying a failed file mount and explains what failed", async () => {
  mocks.lease.mockResolvedValue({
    ...warming, pool_status: "startup_failed", pool_reason: "sandbox_files_mount_failed",
  });
  showSandbox();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
  expect(mocks.lease).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("status")).toHaveTextContent("无法连接文件空间");
  expect(screen.getByRole("button", { name: "重试连接" })).toBeVisible();
});

it("releases a finished environment without reclaiming it until the user reconnects", async () => {
  mocks.lease.mockResolvedValueOnce({ runtime_available: true, runtime: { ticket: "first-ticket" } })
    .mockResolvedValue({ runtime_available: true, runtime: { ticket: "second-ticket" } });
  mocks.usage.mockResolvedValue({});
  mocks.restart.mockResolvedValue({ status: "restarted" });
  showSandbox();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  await act(async () => {});
  fireEvent.change(screen.getByRole("textbox", { name: "沙箱代码" }), { target: { value: "print(42)" } });
  fireEvent.click(screen.getByRole("button", { name: "释放环境" }));
  fireEvent.click(screen.getByRole("button", { name: "取消" }));
  expect(mocks.restart).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "释放环境" }));
  fireEvent.click(screen.getByRole("button", { name: "确认释放" }));
  await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
  expect(mocks.restart).toHaveBeenCalledExactlyOnceWith("first-ticket");
  expect(mocks.lease).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("button", { name: "运行代码" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "重新连接" }));
  await act(async () => {});
  expect(mocks.lease).toHaveBeenCalledTimes(2);
  expect(screen.getByRole("textbox", { name: "沙箱代码" })).toHaveValue("print(42)");
  expect(screen.getByRole("button", { name: "运行代码" })).toBeEnabled();
});

it("backs off and stops repeated network failures", async () => {
  mocks.lease.mockRejectedValue(new TypeError("network unavailable"));
  showSandbox();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
  expect(mocks.lease).toHaveBeenCalledTimes(4);
  expect(screen.getByRole("status")).toHaveTextContent("已停止自动重试");
});

it("honors a rate-limit retry delay before trying again", async () => {
  mocks.lease.mockRejectedValueOnce(Object.assign(new Error("rate limited"), { status: 429, retryAfterSeconds: 5 })).mockResolvedValue(ready);
  showSandbox();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  await act(async () => { await vi.advanceTimersByTimeAsync(4_999); });
  expect(mocks.lease).toHaveBeenCalledTimes(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(mocks.lease).toHaveBeenCalledTimes(2);
  expect(screen.getByRole("button", { name: "运行代码" })).toBeEnabled();
});

it("cancels the pending pool retry when the sandbox is closed", async () => {
  mocks.lease.mockResolvedValue(warming);
  const panel = showSandbox();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  await act(async () => {});
  panel.unmount();
  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(mocks.lease).toHaveBeenCalledTimes(1);
});

it("also bounds an unanswered request and ignores its late response", async () => {
  let finish: (value: typeof warming) => void = () => {};
  mocks.lease.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
  showSandbox();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  await act(async () => { await vi.advanceTimersByTimeAsync(61_000); });
  expect(screen.getByRole("status")).toHaveTextContent("已停止自动等待");
  await act(async () => { finish(warming); });
  await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
  expect(mocks.lease).toHaveBeenCalledTimes(1);
});

it.each([401, 403])("stops resource polling on HTTP %i and lets the user reconnect", async (status) => {
  mocks.lease.mockResolvedValue({ runtime_available: true, runtime: { ticket: "test-ticket" } });
  mocks.usage.mockRejectedValue(Object.assign(new Error("expired"), { status }));
  showSandbox();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  await act(async () => {});
  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(mocks.usage).toHaveBeenCalledTimes(1);
  expect(mocks.lease).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("button", { name: "重试连接" })).toBeVisible();
});

it("also bounds resource polling network failures without disabling a ready kernel", async () => {
  mocks.lease.mockResolvedValue({ runtime_available: true, runtime: { ticket: "test-ticket" } });
  mocks.usage.mockRejectedValue(new TypeError("network"));
  showSandbox();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  await act(async () => {});
  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(mocks.usage).toHaveBeenCalledTimes(4);
  expect(screen.getByRole("button", { name: "运行代码" })).toBeEnabled();
});

it("uses renewed tickets after five minutes without creating an immediate poll loop", async () => {
  mocks.lease.mockResolvedValue({ runtime_available: true, runtime: { ticket: "original" } });
  mocks.usage.mockResolvedValue({ cpu_percent: 1, memory_percent: 2, ticket: "renewed" });
  mocks.execute.mockResolvedValue({ stdout: "state preserved" });
  showSandbox();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  await act(async () => {});
  expect(mocks.usage).toHaveBeenCalledTimes(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(2_000); });
  expect(mocks.usage).toHaveBeenCalledTimes(2);
  expect(mocks.usage).toHaveBeenLastCalledWith("renewed");
  await act(async () => { await vi.advanceTimersByTimeAsync(300_000); });
  expect(mocks.usage).toHaveBeenCalledTimes(152);
  expect(mocks.lease).toHaveBeenCalledTimes(1);
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  await act(async () => {});
  expect(mocks.execute).toHaveBeenCalledWith(expect.any(String), "renewed");
});

it("ignores late resource responses that carry a ticket from before execution", async () => {
  let finish: (value: { ticket: string }) => void = () => {};
  mocks.lease.mockResolvedValue({ runtime_available: true, runtime: { ticket: "original-nonce" } });
  mocks.usage.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }))
    .mockResolvedValue({ ticket: "after-execution", cpu_percent: 0, memory_percent: 0 });
  mocks.execute.mockResolvedValue({ stdout: "ok", ticket: "after-execution" });
  showSandbox();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  await act(async () => {});
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  await act(async () => {});
  await act(async () => { finish({ ticket: "stale-nonce" }); });
  await act(async () => { await vi.advanceTimersByTimeAsync(2_000); });
  expect(mocks.usage).toHaveBeenLastCalledWith("after-execution");
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "运行代码" })); });
  await act(async () => {});
  expect(mocks.execute).toHaveBeenLastCalledWith(expect.any(String), "after-execution");
});

it("displays file unread red badge across dock tab, picker, and tool home list", () => {
  const { rerender } = render(
    <ToolDock open expanded={false} openTools={["files"]} activeTool="files" toolMenuOpen
      onToolMenuOpenChange={vi.fn()} onOpenTool={vi.fn()} onReorderTools={vi.fn()} onCloseTool={vi.fn()}
      onActiveToolChange={vi.fn()} onExplainCode={vi.fn()} learningPanel={null} knowledgeBookPanel={null}
      whiteboardPanel={null} filesUserId={null} filesWorkspaceId="default" fileUnreadCount={5} />,
  );

  expect(screen.getByRole("tab", { name: /文件/ })).toHaveTextContent("5");
  expect(screen.getByRole("menuitem", { name: "打开文件工具" })).toHaveTextContent("5");

  rerender(
    <ToolDock open expanded={false} openTools={[]} activeTool={null} toolMenuOpen={false}
      onToolMenuOpenChange={vi.fn()} onOpenTool={vi.fn()} onReorderTools={vi.fn()} onCloseTool={vi.fn()}
      onActiveToolChange={vi.fn()} onExplainCode={vi.fn()} learningPanel={null} knowledgeBookPanel={null}
      whiteboardPanel={null} filesUserId={null} filesWorkspaceId="default" fileUnreadCount={5} />,
  );
  expect(screen.getByRole("button", { name: "打开文件工具" })).toHaveTextContent("5");
});
