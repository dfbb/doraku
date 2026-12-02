import { describe, expect, it, vi } from "vitest";
import { DorakuApiClient, readInjectedToken } from "../api/client";

describe("DorakuApiClient", () => {
  it("reads injected session token from meta tag", () => {
    const fakeDoc = {
      querySelector: (selector: string) =>
        selector === 'meta[name="doraku-token"]'
          ? ({ getAttribute: () => "tok-abc-123" } as unknown as Element)
          : null,
    };
    expect(readInjectedToken(fakeDoc)).toBe("tok-abc-123");
  });

  it("attaches Bearer token header on JSON requests and query token on download URLs", async () => {
    const mockFetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ status: "ok" }),
    });
    vi.stubGlobal("fetch", mockFetch);

    const client = new DorakuApiClient("http://127.0.0.1:7788", () => "secret-tok");
    const res = await client.get<{ status: string }>("/api/v1/health");
    expect(res.status).toBe("ok");
    expect(mockFetch).toHaveBeenCalledWith(
      "http://127.0.0.1:7788/api/v1/health",
      expect.objectContaining({
        method: "GET",
        headers: expect.objectContaining({
          Authorization: "Bearer secret-tok",
        }),
      }),
    );
    expect(client.downloadUrl("/api/v1/works/w1/download/pptx")).toBe(
      "http://127.0.0.1:7788/api/v1/works/w1/download/pptx?token=secret-tok",
    );
    vi.unstubAllGlobals();
  });
});
