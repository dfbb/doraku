export interface SseEvent {
  type?: string;
  event?: string;
  delta?: string;
  error?: string;
  work_id?: string;
  pptx_path?: string;
  [key: string]: unknown;
}

export function readInjectedToken(doc: Pick<Document, "querySelector"> = document): string {
  const meta = doc.querySelector('meta[name="doraku-token"]');
  return meta?.getAttribute("content")?.trim() ?? "";
}

export class DorakuApiClient {
  private readonly baseUrl: string;
  private readonly tokenProvider: () => string;

  constructor(baseUrl = "", tokenProvider: () => string = () => readInjectedToken()) {
    this.baseUrl = baseUrl.replace(/\/+$/, "");
    this.tokenProvider = tokenProvider;
  }

  get token(): string {
    return this.tokenProvider();
  }

  private authHeaders(extra?: Record<string, string>): Record<string, string> {
    const headers: Record<string, string> = { ...(extra ?? {}) };
    const tok = this.token;
    if (tok) {
      headers["Authorization"] = `Bearer ${tok}`;
    }
    return headers;
  }

  async requestJson<T>(path: string, init: RequestInit = {}): Promise<T> {
    const isFormData = typeof FormData !== "undefined" && init.body instanceof FormData;
    const baseHeaders: Record<string, string> = isFormData
      ? {}
      : { "Content-Type": "application/json" };
    const resp = await fetch(`${this.baseUrl}${path}`, {
      ...init,
      headers: this.authHeaders({
        ...baseHeaders,
        ...((init.headers as Record<string, string>) ?? {}),
      }),
    });
    if (!resp.ok) {
      const errText = await resp.text();
      throw new Error(`HTTP ${resp.status}: ${errText}`);
    }
    return (await resp.json()) as T;
  }

  get<T>(path: string): Promise<T> {
    return this.requestJson<T>(path, { method: "GET" });
  }

  post<T>(path: string, body?: unknown): Promise<T> {
    return this.requestJson<T>(path, {
      method: "POST",
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  }

  put<T>(path: string, body: unknown): Promise<T> {
    return this.requestJson<T>(path, {
      method: "PUT",
      body: JSON.stringify(body),
    });
  }

  patch<T>(path: string, body: unknown): Promise<T> {
    return this.requestJson<T>(path, {
      method: "PATCH",
      body: JSON.stringify(body),
    });
  }

  upload<T>(path: string, form: FormData): Promise<T> {
    return this.requestJson<T>(path, {
      method: "POST",
      body: form,
    });
  }

  downloadUrl(path: string): string {
    const sep = path.includes("?") ? "&" : "?";
    return `${this.baseUrl}${path}${this.token ? `${sep}token=${encodeURIComponent(this.token)}` : ""}`;
  }

  async postSse(path: string, body: unknown, onEvent: (ev: SseEvent) => void): Promise<void> {
    const resp = await fetch(`${this.baseUrl}${path}`, {
      method: "POST",
      headers: this.authHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify(body),
    });
    if (!resp.ok || !resp.body) {
      throw new Error(`SSE HTTP ${resp.status}`);
    }
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split("\n\n");
      buffer = parts.pop() ?? "";
      for (const chunk of parts) {
        const line = chunk
          .split("\n")
          .find((l) => l.startsWith("data: "));
        if (!line) continue;
        try {
          onEvent(JSON.parse(line.slice(6)) as SseEvent);
        } catch {
          // ignore malformed SSE frame
        }
      }
    }
  }
}

export const apiClient = new DorakuApiClient();
