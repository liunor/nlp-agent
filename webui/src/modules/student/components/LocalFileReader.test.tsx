import { expect, it, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { LocalFileReader } from "./LocalFileReader";

it.each(["local.docx", "local.xlsx"])("opens %s with the Office viewer", (name) => {
  const file = new File(["not-a-real-archive"], name);
  render(<LocalFileReader file={file} onClose={vi.fn()} />);
  expect(screen.getByRole("region", { name: `文档预览 ${name}` })).toBeInTheDocument();
  expect(screen.getByRole("status")).toHaveTextContent("正在加载");
});

it("keeps a local PDF offline until the user explicitly requests upload", () => {
  Object.defineProperty(URL, "createObjectURL", { configurable: true, value: vi.fn(() => "about:blank#pdf") });
  Object.defineProperty(URL, "revokeObjectURL", { configurable: true, value: vi.fn() });
  const listener = vi.fn();
  window.addEventListener("file-space:attach-local", listener);
  const file = new File(["%PDF-"], "local.pdf");
  const view = render(<LocalFileReader file={file} onClose={vi.fn()} />);
  expect(listener).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "上传并提问" }));
  expect(listener).toHaveBeenCalledTimes(1);
  view.unmount();
  expect(URL.revokeObjectURL).toHaveBeenCalledWith("about:blank#pdf");
  window.removeEventListener("file-space:attach-local", listener);
});
