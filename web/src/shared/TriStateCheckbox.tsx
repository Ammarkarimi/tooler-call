import { useEffect, useRef } from "react";

/** A native checkbox that can also show "some selected" (indeterminate, announced as "mixed"). */
export function TriStateCheckbox({
  state,
  onChange,
  disabled,
  label,
  className,
  id,
}: {
  state: "all" | "some" | "none";
  /** Called with true to select all, false to select none. */
  onChange: (selectAll: boolean) => void;
  disabled?: boolean;
  /** Accessible name (the checkbox has no visible label of its own). */
  label: string;
  className?: string;
  id?: string;
}) {
  const ref = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (ref.current) ref.current.indeterminate = state === "some";
  }, [state]);
  return (
    <input
      ref={ref}
      id={id}
      type="checkbox"
      className={className}
      checked={state === "all"}
      aria-checked={state === "some" ? "mixed" : state === "all"}
      onChange={() => onChange(state !== "all")}
      disabled={disabled}
      aria-label={label}
      title={label}
    />
  );
}
