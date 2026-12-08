import { useState } from "react";
import { fileSave } from "browser-fs-access";
import { api } from "@/platform/http/api";
import { FileDestinationDialog } from "./FileDestinationDialog";
import { StorageNameDialog } from "./StorageNameDialog";

export function SandboxCodeSave({ request, workspaceId, filename, onSaved }: { request:{id:number;source:string}|null; workspaceId?:string; filename:string; onSaved:(name:string)=>void }) {
 const [previous,setPrevious]=useState<typeof request>(null);
 const [destination,setDestination]=useState(false);
 const [location,setLocation]=useState<"cloud"|"local"|null>(null);
 const [notice,setNotice]=useState("");
 if(request && request!==previous){setPrevious(request);setDestination(true);setNotice("");}
 const save=async(name:string)=>{
  const filename=/\.(py|pyw)$/i.test(name)?name:`${name}.py`;
  // The native save picker uses the File's MIME type as a filter key.
  const type = location === "cloud" ? "text/x-python;charset=utf-8" : "text/x-python";
  const file = new File([request?.source ?? ""], filename, { type });
  if(location==="cloud") {await api.uploadStorageFile(file,workspaceId);window.dispatchEvent(new Event("sandbox:files-changed"));}
  else {try {await fileSave(file,{fileName:filename,extensions:[".py",".pyw"],description:"Python 代码"});} catch(reason) {if(reason instanceof DOMException && reason.name==="AbortError"){setLocation(null);return;}throw reason;}}
  onSaved(filename);setNotice(`已保存到${location==="cloud"?"我的文件":"本地文件"}：${filename}`);
 };
 return <>
 <FileDestinationDialog open={destination} description="选择代码的保存位置，保存后可继续编辑。" onClose={()=>setDestination(false)} onCloud={()=>{setDestination(false);setLocation("cloud");}} onLocal={()=>{setDestination(false);setLocation("local");}}/>
 {location&&<StorageNameDialog mode="create" initialName={filename} title="保存代码" label="文件名称" description="保存为 Python 文件，方便再次打开编辑。" confirmLabel="保存代码" location={location==="cloud"?"我的文件":"本地文件"} onClose={()=>setLocation(null)} onSubmit={save}/>}
 {notice&&<div className="sandbox-lease-notice" role="status">{notice}<button type="button" aria-label="关闭保存提示" onClick={()=>setNotice("")}>×</button></div>}
 </>;
}
