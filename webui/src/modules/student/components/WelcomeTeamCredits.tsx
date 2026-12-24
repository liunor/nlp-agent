import { Code2, GraduationCap } from "lucide-react";
import { TEAM_CREDIT_GROUPS } from "@/shared/team-credits";

/** Displays student developers and faculty advisors neatly beneath the welcome composer. */
export function WelcomeTeamCredits() {
  return (
    <section className="welcome-team-credits" aria-label="开发团队">
      {TEAM_CREDIT_GROUPS.map((group) => (
        <div key={group.id} className={`welcome-team-row is-${group.id}`}>
          <span className="welcome-team-label">
            <span
              className={`welcome-team-label-icon is-${group.id}`}
              aria-hidden="true"
            >
              {group.id === "builders" ? (
                <Code2 size={11} />
              ) : (
                <GraduationCap size={11} />
              )}
            </span>
            <span>{group.title}</span>
          </span>
          <ul className="welcome-team-list" aria-label={group.title}>
            {group.members.map((member) => (
              <li
                key={member.id}
                className={
                  group.id === "advisors"
                    ? "welcome-team-chip is-teacher"
                    : "welcome-team-chip"
                }
              >
                <span
                  className={`welcome-team-avatar is-${member.tone}`}
                  aria-hidden="true"
                >
                  {member.initial}
                </span>
                <span>{member.name}</span>
              </li>
            ))}
          </ul>
        </div>
      ))}
    </section>
  );
}
