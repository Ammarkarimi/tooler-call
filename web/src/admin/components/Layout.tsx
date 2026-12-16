import { useEffect, useState, type ComponentType } from "react";
import { Link, NavLink, Outlet, useLocation } from "react-router-dom";
import {
  ChartColumn,
  ExternalLink,
  FlaskConical,
  History,
  KeyRound,
  LayoutDashboard,
  LogOut,
  Menu,
  Moon,
  Play,
  Settings,
  Sun,
  Wrench,
  X,
} from "lucide-react";
import { useAuth } from "../lib/auth";
import { useAppData } from "../lib/appdata";
import { useTheme } from "../lib/theme";
import { useConfirm } from "../lib/confirm";

type IconType = ComponentType<{ size?: number; strokeWidth?: number }>;

const NAV: { section: string; items: { to: string; label: string; icon: IconType; end?: boolean }[] }[] = [
  {
    section: "Operate",
    items: [
      { to: "/", label: "Dashboard", icon: LayoutDashboard, end: true },
      { to: "/run", label: "Run workflow", icon: Play },
      { to: "/runs", label: "Runs", icon: History },
    ],
  },
  {
    section: "Configure",
    items: [
      { to: "/keys", label: "API keys", icon: KeyRound },
      { to: "/tools", label: "Tools", icon: Wrench },
    ],
  },
  {
    section: "Measure",
    items: [
      { to: "/benchmarks", label: "Benchmarks", icon: FlaskConical },
      { to: "/usage", label: "Usage", icon: ChartColumn },
    ],
  },
  {
    section: "System",
    items: [{ to: "/settings", label: "Settings", icon: Settings }],
  },
];

export function BrandMark({ size = 28 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 32 32" aria-hidden className="brand-mark">
      <rect width="32" height="32" rx="8" fill="var(--accent)" />
      <circle cx="16" cy="13" r="6.5" fill="none" stroke="var(--on-accent)" strokeWidth="2.4" />
      <path
        d="M9.5 18.5c-1.6 2.6-2.8 4.4-4 5.5M13 19.5c-.6 2.6-1.4 4.6-2.4 6M19 19.5c.6 2.6 1.4 4.6 2.4 6M22.5 18.5c1.6 2.6 2.8 4.4 4 5.5"
        stroke="var(--on-accent)"
        strokeWidth="2.2"
        strokeLinecap="round"
        fill="none"
      />
    </svg>
  );
}

export function KeyStatusPill() {
  const { config } = useAppData();
  if (!config) return <span className="status-pill status-pill-loading">Checking key…</span>;
  return config.api_key_configured ? (
    <Link to="/keys" className="status-pill status-pill-ok" title="An OpenAI API key is configured">
      <span className="status-pill-dot" aria-hidden />
      OpenAI key configured
    </Link>
  ) : (
    <Link to="/keys" className="status-pill status-pill-missing" title="No OpenAI API key: runs cannot start">
      <span className="status-pill-dot" aria-hidden />
      OpenAI key missing
    </Link>
  );
}

export function Layout() {
  const { logout } = useAuth();
  const { config } = useAppData();
  const [theme, toggleTheme] = useTheme();
  const confirm = useConfirm();
  const [menuOpen, setMenuOpen] = useState(false);
  const location = useLocation();

  useEffect(() => setMenuOpen(false), [location.pathname]);

  useEffect(() => {
    if (!menuOpen) return;
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setMenuOpen(false);
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [menuOpen]);

  const appName = config?.app_name || "Tooler";

  const signOut = async () => {
    const ok = await confirm({ title: "Sign out?", message: "You will need the admin password to sign in again.", confirmLabel: "Sign out" });
    if (ok) logout("You have signed out.");
  };

  return (
    <div className="shell">
      <a href="#main" className="skip-link">
        Skip to content
      </a>
      <header className="topbar">
        <button
          className="btn btn-ghost btn-icon topbar-menu"
          onClick={() => setMenuOpen((o) => !o)}
          aria-label={menuOpen ? "Close menu" : "Open menu"}
          aria-expanded={menuOpen}
          aria-controls="sidebar"
        >
          {menuOpen ? <X size={18} /> : <Menu size={18} />}
        </button>
        <Link to="/" className="brand">
          <BrandMark />
          <span className="brand-name">{appName}</span>
          <span className="brand-tag">Admin</span>
        </Link>
        <span className="spacer" />
        <KeyStatusPill />
        <a className="btn btn-ghost btn-sm topbar-link" href="/" target="_blank" rel="noreferrer">
          Open app <ExternalLink size={13} />
        </a>
        <button
          className="btn btn-ghost btn-icon"
          onClick={toggleTheme}
          aria-label={theme === "dark" ? "Switch to light theme" : "Switch to dark theme"}
          title={theme === "dark" ? "Light theme" : "Dark theme"}
        >
          {theme === "dark" ? <Sun size={17} /> : <Moon size={17} />}
        </button>
        <button className="btn btn-ghost btn-icon" onClick={signOut} aria-label="Sign out" title="Sign out">
          <LogOut size={17} />
        </button>
      </header>

      <div className="shell-body">
        <aside id="sidebar" className={menuOpen ? "sidebar open" : "sidebar"} aria-label="Main navigation">
          <nav>
            {NAV.map((group) => (
              <div className="nav-group" key={group.section}>
                <div className="nav-section">{group.section}</div>
                {group.items.map((item) => (
                  <NavLink key={item.to} to={item.to} end={item.end} className={({ isActive }) => (isActive ? "nav-item active" : "nav-item")}>
                    <item.icon size={17} strokeWidth={1.9} />
                    <span>{item.label}</span>
                  </NavLink>
                ))}
              </div>
            ))}
          </nav>
          <div className="sidebar-foot">
            <div className="sidebar-foot-row">
              <KeyStatusPill />
            </div>
            <a className="sidebar-foot-link" href="/" target="_blank" rel="noreferrer">
              Open the user app <ExternalLink size={12} />
            </a>
            <div className="faint small">
              {appName} {config ? `v${config.version}` : ""} · OctoTools (arXiv 2502.11271)
            </div>
          </div>
        </aside>
        {menuOpen && <div className="sidebar-scrim" onClick={() => setMenuOpen(false)} aria-hidden />}
        <main className="content" id="main" tabIndex={-1}>
          <Outlet />
        </main>
      </div>
    </div>
  );
}
