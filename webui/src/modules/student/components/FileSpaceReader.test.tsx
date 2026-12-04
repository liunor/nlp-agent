import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { vi, it, expect } from "vitest";
import { api } from "@/platform/http/api";
import { FileSpaceReader } from "./FileSpaceReader";

vi.mock("@/platform/http/api", () => ({ api: { readFileContent: vi.fn() } }));

it("reads document blocks with locations and continues with the same version", async () => {
  vi.mocked(api.readFileContent).mockResolvedValueOnce({
    content: "标题", blocks: [{ kind: "paragraph", number: 1, text: "标题", truncated: false, needs_ocr: false }],
    sha256: "abc", unit: "block", offset: 0, next_offset: 1, truncated: true, warnings: [],
  }).mockResolvedValueOnce({
    content: "结论", blocks: [{ kind: "paragraph", number: 2, text: "结论", truncated: false, needs_ocr: false }],
    sha256: "abc", unit: "block", offset: 1, next_offset: null, truncated: false, warnings: [],
  });
  render(<FileSpaceReader fileId="f" name="报告.txt" workspaceId="w" />);
  expect(await screen.findByText("标题")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "继续读取" }));
  expect(await screen.findByText("结论")).toBeInTheDocument();
  await waitFor(() => expect(api.readFileContent).toHaveBeenLastCalledWith("f", "w", 1, "abc", 0));
});

it.each(["报告.docx", "成绩.xlsx"])("opens %s as an Office preview instead of extracted text", async (name) => {
  vi.mocked(api.readFileContent).mockClear();
  render(<FileSpaceReader fileId="office" name={name} workspaceId="w" />);
  expect(screen.getByRole("region", { name: `文档预览 ${name}` })).toBeInTheDocument();
  expect(api.readFileContent).not.toHaveBeenCalled();
  expect(screen.queryByRole("button", { name: "读取文档文字" })).not.toBeInTheDocument();
});

it.each(["照片.jpg", "截图.png"])("provides image zoom controls for %s", (name) => {
  render(<FileSpaceReader fileId="picture" name={name} workspaceId="w" />);
  expect(screen.getByRole("img", { name })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "放大图片" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "缩小图片" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "重置图片" })).toBeInTheDocument();
});

it("shows a failed image preview with download and retry actions", () => {
  const { rerender } = render(<FileSpaceReader fileId="image-1" name="图片.png" workspaceId="w" />);
  fireEvent.error(screen.getByRole("img", { name: "图片.png" }));
  expect(screen.getByRole("alert")).toHaveTextContent("图片预览失败");
  expect(screen.queryByRole("img", { name: "图片.png" })).not.toBeInTheDocument();
  expect(screen.getByRole("link", { name: "下载" })).toHaveAttribute("href", "/api/v1/storage/files/image-1/download?workspace_id=w");

  fireEvent.click(screen.getByRole("button", { name: "重试预览" }));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  const image = screen.getByRole("img", { name: "图片.png" });
  expect(image).toHaveAttribute("src", "/api/v1/storage/files/image-1/view?workspace_id=w");
  fireEvent.error(image);
  rerender(<FileSpaceReader fileId="image-2" name="另一张.jpg" workspaceId="w" />);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.getByRole("img", { name: "另一张.jpg" })).toBeInTheDocument();
});

it("keeps standalone PDF text toggle in the header and fills available height without a 65vh cap", async () => {
  vi.mocked(api.readFileContent).mockReset();
  vi.mocked(api.readFileContent).mockResolvedValue({
    content: "第一页正文",
    blocks: [{ kind: "page", number: 1, text: "第一页正文", truncated: false, needs_ocr: false }],
    sha256: "pdf-sha",
    unit: "page",
    offset: 0,
    next_offset: null,
    truncated: false,
    warnings: [],
  });

  render(<FileSpaceReader fileId="pdf-1" name="P02-1040.pdf" workspaceId="w" />);

  const frame = screen.getByTitle("预览 P02-1040.pdf");
  expect(frame).toHaveClass("file-pdf-frame");
  expect(frame).not.toHaveStyle({ height: "65vh" });

  const header = screen.getByRole("region", { name: "阅读 P02-1040.pdf" }).querySelector("header")!;
  const toggleBtn = header.querySelector("button");
  expect(toggleBtn).toHaveTextContent("读取页面文字");
  expect(api.readFileContent).not.toHaveBeenCalled();

  fireEvent.click(toggleBtn!);
  expect(await screen.findByText("第一页正文")).toBeInTheDocument();
  expect(toggleBtn).toHaveTextContent("查看原始页面");

  fireEvent.click(toggleBtn!);
  expect(screen.getByTitle("预览 P02-1040.pdf")).toBeInTheDocument();
});

it("supports external toolbar-controlled PDF text mode without rendering a bottom toggle", async () => {
  vi.mocked(api.readFileContent).mockReset();
  vi.mocked(api.readFileContent).mockResolvedValue({
    content: "第二页正文",
    blocks: [{ kind: "page", number: 2, text: "第二页正文", truncated: false, needs_ocr: false }],
    sha256: "pdf-sha-2",
    unit: "page",
    offset: 0,
    next_offset: null,
    truncated: false,
    warnings: [],
  });

  const { rerender } = render(
    <FileSpaceReader fileId="pdf-2" name="slides.pdf" workspaceId="w" showText={false} hideModeToggle />,
  );

  expect(screen.getByTitle("预览 slides.pdf")).toHaveClass("file-pdf-frame");
  expect(screen.queryByRole("button", { name: /读取页面文字|页面文字/ })).not.toBeInTheDocument();

  rerender(<FileSpaceReader fileId="pdf-2" name="slides.pdf" workspaceId="w" showText hideModeToggle />);
  expect(await screen.findByText("第二页正文")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "查看原始页面" })).not.toBeInTheDocument();

  rerender(<FileSpaceReader fileId="pdf-2" name="slides.pdf" workspaceId="w" showText={false} hideModeToggle />);
  expect(screen.getByTitle("预览 slides.pdf")).toBeInTheDocument();
  expect(api.readFileContent).toHaveBeenCalledTimes(1);
});
