import * as Dialog from "@radix-ui/react-dialog";
import { Cloud, HardDrive, X } from "lucide-react";

export function FileDestinationDialog({ open, title = "保存到…", description, allowLocal = true, busy = false, onClose, onCloud, onLocal }: {
 open:boolean; title?:string; description:string; allowLocal?:boolean; busy?:boolean;
 onClose:()=>void; onCloud:()=>void; onLocal:()=>void;
}) {
 return <Dialog.Root open={open} onOpenChange={value=>{if(!value)onClose();}}><Dialog.Portal><Dialog.Overlay className="file-picker-overlay"/><Dialog.Content className="file-picker-dialog whiteboard-destination-dialog">
 <header><Dialog.Title>{title}</Dialog.Title><Dialog.Close aria-label="关闭位置选择"><X size={18}/></Dialog.Close></header>
 <Dialog.Description>{description}</Dialog.Description>
 <div className="whiteboard-destination-options"><button type="button" aria-label="文件空间" disabled={busy} onClick={onCloud}><Cloud size={24}/><strong>文件空间</strong><span>保存到“我的文件”，可在其他设备继续使用</span></button>{allowLocal&&<button type="button" aria-label="本地文件" disabled={busy} onClick={onLocal}><HardDrive size={24}/><strong>本地文件</strong><span>选择电脑上的文件</span></button>}</div>
 </Dialog.Content></Dialog.Portal></Dialog.Root>;
}
