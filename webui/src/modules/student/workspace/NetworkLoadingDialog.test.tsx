import { act, fireEvent, render, screen } from "@testing-library/react";

import { NetworkLoadingDialog } from "./NetworkLoadingDialog";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("shows the loading dialog and closes after a successful health check", async () => {
  vi.useFakeTimers();
  const check = vi.fn().mockResolvedValue({ ok: true });
  vi.stubGlobal("fetch", check);
  const close = vi.fn();
  render(<NetworkLoadingDialog onClose={close} />);

  expect(screen.getByRole("dialog", { name: "网络正在加载…" })).toBeInTheDocument();
  expect(check).toHaveBeenCalledExactlyOnceWith("/health/ready", expect.objectContaining({ cache: "no-store" }));
  expect(close).not.toHaveBeenCalled();
  await act(async () => { await vi.advanceTimersByTimeAsync(800); });
  expect(close).toHaveBeenCalledTimes(1);
});

it("stops spinning on timeout and allows a fresh check", async () => {
  vi.useFakeTimers();
  const check = vi.fn()
    .mockImplementationOnce(() => new Promise(() => {}))
    .mockResolvedValueOnce({ ok: true });
  vi.stubGlobal("fetch", check);
  const close = vi.fn();
  render(<NetworkLoadingDialog onClose={close} />);

  await act(async () => { await vi.advanceTimersByTimeAsync(8_000); });
  expect(check.mock.calls[0][1].signal.aborted).toBe(true);
  expect(screen.getByRole("dialog", { name: "暂时无法连接" })).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "重新检测" }));
  expect(screen.getByRole("dialog", { name: "网络正在加载…" })).toBeInTheDocument();
  await act(async () => { await vi.advanceTimersByTimeAsync(800); });
  expect(check).toHaveBeenCalledTimes(2);
  expect(close).toHaveBeenCalledTimes(1);
});
