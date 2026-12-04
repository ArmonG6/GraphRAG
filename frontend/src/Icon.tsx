import type { ReactElement } from "react";

// Line icons on a 16px grid, drawn in the text color (styles: .icon).
const ICONS = {
  plus: <path d="M8 3v10M3 8h10" />,
  search: (
    <>
      <circle cx="7" cy="7" r="4.25" />
      <path d="m10.25 10.25 3.5 3.5" />
    </>
  ),
  sidebar: (
    <>
      <rect x="1.75" y="2.75" width="12.5" height="10.5" rx="1.5" />
      <path d="M6 2.75v10.5" />
    </>
  ),
  more: (
    <>
      <circle cx="3.5" cy="8" r="1" fill="currentColor" stroke="none" />
      <circle cx="8" cy="8" r="1" fill="currentColor" stroke="none" />
      <circle cx="12.5" cy="8" r="1" fill="currentColor" stroke="none" />
    </>
  ),
  pencil: <path d="M2.75 13.25l.6-2.9 7.6-7.6a1.4 1.4 0 0 1 2 0l.3.3a1.4 1.4 0 0 1 0 2l-7.6 7.6ZM9.75 4l2.25 2.25" />,
  trash: <path d="M2.75 4.25h10.5M6.25 4.25v-1.5h3.5v1.5M4.25 4.25l.6 9h6.3l.6-9M6.75 6.75v4M9.25 6.75v4" />,
  restore: <path d="M3.5 6.5h6.25a3.25 3.25 0 0 1 0 6.5H6.5M5.75 4.25 3.5 6.5l2.25 2.25" />,
  chevron: <path d="m4.5 6.25 3.5 3.5 3.5-3.5" />,
  check: <path d="m3.25 8.25 3 3 6.5-6.5" />,
  close: <path d="m4 4 8 8M12 4l-8 8" />,
  alert: (
    <>
      <path d="M8 1.75 14.75 13.5H1.25Z" />
      <path d="M8 6.25v3.5M8 11.6v.15" />
    </>
  ),
  users: (
    <>
      <circle cx="6" cy="5.5" r="2.25" />
      <path d="M1.75 13.5c.4-2.5 2-3.75 4.25-3.75s3.85 1.25 4.25 3.75" />
      <path d="M10.5 3.4a2.25 2.25 0 0 1 0 4.2M11.9 9.9c1.25.5 2.05 1.6 2.35 3.6" />
    </>
  ),
  repo: <path d="M3.5 13V3.25a1.5 1.5 0 0 1 1.5-1.5h7.25v9.75H5A1.5 1.5 0 0 0 3.5 13Zm0 0a1.5 1.5 0 0 0 1.5 1.25h7.25" />,
  layers: <path d="m8 2.25 6 3.25-6 3.25-6-3.25ZM2 9.25l6 3.25 6-3.25" />,
  // Projects: a workspace of tiles.
  projects: (
    <>
      <rect x="2.25" y="2.25" width="5" height="5" rx="1" />
      <rect x="8.75" y="2.25" width="5" height="5" rx="1" />
      <rect x="2.25" y="8.75" width="5" height="5" rx="1" />
      <rect x="8.75" y="8.75" width="5" height="5" rx="1" />
    </>
  ),
  // A Jira issue: a ticket with a notch on each side.
  ticket: <path d="M3 4.25h10v2.5a1.25 1.25 0 0 0 0 2.5v2.5H3v-2.5a1.25 1.25 0 0 0 0-2.5ZM6.5 4.25v0M6.5 7.5v1M6.5 10.75v0" />,
  sun: (
    <>
      <circle cx="8" cy="8" r="2.75" />
      <path d="M8 1.5v1.5M8 13v1.5M1.5 8H3M13 8h1.5M3.4 3.4l1.06 1.06M11.54 11.54l1.06 1.06M3.4 12.6l1.06-1.06M11.54 4.46l1.06-1.06" />
    </>
  ),
  moon: <path d="M13.25 9.6A5.5 5.5 0 0 1 6.4 2.75a5.5 5.5 0 1 0 6.85 6.85Z" />,
  monitor: (
    <>
      <rect x="1.75" y="2.75" width="12.5" height="8.5" rx="1" />
      <path d="M5.5 13.75h5M8 11.25v2.5" />
    </>
  ),
  pin: <path d="M5.5 2h5M6.5 2v4.25L4.5 9h7L9.5 6.25V2M8 9v5" />,
  unpin: <path d="M5.5 2h5M6.5 2v4.25L4.5 9h7L9.5 6.25V2M8 9v5M2.5 2.5l11 11" />,
} satisfies Record<string, ReactElement>;

export type IconName = keyof typeof ICONS;

export default function Icon({ name }: { name: IconName }) {
  return (
    <svg className="icon" viewBox="0 0 16 16" aria-hidden>
      {ICONS[name]}
    </svg>
  );
}
