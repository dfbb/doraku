import { describe, expect, it } from "vitest";
import { parseDeepLink, resolveTabAfterPageLoad } from "../api/deepLink";

describe("parseDeepLink", () => {
  it("parses reading doc deep links and proposal wiki deep links", () => {
    expect(parseDeepLink("/reading", "?doc=doc_123&anchor=p04")).toEqual({
      route: "reading",
      docId: "doc_123",
      anchor: "p04",
      wikiTab: "pages",
      proposalId: null,
    });
    expect(parseDeepLink("/wiki", "?proposal=prop_456")).toEqual({
      route: "wiki",
      docId: null,
      anchor: "",
      wikiTab: "proposals",
      proposalId: "prop_456",
    });
    expect(parseDeepLink("/wiki", "?tab=viewpoints")).toEqual({
      route: "wiki",
      docId: null,
      anchor: "",
      wikiTab: "viewpoints",
      proposalId: null,
    });
  });

  it("preserves proposals/viewpoints deep-link tab during background wiki page preload", () => {
    expect(resolveTabAfterPageLoad("proposals", false)).toBe("proposals");
    expect(resolveTabAfterPageLoad("viewpoints", false)).toBe("viewpoints");
    expect(resolveTabAfterPageLoad("proposals", true)).toBe("pages");
  });
});
