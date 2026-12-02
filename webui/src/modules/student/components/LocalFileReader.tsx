import { visualFileKind } from "./document-import";
import { LocalVisualPreview, OfficeFilePreview } from "./VisualFilePreview";

export function LocalFileReader({ file, onClose }: { file: File; onClose: () => void }) {
  const kind = visualFileKind(file.name, file.type);
  const tooLarge = file.size > 25 * 1024 * 1024;
  return <section className="files-panel-preview" aria-label={`本地阅读 ${file.name}`}>
    <header className="files-panel-preview-header"><strong>{file.name}</strong><button type="button" onClick={onClose}>关闭阅读</button></header>
    <div className="local-file-notice"><span>仅在本机查看，未上传；刷新后需重新导入。</span><button type="button" onClick={() => window.dispatchEvent(new CustomEvent("file-space:attach-local", { detail: { file } }))}>上传并提问</button></div>
    {tooLarge ? <p role="alert">本地阅读暂支持 25 MiB 以内的文件</p>
      : kind === "docx" || kind === "xlsx" ? <OfficeFilePreview key={file.name} source={file} name={file.name} kind={kind} />
      : kind === "pdf" || kind === "image" ? <LocalVisualPreview key={file.name} file={file} kind={kind} />
      : <p role="alert">该文件格式暂不支持预览。</p>}
  </section>;
}
