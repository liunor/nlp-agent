import * as Dialog from "@radix-ui/react-dialog";
import { FolderPlus, Pencil, Check, LoaderCircle, X } from "lucide-react";
import { useRef, useState } from "react";

export function StorageNameDialog({ mode, initialName, location, folder = false, title: customTitle, label: customLabel, description, confirmLabel, onClose, onSubmit }: {
  title?:string; label?:string; description?:string; confirmLabel?:string;
  mode: "create" | "rename"; initialName: string; location: string; folder?: boolean;
  onClose: () => void; onSubmit: (name: string) => Promise<void>;
}) {
  const [name, setName] = useState(initialName);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const pending = useRef(false);
  const input = useRef<HTMLInputElement>(null);
  const create = mode === "create";
  const title = customTitle ?? (create ? "新建文件夹" : folder ? "重命名文件夹" : "重命名文件");
  const invalid = /[\\/<>:"|?*]/.test(name) || Array.from(name).some(char => char.charCodeAt(0) < 32) || [".",".."].includes(name.trim());
  const submit = async () => {
    if (pending.current || !name.trim() || invalid) return;
    pending.current = true; setBusy(true); setError("");
    try { await onSubmit(name.trim()); onClose(); }
    catch (reason) { setError(reason instanceof Error ? reason.message : "操作失败，请重试"); }
    finally { pending.current=false; setBusy(false); }
  };
  return <Dialog.Root open onOpenChange={open => {if(!open && !pending.current)onClose();}}><Dialog.Portal>
    <Dialog.Overlay className="file-picker-overlay" />
    <Dialog.Content className="file-picker-dialog storage-name-dialog" onEscapeKeyDown={event => {if(pending.current)event.preventDefault();}} onInteractOutside={event=>event.preventDefault()} onOpenAutoFocus={event => {
      event.preventDefault();input.current?.focus();const dot=initialName.lastIndexOf(".");input.current?.setSelectionRange(0,!folder && !create && dot>0 ? dot : initialName.length);
    }}>
      <header><span className="storage-name-icon">{create ? <FolderPlus size={22}/> : <Pencil size={22}/>}</span><div><Dialog.Title>{title}</Dialog.Title><Dialog.Description>{description ?? (create ? "为资料建立清晰的分类，方便后续查找。" : "更新名称，文件内容保持不变。")}</Dialog.Description></div><Dialog.Close aria-label={`关闭${title}`} disabled={busy}><X size={18}/></Dialog.Close></header>
      <form onSubmit={event=>{event.preventDefault();void submit();}}>
        <p className="storage-name-location" title={location}>所在位置：{location}</p>
        <label htmlFor="storage-item-name">{customLabel ?? (create || folder ? "文件夹名称" : "文件名称")}</label>
        <input ref={input} id="storage-item-name" value={name} maxLength={255} disabled={busy} aria-invalid={invalid || Boolean(error)} aria-describedby="storage-name-feedback" onChange={event=>{setName(event.target.value);setError("");}} autoComplete="off" />
        <p id="storage-name-feedback" className="storage-name-hint" role={error || invalid ? "alert" : undefined}>{error || (invalid ? "名称不能包含路径分隔符或特殊字符。" : !folder && !create ? "已选中文件名正文，建议保留扩展名。" : "名称最多 255 个字符，不支持 / 和 \\ 等特殊字符。")}</p>
        <footer><button type="button" disabled={busy} onClick={onClose}>取消</button><button type="submit" className="storage-name-confirm" disabled={busy || !name.trim() || invalid || (!create && name.trim()===initialName)}>{busy ? <LoaderCircle size={15} className="animate-spin"/> : <Check size={15}/>} {busy ? "正在保存…" : confirmLabel ?? (create ? "创建文件夹" : "保存名称")}</button></footer>
      </form>
    </Dialog.Content>
  </Dialog.Portal></Dialog.Root>;
}
