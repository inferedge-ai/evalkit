import {
  createContext,
  useContext,
  useEffect,
  useState,
  useSyncExternalStore,
} from "react";
import type { ReactNode } from "react";

type Theme = "light" | "dark";

export type ThemeChoice = "system" | Theme;

const KEY = "devtools.theme";
const DARK_QUERY = "(prefers-color-scheme: dark)";

const Ctx = createContext<{
  theme: Theme;
  toggle: () => void;
  choice: ThemeChoice;
  setChoice: (choice: ThemeChoice) => void;
}>({
  theme: "light",
  toggle: () => {},
  choice: "system",
  setChoice: () => {},
});

export function useTheme() {
  return useContext(Ctx);
}

export function monacoTheme(theme: Theme): string {
  return theme === "dark" ? "vs-dark" : "light";
}

function subscribeToSystemTheme(onChange: () => void) {
  const query = matchMedia(DARK_QUERY);
  query.addEventListener("change", onChange);
  return () => query.removeEventListener("change", onChange);
}

function readSystemTheme(): Theme {
  return matchMedia(DARK_QUERY).matches ? "dark" : "light";
}

export function ThemeProvider({ children }: { children: ReactNode }) {
  const [choice, setChoice] = useState<ThemeChoice>(() => {
    const saved = localStorage.getItem(KEY);
    return saved === "light" || saved === "dark" ? saved : "system";
  });
  const systemTheme = useSyncExternalStore(
    subscribeToSystemTheme,
    readSystemTheme,
  );
  const theme = choice === "system" ? systemTheme : choice;

  useEffect(() => {
    document.documentElement.classList.toggle("dark", theme === "dark");
  }, [theme]);

  useEffect(() => {
    localStorage.setItem(KEY, choice);
  }, [choice]);

  return (
    <Ctx.Provider
      value={{
        theme,
        toggle: () => setChoice(theme === "dark" ? "light" : "dark"),
        choice,
        setChoice,
      }}
    >
      {children}
    </Ctx.Provider>
  );
}
