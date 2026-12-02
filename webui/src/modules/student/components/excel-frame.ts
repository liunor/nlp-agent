import excelModuleUrl from "@js-preview/excel/lib/index.js?url";
import excelStylesUrl from "@js-preview/excel/lib/index.css?url";

/** Each workbook owns its window so SDK global listeners die with the frame. */
export function mountExcelFrame(host: HTMLElement, bytes: ArrayBuffer, name: string) {
  const frame = document.createElement("iframe");
  frame.title = `Excel 预览 ${name}`;
  frame.className = "docx-file-frame";
  const moduleUrl = new URL(excelModuleUrl, location.href).href;
  const styleUrl = new URL(excelStylesUrl, location.href).href;
  let dispose = () => {};
  const ready = new Promise<void>((resolve, reject) => {
    const receive = (event: MessageEvent) => {
      if (event.source !== frame.contentWindow) return;
      if (event.data?.type === "excel-ready") frame.contentWindow?.postMessage({type:"excel-load",bytes}, location.origin);
      if (event.data?.type === "excel-loaded") resolve();
      if (event.data?.type === "excel-error") reject(new Error(event.data.message));
    };
    window.addEventListener("message", receive);
    dispose = () => { window.removeEventListener("message",receive); frame.remove(); };
    frame.srcdoc = `<!doctype html><html><head><link rel="stylesheet" href="${styleUrl}"><style>html,body,#sheet{margin:0;width:100%;height:100%;overflow:hidden}</style></head><body><div id="sheet"></div><script type="module">
      const parentOrigin=${JSON.stringify(location.origin)};
      try {
        const {default:excel} = await import(${JSON.stringify(moduleUrl)});
        const viewer=excel.init(document.getElementById('sheet'),{showContextmenu:false});
        addEventListener('message',async event=>{
          if(event.source!==parent || event.data?.type!=='excel-load')return;
          try{await viewer.preview(event.data.bytes);parent.postMessage({type:'excel-loaded'},parentOrigin);}
          catch(error){parent.postMessage({type:'excel-error',message:String(error.message||error)},parentOrigin);}
        });
        new ResizeObserver(()=>dispatchEvent(new Event('resize'))).observe(document.getElementById('sheet'));
        parent.postMessage({type:'excel-ready'},parentOrigin);
      }catch(error){parent.postMessage({type:'excel-error',message:String(error.message||error)},parentOrigin);}
    </script></body></html>`;
    host.append(frame);
  });
  return {ready,dispose:()=>dispose()};
}
