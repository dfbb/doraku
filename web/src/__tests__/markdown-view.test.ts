import { describe, expect, it } from "vitest";
import { resolveImageSrc, resolveSafeHref } from "../components/MarkdownView";

describe("MarkdownView URL & asset resolution", () => {
  it("unwraps zhihu redirect links and blocks dangerous schemes", () => {
    expect(resolveSafeHref("https://link.zhihu.com/?target=https%3A//github.com/junegunn/fzf")).toBe(
      "https://github.com/junegunn/fzf",
    );
    expect(resolveSafeHref("javascript:alert(1)")).toBeNull();
    expect(resolveSafeHref("data:text/html,<script>alert(1)</script>")).toBeNull();
  });

  it("maps vault-relative asset paths to authenticated API asset URLs and rejects traversal", () => {
    const mockDownload = (p: string) => `${p}?token=tok123`;
    expect(resolveImageSrc("../../assets/doc_abc/img_01.jpg", mockDownload)).toBe(
      "/api/v1/assets/doc_abc/img_01.jpg?token=tok123",
    );
    expect(resolveImageSrc("raw/assets/doc_abc/img_02.png", mockDownload)).toBe(
      "/api/v1/assets/doc_abc/img_02.png?token=tok123",
    );
    expect(resolveImageSrc("../../assets/../wiki/index.md", mockDownload)).toBeNull();
  });
});
