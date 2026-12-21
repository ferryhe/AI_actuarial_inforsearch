import { useState, useEffect, useCallback } from "react";

const SYSTEM_THEME = "(prefers-color-scheme: dark)";

export function useTheme() {
  const [preference, setPreference] = useState(() => localStorage.getItem("theme"));
  const [systemDark, setSystemDark] = useState(() => window.matchMedia(SYSTEM_THEME).matches);
  const theme = preference === "dark" || preference === "light" ? preference : systemDark ? "dark" : "light";

  useEffect(() => {
    document.documentElement.classList.toggle("dark", theme === "dark");
  }, [theme]);
  useEffect(() => {
    const systemTheme = window.matchMedia(SYSTEM_THEME);
    const updateSystem = () => setSystemDark(systemTheme.matches);
    const restore = () => {
      setPreference(localStorage.getItem("theme"));
      updateSystem();
    };
    systemTheme.addEventListener("change", updateSystem);
    window.addEventListener("pageshow", restore);
    return () => {
      systemTheme.removeEventListener("change", updateSystem);
      window.removeEventListener("pageshow", restore);
    };
  }, []);

  const toggleTheme = useCallback(() => {
    const next = theme === "dark" ? "light" : "dark";
    localStorage.setItem("theme", next);
    setPreference(next);
  }, [theme]);

  return { theme, toggleTheme };
}
