import userEvent from "@testing-library/user-event";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QuestionActivityPanel } from "./QuestionActivityPanel";
const { read } = vi.hoisted(() => ({ read: vi.fn() }));
vi.mock("@/platform/http/api", () => ({ api: { getTeacherQuestionActivity: read } }));
beforeEach(() => {
  read.mockReset().mockResolvedValue({ summary:{question_count:3,user_count:2}, start_date:"2026-11-01",end_date:"2026-11-19",timezone:"Asia/Shanghai", total:3, items:[{id:"q1",user_id:"u1",username:"student",display_name:"张三",question:"什么是注意力？",created_at:"2026-11-19T12:00:00+08:00"}],frequent_total:1,frequent:[{group_id:"abc",question:"什么是注意力？",user_count:2,question_count:3}] });
});
function renderPage(path = "/teacher/reports/questions") {
  render(<MemoryRouter initialEntries={[path]}><Routes>
    <Route path="/teacher/reports/:section/:questionId?" element={<QuestionActivityPanel workspaceId="w1" classroomId="c1" />} />
  </Routes></MemoryRouter>);
}

it("queries the applied date range and current classroom, and filters original questions", async () => {
  renderPage("/teacher/reports/frequent");
  expect(screen.queryByRole("region", { name: "提问明细" })).toBeNull();
  const details=screen.getByRole("region",{name:"共同高频问题"});
  expect(await within(details).findByText("什么是注意力？")).toBeVisible();
  fireEvent.change(screen.getByLabelText("提问开始日期"),{target:{value:"2026-11-01"}});
  fireEvent.change(screen.getByLabelText("提问结束日期"),{target:{value:"2026-11-19"}});
  fireEvent.click(screen.getByRole("button",{name:"查询"}));
  await waitFor(() => expect(read.mock.lastCall?.[0].get("start_date")).toBe("2026-11-01"));
  expect(read.mock.lastCall?.[0].get("classroom_id")).toBe("c1");
  expect(await within(details).findByText("什么是注意力？")).toBeVisible();
  fireEvent.click(screen.getByRole("button",{name:/查看原始提问/}));
  await waitFor(() => expect(read.mock.lastCall?.[0].get("group_id")).toBe("abc"));
  expect(read.mock.lastCall?.[0].get("start_date")).toBe("2026-11-01");
  expect(await within(screen.getByRole("region", { name: "提问明细" })).findByText("张三")).toBeVisible();
  expect(screen.queryByRole("region", { name: "共同高频问题" })).toBeNull();
});
it("rejects a reversed date range without sending a new request", async () => {
  renderPage();
  expect(await screen.findByText("3 次提问",{exact:false})).toBeVisible();
  const count=read.mock.calls.length;
  fireEvent.change(screen.getByLabelText("提问开始日期"),{target:{value:"2026-11-20"}});
  fireEvent.change(screen.getByLabelText("提问结束日期"),{target:{value:"2026-11-01"}});
  fireEvent.click(screen.getByRole("button",{name:"查询"}));
  expect(await screen.findByRole("alert")).toHaveTextContent("有效时间段");
  expect(read).toHaveBeenCalledTimes(count);
  expect(within(screen.getByRole("region",{name:"提问明细"})).getByText("什么是注意力？")).toBeVisible();
});

it("returns to a valid page when the result set shrinks", async () => {
  const original = await read();
  let shrunk=false;
  read.mockImplementation(async (params: URLSearchParams) => {
    if(params.get("page")==="3") shrunk=true;
    return { ...original,total:shrunk ? 1 : 21 };
  });
  renderPage();
  const details=screen.getByRole("region",{name:"提问明细"});
  expect(await within(details).findByText("共 21 条")).toBeVisible();
  const user = userEvent.setup();
  await user.click(within(details).getByRole("button", { name: "Page 2" }));
  await waitFor(() => expect(read.mock.lastCall?.[0].get("page")).toBe("2"));
  await user.click(await within(details).findByRole("button", { name: "Page 3" }));
  expect(await within(details).findByText("共 1 条")).toBeVisible();
  expect(read.mock.lastCall?.[0].get("page")).toBe("1");
});

it("opens full question and answer separately and restores the student filter", async () => {
  read.mockResolvedValue({
    summary: { question_count: 5, user_count: 1 },
    start_date: "2026-11-01",
    end_date: "2026-11-19",
    timezone: "Asia/Shanghai",
    total: 5,
    items: [
      {
        id: "q1",
        user_id: "u1",
        username: "student",
        display_name: "张三",
        question: "这是一篇非常长的学术论文提问内容，包含了大量BLEU评估指标的详细数学推导和实验分析。".repeat(4),
        answer: "**BLEU算法**通过计算生成文本与参考译文之间的n-gram精确度来评估机器翻译质量。",
        status: "completed",
        created_at: "2026-11-19T12:00:00+08:00",
      },
    ],
    frequent_total: 0,
    frequent: [],
  });

  renderPage();
  const details = screen.getByRole("region", { name: "提问明细" });
  expect(await within(details).findByText("张三")).toBeVisible();
  fireEvent.click(within(details).getByRole("button", { name: "张三" }));
  await waitFor(() => expect(read.mock.lastCall?.[0].get("student_id")).toBe("u1"));
  expect(await within(details).findByText("用户：张三（共提问 5 个问题）")).toBeVisible();
  expect(screen.queryByText(/BLEU算法/)).toBeNull();
  const link = await screen.findByRole("link", { name: /学术论文/ });
  expect(link).toHaveAttribute("href", "/teacher/reports/questions/q1?date=2026-11-19");
  fireEvent.click(link);
  expect(await screen.findByText("BLEU算法", { selector: "strong" })).toBeVisible();
  expect(screen.queryByRole("table")).toBeNull();
  expect(screen.queryByText("展开全文")).toBeNull();
  fireEvent.click(screen.getByRole("link", { name: "返回提问明细" }));
  expect(await screen.findByRole("button", { name: "清除明细筛选" })).toBeVisible();
  expect(read.mock.lastCall?.[0].get("student_id")).toBe("u1");
});

it("opens a question by ID and date within the current classroom", async () => {
  renderPage("/teacher/reports/questions/q1?date=2026-11-19");
  expect(await screen.findByText("模型未返回内容或暂无答复。")).toBeVisible();
  expect(Object.fromEntries(read.mock.lastCall?.[0])).toMatchObject({
    classroom_id: "c1", question_id: "q1", start_date: "2026-11-19", end_date: "2026-11-19",
  });
});

it("never substitutes another record for an unavailable question", async () => {
  renderPage("/teacher/reports/questions/missing?date=2026-11-19");
  expect(await screen.findByText("当前范围内找不到这条提问。")).toBeVisible();
  expect(screen.queryByText("什么是注意力？")).toBeNull();
});
