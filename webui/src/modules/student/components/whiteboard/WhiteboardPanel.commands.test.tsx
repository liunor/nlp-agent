import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
const adapter=vi.hoisted(()=>vi.fn());
vi.mock("./ExcalidrawAdapter",()=>({ExcalidrawAdapter:(props:unknown)=>{adapter(props);return null;}}));
vi.mock("./WhiteboardFileActions",()=>({WhiteboardFileActions:({onLoad}:{onLoad:(scene:unknown)=>void})=><button onClick={()=>onLoad({schemaVersion:1,elements:[],appState:{},files:{}})}>Load scene</button>}));
import { WhiteboardPanel } from "./WhiteboardPanel";
it("consumes the previous textbook presentation when replacing the scene",()=>{
 const previous={requestId:"old",assetId:"asset",name:"Old illustration",elements:[{id:"shape"}]};
 const view=render(<WhiteboardPanel userId="student" workspaceId="w" presentRequest={previous} />);
 expect(adapter.mock.calls.at(-1)?.[0].presentRequest).toBe(previous);
 fireEvent.click(screen.getByRole("button",{name:"Load scene"}));
 expect(adapter.mock.calls.at(-1)?.[0].presentRequest).toBeNull();
 view.rerender(<WhiteboardPanel userId="student" workspaceId="w" presentRequest={{...previous,requestId:"new"}} />);
 expect(adapter.mock.calls.at(-1)?.[0].presentRequest.requestId).toBe("new");
});
