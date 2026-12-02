import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { zipSync, strToU8 } from "fflate";
import { OfficeFilePreview } from "./VisualFilePreview";

const { preview, destroy, init } = vi.hoisted(() => {
  const preview = vi.fn().mockResolvedValue(undefined);
  const destroy = vi.fn();
  return { preview, destroy, init: vi.fn(() => ({ preview, destroy })) };
});
vi.mock("./excel-frame", () => ({ mountExcelFrame: (host: HTMLElement, bytes: ArrayBuffer) => { const viewer=init(); void host; return {ready:viewer.preview(bytes),dispose:viewer.destroy}; } }));

afterEach(() => { vi.unstubAllGlobals(); vi.clearAllMocks(); });

it("loads the authenticated original workbook and releases the viewer on close", async () => {
  const bytes = zipSync({ "xl/workbook.xml": strToU8("<workbook/>") }).buffer;
  const fetchFile = vi.fn().mockResolvedValue({ ok: true, headers: new Headers(), arrayBuffer: async () => bytes });
  vi.stubGlobal("fetch", fetchFile);
  const view = render(<OfficeFilePreview source="/original.xlsx" name="成绩.xlsx" kind="xlsx" />);
  await waitFor(() => expect(preview).toHaveBeenCalledWith(bytes));
  expect(fetchFile).toHaveBeenCalledWith("/original.xlsx", expect.objectContaining({ credentials: "include", signal: expect.any(AbortSignal) }));
  view.unmount();
  expect(destroy).toHaveBeenCalledTimes(1);
  expect(fetchFile.mock.calls[0][1].signal.aborted).toBe(true);
});

it("shows download-fetch errors and retries the original file", async () => {
  vi.stubGlobal("fetch", vi.fn()
    .mockResolvedValueOnce({ ok: false, status: 403 })
    .mockResolvedValueOnce({ ok: true, headers: new Headers(), arrayBuffer: async () => zipSync({ "xl/workbook.xml": strToU8("<workbook/>") }).buffer }));
  render(<OfficeFilePreview source="/original.xlsx" name="成绩.xlsx" kind="xlsx" />);
  expect(await screen.findByRole("alert")).toHaveTextContent("HTTP 403");
  fireEvent.click(screen.getByRole("button", { name: "重试预览" }));
  await waitFor(() => expect(preview).toHaveBeenCalledTimes(1));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("ignores a completed read after closing the document", async () => {
  let finish!: (bytes: ArrayBuffer) => void;
  const pending = new Promise<ArrayBuffer>(resolve => { finish = resolve; });
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: true, headers: new Headers(), arrayBuffer: () => pending }));
  const view = render(<OfficeFilePreview source="/original.xlsx" name="成绩.xlsx" kind="xlsx" />);
  view.unmount();
  await act(async () => { finish(new ArrayBuffer(1)); await pending; });
  expect(init).not.toHaveBeenCalled();
});

it("rejects oversized local workbooks before reading or initializing the viewer", async () => {
  const file = new File(["xlsx"], "huge.xlsx");
  Object.defineProperty(file, "size", { value: 26 * 1024 * 1024 });
  const read = vi.spyOn(file, "arrayBuffer");
  render(<OfficeFilePreview source={file} name={file.name} kind="xlsx" />);
  expect(await screen.findByRole("alert")).toHaveTextContent("超过 25 MB");
  expect(read).not.toHaveBeenCalled();
  expect(init).not.toHaveBeenCalled();
});

it.each(["docx", "xlsx"] as const)("rejects oversized expanded %s XML before rendering", async kind => {
  const path = kind === "docx" ? "word/document.xml" : "xl/worksheets/sheet1.xml";
  const bytes = zipSync({ [path]: new Uint8Array(9 * 1024 * 1024) });
  render(<OfficeFilePreview source={new File([bytes], `large.${kind}`)} name={`large.${kind}`} kind={kind} />);
  expect(await screen.findByRole("alert")).toHaveTextContent("解压");
  expect(init).not.toHaveBeenCalled();
});
it.each(["entries", "total"])("rejects archives exceeding the %s budget before initializing Excel", async limit => {
  const files: Record<string, Uint8Array> = {};
  const count = limit === "entries" ? 2001 : 9;
  for (let i = 0; i < count; i++) files[`item-${i}.bin`] = new Uint8Array(0);
  const bytes = zipSync(files);
  if (limit === "total") {
    const directory = new DataView(bytes.buffer);
    for (let i = 0; i <= bytes.length - 46; i++) {
      if (directory.getUint32(i, true) === 0x02014b50) directory.setUint32(i + 24, 8 * 1024 * 1024, true);
    }
  }
  render(<OfficeFilePreview source={new File([bytes], "large.xlsx")} name="large.xlsx" kind="xlsx" />);
  expect(await screen.findByRole("alert")).toHaveTextContent("解压");
  expect(init).not.toHaveBeenCalled();
});
