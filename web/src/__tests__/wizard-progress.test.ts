import { describe, expect, it } from "vitest";
import { parseDeepLink, shouldAutoEnterWizard } from "../api/deepLink";
import {
  formatCookieBadge,
  isSupportedPersonalFilePath,
  normalizeUploadRelativePath,
  parseOwnerNamesInput,
  resolvePipelineSourcesFromPlugins,
} from "../components/OnboardingWizardFlow";

describe("Wizard routing and progress helpers", () => {
  it("parses /progress deep link as progress route", () => {
    expect(parseDeepLink("/progress", "").route).toBe("progress");
  });

  it("auto-enters wizard only on first run without explicit deep link", () => {
    expect(shouldAutoEnterWizard(false, parseDeepLink("/", ""), "/")).toBe(true);
    expect(shouldAutoEnterWizard(true, parseDeepLink("/", ""), "/")).toBe(false);
    expect(shouldAutoEnterWizard(false, parseDeepLink("/reading", "?doc=doc_1"), "/reading")).toBe(false);
    expect(shouldAutoEnterWizard(false, parseDeepLink("/wiki", "?proposal=prop_1"), "/wiki")).toBe(false);
    expect(shouldAutoEnterWizard(false, parseDeepLink("/progress", ""), "/progress")).toBe(false);
  });

  it("filters supported personal folder uploads and normalizes relative paths", () => {
    expect(isSupportedPersonalFilePath("personal/caifang/talk.md")).toBe(true);
    expect(isSupportedPersonalFilePath("personal/think/note.EPUB")).toBe(true);
    expect(isSupportedPersonalFilePath("personal/.DS_Store")).toBe(false);
    expect(isSupportedPersonalFilePath("personal/.git/config")).toBe(false);
    expect(isSupportedPersonalFilePath("personal/node_modules/pkg/readme.md")).toBe(false);
    expect(isSupportedPersonalFilePath("personal/image.png")).toBe(false);

    expect(
      normalizeUploadRelativePath({
        webkitRelativePath: "\\personal\\speech\\deck.markdown",
        name: "deck.markdown",
      }),
    ).toBe("personal/speech/deck.markdown");
  });

  it("parses owner names, pipeline sources, and cookie badges", () => {
    expect(parseOwnerNamesInput("方汉, Han；Alex\n")).toEqual(["方汉", "Han", "Alex"]);
    expect(
      resolvePipelineSourcesFromPlugins([
        { id: "rss", display_name: "RSS", stage: "M1", enabled: true, status: "ready" },
        { id: "zhihu", display_name: "Zhihu", stage: "M2", enabled: true, status: "ready" },
        { id: "active_search", display_name: "Search", stage: "M2", enabled: true, status: "ready" },
        { id: "weibo", display_name: "Weibo", stage: "M2", enabled: false, status: "unconfigured" },
      ]),
    ).toEqual(["rss", "zhihu"]);

    expect(
      formatCookieBadge({ platform: "x", valid_count: 4, expired_count: 0, has_auth: true }),
    ).toEqual({ text: "已登录 · 4 条有效 Cookie", tone: "ok" });
    expect(
      formatCookieBadge({ platform: "x", valid_count: 0, expired_count: 2, has_auth: false }),
    ).toEqual({ text: "已过期（2 条）", tone: "warn" });
    expect(formatCookieBadge(undefined)).toEqual({ text: "未登录", tone: "warn" });
  });
});
