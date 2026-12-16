import { Link, useLocation } from "react-router-dom";
import { Compass } from "lucide-react";
import { useDocumentTitle } from "../lib/hooks";

export function NotFoundPage() {
  useDocumentTitle("Not found");
  const location = useLocation();
  return (
    <div className="page">
      <div className="card not-found">
        <div className="not-found-icon" aria-hidden>
          <Compass size={26} />
        </div>
        <div className="not-found-code">404</div>
        <h1>This page does not exist</h1>
        <p className="muted">
          Nothing lives at <code>/admin{location.pathname}</code>. It may have moved, or the link is mistyped.
        </p>
        <div className="row" style={{ justifyContent: "center" }}>
          <Link to="/" className="btn btn-primary">
            Go to the dashboard
          </Link>
          <Link to="/runs" className="btn">
            Browse runs
          </Link>
        </div>
      </div>
    </div>
  );
}
