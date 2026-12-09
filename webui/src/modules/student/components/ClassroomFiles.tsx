import { useEffect, useState } from "react";
import { api, type StorageFile } from "@/platform/http/api";
import { SandboxArtifactFrame } from "./SandboxArtifactFrame";

type Input = { file_id: string; sha256: string };

export function ClassroomInputs({ workspaceId, inputs, onChange }: {
  workspaceId?: string; inputs: Input[]; onChange: (files: Input[]) => void;
}) {
  const [open, setOpen] = useState(false);
  const [folders, setFolders] = useState<string[]>([]);
  const [items, setItems] = useState<StorageFile[]>([]);
  const [error, setError] = useState("");
  useEffect(() => {
    if (!open) return;
    let active = true;
    setItems([]);
    setError("");
    void api.listStorageFiles(workspaceId, folders.at(-1)).then(value => {
      if (active) setItems(value.items);
    }).catch(() => { if (active) setError("文件列表读取失败。"); });
    return () => { active = false; };
  }, [open, folders, workspaceId]);
  return <div>
    <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}>选择输入文件（{inputs.length}/16）</button>
    {open && <div>
      <p>从 inputs/文件名 读取选中的版本。输入合计最多 1 MiB，文件名须唯一。</p>
      {folders.length > 0 && <button type="button" onClick={() => setFolders(folders.slice(0, -1))}>上级目录</button>}
      {items.map(item => item.kind === "folder"
        ? <button type="button" key={item.id} onClick={() => setFolders([...folders, item.id])}>{item.name}/</button>
        : <label key={item.id}><input type="checkbox" checked={inputs.some(input => input.file_id === item.id)}
          disabled={!item.sha256 || (inputs.length >= 16 && !inputs.some(input => input.file_id === item.id))}
          onChange={event => onChange(event.target.checked && item.sha256
            ? [...inputs, { file_id: item.id, sha256: item.sha256 }] : inputs.filter(input => input.file_id !== item.id))} />{item.name}</label>)}
      {error && <p role="status">{error}</p>}
    </div>}
  </div>;
}

export function ClassroomArtifact({ taskId, artifact }: { taskId: string; artifact: {id: string; name: string} }) {
  const [url, setUrl] = useState("");
  const [notice, setNotice] = useState("");
  return <div><span>{artifact.name}</span>
    <button type="button" onClick={() => void api.getSandboxArtifactUrl(artifact.id)
      .then(access => setUrl(access.url)).catch(() => setNotice("当前无法预览。"))}>预览</button>
    <button type="button" onClick={() => void api.saveClassroomArtifact(taskId, artifact.id)
      .then(file => { setNotice("已保存 " + file.name); window.dispatchEvent(new Event("sandbox:files-changed")); })
      .catch(() => setNotice("保存失败，请检查文件配额后重试。"))}>保存到文件</button>
    {notice && <span role="status">{notice}</span>}
    {url && <SandboxArtifactFrame url={url} />}
  </div>;
}
