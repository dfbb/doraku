import type { ReactNode } from "react";
import { apiClient } from "../api/client";

const CONTROL_CHAR_RE = /[\u0000-\u001f\u007f]/;

export function resolveSafeHref(raw: string): string | null {
  const trimmed = raw.trim().replace(/\\_/g, "_");
  if (!trimmed || CONTROL_CHAR_RE.test(trimmed)) return null;
  try {
    const u = new URL(trimmed);
    if (u.protocol !== "http:" && u.protocol !== "https:") return null;
    if (u.hostname.toLowerCase() === "link.zhihu.com") {
      const target = u.searchParams.get("target");
      if (target) {
        const inner = resolveSafeHref(target);
        if (inner) return inner;
      }
    }
    return u.toString();
  } catch {
    return null;
  }
}

export function resolveImageSrc(raw: string, downloadUrl: (p: string) => string = (p) => apiClient.downloadUrl(p)): string | null {
  const trimmed = raw.trim().replace(/\\_/g, "_");
  if (!trimmed || CONTROL_CHAR_RE.test(trimmed)) return null;
  const relMatch = trimmed.match(/^(?:(?:\.\.\/)+|\/?raw\/)assets\/(.+)$/);
  if (relMatch) {
    const subPath = relMatch[1].replace(/^\/+/, "");
    if (!subPath || subPath.split("/").some((seg) => seg === "..")) return null;
    return downloadUrl(`/api/v1/assets/${subPath}`);
  }
  if (trimmed.startsWith("/api/v1/assets/")) {
    return downloadUrl(trimmed);
  }
  return resolveSafeHref(trimmed);
}

const INLINE_TOKEN_RE =
  /!\[([^\]]*)\]\(([^)\s]+)(?:\s+"[^"]*")?\)|\[([^\]]+)\]\(([^)\s]+)(?:\s+"[^"]*")?\)|`([^`]+)`|\*\*([^*]+)\*\*|\*([^*]+)\*|(https?:\/\/[^\s<>)\]]+)/g;

function renderInline(text: string, keyPrefix: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  let lastIdx = 0;
  let seq = 0;
  INLINE_TOKEN_RE.lastIndex = 0;
  let m: RegExpExecArray | null;
  while ((m = INLINE_TOKEN_RE.exec(text)) !== null) {
    if (m.index > lastIdx) {
      nodes.push(text.slice(lastIdx, m.index));
    }
    const key = `${keyPrefix}-${seq++}`;
    if (m[2] !== undefined) {
      const alt = m[1] || "";
      const src = resolveImageSrc(m[2]);
      if (src) {
        nodes.push(
          <figure key={key} className="md-figure">
            <img src={src} alt={alt} loading="lazy" referrerPolicy="no-referrer" />
            {alt && <figcaption>{alt}</figcaption>}
          </figure>,
        );
      }
    } else if (m[4] !== undefined) {
      const label = m[3];
      const href = resolveSafeHref(m[4]);
      if (href) {
        nodes.push(
          <a key={key} href={href} target="_blank" rel="noopener noreferrer">
            {label}
          </a>,
        );
      } else {
        nodes.push(label);
      }
    } else if (m[5] !== undefined) {
      nodes.push(<code key={key}>{m[5]}</code>);
    } else if (m[6] !== undefined) {
      nodes.push(<strong key={key}>{m[6]}</strong>);
    } else if (m[7] !== undefined) {
      nodes.push(<em key={key}>{m[7]}</em>);
    } else if (m[8] !== undefined) {
      const rawUrl = m[8].replace(/[.,;:!?。，；：！？]+$/, "");
      const trailing = m[8].slice(rawUrl.length);
      const href = resolveSafeHref(rawUrl);
      if (href) {
        nodes.push(
          <a key={key} href={href} target="_blank" rel="noopener noreferrer">
            {href}
          </a>,
        );
        if (trailing) nodes.push(trailing);
      } else {
        nodes.push(m[8]);
      }
    }
    lastIdx = m.index + m[0].length;
  }
  if (lastIdx < text.length) {
    nodes.push(text.slice(lastIdx));
  }
  return nodes;
}

interface MarkdownViewProps {
  content: string;
}

export function MarkdownView({ content }: MarkdownViewProps) {
  const lines = content.replace(/\r\n/g, "\n").split("\n");
  const elements: ReactNode[] = [];
  let i = 0;
  let seq = 0;

  while (i < lines.length) {
    const raw = lines[i];
    const trimmed = raw.trim();
    if (!trimmed) {
      i += 1;
      continue;
    }
    const key = `md-${seq++}`;

    // Fenced code block
    const fenceMatch = trimmed.match(/^(`{3,}|~{3,})(.*)$/);
    if (fenceMatch) {
      const marker = fenceMatch[1][0].repeat(fenceMatch[1].length);
      const lang = fenceMatch[2].trim();
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length) {
        const cur = lines[i].trim();
        if (cur.startsWith(marker) && cur.replace(new RegExp(`\\${marker[0]}`, "g"), "") === "") {
          i += 1;
          break;
        }
        codeLines.push(lines[i]);
        i += 1;
      }
      elements.push(
        <pre key={key} className="md-pre" data-lang={lang || undefined}>
          <code>{codeLines.join("\n")}</code>
        </pre>,
      );
      continue;
    }

    // Horizontal rule
    if (/^(?:-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      elements.push(<hr key={key} className="md-hr" />);
      i += 1;
      continue;
    }

    // Headings
    const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      const level = hMatch[1].length;
      const body = renderInline(hMatch[2], key);
      if (level === 1) elements.push(<h2 key={key} className="md-h1">{body}</h2>);
      else if (level === 2) elements.push(<h3 key={key} className="md-h2">{body}</h3>);
      else if (level === 3) elements.push(<h4 key={key} className="md-h3">{body}</h4>);
      else elements.push(<h5 key={key} className="md-h4">{body}</h5>);
      i += 1;
      continue;
    }

    // Standalone image line
    const imgMatch = trimmed.match(/^!\[([^\]]*)\]\(([^)\s]+)(?:\s+"[^"]*")?\)$/);
    if (imgMatch) {
      const alt = imgMatch[1] || "";
      const src = resolveImageSrc(imgMatch[2]);
      if (src) {
        elements.push(
          <figure key={key} className="md-figure">
            <img src={src} alt={alt} loading="lazy" referrerPolicy="no-referrer" />
            {alt && <figcaption>{alt}</figcaption>}
          </figure>,
        );
      }
      i += 1;
      continue;
    }

    // Blockquote
    if (trimmed.startsWith(">")) {
      const qLines: string[] = [];
      while (i < lines.length && lines[i].trim().startsWith(">")) {
        qLines.push(lines[i].trim().replace(/^>\s?/, ""));
        i += 1;
      }
      elements.push(
        <blockquote key={key} className="md-quote">
          {qLines.map((ql, idx) => (
            <p key={`${key}-q-${idx}`}>{renderInline(ql, `${key}-q-${idx}`)}</p>
          ))}
        </blockquote>,
      );
      continue;
    }

    // Unordered list
    if (/^[-*+]\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^[-*+]\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^[-*+]\s+/, ""));
        i += 1;
      }
      elements.push(
        <ul key={key} className="md-list">
          {items.map((it, idx) => (
            <li key={`${key}-li-${idx}`}>{renderInline(it, `${key}-li-${idx}`)}</li>
          ))}
        </ul>,
      );
      continue;
    }

    // Ordered list
    if (/^\d+\.\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^\d+\.\s+/, ""));
        i += 1;
      }
      elements.push(
        <ol key={key} className="md-list">
          {items.map((it, idx) => (
            <li key={`${key}-oli-${idx}`}>{renderInline(it, `${key}-oli-${idx}`)}</li>
          ))}
        </ol>,
      );
      continue;
    }

    // Regular paragraph (stop before next block construct)
    const paraLines: string[] = [raw.trim()];
    i += 1;
    while (i < lines.length) {
      const next = lines[i].trim();
      if (
        !next ||
        /^(`{3,}|~{3,})/.test(next) ||
        /^#{1,4}\s+/.test(next) ||
        /^!\[[^\]]*\]\([^)\s]+/.test(next) ||
        next.startsWith(">") ||
        /^[-*+]\s+/.test(next) ||
        /^\d+\.\s+/.test(next)
      ) {
        break;
      }
      paraLines.push(next);
      i += 1;
    }
    elements.push(
      <p key={key} className="prose md-p">
        {paraLines.map((pl, idx) => (
          <span key={`${key}-pl-${idx}`}>
            {idx > 0 && <br />}
            {renderInline(pl, `${key}-pl-${idx}`)}
          </span>
        ))}
      </p>,
    );
  }

  return <div className="md-render">{elements}</div>;
}
