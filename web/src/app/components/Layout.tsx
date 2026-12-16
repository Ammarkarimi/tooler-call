import { BookOpen, ExternalLink, History, Menu, Plus, Shapes, TriangleAlert, Wrench, X } from "lucide-react";
import { useEffect, useState } from "react";
import { Link, NavLink, Outlet, useLocation } from "react-router-dom";
import { useAppConfig } from "../context/AppContext";
import { Logo } from "./Logo";
import { ThemeToggle } from "./ThemeToggle";

const NAV = [
  { to: "/", label: "New task", icon: Plus, end: true },
  { to: "/history", label: "History", icon: History, end: false },
  { to: "/tools", label: "Tools", icon: Wrench, end: false },
  { to: "/about", label: "How it works", icon: Shapes, end: false },
];

function Header() {
  const { config } = useAppConfig();
  const [open, setOpen] = useState(false);
  const location = useLocation();

  useEffect(() => setOpen(false), [location.pathname]);
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);

  // Runs are part of the "History" section.
  const isRunPage = location.pathname.startsWith("/runs/");

  return (
    <header className="app-header">
      <div className="container app-header-inner">
        <Link to="/" className="brand" aria-label={`${config.app_name} home`}>
          <Logo size={28} />
          <span className="brand-name">{config.app_name}</span>
        </Link>
        <nav className="main-nav" aria-label="Main">
          {NAV.map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              end={item.end}
              className={({ isActive }) =>
                `nav-link ${isActive || (item.to === "/history" && isRunPage) ? "active" : ""}`
              }
            >
              {item.label}
            </NavLink>
          ))}
        </nav>
        <div className="header-actions">
          <a className="btn btn-ghost btn-sm admin-link" href="/admin/" title="Open the Admin app">
            Admin
            <ExternalLink size={13} aria-hidden="true" />
          </a>
          <ThemeToggle />
          <button
            type="button"
            className="btn btn-ghost btn-icon icon-btn menu-btn"
            aria-label={open ? "Close menu" : "Open menu"}
            aria-expanded={open}
            aria-controls="mobile-nav"
            onClick={() => setOpen((o) => !o)}
          >
            {open ? <X size={20} aria-hidden="true" /> : <Menu size={20} aria-hidden="true" />}
          </button>
        </div>
      </div>
      {open && (
        <nav id="mobile-nav" className="mobile-nav" aria-label="Main">
          {NAV.map((item) => {
            const Icon = item.icon;
            return (
              <NavLink
                key={item.to}
                to={item.to}
                end={item.end}
                className={({ isActive }) =>
                  `mobile-nav-link ${isActive || (item.to === "/history" && isRunPage) ? "active" : ""}`
                }
              >
                <Icon size={18} aria-hidden="true" />
                {item.label}
              </NavLink>
            );
          })}
          <a className="mobile-nav-link" href="/admin/">
            <ExternalLink size={18} aria-hidden="true" />
            Admin app
          </a>
        </nav>
      )}
    </header>
  );
}

function Banners() {
  const { config } = useAppConfig();
  if (config.api_key_configured) return null;
  return (
    <div className="banner banner-warning" role="status">
      <div className="container banner-inner">
        <TriangleAlert size={18} className="banner-icon" aria-hidden="true" />
        <div className="banner-text">
          <strong>No OpenAI API key yet — an admin needs to add one in the Admin app.</strong>{" "}
          {config.admin_setup_required ? (
            <span>
              First-time setup is needed: the admin opens the one-time setup link printed in the server console, chooses a
              password, then adds the key.
            </span>
          ) : (
            <span>You can look around, but new tasks can’t start until a key is configured.</span>
          )}
        </div>
        <a className="btn btn-sm banner-btn" href="/admin/">
          {config.admin_setup_required ? "Set up in Admin" : "Open Admin app"}
          <ExternalLink size={13} aria-hidden="true" />
        </a>
      </div>
    </div>
  );
}

function Footer() {
  const { config } = useAppConfig();
  return (
    <footer className="app-footer">
      <div className="container app-footer-inner">
        <span className="faint">
          {config.app_name} {config.version ? `v${config.version}` : ""}
        </span>
        <span className="faint">
          A reimplementation of{" "}
          <a href="https://arxiv.org/abs/2502.11271" target="_blank" rel="noreferrer">
            OctoTools
          </a>{" "}
          (Lu et al., 2025)
        </span>
        <Link to="/about" className="footer-link">
          <BookOpen size={14} aria-hidden="true" />
          How it works
        </Link>
      </div>
    </footer>
  );
}

export function Layout() {
  const { authEpoch } = useAppConfig();
  const location = useLocation();
  useEffect(() => {
    // New page → start at the top (run pages manage their own scrolling).
    window.scrollTo({ top: 0 });
  }, [location.pathname]);
  return (
    <div className="app">
      <a className="skip-link" href="#main">
        Skip to content
      </a>
      <Header />
      <Banners />
      <main id="main" className="app-main" key={authEpoch} tabIndex={-1}>
        <Outlet />
      </main>
      <Footer />
    </div>
  );
}
