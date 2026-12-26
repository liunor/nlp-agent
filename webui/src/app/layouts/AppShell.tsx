import { Suspense } from "react";
import { Outlet, useLocation } from "react-router-dom";

import { IcpRecordBar } from "@/shared/ui/IcpRecordBar";
import { SHOW_STUDENT_SCHOOL_BRANDING } from "@/shared/branding";
import { studentTeamGroups } from "@/shared/student-team";
import { ChevronUp } from "lucide-react";

import { LoginDialog } from "@/modules/student/components/LoginDialog";
import { useAuth } from "@/platform/auth/AuthContext";

export function AppShell() {
  const auth = useAuth();
  const location = useLocation();

  return (
    <div className="app-shell-root">
      <Suspense
        fallback={
          <div className="boot-screen" role="status">
            <span className="boot-orbit" />
            <strong>正在进入 NLP 学习空间</strong>
            <p>连接教学 Agent 与学习记录……</p>
          </div>
        }
      >
        <Outlet />
      </Suspense>
      {location.pathname === "/" && (
        <footer className="site-home-footer">
          {SHOW_STUDENT_SCHOOL_BRANDING && (
            <details className="site-team-credits" onKeyDown={(event) => {
              const disclosure = event.currentTarget;
              if (event.key === "Escape" && disclosure.open) {
                event.stopPropagation();
                disclosure.open = false;
                disclosure.querySelector("summary")?.focus();
              }
            }}>
              <summary>开发团队 <ChevronUp size={13} aria-hidden="true" /></summary>
              <div className="site-team-panel">
                {studentTeamGroups.map((group) => (
                  <div key={group.id}>
                    <h2>{group.title}</h2>
                    <ul
                      aria-label={group.title}
                      className={group.id === "builders" ? "site-team-student-list" : undefined}
                      tabIndex={group.id === "builders" ? 0 : undefined}
                    >
                      {group.members.map((member) => <li key={member.id}>{member.name}</li>)}
                    </ul>
                  </div>
                ))}
              </div>
            </details>
          )}
          <IcpRecordBar />
        </footer>
      )}

      <LoginDialog
        open={auth.isAuthExpired}
        expired
        onClose={() => undefined}
        onAuthenticate={async (username, password) => {
          await auth.login(username, password);
        }}
      />
    </div>
  );
}
