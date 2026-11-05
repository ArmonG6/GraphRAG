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
