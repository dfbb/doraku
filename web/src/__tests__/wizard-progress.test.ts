import { describe, expect, it } from "vitest";
import { parseDeepLink, shouldAutoEnterWizard } from "../api/deepLink";
import {
  formatCookieBadge,
  getAgentReachButtonLabels,
  isSupportedPersonalFilePath,
  normalizeUploadRelativePath,
  parseOwnerNamesInput,
  resolvePipelineSourcesFromPlugins,
  STEP3_CHANNEL_ORDER,
} from "../components/OnboardingWizardFlow";
import {
  mergeRssEntriesPage,
  RSS_SUMMARY_MAX_CHARS,
  truncateRssSummary,
} from "../pages/TodayReadingPage";
import {
  computeBarSegments,
  filterCheckpoints,
  formatTokenCount,
  getPipelineActionAvailability,
} from "../pages/ProgressPage";
import { normalizeFontSize, normalizeThemeMode } from "../styles/preferences";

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
    expect(getAgentReachButtonLabels(false)).toEqual({
      loginLabel: "使用 Agent-Reach 登录",
      syncLabel: "同步登录态",
    });
    expect(getAgentReachButtonLabels(true)).toEqual({
      loginLabel: "重新登录",
      syncLabel: "刷新登录态",
    });
  });

  it("omits rss from Step 3 channel picker and always includes rss by default", () => {
    expect(STEP3_CHANNEL_ORDER).not.toContain("rss");
    expect(STEP3_CHANNEL_ORDER).toContain("zhihu");
    expect(
      resolvePipelineSourcesFromPlugins([
        { id: "rss", display_name: "RSS", stage: "M1", enabled: false, status: "ready" },
        { id: "zhihu", display_name: "Zhihu", stage: "M2", enabled: true, status: "ready" },
        { id: "active_search", display_name: "Search", stage: "M2", enabled: true, status: "ready" },
        { id: "weibo", display_name: "Weibo", stage: "M2", enabled: false, status: "unconfigured" },
      ]),
    ).toEqual(["rss", "zhihu"]);
    expect(resolvePipelineSourcesFromPlugins([])).toEqual(["rss"]);
  });

  it("truncates RSS summaries cleanly to 300 characters max", () => {
    expect(truncateRssSummary("")).toBe("");
    expect(truncateRssSummary("  <p>Hello   <b>World</b></p>  ")).toBe("Hello World");
    const exact300 = "汉".repeat(RSS_SUMMARY_MAX_CHARS);
    expect(truncateRssSummary(exact300)).toBe(exact300);
    const longText = `<p>${"字".repeat(420)}</p>`;
    const out = truncateRssSummary(longText);
    expect(out.endsWith("…")).toBe(true);
    expect(Array.from(out).length).toBe(RSS_SUMMARY_MAX_CHARS + 1);
  });

  it("merges paginated RSS entries without duplicates on append", () => {
    const page1 = [{ id: "e1", title: "One" }, { id: "e2", title: "Two" }];
    const page2 = [{ id: "e2", title: "Two" }, { id: "e3", title: "Three" }];
    expect(mergeRssEntriesPage(page1, page2, true)).toEqual([
      { id: "e1", title: "One" },
      { id: "e2", title: "Two" },
      { id: "e3", title: "Three" },
    ]);
    expect(mergeRssEntriesPage(page1, page2, false)).toEqual(page2);
  });
});

describe("computeBarSegments", () => {
  it("computes clamped percentages for horizontal crawl/compile bars", () => {
    expect(computeBarSegments(0, 0, 0)).toEqual({ donePct: 0, failedPct: 0, pctLabel: 0 });
    expect(computeBarSegments(6, 2, 10)).toEqual({ donePct: 60, failedPct: 20, pctLabel: 80 });
    expect(computeBarSegments(12, 1, 10)).toEqual({ donePct: 100, failedPct: 0, pctLabel: 100 });
    expect(computeBarSegments(-3, 2, 10)).toEqual({ donePct: 0, failedPct: 20, pctLabel: 20 });
    expect(computeBarSegments(7, 5, 10)).toEqual({ donePct: 70, failedPct: 30, pctLabel: 100 });
  });

  it("filters checkpoints by status group and lane", () => {
    const items = [
      { lane: "crawl", stage: "crawl_item", item_key: "a", source_id: "x", status: "failed", title: "A", error_msg: "err", retry_count: 1, updated_at: "" },
      { lane: "compile", stage: "rate", item_key: "b", source_id: "x", status: "running", title: "B", error_msg: "", retry_count: 0, updated_at: "" },
      { lane: "compile", stage: "extract", item_key: "c", source_id: "x", status: "pending", title: "C", error_msg: "", retry_count: 0, updated_at: "" },
      { lane: "import", stage: "import_personal", item_key: "d", source_id: "personal", status: "done", title: "D", error_msg: "", retry_count: 0, updated_at: "" },
      { lane: "draft", stage: "draft_focus", item_key: "e", source_id: "", status: "skipped", title: "E", error_msg: "", retry_count: 0, updated_at: "" },
    ];
    expect(filterCheckpoints(items, "all", "all")).toHaveLength(5);
    expect(filterCheckpoints(items, "failed", "all").map((x) => x.item_key)).toEqual(["a"]);
    expect(filterCheckpoints(items, "active", "all").map((x) => x.item_key)).toEqual(["b", "c"]);
    expect(filterCheckpoints(items, "done", "all").map((x) => x.item_key)).toEqual(["d", "e"]);
    expect(filterCheckpoints(items, "active", "compile").map((x) => x.item_key)).toEqual(["b", "c"]);
  });

  it("aligns resume and retry-all button availability with backend pipeline state machine", () => {
    expect(getPipelineActionAvailability(undefined, 0)).toEqual({ canResume: false, canRetryAll: false });
    expect(getPipelineActionAvailability("idle", 0)).toEqual({ canResume: false, canRetryAll: false });
    expect(getPipelineActionAvailability("running", 3)).toEqual({ canResume: false, canRetryAll: false });
    expect(getPipelineActionAvailability("awaiting_media", 0)).toEqual({ canResume: false, canRetryAll: false });
    expect(getPipelineActionAvailability("completed", 0)).toEqual({ canResume: false, canRetryAll: false });
    expect(getPipelineActionAvailability("paused", 0)).toEqual({ canResume: true, canRetryAll: false });
    expect(getPipelineActionAvailability("paused", 2)).toEqual({ canResume: true, canRetryAll: true });
    expect(getPipelineActionAvailability("completed_with_errors", 1)).toEqual({ canResume: true, canRetryAll: true });
    expect(getPipelineActionAvailability("failed", 0)).toEqual({ canResume: true, canRetryAll: true });
  });

  it("formats token counts and normalizes font size / theme display preferences", () => {
    expect(formatTokenCount(0)).toBe("0");
    expect(formatTokenCount(842)).toBe("842");
    expect(formatTokenCount(12345)).toBe("12,345");
    expect(formatTokenCount(1_500_000)).toBe("1.50M");
    expect(formatTokenCount(undefined)).toBe("0");

    expect(normalizeFontSize(null)).toBe("medium");
    expect(normalizeFontSize("small")).toBe("small");
    expect(normalizeFontSize("large")).toBe("large");
    expect(normalizeFontSize("bogus")).toBe("medium");

    expect(normalizeThemeMode(null)).toBe("light");
    expect(normalizeThemeMode("dark")).toBe("dark");
    expect(normalizeThemeMode("light")).toBe("light");
    expect(normalizeThemeMode("sepia")).toBe("light");
  });
});
