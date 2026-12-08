import {fireEvent,render,screen,waitFor,within} from "@testing-library/react";
import {afterEach,expect,it,vi} from "vitest";
import {api} from "@/platform/http/api";
import {SandboxCodeSave} from "./SandboxCodeSave";
const local=vi.hoisted(()=>vi.fn().mockResolvedValue(undefined));
vi.mock("browser-fs-access",()=>({fileSave:local}));
vi.mock("@/platform/http/api",()=>({api:{uploadStorageFile:vi.fn()}}));
afterEach(()=>vi.clearAllMocks());
it.each(["cloud","local"])("saves the source snapshot with its chosen filename to %s",async location=>{
 const source = 'print("你好，Nova")\n';
 vi.mocked(api.uploadStorageFile).mockResolvedValue({} as never);
 render(<SandboxCodeSave request={{id:1,source}} workspaceId="w" filename="lesson.py" onSaved={vi.fn()}/>);
 fireEvent.click(screen.getByRole("button",{name:location==="cloud"?"文件空间":"本地文件"}));
 const dialog=screen.getByRole("dialog",{name:"保存代码"});fireEvent.change(within(dialog).getByRole("textbox"),{target:{value:"作业"}});fireEvent.click(within(dialog).getByRole("button",{name:"保存代码"}));
 await waitFor(()=>expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
 const file = location === "cloud" ? vi.mocked(api.uploadStorageFile).mock.calls[0][0] : local.mock.calls[0][0];
 expect(file.name).toBe("作业.py");
 expect(await file.text()).toBe(source);
 if (location === "cloud") {
   expect(file.type).toBe("text/x-python;charset=utf-8");
   expect(api.uploadStorageFile).toHaveBeenCalledWith(file, "w");
 } else {
   expect(file.type).toBe("text/x-python");
   expect(local).toHaveBeenCalledWith(file, expect.objectContaining({ fileName: "作业.py", extensions: [".py", ".pyw"] }));
 }
});
it("retains cloud quota errors in the name dialog",async()=>{
 vi.mocked(api.uploadStorageFile).mockRejectedValue(new Error("空间不足"));render(<SandboxCodeSave request={{id:1,source:"x=1"}} filename="main.py" onSaved={vi.fn()}/>);
 fireEvent.click(screen.getByRole("button",{name:"文件空间"}));fireEvent.click(screen.getByRole("button",{name:"保存代码"}));expect(await screen.findByRole("alert")).toHaveTextContent("空间不足");
});

it("treats native picker cancellation as cancellation rather than failure",async()=>{
 local.mockRejectedValueOnce(new DOMException("cancelled","AbortError"));const onSaved=vi.fn();
 render(<SandboxCodeSave request={{id:1,source:"print(1)"}} filename="main.py" onSaved={onSaved}/>);
 fireEvent.click(screen.getByRole("button",{name:"本地文件"}));fireEvent.click(screen.getByRole("button",{name:"保存代码"}));
 await waitFor(()=>expect(screen.queryByRole("dialog")).not.toBeInTheDocument());expect(onSaved).not.toHaveBeenCalled();expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});
