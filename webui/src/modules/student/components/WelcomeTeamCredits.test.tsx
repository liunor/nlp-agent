import { render, screen, within } from "@testing-library/react";
import { expect, it } from "vitest";
import { WelcomeTeamCredits } from "./WelcomeTeamCredits";

it("renders student developers above guiding teachers on the welcome screen", () => {
  render(<WelcomeTeamCredits />);

  expect(screen.getByRole("region", { name: "开发团队" })).toBeVisible();
  const studentList = screen.getByRole("list", { name: "开发学生" });
  const teacherList = screen.getByRole("list", { name: "指导教师" });

  expect(studentList.compareDocumentPosition(teacherList) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(within(studentList).getAllByRole("listitem")).toHaveLength(7);
  for (const name of ["桂林", "李勇文", "王程", "苏伟", "周昊屹", "郑程鹏", "杨双霜"]) {
    expect(within(studentList).getByText(name)).toBeVisible();
  }

  expect(within(teacherList).getAllByRole("listitem")).toHaveLength(4);
  for (const name of ["金澎", "苏宁", "许玲娇", "陈兴元"]) {
    expect(within(teacherList).getByText(name)).toBeVisible();
  }
});
