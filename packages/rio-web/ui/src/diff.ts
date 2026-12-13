/** `git diff` text, per file. */

export interface FileDiff {
  path: string;
  lines: string[];
  add: number;
  del: number;
  note: string;
}

export function parseDiff(text: string): FileDiff[] {
  const files: FileDiff[] = [];
  let f: FileDiff | undefined;
  for (const line of text.split("\n")) {
    const m = line.match(/^diff --git a\/(.*) b\/(.*)$/);
    if (m) {
      f = { path: m[2] ?? "", lines: [], add: 0, del: 0, note: "" };
      files.push(f);
      continue;
    }
    if (!f) continue;
    if (/^(index |--- |\+\+\+ |old mode|new mode)/.test(line)) continue;
    if (/^new file/.test(line)) f.note = "Added";
    else if (/^deleted file/.test(line)) f.note = "Deleted";
    else if (/^Binary files/.test(line)) f.note = f.note ? f.note + ", binary" : "Binary file changed";
    else if (line) {
      if (line[0] === "+") f.add++;
      else if (line[0] === "-") f.del++;
      f.lines.push(line);
    }
  }
  return files;
}
