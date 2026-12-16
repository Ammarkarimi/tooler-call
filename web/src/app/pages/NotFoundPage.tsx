import { ArrowLeft, Compass } from "lucide-react";
import { Link, useLocation } from "react-router-dom";
import { EmptyState } from "../components/ui";
import { useDocumentTitle } from "../hooks/useDocumentTitle";

export function NotFoundPage() {
  useDocumentTitle("Page not found");
  const location = useLocation();
  return (
    <div className="container page notfound">
      <div className="notfound-code" aria-hidden="true">
        404
      </div>
      <EmptyState
        icon={Compass}
        title="This page doesn’t exist"
        action={
          <div className="row-wrap center">
            <Link to="/" className="btn btn-primary">
              <ArrowLeft size={15} aria-hidden="true" /> Start a new task
            </Link>
            <Link to="/history" className="btn">
              View history
            </Link>
          </div>
        }
      >
        Nothing lives at <code>{location.pathname}</code>. The link may be mistyped, or the page has moved.
      </EmptyState>
    </div>
  );
}
