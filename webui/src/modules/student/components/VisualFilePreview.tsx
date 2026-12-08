import { mountExcelFrame } from "./excel-frame";
import { unzipSync } from "fflate";
import { useEffect, useRef, useState } from "react";
import { Minus, Plus, RotateCcw } from "lucide-react";
import { TransformComponent, TransformWrapper } from "react-zoom-pan-pinch";

export function ImageFilePreview({ src, name }: { src: string; name: string }) {
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  if (failed) return <div className="files-panel-preview-body">
    <p role="alert">图片预览失败。请重试，或下载原件查看。</p>
    <button type="button" onClick={() => { setFailed(false); setAttempt(value => value + 1); }}>重试预览</button>
  </div>;
  return <div className="image-file-preview">
    <TransformWrapper key={`${src}:${attempt}`} minScale={0.25} maxScale={8} centerOnInit>
      {({ zoomIn, zoomOut, resetTransform }) => <>
        <div className="visual-preview-tools" role="group" aria-label="图片查看工具">
          <button type="button" aria-label="缩小图片" onClick={() => zoomOut()}><Minus size={15} /></button>
          <button type="button" aria-label="放大图片" onClick={() => zoomIn()}><Plus size={15} /></button>
          <button type="button" aria-label="重置图片" onClick={() => resetTransform()}><RotateCcw size={15} />复位</button>
          <span>滚轮缩放 · 拖动查看</span>
        </div>
        <TransformComponent wrapperClass="image-file-viewport" contentClass="image-file-content">
          <img src={src} alt={name} onError={() => setFailed(true)} draggable={false} />
        </TransformComponent>
      </>}
    </TransformWrapper>
  </div>;
}

const MAX_OFFICE_BYTES = 25 * 1024 * 1024;

// Read ZIP directory metadata only; rejected entries are never inflated here.
function validateOfficeArchive(bytes: ArrayBuffer) {
  let entries = 0;
  let expandedBytes = 0;
  unzipSync(new Uint8Array(bytes), { filter: entry => {
    entries++;
    expandedBytes += entry.originalSize;
    if (entries > 2000) throw new Error("文档解压项目超过 2000 个，请下载原件查看。");
    if (entry.originalSize > 25 * 1024 * 1024 || expandedBytes > 64 * 1024 * 1024 || (/\.xml$/i.test(entry.name) && entry.originalSize > 8 * 1024 * 1024)) {
      throw new Error("文档解压后内容过大，请下载原件查看。");
    }
    return false;
  } });
  if (entries === 0) throw new Error("文档不包含有效的 Office 内容。");
}

export function OfficeFilePreview({ source, name, kind }: { source: File | string; name: string; kind: "docx" | "xlsx" }) {
  const container = useRef<HTMLDivElement>(null);
  const [status, setStatus] = useState<"loading" | "ready" | "error">("loading");
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const host = container.current;
    if (!host) return;
    let active = true;
    let destroy: (() => void) | undefined;
    const controller = new AbortController();
    const mount = document.createElement("div");
    mount.className = "office-renderer-mount";
    host.replaceChildren(mount);
    const render = async () => {
      let bytes: ArrayBuffer;
      if (typeof source === "string") {
        const response = await fetch(source, { credentials: "include", signal: controller.signal });
        if (!response.ok) throw new Error(`无法读取原文件（HTTP ${response.status}）`);
        if (Number(response.headers.get("Content-Length")) > MAX_OFFICE_BYTES) throw new Error("文档超过 25 MB，请下载原件查看。");
        bytes = await response.arrayBuffer();
      } else {
        if (source.size > MAX_OFFICE_BYTES) throw new Error("文档超过 25 MB，请下载原件查看。");
        bytes = await source.arrayBuffer();
      }
      if (bytes.byteLength > MAX_OFFICE_BYTES) throw new Error("文档超过 25 MB，请下载原件查看。");
      if (!active) return;
      validateOfficeArchive(bytes);
      if (kind === "docx") {
        const { renderAsync } = await import("docx-preview");
        if (!active) return;
        // Keep document styles and links inside an iframe without script execution.
        const frame = document.createElement("iframe");
        frame.title = `Word 预览 ${name}`;
        frame.setAttribute("sandbox", "allow-same-origin");
        frame.className = "docx-file-frame";
        mount.append(frame);
        const body = frame.contentDocument?.body;
        if (!body) throw new Error("无法初始化 Word 查看器");
        await renderAsync(bytes, body, undefined, { useBase64URL: true, renderAltChunks: false, ignoreFonts: true, ignoreWidth: true, ignoreHeight: true, breakPages: false });
        if (!active) return;
        const style = frame.contentDocument!.createElement("style");
        style.textContent = `
          html, body { margin: 0; width: 100%; }
          .docx-wrapper { box-sizing: border-box; width: 100%; min-height: 100vh; padding: 12px !important; background: #f4f4f5 !important; }
          .docx-wrapper > section.docx { box-sizing: border-box; width: 100% !important; min-height: 0 !important; margin: 0 0 12px; padding: clamp(16px, 3vw, 40px) !important; overflow-wrap: anywhere; }
          section.docx article { min-width: 0; }
          section.docx article * { max-width: 100% !important; box-sizing: border-box; }
          section.docx img, section.docx svg { max-width: 100% !important; height: auto !important; }
          section.docx p > span { max-width: 100%; }
          section.docx table { max-width: 100%; }
        `;
        frame.contentDocument!.head.append(style);
      } else {
        const viewer=mountExcelFrame(mount,bytes,name);
        destroy=viewer.dispose;
        await viewer.ready;
      }
      if (active) setStatus("ready");
    };
    void render().catch((reason: unknown) => {
      if (!active) return;
      setError(reason instanceof Error ? reason.message : "文档预览失败");
      setStatus("error");
    });
    return () => { active = false; controller.abort(); destroy?.(); mount.remove(); };
  }, [source, name, kind, attempt]);
  return <section className="office-file-preview" aria-label={`文档预览 ${name}`}>
    {status === "loading" && <p role="status">正在加载{kind === "docx" ? " Word 文档" : " Excel 工作簿"}…</p>}
    {status === "error" && <div className="files-panel-preview-body"><p role="alert">{error}</p><button type="button" onClick={() => { setError(""); setStatus("loading"); setAttempt(value => value + 1); }}>重试预览</button></div>}
    <div ref={container} className="office-file-canvas" hidden={status === "error"} />
  </section>;
}

export function LocalVisualPreview({ file, kind }: { file: File; kind: "image" | "pdf" }) {
  const [url, setUrl] = useState("");
  useEffect(() => {
    let active = true;
    const objectUrl = URL.createObjectURL(kind === "pdf" ? file.slice(0, file.size, "application/pdf") : file);
    queueMicrotask(() => { if (active) setUrl(objectUrl); });
    return () => { active = false; URL.revokeObjectURL(objectUrl); };
  }, [file, kind]);
  if (!url) return <p role="status">正在打开文件…</p>;
  return kind === "image" ? <ImageFilePreview key={url} src={url} name={file.name} /> : <iframe title={`本地预览 ${file.name}`} src={url} className="docx-file-frame" />;
}
