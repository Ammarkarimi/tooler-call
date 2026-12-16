import { useId } from "react";

/** The octopus mark (same drawing as /favicon.svg). */
export function Logo({ size = 28, className }: { size?: number; className?: string }) {
  const id = `logo-${useId().replace(/:/g, "")}`;
  return (
    <svg
      className={className}
      width={size}
      height={size}
      viewBox="0 0 64 64"
      role="img"
      aria-hidden="true"
      focusable="false"
    >
      <defs>
        <linearGradient id={id} x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stopColor="#7c5cff" />
          <stop offset="1" stopColor="#5a36f0" />
        </linearGradient>
      </defs>
      <rect width="64" height="64" rx="15" fill={`url(#${id})`} />
      <circle cx="32" cy="26" r="13" fill="#fff" />
      <circle cx="27" cy="25" r="2.6" fill="#5a36f0" />
      <circle cx="37" cy="25" r="2.6" fill="#5a36f0" />
      <path
        d="M17 40c2 8 6 12 9 12M25 41c0 7 2 11 4 13M39 41c0 7-2 11-4 13M47 40c-2 8-6 12-9 12"
        stroke="#fff"
        strokeWidth="4"
        strokeLinecap="round"
        fill="none"
      />
    </svg>
  );
}
