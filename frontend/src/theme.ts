// Light, dark, or the computer's setting (the default). The choice is kept in this browser and
// set as data-theme on <html>, which styles.css reads; index.html applies it before the page
// draws, so dark mode doesn't flash white on load.

import { useEffect, useState } from "react";

export type ThemeChoice = "system" | "light" | "dark";

// Also read by the script in index.html: keep the two in sync.
const THEME_KEY = "contribution-intelligence.theme.v1";

export function loadTheme(): ThemeChoice {
  try {
    const saved = localStorage.getItem(THEME_KEY);
    return saved === "light" || saved === "dark" ? saved : "system";
  } catch {
    return "system";
  }
}

function applyTheme(choice: ThemeChoice) {
  const root = document.documentElement;
  if (choice === "system") delete root.dataset.theme;
  else root.dataset.theme = choice;
  try {
    if (choice === "system") localStorage.removeItem(THEME_KEY);
    else localStorage.setItem(THEME_KEY, choice);
  } catch {
    // Not saved; the choice lasts until the page is reloaded.
  }
}

/** The theme choice, applied and remembered whenever it changes. */
export function useTheme(): [ThemeChoice, (choice: ThemeChoice) => void] {
  const [choice, setChoice] = useState(loadTheme);
  useEffect(() => applyTheme(choice), [choice]);
  return [choice, setChoice];
}
