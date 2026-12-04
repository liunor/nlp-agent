import { fireEvent, render, screen, waitFor } from "@testing-library/react";

import { DistributeBookModal } from "./DistributeBookModal";

const { getTargetsMock, distributeBookMock } = vi.hoisted(() => ({
  getTargetsMock: vi.fn(),
  distributeBookMock: vi.fn(),
}));

vi.mock("@/platform/http/api", () => ({
  api: {
    getTeacherBookDistributeTargets: getTargetsMock,
    distributeTeacherBook: distributeBookMock,
  },
}));

describe("DistributeBookModal", () => {
  beforeEach(() => {
    getTargetsMock.mockReset();
    distributeBookMock.mockReset();
    getTargetsMock.mockResolvedValue({
      source_workspace_id: "admin-ws",
      topics: [
        { id: "t1", name: "PyTorch 基础", status: "enabled", total_points: 3, published_points: 3 },
        { id: "t2", name: "草稿专题", status: "enabled", total_points: 1, published_points: 0 },
      ],
      blueprint_counts: { exercise: 2, review: 1, guided: 1 },
      classrooms: [
        {
          classroom_id: "c1",
          classroom_name: "NLP 1班",
          workspace_id: "ws-class-1",
          workspace_name: "1班工作区",
          teacher_names: ["张老师"],
          topic_count: 1,
          published_page_count: 1,
          is_same_workspace: false,
        },
        {
          classroom_id: "c2",
          classroom_name: "NLP 2班",
          workspace_id: "ws-class-1",
          workspace_name: "1班工作区",
          teacher_names: ["张老师"],
          topic_count: 1,
          published_page_count: 1,
          is_same_workspace: false,
        },
        {
          classroom_id: "c-admin",
          classroom_name: "管理员演示班",
          workspace_id: "admin-ws",
          workspace_name: "管理员工作区",
          teacher_names: ["管理员"],
          topic_count: 2,
          published_page_count: 1,
          is_same_workspace: true,
        },
      ],
    });
    distributeBookMock.mockResolvedValue({
      source_workspace_id: "admin-ws",
      mode: "merge",
      source_scope: "published",
      publish_immediately: true,
      include_blueprints: false,
      targets: [
        {
          workspace_id: "ws-class-1",
          classroom_ids: ["c1", "c2"],
          classroom_names: ["NLP 1班", "NLP 2班"],
          topics_created: 1,
          topics_updated: 0,
          points_created: 3,
          points_updated: 0,
          pages_written: 3,
          pages_published: 3,
          assets_copied: 1,
          files_copied: 0,
          blueprints_copied: 0,
        },
      ],
    });
  });

  it("uses merge + exclude-blueprints + publish-immediately defaults and warns when classrooms share a workspace", async () => {
    render(<DistributeBookModal open workspaceId="admin-ws" hasUnsavedChanges onClose={vi.fn()} />);

    expect(await screen.findByText(/当前页面有未保存或未发布的修改/)).toBeVisible();
    expect(getTargetsMock).toHaveBeenCalledWith("admin-ws");

    // Default options match approved behavior.
    const mergeRadio = screen.getByRole("radio", { name: /追加并同步更新已下发内容/ });
    expect(mergeRadio).toBeChecked();
    const blueprintsCheckbox = screen.getByRole("checkbox", { name: /同时下发关联的出题/ });
    expect(blueprintsCheckbox).not.toBeChecked();
    const publishCheckbox = screen.getByRole("checkbox", { name: /下发后直接对学生发布/ });
    expect(publishCheckbox).toBeChecked();

    // Same-workspace classroom is disabled; shared-workspace classrooms trigger info notice.
    expect(screen.getByRole("checkbox", { name: /管理员演示班/ })).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: /NLP 1班/ }));
    fireEvent.click(screen.getByRole("checkbox", { name: /NLP 2班/ }));
    expect(screen.getByText(/检测到共用同一工作区的班级/)).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: /确认下发到所选班级（2）/ }));
    await waitFor(() => expect(distributeBookMock).toHaveBeenCalledWith("admin-ws", {
      classroom_ids: ["c1", "c2"],
      topic_ids: ["t1"],
      mode: "merge",
      source_scope: "published",
      publish_immediately: true,
      include_blueprints: false,
    }));

    expect(await screen.findByRole("status", { name: "教材下发结果" })).toHaveTextContent("新增 1 个主题");
  });

  it("requires secondary confirmation before replace-mode distribution and supports including blueprints", async () => {
    render(<DistributeBookModal open workspaceId="admin-ws" onClose={vi.fn()} />);

    await screen.findByText("NLP 1班");
    fireEvent.click(screen.getByRole("checkbox", { name: /NLP 1班/ }));
    fireEvent.click(screen.getByRole("checkbox", { name: /同时下发关联的出题/ }));
    fireEvent.click(screen.getByRole("radio", { name: /全量覆盖目标班级原有教材/ }));

    fireEvent.click(screen.getByRole("button", { name: /全量覆盖下发（1 个班级）/ }));
    expect(distributeBookMock).not.toHaveBeenCalled();

    const confirmDialog = await screen.findByRole("alertdialog");
    expect(confirmDialog).toHaveTextContent("确认全量覆盖目标班级教材");
    fireEvent.click(screen.getByRole("button", { name: "确认覆盖并下发" }));

    await waitFor(() => expect(distributeBookMock).toHaveBeenCalledWith("admin-ws", {
      classroom_ids: ["c1"],
      topic_ids: ["t1"],
      mode: "replace",
      source_scope: "published",
      publish_immediately: true,
      include_blueprints: true,
    }));
  });
});
