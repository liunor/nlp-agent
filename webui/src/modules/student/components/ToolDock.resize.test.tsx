import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { ToolDock } from "./ToolDock";
it.each(["调整工具侧栏宽度", "调整学习记录与白板面板宽度"].flatMap(name => ["release", "cancel", "blur"].map(mode => ({ name, mode }))))("ends $name resizing on $mode and ignores hover", ({ name, mode }) => {
 render(<ToolDock open expanded={false} openTools={["learning", "whiteboard"]} activeTool="learning" toolMenuOpen={false} onToolMenuOpenChange={vi.fn()} onOpenTool={vi.fn()} onReorderTools={vi.fn()} onCloseTool={vi.fn()} onActiveToolChange={vi.fn()} onExplainCode={vi.fn()} learningPanel={<div>Learning</div>} knowledgeBookPanel={null} whiteboardPanel={<div>Board</div>} filesUserId={null} filesWorkspaceId="default" />);
 const handle = screen.getByRole("separator", { name });
 fireEvent.pointerDown(handle, { clientX: 500, button: 0, buttons: 1, pointerId: 1 });
 if (mode === "cancel") fireEvent.pointerCancel(window);
 if (mode === "blur") fireEvent(window, new Event("blur"));
 const width = handle.getAttribute("aria-valuenow");
 fireEvent.pointerMove(window, { clientX: 200, buttons: 0, pointerType: "mouse" });
 expect(handle).toHaveAttribute("aria-valuenow", width);
 expect(screen.getByLabelText("工具侧栏")).not.toHaveClass("resizing");
 expect(screen.getByLabelText("工具侧栏")).not.toHaveClass("resizing-panels");
});
