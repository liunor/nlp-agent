export type TeamMember = {
  readonly id: string;
  readonly name: string;
  readonly initial: string;
  readonly tone: string;
};

export type TeamGroup = {
  readonly id: "builders" | "advisors";
  readonly title: string;
  readonly members: readonly TeamMember[];
};

/** Core student developers listed in contributor display order. */
export const STUDENT_DEVELOPERS: readonly TeamMember[] = [
  { id: "guilin", name: "桂林", initial: "桂", tone: "s1" },
  { id: "liyongwen", name: "李勇文", initial: "李", tone: "s2" },
  { id: "wangcheng", name: "王程", initial: "王", tone: "s3" },
  { id: "suwei", name: "苏伟", initial: "苏", tone: "s4" },
  { id: "zhouhaoyi", name: "周昊屹", initial: "周", tone: "s5" },
  { id: "zhengchengpeng", name: "郑程鹏", initial: "郑", tone: "s6" },
  { id: "yangshuangshuang", name: "杨双霜", initial: "杨", tone: "s7" },
];

/** Guiding faculty advisors supporting the project. */
export const GUIDING_TEACHERS: readonly TeamMember[] = [
  { id: "jinpeng", name: "金澎", initial: "金", tone: "t1" },
  { id: "suning", name: "苏宁", initial: "苏", tone: "t2" },
  { id: "xulingjiao", name: "许玲娇", initial: "许", tone: "t3" },
  { id: "chenxingyuan", name: "陈兴元", initial: "陈", tone: "t4" },
];

/** Ordered team groups rendered on the welcome screen (students above advisors). */
export const TEAM_CREDIT_GROUPS: readonly TeamGroup[] = [
  { id: "builders", title: "开发学生", members: STUDENT_DEVELOPERS },
  { id: "advisors", title: "指导教师", members: GUIDING_TEACHERS },
];
