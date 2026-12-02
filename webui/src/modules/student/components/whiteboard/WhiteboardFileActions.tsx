import * as Dialog from "@radix-ui/react-dialog";
import { fileSave } from "browser-fs-access";
import { Cloud, HardDrive, X } from "lucide-react";
import { createPortal } from "react-dom";
import { useEffect, useRef, useState } from "react";
import { loadFromBlob } from "@excalidraw/excalidraw";
import { api, storageFileDownloadUrl, type StorageFile } from "@/platform/http/api";
import { TextInputDialog } from "@/shared/ui/TextInputDialog";
import { FileSpacePicker } from "../FileSpacePicker";
import { sanitizeWhiteboardScene, type StoredWhiteboardScene } from "./storage";

export interface WhiteboardOpenFileRequest { requestId: string; file: Pick<StorageFile,"id"|"name"|"size_bytes">; userId: string | null; workspaceId?: string; originWorkspaceId?: string; }

export function WhiteboardFileActions({ workspaceId, getScene, onLoad, request, openFileRequest, onFileRequestConsumed, allowLocalFiles = false }: { onFileRequestConsumed?: (requestId:string) => void; openFileRequest?: WhiteboardOpenFileRequest | null; request?: {id:number; mode:"save"|"load"} | null; allowLocalFiles?: boolean; workspaceId?: string; getScene: () => StoredWhiteboardScene | null; onLoad: (scene: StoredWhiteboardScene) => void }) {
  const localInput = useRef<HTMLInputElement>(null);
  const [destination, setDestination] = useState<"save"|"load"|null>(null);
  const [previousRequest, setPreviousRequest] = useState<typeof request>(null);
  const [saveOpen, setSaveOpen] = useState(false);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [folders, setFolders] = useState<string[]>([]);
  const [files, setFiles] = useState<StorageFile[]>([]);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const generation = useRef(0);
  useEffect(() => () => { generation.current++; }, []);
  if (request && request !== previousRequest) { setPreviousRequest(request); setDestination(request.mode); }
  const sceneBlob = () => {
    const scene = getScene() ?? {elements:[],appState:{},files:{}};
    return new Blob([JSON.stringify({type:"excalidraw",version:2,source:window.location.origin,...scene})],{type:"application/json"});
  };
  const localSave = async () => {
    if (!allowLocalFiles) return;
    try { await fileSave(sceneBlob(), {fileName:"我的白板.excalidraw", extensions:[".excalidraw"], description:"Excalidraw 白板"}); setNotice("已保存到本地文件"); }
    catch (reason) { if (!(reason instanceof DOMException && reason.name === "AbortError")) setError(reason instanceof Error ? reason.message : "本地保存失败"); }
  };
  const localLoad = async (file: File) => {
    if (!allowLocalFiles) return;
    const request = ++generation.current;
    setBusy(true); setError("");
    try {
      if (file.size > 25 * 1024 * 1024) throw new Error("白板超过 25 MB，无法加载。");
      const scene = await loadFromBlob(file,null,null);
      if (request !== generation.current) return;
      onLoad(sanitizeWhiteboardScene({schemaVersion:1,elements:scene.elements,appState:scene.appState,files:scene.files??{}}));
      setNotice(`已加载：${file.name}`);
    } catch(reason) { if(request === generation.current) setError(reason instanceof Error ? reason.message : "本地文件加载失败"); }
    finally { if(request === generation.current) setBusy(false); }
  };
  const list = async (path: string[]) => {
    const request = ++generation.current;
    setBusy(false); setFolders(path); setLoading(true); setError("");
    try {
      const result = await api.listStorageFiles(workspaceId, path.at(-1));
      if (request === generation.current) setFiles(result.items.filter(file => file.kind === "folder" || /\.excalidraw$/i.test(file.name)));
    } catch (reason) { if (request === generation.current) setError(reason instanceof Error ? reason.message : "无法读取文件列表"); }
    finally { if (request === generation.current) setLoading(false); }
  };
  const save = async (name: string) => {
    if (busy) return;
    setBusy(true); setError(""); setNotice("");
    const request = generation.current;
    const scene = getScene() ?? { elements: [], appState: {}, files: {} };
    const filename = /\.excalidraw$/i.test(name) ? name : `${name}.excalidraw`;
    try {
      await api.uploadStorageFile(new File([JSON.stringify({ type: "excalidraw", version: 2, source: window.location.origin, elements: scene.elements, appState: scene.appState, files: scene.files })], filename, { type: "application/json" }), workspaceId);
      if (request === generation.current) { setNotice(`已保存到我的文件：${filename}`); window.dispatchEvent(new Event("sandbox:files-changed")); }
    } catch (reason) { if (request === generation.current) setError(reason instanceof Error ? reason.message : "保存白板失败"); }
    finally { if (request === generation.current) setBusy(false); }
  };
  const choose = async (file: Pick<StorageFile,"id"|"kind"|"name"|"size_bytes">, replacePending = false, sourceWorkspaceId = workspaceId) => {
    if (file.kind === "folder") { void list([...folders, file.id]); return; }
    if (busy && !replacePending) return;
    setBusy(true); setError("");
    const request = ++generation.current;
    try {
      if (file.size_bytes > 25 * 1024 * 1024) throw new Error("白板超过 25 MB，无法加载。");
      const response = await fetch(storageFileDownloadUrl(file.id, sourceWorkspaceId), { credentials: "include" });
      if (!response.ok) throw new Error(`加载白板失败（HTTP ${response.status}）`);
      const blob = await response.blob();
      if (blob.size > 25 * 1024 * 1024) throw new Error("白板超过 25 MB，无法加载。");
      const scene = await loadFromBlob(blob, null, null);
      if (request !== generation.current) return;
      onLoad(sanitizeWhiteboardScene({ schemaVersion: 1, elements: scene.elements, appState: scene.appState, files: scene.files ?? {} }));
      setPickerOpen(false); setNotice(`已加载：${file.name}`);
    } catch (reason) { if (request === generation.current) setError(reason instanceof Error ? reason.message : "白板文件无效"); }
    finally { if (request === generation.current) setBusy(false); }
  };
  useEffect(() => {
    if (!openFileRequest) return;
    const timer=window.setTimeout(() => { void choose({...openFileRequest.file,kind:"file"}, true, openFileRequest.workspaceId); onFileRequestConsumed?.(openFileRequest.requestId); },0);
    return () => { window.clearTimeout(timer); };
    // Each explicit file-open command captures its own scene loader and workspace.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openFileRequest]);
  return <>
    {(busy || notice || (error && !pickerOpen)) && <div className="whiteboard-file-feedback">{busy && <span role="status">正在处理…</span>}{notice && <span role="status">{notice}</span>}{error && !pickerOpen && <span role="alert">{error}</span>}<button type="button" aria-label="关闭白板文件提示" onClick={() => {setNotice("");setError("");}}>×</button></div>}
    <input ref={localInput} hidden type="file" accept=".excalidraw,.json" aria-label="选择本地白板" onChange={event => { const file=event.target.files?.[0]; event.target.value=""; if(file) void localLoad(file); }} />
    <Dialog.Root open={destination !== null} onOpenChange={open => {if(!open)setDestination(null);}}><Dialog.Portal><Dialog.Overlay className="file-picker-overlay" /><Dialog.Content className="file-picker-dialog whiteboard-destination-dialog">
      <header><Dialog.Title>{destination === "save" ? "保存到…" : "从哪里打开？"}</Dialog.Title><Dialog.Close aria-label="关闭位置选择"><X size={18}/></Dialog.Close></header>
      <Dialog.Description>{destination === "save" ? "选择白板文件的保存位置。" : "选择白板文件来源；加载后将替换当前画布，请先保存修改。"}</Dialog.Description>
      <div className="whiteboard-destination-options">
        <button type="button" disabled={busy} aria-label="文件空间" onClick={() => {const mode=destination;setDestination(null);setError("");setNotice("");if(mode==="save")setSaveOpen(true);else {setPickerOpen(true);void list([]);}}}><Cloud size={24}/><strong>文件空间</strong><span>保存到“我的文件”，可在其他设备继续使用</span></button>
        {allowLocalFiles && <button type="button" disabled={busy} aria-label="本地文件" onClick={() => {const mode=destination;setDestination(null);setError("");setNotice("");if(mode==="save")void localSave();else localInput.current?.click();}}><HardDrive size={24}/><strong>本地文件</strong><span>选择电脑上的白板文件</span></button>}
      </div>
    </Dialog.Content></Dialog.Portal></Dialog.Root>
    {saveOpen && createPortal(<TextInputDialog open={saveOpen} title="保存白板到文件空间" description="保存为可再次编辑的白板文件；同名文件会提示冲突。" label="文件名" initialValue="我的白板" confirmLabel="保存到我的文件" onClose={() => setSaveOpen(false)} onConfirm={name => { void save(name); }} />, document.body)}
    <FileSpacePicker open={pickerOpen} title="从文件空间加载白板" description="选择 .excalidraw 文件替换当前画布，请先保存尚未保存的内容。" files={files} loading={loading || busy} error={error} nested={folders.length > 0} onClose={() => { generation.current++; setBusy(false); setPickerOpen(false); }} onBack={() => { void list(folders.slice(0, -1)); }} onChoose={file => { void choose(file); }} />
  </>;
}
