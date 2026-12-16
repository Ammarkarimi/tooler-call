import { ArrowRight, BookOpen, CircleCheck, Code, ExternalLink, FileText, MessagesSquare, Repeat, Timer, User, Wrench } from "lucide-react";
import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { ROLES } from "@shared/roles";
import type { Team } from "@shared/types";
import { useAppConfig } from "../context/AppContext";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { teamClass } from "../lib/roles";
import { RoleAvatar, TeamBadge, ToolChip } from "../components/ui";

const DETAILS: Record<string, string> = {
  "Query Analyzer":
    "Reads the question (and image) with the toolbox in mind and writes a high-level plan: a short summary, the skills needed, the relevant tools and anything to watch out for.",
  "Action Predictor":
    "Looks at the plan and everything done so far, then picks the next sub-goal and the single best tool for it — with a justification and the context the tool will need.",
  "Command Generator":
    "Turns that decision into an exact tool call: concrete arguments that match the input types on the tool’s card.",
  "Command Executor":
    "Runs the call and reports the raw result back — text, JSON, or images such as zoomed patches and detected-object crops.",
  "Context Verifier":
    "Checks the evidence gathered so far for completeness, contradictions and ambiguity, then decides: CONTINUE with another step, or STOP.",
  "Solution Summarizer":
    "Writes the answer from the whole trajectory: a concise direct answer plus a detailed, step-by-step write-up.",
};

function FlowNode({ role, compact = false }: { role: string; compact?: boolean }) {
  const info = ROLES[role];
  return (
    <div className={`flow-node ${teamClass(info?.team ?? "System")} ${compact ? "flow-node-compact" : ""}`}>
      <RoleAvatar role={role} size={34} />
      <span className="flow-node-name">{role}</span>
      <span className="flow-node-team">{info?.team}</span>
    </div>
  );
}

function Arrow({ label }: { label?: string }) {
  return (
    <div className="flow-arrow" aria-hidden="true">
      {label && <span className="flow-arrow-label">{label}</span>}
      <ArrowRight size={18} />
    </div>
  );
}

function Diagram() {
  const { config } = useAppConfig();
  return (
    <figure className="diagram" aria-labelledby="diagram-caption">
      <div className="flow">
        <div className="flow-node flow-node-io team-user">
          <span className="role-avatar team-user" style={{ width: 34, height: 34 }}>
            <User size={17} aria-hidden="true" />
          </span>
          <span className="flow-node-name">Question</span>
          <span className="flow-node-team">+ optional image</span>
        </div>
        <Arrow />
        <FlowNode role="Query Analyzer" />
        <Arrow />
        <div className="flow-loop">
          <span className="flow-loop-tag">
            <Repeat size={12} aria-hidden="true" /> each step · up to {config.limits.max_steps_default} steps / {config.limits.max_time_default} s
          </span>
          <div className="flow-loop-row">
            <FlowNode role="Action Predictor" compact />
            <Arrow />
            <FlowNode role="Command Generator" compact />
            <Arrow />
            <FlowNode role="Command Executor" compact />
            <Arrow />
            <FlowNode role="Context Verifier" compact />
          </div>
          <div className="flow-return" aria-hidden="true">
            <span className="flow-return-label">
              <Repeat size={12} /> CONTINUE — not enough evidence yet
            </span>
          </div>
        </div>
        <Arrow label="STOP" />
        <FlowNode role="Solution Summarizer" />
        <Arrow />
        <div className="flow-node flow-node-io flow-node-answer">
          <span className="role-avatar team-answer" style={{ width: 34, height: 34 }}>
            <CircleCheck size={17} aria-hidden="true" />
          </span>
          <span className="flow-node-name">Answer</span>
          <span className="flow-node-team">direct + detailed</span>
        </div>
      </div>
      <figcaption id="diagram-caption" className="diagram-caption faint">
        Query Analyzer → [Action Predictor → Command Generator → Command Executor → Context Verifier]* → Solution
        Summarizer. Purple roles form the <strong>Planner</strong>, teal roles the <strong>Executor</strong>.
      </figcaption>
    </figure>
  );
}

function TeamColumn({ team, title, text, children }: { team: Team; title: string; text: string; children?: ReactNode }) {
  const roles = Object.values(ROLES).filter((r) => r.team === team);
  return (
    <section className={`team-col ${teamClass(team)}`} aria-labelledby={`team-${team}`}>
      <div className="team-col-head">
        <TeamBadge team={team} />
        <h3 id={`team-${team}`}>{title}</h3>
      </div>
      <p className="muted">{text}</p>
      <ul className="role-list" role="list">
        {roles.map((role) => (
          <li key={role.name} className="role-item">
            <RoleAvatar role={role.name} size={32} />
            <div>
              <div className="role-item-name">{role.name}</div>
              <p className="role-item-text">{DETAILS[role.name] ?? role.short}</p>
            </div>
          </li>
        ))}
      </ul>
      {children}
    </section>
  );
}

export function AboutPage() {
  useDocumentTitle("How it works");
  const { config } = useAppConfig();
  return (
    <div className="container page about">
      <header className="about-hero">
        <span className="eyebrow">How it works</span>
        <h1 className="about-title">A small team of agents that plans, uses tools and checks its own work.</h1>
        <p className="about-lead muted">
          {config.app_name} reimplements <strong>OctoTools</strong>, a training-free agent framework. Nothing is fine-tuned:
          the agents are prompted language models that read standardised descriptions of each tool, take one small step at a
          time, and stop only when a verifier is convinced the evidence answers the question.
        </p>
      </header>

      <Diagram />

      <section className="about-section" aria-labelledby="teams-title">
        <h2 id="teams-title" className="about-h2">
          <MessagesSquare size={20} aria-hidden="true" /> Two teams, six roles
        </h2>
        <p className="muted about-p">
          In the paper the work is split between a <strong>planner</strong> and an <strong>executor</strong>. Here each role is its
          own agent and posts a message to the next one, so a run reads like a team handing off work — which is exactly what
          the run page shows as a live chat.
        </p>
        <div className="team-cols">
          <TeamColumn team="Planner" title="Planner" text="Decides what to do: makes the plan, picks each next step, judges the evidence and writes the answer." />
          <TeamColumn team="Executor" title="Executor" text="Does it: turns each decision into a concrete tool call and runs it.">
            <div className="team-toolbox">
              <h4 className="team-toolbox-title">The toolbox on this server</h4>
              <div className="side-tools">
                {config.tools
                  .filter((t) => t.available)
                  .map((t) => (
                    <ToolChip key={t.name} name={t.name} />
                  ))}
              </div>
            </div>
          </TeamColumn>
        </div>
      </section>

      <section className="about-section about-grid" aria-labelledby="cards-title">
        <div>
          <h2 id="cards-title" className="about-h2">
            <Wrench size={20} aria-hidden="true" /> Tool cards
          </h2>
          <p className="muted about-p">
            Every tool is wrapped in a <strong>tool card</strong> — the same small, standard description for every tool. The
            planner reads the cards to choose a tool; the executor reads them to write valid arguments. Adding a tool means
            writing a card and an <code>execute()</code> function; nothing else in the framework changes.
          </p>
          <Link to="/tools" className="btn">
            Browse the tool cards <ArrowRight size={15} aria-hidden="true" />
          </Link>
        </div>
        <dl className="card-anatomy">
          {[
            ["Name & description", "What the tool does, in a sentence or two."],
            ["Input types", "Each argument with its type, e.g. image: str — path to the image."],
            ["Output type", "What comes back: text, a dict, a list of detections…"],
            ["Demo commands", "Example calls the executor can imitate."],
            ["User metadata", "Limitations and best practices, so the planner knows when not to trust it."],
          ].map(([term, desc]) => (
            <div key={term} className="anatomy-row">
              <dt>{term}</dt>
              <dd>{desc}</dd>
            </div>
          ))}
        </dl>
      </section>

      <section className="about-section" aria-labelledby="run-title">
        <h2 id="run-title" className="about-h2">
          <Timer size={20} aria-hidden="true" /> Budgets and options
        </h2>
        <div className="facts">
          <div className="fact">
            <span className="fact-value">{config.limits.max_steps_default}</span>
            <span className="fact-label">steps by default (paper: 10). Each step is one tool call.</span>
          </div>
          <div className="fact">
            <span className="fact-value">{config.limits.max_time_default}s</span>
            <span className="fact-label">time budget by default (paper: 300 s). When a budget runs out the summarizer answers with what it has.</span>
          </div>
          <div className="fact">
            <span className="fact-value fact-value-sm">Off</span>
            <span className="fact-label">
              <strong>Share verifier feedback</strong> is an extension: it passes the verifier’s explanation to the next action
              prediction. The paper doesn’t do this, so it is off unless you turn it on under Advanced.
            </span>
          </div>
        </div>
      </section>

      <section className="credit card" aria-labelledby="credit-title">
        <div className="credit-icon">
          <BookOpen size={22} aria-hidden="true" />
        </div>
        <div className="credit-body">
          <h2 id="credit-title" className="credit-title">
            Credit
          </h2>
          <p>
            Based on <em>OctoTools: An Agentic Framework with Extensible Tools for Complex Reasoning</em> by Pan Lu, Bowen Chen,
            Sheng Liu, Rahul Thapa, Joseph Boen and James Zou (Stanford, 2025).
          </p>
          <div className="credit-links">
            <a className="btn btn-sm" href="https://arxiv.org/abs/2502.11271" target="_blank" rel="noreferrer">
              <FileText size={14} aria-hidden="true" /> Paper · arXiv 2502.11271 <ExternalLink size={12} aria-hidden="true" />
            </a>
            <a className="btn btn-sm" href="https://github.com/octotools/octotools" target="_blank" rel="noreferrer">
              <Code size={14} aria-hidden="true" /> Official code · github.com/octotools <ExternalLink size={12} aria-hidden="true" />
            </a>
          </div>
        </div>
      </section>
    </div>
  );
}
