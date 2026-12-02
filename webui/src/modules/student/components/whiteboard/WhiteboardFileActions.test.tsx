import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "@/platform/http/api";
import { WhiteboardFileActions } from "./WhiteboardFileActions";
const load = vi.hoisted(() => vi.fn());
vi.mock("@excalidraw/excalidraw", () => ({ loadFromBlob: load }));
vi.mock("@/platform/http/api", () => ({ api: { uploadStorageFile: vi.fn(), listStorageFiles: vi.fn() }, storageFileDownloadUrl: (id: string, workspace?: string) => `/files/${id}?workspace=${workspace}` }));
afterEach(() => { vi.clearAllMocks(); vi.unstubAllGlobals(); });
it("saves a portable Excalidraw scene to the active workspace", async () => {
 vi.mocked(api.uploadStorageFile).mockResolvedValue({ id: "new" } as never);
 render(<WhiteboardFileActions request={{id:1,mode:"save"}} workspaceId="w" getScene={() => ({schemaVersion:1,elements:[],appState:{},files:{}})} onLoad={vi.fn()} />);
 fireEvent.click(screen.getByRole("button", { name: "文件空间" }));
 fireEvent.click(screen.getByRole("button", { name: "保存到我的文件" }));
 await screen.findByText(/已保存到我的文件/);
 const [file, workspace] = vi.mocked(api.uploadStorageFile).mock.calls[0];
 expect(workspace).toBe("w");expect(file.name).toBe("我的白板.excalidraw");
 expect(JSON.parse(await file.text())).toMatchObject({type:"excalidraw",version:2,elements:[]});
});
it("loads a stored board through the existing file picker", async () => {
 vi.mocked(api.listStorageFiles).mockResolvedValue({items:[{id:"board",kind:"file",name:"test.excalidraw",size_bytes:10},{id:"text",kind:"file",name:"text.txt",size_bytes:10}] as never});
 vi.stubGlobal("fetch",vi.fn().mockResolvedValue({ok:true,blob:async()=>new Blob(["scene"])}));
 load.mockResolvedValue({elements:[],appState:{},files:{}});const onLoad=vi.fn();
 render(<WhiteboardFileActions request={{id:1,mode:"load"}} workspaceId="w" getScene={()=>null} onLoad={onLoad} />);
 fireEvent.click(screen.getByRole("button",{name:"文件空间"}));
 fireEvent.click(await screen.findByRole("button",{name:"test.excalidraw"}));
 await waitFor(()=>expect(onLoad).toHaveBeenCalledWith({schemaVersion:1,elements:[],appState:{},files:{}}));
 expect(screen.queryByText("text.txt")).not.toBeInTheDocument();
});
it("keeps quota failures visible without claiming save success", async () => {
 vi.mocked(api.uploadStorageFile).mockRejectedValue(new Error("个人文件空间不足"));
 render(<WhiteboardFileActions request={{id:1,mode:"save"}} getScene={()=>null} onLoad={vi.fn()} />);
 fireEvent.click(screen.getByRole("button",{name:"文件空间"}));fireEvent.click(screen.getByRole("button",{name:"保存到我的文件"}));
 expect(await screen.findByRole("alert")).toHaveTextContent("个人文件空间不足");expect(screen.queryByText(/已保存到我的文件/)).not.toBeInTheDocument();
});
it("offers local files only for editing roles", () => {
 const view=render(<WhiteboardFileActions request={{id:1,mode:"save"}} allowLocalFiles getScene={()=>null} onLoad={vi.fn()} />);
 expect(screen.getByRole("button",{name:"本地文件"})).toBeInTheDocument();
 view.unmount();
 render(<WhiteboardFileActions request={{id:1,mode:"save"}} getScene={()=>null} onLoad={vi.fn()} />);
 expect(screen.queryByRole("button",{name:"本地文件"})).not.toBeInTheDocument();
});
it("reopens the destination picker for repeated save and load requests", () => {
 const props={getScene:()=>null,onLoad:vi.fn()};
 const view=render(<WhiteboardFileActions {...props} request={{id:1,mode:"save"}} />);
 expect(screen.getByRole("dialog",{name:"保存到…"})).toBeInTheDocument();
 fireEvent.click(screen.getByRole("button",{name:"关闭位置选择"}));
 view.rerender(<WhiteboardFileActions {...props} request={{id:2,mode:"load"}} />);
 expect(screen.getByRole("dialog",{name:"从哪里打开？"})).toBeInTheDocument();
});

it("consumes direct opens once and uses the file's authorized workspace", async () => {
 const onConsumed=vi.fn();const onLoad=vi.fn();
 vi.stubGlobal("fetch",vi.fn().mockResolvedValue({ok:true,blob:async()=>new Blob(["scene"])}));
 load.mockResolvedValue({elements:[],appState:{},files:{}});
 const base={workspaceId:"classroom",getScene:()=>null,onLoad,onFileRequestConsumed:onConsumed};
 const view=render(<WhiteboardFileActions {...base} openFileRequest={{requestId:"once",userId:"u",workspaceId:"personal",file:{id:"board",name:"board.excalidraw",size_bytes:10}}} />);
 await waitFor(()=>expect(onConsumed).toHaveBeenCalledWith("once"));
 view.rerender(<WhiteboardFileActions {...base} openFileRequest={null} />);
 await waitFor(()=>expect(onLoad).toHaveBeenCalledTimes(1));
 expect(fetch).toHaveBeenCalledWith("/files/board?workspace=personal",expect.anything());
 view.unmount();render(<WhiteboardFileActions {...base} openFileRequest={null} />);
 await act(async()=>{await new Promise(resolve=>setTimeout(resolve,10));});
 expect(fetch).toHaveBeenCalledTimes(1);
});
it("does not apply an older local parse after a newer cloud open", async () => {
 let finish!: (value: {elements:never[];appState:object;files:object})=>void;
 load.mockImplementationOnce(()=>new Promise(resolve=>{finish=resolve;})).mockResolvedValueOnce({elements:[],appState:{theme:"dark"},files:{}});
 vi.stubGlobal("fetch",vi.fn().mockResolvedValue({ok:true,blob:async()=>new Blob(["scene"])}));
 const onLoad=vi.fn();const base={allowLocalFiles:true,getScene:()=>null,onLoad};
 const view=render(<WhiteboardFileActions {...base} />);
 fireEvent.change(screen.getByLabelText("选择本地白板"),{target:{files:[new File(["scene"],"old.excalidraw")]}});
 view.rerender(<WhiteboardFileActions {...base} openFileRequest={{requestId:"new",userId:"u",file:{id:"new",name:"new.excalidraw",size_bytes:5}}} />);
 await waitFor(()=>expect(onLoad).toHaveBeenCalledTimes(1));
 await act(async()=>{finish({elements:[],appState:{},files:{}});});
 expect(onLoad).toHaveBeenCalledTimes(1);
 expect(onLoad.mock.calls[0][0].appState).toEqual({theme:"dark"});
});
it("returning to the parent folder cancels an active scene load without freezing", async () => {
 let finish!: (response: unknown)=>void;
 vi.mocked(api.listStorageFiles).mockImplementation(async (_workspace,parent)=>({items: parent ? [{id:"board",name:"board.excalidraw",kind:"file",size_bytes:5}] : [{id:"folder",name:"Folder",kind:"folder",size_bytes:0}]} as never));
 vi.stubGlobal("fetch",vi.fn(()=>new Promise(resolve=>{finish=resolve;})));
 const onLoad=vi.fn();load.mockResolvedValue({elements:[],appState:{},files:{}});
 render(<WhiteboardFileActions request={{id:1,mode:"load"}} getScene={()=>null} onLoad={onLoad} />);
 fireEvent.click(screen.getByRole("button",{name:"文件空间"}));
 fireEvent.click(await screen.findByRole("button",{name:"Folder"}));
 fireEvent.click(await screen.findByRole("button",{name:"board.excalidraw"}));
 fireEvent.click(screen.getByRole("button",{name:"上一级"}));
 await screen.findByRole("button",{name:"Folder"});
 await act(async()=>{finish({ok:true,blob:async()=>new Blob(["scene"])});});
 expect(onLoad).not.toHaveBeenCalled();
 expect(screen.queryByText("正在处理…")).not.toBeInTheDocument();
});
