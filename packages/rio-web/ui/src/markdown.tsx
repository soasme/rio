/** Markdown as React elements: model text never becomes HTML. */

import type { ReactNode } from "react";

function inline(text: string): ReactNode[] {
  const re = /(`[^`\n]+`)|(\*\*[^*\n]+\*\*)|(\[[^\]\n]+\]\((https?:\/\/[^)\s]+)\))/g;
  const out: ReactNode[] = [];
  let at = 0;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text))) {
    if (m.index > at) out.push(text.slice(at, m.index));
    const k = out.length;
    if (m[1]) out.push(<code key={k}>{m[1].slice(1, -1)}</code>);
    else if (m[2]) out.push(<strong key={k}>{m[2].slice(2, -2)}</strong>);
    else if (m[3] && m[4])
      out.push(
        <a key={k} href={m[4]} target="_blank" rel="noopener noreferrer">
          {m[3].slice(1, m[3].indexOf("]("))}
        </a>,
      );
    at = re.lastIndex;
  }
  if (at < text.length) out.push(text.slice(at));
  return out;
}

const ITEM = /^\s*([-*]|\d+\.)\s+/;

export function Markdown({ text }: { text: string }) {
  const lines = text.replace(/\r/g, "").split("\n");
  const blocks: ReactNode[] = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i] ?? "";
    const k = blocks.length;
    if (/^\s*```/.test(line)) {
      const body: string[] = [];
      i++;
      while (i < lines.length && !/^\s*```/.test(lines[i] ?? "")) body.push(lines[i++] ?? "");
      i++;
      blocks.push(
        <pre key={k}>
          <code>{body.join("\n")}</code>
        </pre>,
      );
      continue;
    }
    const h = line.match(/^(#{1,3})\s+(.*)/);
    if (h) {
      const H = `h${h[1]?.length ?? 1}` as "h1" | "h2" | "h3";
      blocks.push(<H key={k}>{inline(h[2] ?? "")}</H>);
      i++;
      continue;
    }
    if (ITEM.test(line)) {
      const ordered = /^\s*\d+\./.test(line);
      const items: ReactNode[] = [];
      while (i < lines.length && ITEM.test(lines[i] ?? "")) {
        items.push(<li key={items.length}>{inline((lines[i] ?? "").replace(ITEM, ""))}</li>);
        i++;
      }
      blocks.push(ordered ? <ol key={k}>{items}</ol> : <ul key={k}>{items}</ul>);
      continue;
    }
    if (!line.trim()) {
      i++;
      continue;
    }
    const para: ReactNode[] = [];
    while (i < lines.length) {
      const l = lines[i] ?? "";
      if (!l.trim() || /^\s*```/.test(l) || ITEM.test(l) || /^#{1,3}\s/.test(l)) break;
      if (para.length) para.push(<br key={"b" + i} />);
      para.push(...inline(l));
      i++;
    }
    blocks.push(<p key={k}>{para}</p>);
  }
  return <div>{blocks}</div>;
}
