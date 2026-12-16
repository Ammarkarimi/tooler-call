import type { ReactNode } from "react";
import { BrowserRouter, Navigate, Route, Routes, useLocation } from "react-router-dom";
import { LoaderCircle } from "lucide-react";
import { Layout } from "./components/Layout";
import { AppDataProvider } from "./lib/appdata";
import { AuthProvider, rememberReturnTo, useAuth } from "./lib/auth";
import { ConfirmProvider } from "./lib/confirm";
import { ToastProvider } from "./lib/toast";
import { LoginPage, OfflineScreen, SetupPage } from "./pages/AuthPages";
import { BenchmarksPage } from "./pages/BenchmarksPage";
import { DashboardPage } from "./pages/DashboardPage";
import { JobDetailPage } from "./pages/JobDetailPage";
import { KeysPage } from "./pages/KeysPage";
import { NotFoundPage } from "./pages/NotFoundPage";
import { OnboardingPage } from "./pages/OnboardingPage";
import { RunDetailPage } from "./pages/RunDetailPage";
import { RunsPage } from "./pages/RunsPage";
import { RunWorkflowPage } from "./pages/RunWorkflowPage";
import { SettingsPage } from "./pages/SettingsPage";
import { ToolsPage } from "./pages/ToolsPage";
import { UsagePage } from "./pages/UsagePage";

function FullScreenLoader() {
  return (
    <div className="fullscreen-center" role="status">
      <LoaderCircle size={22} className="spin faint" aria-hidden />
      <span className="sr-only">Loading</span>
    </div>
  );
}

/** Only render children for a signed-in admin; otherwise send to setup or login. */
function RequireAdmin({ children }: { children: ReactNode }) {
  const { phase, retry } = useAuth();
  const location = useLocation();
  if (phase === "loading") return <FullScreenLoader />;
  if (phase === "offline") return <OfflineScreen onRetry={retry} />;
  if (phase === "setup") return <Navigate to={`/setup${location.search}`} replace />;
  if (phase === "anonymous") {
    const from = location.pathname + location.search;
    rememberReturnTo(from);
    return <Navigate to="/login" replace state={{ from }} />;
  }
  return <AppDataProvider>{children}</AppDataProvider>;
}

function PublicOnly({ children }: { children: ReactNode }) {
  const { phase, retry } = useAuth();
  if (phase === "loading") return <FullScreenLoader />;
  if (phase === "offline") return <OfflineScreen onRetry={retry} />;
  return <>{children}</>;
}

export function App() {
  return (
    <BrowserRouter basename="/admin">
      <ToastProvider>
        <ConfirmProvider>
          <AuthProvider>
            <Routes>
              <Route path="/setup" element={<PublicOnly><SetupPage /></PublicOnly>} />
              <Route path="/login" element={<PublicOnly><LoginPage /></PublicOnly>} />
              <Route path="/onboarding" element={<RequireAdmin><OnboardingPage /></RequireAdmin>} />
              <Route element={<RequireAdmin><Layout /></RequireAdmin>}>
                <Route index element={<DashboardPage />} />
                <Route path="run" element={<RunWorkflowPage />} />
                <Route path="runs" element={<RunsPage />} />
                <Route path="runs/:id" element={<RunDetailPage />} />
                <Route path="keys" element={<KeysPage />} />
                <Route path="tools" element={<ToolsPage />} />
                <Route path="benchmarks" element={<BenchmarksPage />} />
                <Route path="benchmarks/jobs/:id" element={<JobDetailPage />} />
                <Route path="usage" element={<UsagePage />} />
                <Route path="settings" element={<SettingsPage />} />
                <Route path="*" element={<NotFoundPage />} />
              </Route>
            </Routes>
          </AuthProvider>
        </ConfirmProvider>
      </ToastProvider>
    </BrowserRouter>
  );
}
