import { describe, expect, it } from "vitest";
import { parseDeepLink, resolveTabAfterPageLoad } from "../api/deepLink";

describe("parseDeepLink", () => {
  it("parses reading doc deep links and wiki sub-tab deep links", () => {
    expect(parseDeepLink("/reading", "?doc=doc_123&anchor=p04")).toEqual({
      route: "reading",
      docId: "doc_123",
      anchor: "p04",
      wikiTab: "focus",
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
    expect(parseDeepLink("/wiki", "?tab=outputs")).toEqual({
      route: "wiki",
      docId: null,
      anchor: "",
      wikiTab: "outputs",
      proposalId: null,
    });
    expect(parseDeepLink("/wiki", "?tab=methodology")).toEqual({
      route: "wiki",
      docId: null,
      anchor: "",
      wikiTab: "methodology",
      proposalId: null,
    });
    expect(parseDeepLink("/wiki", "?tab=worldview")).toEqual({
      route: "wiki",
      docId: null,
      anchor: "",
      wikiTab: "worldview",
      proposalId: null,
    });
    expect(parseDeepLink("/wiki", "?tab=pages")).toEqual({
      route: "wiki",
      docId: null,
      anchor: "",
      wikiTab: "focus",
      proposalId: null,
    });
  });

  it("preserves proposals/viewpoints deep-link tab unless explicitly switching to focus", () => {
    expect(resolveTabAfterPageLoad("proposals", false)).toBe("proposals");
    expect(resolveTabAfterPageLoad("viewpoints", false)).toBe("viewpoints");
    expect(resolveTabAfterPageLoad("proposals", true)).toBe("focus");
  });
});
