import Icon, { type IconName } from "./Icon";
import { useTheme, type ThemeChoice } from "./theme";

const OPTIONS: { choice: ThemeChoice; label: string; icon: IconName }[] = [
  { choice: "system", label: "System", icon: "monitor" },
  { choice: "light", label: "Light", icon: "sun" },
  { choice: "dark", label: "Dark", icon: "moon" },
];

/** System / Light / Dark, as three joined buttons. */
export default function ThemeSwitch() {
  const [theme, setTheme] = useTheme();
  return (
    <div className="theme-switch" role="radiogroup" aria-label="Appearance">
      {OPTIONS.map(({ choice, label, icon }) => (
        <button
          key={choice}
          role="radio"
          aria-checked={theme === choice}
          className={theme === choice ? "selected" : undefined}
          onClick={() => setTheme(choice)}
          title={choice === "system" ? "Match your computer's setting" : `${label} mode`}
        >
          <Icon name={icon} />
          <span>{label}</span>
        </button>
      ))}
    </div>
  );
}
