const aboutStudentDevelopers = [
  { id: "guilin", name: "桂林" },
  { id: "zhengpengcheng", name: "郑鹏程" },
  { id: "suwei", name: "苏伟" },
  { id: "liyongwen", name: "李勇文" },
  { id: "wangcheng", name: "王程" },
  { id: "zhouhaoyi", name: "周昊屹" },
  { id: "yangshuangshuang", name: "杨双霜" },
] as const;

const aboutGuidingTeachers = [
  { id: "jinpeng", name: "金澎" },
  { id: "suning", name: "苏宁" },
  { id: "xulingjiao", name: "许玲娇" },
  { id: "chenxingyuan", name: "陈兴元" },
] as const;

export const studentTeamGroups = [
  {
    id: "builders",
    title: "开发学生",
    members: aboutStudentDevelopers,
  },
  {
    id: "advisors",
    title: "指导教师",
    members: aboutGuidingTeachers,
  },
] as const;
