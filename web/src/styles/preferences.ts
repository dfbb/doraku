export type FontSizeOption = "small" | "medium" | "large";
export type ThemeMode = "light" | "dark";

export const FONT_SIZE_STORAGE_KEY = "doraku-font-size";
export const THEME_STORAGE_KEY = "doraku-theme";

export function normalizeFontSize(raw: string | null | undefined): FontSizeOption {
  if (raw === "small" || raw === "medium" || raw === "large") {
    return raw;
  }
  return "medium";
}

export function normalizeThemeMode(raw: string | null | undefined): ThemeMode {
  if (raw === "dark" || raw === "light") {
    return raw;
  }
  return "light";
}

export function loadFontSize(): FontSizeOption {
  try {
    if (typeof window === "undefined" || !window.localStorage) return "medium";
    return normalizeFontSize(window.localStorage.getItem(FONT_SIZE_STORAGE_KEY));
  } catch {
    return "medium";
  }
}

export function loadThemeMode(): ThemeMode {
  try {
    if (typeof window === "undefined" || !window.localStorage) return "light";
    return normalizeThemeMode(window.localStorage.getItem(THEME_STORAGE_KEY));
  } catch {
    return "light";
  }
}

export function applyDisplayPreferences(fontSize: FontSizeOption, theme: ThemeMode): void {
  if (typeof document !== "undefined" && document.documentElement) {
    document.documentElement.dataset.fontSize = fontSize;
    document.documentElement.dataset.theme = theme;
  }
  try {
    if (typeof window !== "undefined" && window.localStorage) {
      window.localStorage.setItem(FONT_SIZE_STORAGE_KEY, fontSize);
      window.localStorage.setItem(THEME_STORAGE_KEY, theme);
    }
  } catch {
    // Ignore storage quota or private mode failures
  }
}
