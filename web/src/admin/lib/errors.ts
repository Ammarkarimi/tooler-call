import { ApiError } from "@shared/api";

/** Human-friendly text for an error thrown by the API client. */
export function errorMessage(err: unknown, fallback = "Something went wrong."): string {
  if (err instanceof ApiError) {
    switch (err.code) {
      case "network_error":
        return "Cannot reach the Tooler server. Is it running?";
      case "rate_limited":
        return err.message || "Too many attempts. Wait a minute and try again.";
      case "invalid_password":
        return "That password is not correct.";
      case "invalid_setup_code":
        return "That setup code is not valid. Check the server console or setup_code.txt.";
      case "invalid_api_key":
        return err.message || "OpenAI rejected this key. Check that you copied it completely.";
      case "no_api_key":
        return "No OpenAI API key is configured yet. Add one on the API keys page.";
      default:
        return err.message || fallback;
    }
  }
  if (err instanceof Error) return err.message || fallback;
  return fallback;
}

export function isApiError(err: unknown, status?: number, code?: string): err is ApiError {
  if (!(err instanceof ApiError)) return false;
  if (status !== undefined && err.status !== status) return false;
  if (code !== undefined && err.code !== code) return false;
  return true;
}
