// Build the page into ../src/rio_web/app.html: the template, with the bundle
// inlined under the server's per-request nonce. `--test` builds the tests;
// `--verify` fails if the committed page is not what the sources build.
import { build } from "esbuild";
import { readdirSync, readFileSync, writeFileSync } from "node:fs";

const common = { bundle: true, jsx: "automatic", target: "es2022", legalComments: "none", logLevel: "warning" };

if (process.argv.includes("--test")) {
  const tests = readdirSync("src").filter((f) => f.endsWith(".test.ts")).map((f) => "src/" + f);
  await build({ ...common, entryPoints: tests, outdir: ".test", platform: "node", format: "esm", outExtension: { ".js": ".mjs" } });
} else {
  const out = await build({
    ...common,
    entryPoints: ["src/main.tsx"],
    write: false,
    minify: true,
    format: "iife",
    define: { "process.env.NODE_ENV": '"production"' },
  });
  const js = out.outputFiles[0].text.replace(/<\/script/gi, "<\\/script");
  const page = readFileSync("index.html", "utf8").replace(
    "<!--APP-->",
    () => `<script nonce="{{NONCE}}">${js}</script>`,
  );
  const target = "../src/rio_web/app.html";
  if (process.argv.includes("--verify")) {
    if (readFileSync(target, "utf8") !== page) {
      console.error("rio_web/app.html is stale: run `pnpm build` in packages/rio-web/ui");
      process.exit(1);
    }
  } else {
    writeFileSync(target, page);
    console.log(`app.html: ${Math.round(page.length / 1024)} KB`);
  }
}
