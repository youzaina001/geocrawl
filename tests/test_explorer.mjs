import test from "node:test";
import assert from "node:assert/strict";
import childProcess from "node:child_process";
import { EventEmitter } from "node:events";
import fs from "node:fs";
import { syncBuiltinESMExports } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  buildReproduceInfo,
  filterAndSortPages,
  isAllowedArchiveUrl,
  validateAttributionLink,
  validateComparisonPayload,
} from "../explorer/lib.js";
import { CdpClient, launchChrome } from "./cdp_driver.mjs";

const COMMIT_A = "a".repeat(40);
const SHA256_B = "b".repeat(64);

function makeCloudflareComparison(overrides = {}) {
  return {
    schema_version: 1,
    sample_id: "cloudflare-ai-crawl-control",
    producing_commit: COMMIT_A,
    manifest_sha256: SHA256_B,
    earlier_window: "2025-10",
    later_window: "2026-04",
    archive_host: "web.archive.org",
    attribution: {
      license: "CC BY 4.0",
      license_url: "https://creativecommons.org/licenses/by/4.0/",
      authors: "Cloudflare, Inc. and Cloudflare Documentation contributors",
      source_url: "https://github.com/cloudflare/cloudflare-docs#license-and-legal-notices",
      modifications: "Extracted main article HTML.",
    },
    summary: {
      compared_pages: 2,
      excluded_pages: 0,
      distinct_new_words: 1358,
    },
    pages: [
      {
        url: "https://developers.cloudflare.com/ai-crawl-control/",
        status: "compared",
        new_words: 1000,
        earlier_capture_url:
          "https://web.archive.org/web/20251002000737/https://developers.cloudflare.com/ai-crawl-control/",
        later_capture_url:
          "https://web.archive.org/web/20260429223141/https://developers.cloudflare.com/ai-crawl-control/",
      },
      {
        url: "https://developers.cloudflare.com/ai-crawl-control/changelog/",
        status: "compared",
        new_words: 400,
        earlier_capture_url:
          "https://web.archive.org/web/20251012003851/https://developers.cloudflare.com/ai-crawl-control/changelog/",
        later_capture_url:
          "https://web.archive.org/web/20260411015127/https://developers.cloudflare.com/ai-crawl-control/changelog/",
      },
    ],
    ...overrides,
  };
}

function makeHandwrittenComparison(overrides = {}) {
  return {
    schema_version: 1,
    sample_id: "handwritten",
    producing_commit: COMMIT_A,
    manifest_sha256: SHA256_B,
    earlier_window: "synthetic-earlier",
    later_window: "synthetic-later",
    archive_host: null,
    attribution: null,
    summary: {
      compared_pages: 2,
      excluded_pages: 0,
      distinct_new_words: 1,
    },
    pages: [
      {
        url: "https://example.invalid/guide",
        status: "compared",
        new_words: 1,
        earlier_capture_url: null,
        later_capture_url: null,
      },
      {
        url: "https://example.invalid/reference",
        status: "compared",
        new_words: 1,
        earlier_capture_url: null,
        later_capture_url: null,
      },
    ],
    ...overrides,
  };
}

test("isAllowedArchiveUrl allows exact HTTPS host match and rejects unsafe authorities", () => {
  assert.equal(
    isAllowedArchiveUrl(
      "https://web.archive.org/web/20251002000737/https://developers.cloudflare.com/ai-crawl-control/",
      "web.archive.org",
    ),
    true,
  );
  assert.equal(isAllowedArchiveUrl("https://WEB.ARCHIVE.ORG/web/123?a=1#frag", "web.archive.org"), true);
  assert.equal(isAllowedArchiveUrl("https://web.archive.org/web/123", "WEB.ARCHIVE.ORG"), true);

  const rejectedUrls = [
    "http://web.archive.org/web/123",
    "https:web.archive.org/web/123",
    "https://web.archive.org:443/web/123",
    "https://web.archive.org:8443/web/123",
    "https://web.archive.org:/web/123",
    "https://web.archive.org:bad/web/123",
    "https://web.archive.org:99999/web/123",
    "https://user@web.archive.org/web/123",
    "https://user:pass@web.archive.org/web/123",
    "https://@web.archive.org/web/123",
    " https://web.archive.org/web/123",
    "https://web.archive.org/web/123 ",
    "https://web.archive.org/web/1 23",
    "https://web.archive.org/web/1\t23",
    "https://web.archive.org/web/1\n23",
    "https://web.archive.org/web/1\x0023",
    "https://web.archive.org/web/1\x1f23",
    "https://web.archive.org/web/1\x7f23",
    "https://web.archive.org/web/1\u008023",
    "https://web.archive.org/web/1\u008523",
    "https://web.archive.org/web/1\u009f23",
    "https://[::1]/web/123",
    "https://[::1/web/123",
    "https://sub.web.archive.org/web/123",
    "https://web.archive.org./web/123",
    "https://web.archive.org\\web/123",
    "javascript:alert(1)",
    "",
  ];
  for (const url of rejectedUrls) {
    assert.equal(isAllowedArchiveUrl(url, "web.archive.org"), false, `Expected false for ${url}`);
  }

  for (const badHost of [null, undefined, "", "   ", 123, {}]) {
    assert.equal(isAllowedArchiveUrl("https://web.archive.org/web/123", badHost), false);
  }
  for (const badUrl of [null, undefined, 123, {}]) {
    assert.equal(isAllowedArchiveUrl(badUrl, "web.archive.org"), false);
  }
});

test("validateAttributionLink permits http/https without userinfo or whitespace", () => {
  assert.equal(validateAttributionLink("https://creativecommons.org/licenses/by/4.0/"), true);
  assert.equal(validateAttributionLink("http://example.org/docs?v=1#top"), true);
  assert.equal(validateAttributionLink("http://localhost:8000/license"), true);

  for (const bad of [
    "javascript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "ftp://example.com/file",
    "https:example.com/docs",
    "https://user@example.com/docs",
    "https://@example.com/docs",
    " https://example.com/docs",
    "https://example.com/docs ",
    "https://example.com/a b",
    "https://example.com/a\nb",
    "https://example.com/a\u0080b",
    "https://example.com/a\u009fb",
    "",
    null,
    undefined,
    42,
  ]) {
    assert.equal(validateAttributionLink(bad), false, `Expected false for ${String(bad)}`);
  }
});

test("validateComparisonPayload accepts valid Cloudflare, handwritten, and incomplete payloads", () => {
  const cf = validateComparisonPayload(makeCloudflareComparison());
  assert.equal(cf.sample_id, "cloudflare-ai-crawl-control");
  assert.equal(cf.summary.distinct_new_words, 1358);

  const hw = validateComparisonPayload(makeHandwrittenComparison());
  assert.equal(hw.archive_host, null);
  assert.equal(hw.attribution, null);

  const withIncompleteAndStrayLink = validateComparisonPayload(
    makeCloudflareComparison({
      summary: { compared_pages: 1, excluded_pages: 1, distinct_new_words: 10 },
      pages: [
        {
          url: "https://developers.cloudflare.com/ai-crawl-control/",
          status: "compared",
          new_words: 10,
          earlier_capture_url: "https://evil.example/x",
          later_capture_url: "https://web.archive.org:443/web/123",
        },
        {
          url: "https://developers.cloudflare.com/ai-crawl-control/broken/",
          status: "comparison_incomplete",
          new_words: null,
          earlier_capture_url: null,
          later_capture_url: null,
        },
      ],
    }),
  );
  assert.equal(withIncompleteAndStrayLink.pages.length, 2);
});

test("validateComparisonPayload rejects malformed roots, commits, counts, statuses, and duplicates", () => {
  assert.throws(() => validateComparisonPayload(null), /object/i);
  assert.throws(() => validateComparisonPayload([]), /object/i);

  const missingKey = makeCloudflareComparison();
  delete missingKey.pages;
  assert.throws(() => validateComparisonPayload(missingKey), /root keys/i);

  assert.throws(
    () => validateComparisonPayload(makeCloudflareComparison({ extra: 1 })),
    /root keys/i,
  );
  assert.throws(
    () => validateComparisonPayload(makeCloudflareComparison({ schema_version: 2 })),
    /schema_version/i,
  );
  assert.throws(
    () => validateComparisonPayload(makeCloudflareComparison({ schema_version: true })),
    /schema_version/i,
  );
  assert.throws(
    () => validateComparisonPayload(makeCloudflareComparison({ producing_commit: "abc" })),
    /producing_commit/i,
  );
  assert.throws(
    () => validateComparisonPayload(makeCloudflareComparison({ producing_commit: "A".repeat(40) })),
    /producing_commit/i,
  );
  assert.throws(
    () => validateComparisonPayload(makeCloudflareComparison({ manifest_sha256: "short" })),
    /manifest_sha256/i,
  );
  assert.throws(
    () => validateComparisonPayload(makeCloudflareComparison({ archive_host: "" })),
    /archive_host/i,
  );
  assert.throws(
    () => validateComparisonPayload(makeCloudflareComparison({ attribution: "CC BY 4.0" })),
    /attribution/i,
  );
  for (const attrKey of ["license", "license_url", "authors", "source_url", "modifications"]) {
    const emptyAttr = makeCloudflareComparison();
    emptyAttr.attribution[attrKey] = "   ";
    assert.throws(
      () => validateComparisonPayload(emptyAttr),
      /attribution/i,
      `Expected whitespace-only attribution.${attrKey} to be rejected`,
    );
  }
  assert.throws(
    () =>
      validateComparisonPayload(
        makeCloudflareComparison({
          summary: { compared_pages: true, excluded_pages: 0, distinct_new_words: 1358 },
        }),
      ),
    /compared_pages/i,
  );
  assert.throws(
    () =>
      validateComparisonPayload(
        makeCloudflareComparison({
          summary: { compared_pages: 2, excluded_pages: 0, distinct_new_words: 999 },
        }),
      ),
    /distinct_new_words/i,
  );
  assert.throws(
    () =>
      validateComparisonPayload(
        makeCloudflareComparison({
          summary: { compared_pages: 2, excluded_pages: 0, distinct_new_words: 1401 },
        }),
      ),
    /distinct_new_words/i,
  );

  const dupPages = makeHandwrittenComparison();
  dupPages.pages[1].url = dupPages.pages[0].url;
  assert.throws(() => validateComparisonPayload(dupPages), /url/i);

  const negativeWords = makeHandwrittenComparison({
    summary: { compared_pages: 2, excluded_pages: 0, distinct_new_words: 0 },
  });
  negativeWords.pages[0].new_words = -1;
  assert.throws(() => validateComparisonPayload(negativeWords), /new_words/i);

  const incompleteWithNumber = makeHandwrittenComparison({
    summary: { compared_pages: 1, excluded_pages: 1, distinct_new_words: 1 },
  });
  incompleteWithNumber.pages[1].status = "comparison_incomplete";
  incompleteWithNumber.pages[1].new_words = 0;
  assert.throws(() => validateComparisonPayload(incompleteWithNumber), /new_words/i);

  const badStatus = makeHandwrittenComparison();
  badStatus.pages[0].status = "ok";
  assert.throws(() => validateComparisonPayload(badStatus), /status/i);

  const badCaptureType = makeHandwrittenComparison();
  badCaptureType.pages[0].earlier_capture_url = 123;
  assert.throws(() => validateComparisonPayload(badCaptureType), /earlier_capture_url/i);
});

test("filterAndSortPages filters by query and status and sorts deterministically", () => {
  const pages = [
    { url: "https://example.invalid/z-zero", status: "compared", new_words: 0, earlier_capture_url: null, later_capture_url: null },
    { url: "https://example.invalid/b-incomplete", status: "comparison_incomplete", new_words: null, earlier_capture_url: null, later_capture_url: null },
    { url: "https://example.invalid/b-tie", status: "compared", new_words: 5, earlier_capture_url: null, later_capture_url: null },
    { url: "https://example.invalid/a-tie", status: "compared", new_words: 5, earlier_capture_url: null, later_capture_url: null },
    { url: "https://example.invalid/a-incomplete", status: "comparison_incomplete", new_words: null, earlier_capture_url: null, later_capture_url: null },
    { url: "https://example.invalid/top", status: "compared", new_words: 42, earlier_capture_url: null, later_capture_url: null },
  ];
  const snapshot = pages.map((p) => p.url);

  const desc = filterAndSortPages(pages, { sortBy: "new_words_desc" });
  assert.deepEqual(
    desc.map((p) => p.url),
    [
      "https://example.invalid/top",
      "https://example.invalid/a-tie",
      "https://example.invalid/b-tie",
      "https://example.invalid/z-zero",
      "https://example.invalid/a-incomplete",
      "https://example.invalid/b-incomplete",
    ],
  );

  const asc = filterAndSortPages(pages, { sortBy: "new_words_asc" });
  assert.deepEqual(
    asc.map((p) => p.url),
    [
      "https://example.invalid/z-zero",
      "https://example.invalid/a-tie",
      "https://example.invalid/b-tie",
      "https://example.invalid/top",
      "https://example.invalid/a-incomplete",
      "https://example.invalid/b-incomplete",
    ],
  );

  const byUrl = filterAndSortPages(pages, { sortBy: "url_asc" });
  assert.deepEqual(
    byUrl.map((p) => p.url),
    [
      "https://example.invalid/a-incomplete",
      "https://example.invalid/a-tie",
      "https://example.invalid/b-incomplete",
      "https://example.invalid/b-tie",
      "https://example.invalid/top",
      "https://example.invalid/z-zero",
    ],
  );

  const onlyTieQuery = filterAndSortPages(pages, { query: " TIE ", statusFilter: "compared" });
  assert.deepEqual(
    onlyTieQuery.map((p) => p.url),
    ["https://example.invalid/a-tie", "https://example.invalid/b-tie"],
  );

  const onlyIncomplete = filterAndSortPages(pages, { statusFilter: "comparison_incomplete" });
  assert.deepEqual(
    onlyIncomplete.map((p) => p.url),
    ["https://example.invalid/a-incomplete", "https://example.invalid/b-incomplete"],
  );

  assert.deepEqual(
    pages.map((p) => p.url),
    snapshot,
    "filterAndSortPages must not mutate the input array",
  );
});

test("buildReproduceInfo formats GitHub links and guards unsafe sample_id values", () => {
  const info = buildReproduceInfo(makeCloudflareComparison());
  assert.equal(info.repoUrl, "https://github.com/youzaina001/geocrawl");
  assert.equal(info.treeUrl, `https://github.com/youzaina001/geocrawl/tree/${COMMIT_A}`);
  assert.equal(
    info.manifestUrl,
    `https://github.com/youzaina001/geocrawl/blob/${COMMIT_A}/fixtures/cloudflare-ai-crawl-control/manifest.json`,
  );
  assert.equal(info.shortCommit, COMMIT_A.slice(0, 12));
  assert.equal(info.demoCommand, `git checkout ${COMMIT_A} && make demo`);

  for (const unsafeId of ["../secret", "a/b", "Bad_Id", "", "x..y"]) {
    const unsafeInfo = buildReproduceInfo(
      makeCloudflareComparison({ sample_id: unsafeId }),
      "https://github.com/youzaina001/geocrawl/",
    );
    assert.equal(unsafeInfo.manifestUrl, null, `Expected null manifestUrl for ${unsafeId}`);
    assert.equal(unsafeInfo.repoUrl, "https://github.com/youzaina001/geocrawl");
  }

  assert.throws(
    () => buildReproduceInfo(makeCloudflareComparison({ producing_commit: "bad" })),
    /producing_commit/i,
  );
  assert.throws(
    () => buildReproduceInfo(makeCloudflareComparison(), "javascript:alert(1)"),
    /repoBaseUrl/i,
  );
});

let explorerMountCount = 0;

// Run explorer/app.js against a minimal fake DOM built from the data-* hooks in
// index.html. Each call imports a fresh copy of app.js so init() runs again.
async function mountExplorerWithFakeDom(t, comparison, { omit = [] } = {}) {
  const pageRows = [];
  const createElement = () => {
    const element = {
      textContent: "",
      value: "",
      listeners: {},
      children: [],
      replacedWith: [],
      addEventListener(type, listener) {
        element.listeners[type] = listener;
      },
      append() {},
      appendChild(child) {
        element.children.push(child);
      },
      replaceChildren(...nodes) {
        element.replacedWith = nodes;
      },
      setAttribute(name) {
        if (name === "data-page-row") {
          pageRows.push(element);
        }
      },
    };
    return element;
  };
  const html = fs.readFileSync(new URL("../explorer/index.html", import.meta.url), "utf8");
  const elements = new Map(
    [...html.matchAll(/\bdata-[\w-]+/g)].map(([name]) => [`[${name}]`, createElement()]),
  );
  for (const selector of omit) {
    elements.delete(selector);
  }
  globalThis.document = {
    querySelector: (selector) => elements.get(selector) ?? null,
    querySelectorAll: () => [],
    createElement,
    createDocumentFragment: () => Object.assign(createElement(), { isFragment: true }),
    createTextNode: (textContent) => ({ textContent }),
  };
  t.after(() => { delete globalThis.document; });
  t.mock.method(globalThis, "fetch", async () => ({ ok: true, json: async () => comparison }));

  explorerMountCount += 1;
  await import(new URL(`../explorer/app.js?mount=${explorerMountCount}`, import.meta.url));
  await new Promise(setImmediate);
  return { elements, pageRows };
}

function makeLargeComparison(pageCount) {
  const pages = [];
  for (let i = 0; i < pageCount; i += 1) {
    pages.push({
      url: `https://example.invalid/large/page-${i}/`,
      status: "compared",
      new_words: (i % 50) + 1,
      earlier_capture_url: null,
      later_capture_url: null,
    });
  }
  return makeCloudflareComparison({
    archive_host: null,
    attribution: null,
    summary: { compared_pages: pageCount, excluded_pages: 0, distinct_new_words: 50 },
    pages,
  });
}

test("explorer renders Cloudflare page counts on older markup without the word balance note", async (t) => {
  const comparison = makeCloudflareComparison({
    summary: { compared_pages: 13, excluded_pages: 0, distinct_new_words: 1694 },
  });
  const [page] = comparison.pages;
  const pageWords = [13, 1222, 261, 49, 0, 36, 0, 46, 0, 0, 19, 0, 51];
  comparison.pages = pageWords.map((new_words, index) => ({
    ...page,
    url: `${page.url}${index}/`,
    new_words,
  }));

  const { elements } = await mountExplorerWithFakeDom(t, comparison, { omit: ["[data-word-balance]"] });
  assert.equal(elements.get("[data-error-message]").textContent, "");
  assert.equal(elements.get("[data-compared-count]").textContent, "13");
  assert.equal(elements.get("[data-excluded-count]").textContent, "0");
});

test("explorer lists at most 500 pages of a large comparison and finds the rest by URL search", async (t) => {
  const { elements, pageRows } = await mountExplorerWithFakeDom(t, makeLargeComparison(150_000));

  assert.equal(elements.get("[data-error-message]").textContent, "");
  assert.equal(pageRows.length, 500);
  assert.equal(
    elements.get("[data-match-count]").textContent,
    "Showing the first 500 of 150,000 matching pages (150,000 in total). Search by URL to narrow the list.",
  );
  // The rows go into the list as one DocumentFragment, never as one argument per row.
  const inserted = elements.get("[data-page-list]").replacedWith;
  assert.equal(inserted.length, 1);
  assert.equal(inserted[0].isFragment, true);
  assert.equal(inserted[0].children.length, 500);

  // page-149950 has the lowest word count, so it sits far outside the first 500 rows.
  pageRows.length = 0;
  elements.get("[data-url-filter]").listeners.input({ target: { value: "page-149950/" } });
  assert.equal(pageRows.length, 1);
  assert.equal(elements.get("[data-match-count]").textContent, "Showing 1 of 150,000 pages");
  assert.equal(elements.get("[data-error-message]").textContent, "");
});

test("explorer loads an empty host theme stylesheet after its own styles", () => {
  const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
  const explorerDir = path.join(repoRoot, "explorer");
  const html = fs.readFileSync(path.join(explorerDir, "index.html"), "utf8");
  const theme = fs.readFileSync(path.join(explorerDir, "theme.css"), "utf8");

  const hrefs = [...html.matchAll(/<link\b[^>]*rel=["']stylesheet["'][^>]*href=["']([^"']+)["'][^>]*>/gi)].map(
    (match) => match[1],
  );
  assert.deepEqual(hrefs, ["./styles.css", "./theme.css"]);

  const rules = theme.replace(/\/\*[\s\S]*?\*\//g, "").trim();
  assert.equal(rules, "", "theme.css ships without rules; a host page replaces it");
});

test("static explorer assets are self-contained, free of innerHTML, and expose required hooks", () => {
  const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
  const explorerDir = path.join(repoRoot, "explorer");
  const htmlPath = path.join(explorerDir, "index.html");
  const cssPath = path.join(explorerDir, "styles.css");
  const jsPath = path.join(explorerDir, "app.js");
  const libPath = path.join(explorerDir, "lib.js");

  const html = fs.readFileSync(htmlPath, "utf8");
  const css = fs.readFileSync(cssPath, "utf8");
  const js = fs.readFileSync(jsPath, "utf8");
  const libJs = fs.readFileSync(libPath, "utf8");

  assert.match(html, /<link\b[^>]*href=["']\.\/styles\.css["'][^>]*>/i);
  assert.match(html, /<script\b[^>]*src=["']\.\/app\.js["'][^>]*>/i);

  assert.doesNotMatch(html, /<(script|link|img|iframe)\b[^>]*\b(src|href)=["']https?:\/\//i);
  assert.doesNotMatch(css, /@import\s+(?:url\()?["']?https?:\/\//i);
  assert.doesNotMatch(css, /url\(["']?https?:\/\//i);
  assert.doesNotMatch(js, /https?:\/\//i);

  for (const scriptSource of [js, libJs]) {
    assert.doesNotMatch(scriptSource, /\.innerHTML\s*=/);
    assert.doesNotMatch(scriptSource, /\binsertAdjacentHTML\b/);
    assert.doesNotMatch(scriptSource, /\bdocument\.write\b/);
  }

  for (const attr of [
    "data-summary-words",
    "data-word-balance",
    "data-window-range",
    "data-compared-count",
    "data-excluded-count",
    "data-reproduce-link",
    "data-page-detail",
    "data-error-banner",
  ]) {
    assert.ok(html.includes(attr), `index.html missing required attribute ${attr}`);
  }

  for (const attr of ["data-page-row", "data-capture-fallback"]) {
    assert.ok(
      html.includes(attr) || js.includes(attr),
      `explorer UI missing required attribute ${attr}`,
    );
  }

  assert.match(html, /aria-live=["']polite["']/i);
  assert.doesNotMatch(html + css + js + libJs, /[\u2013\u2014]/, "UI files must not use em or en dashes");
});

function mockChrome(t) {
  const proc = Object.assign(new EventEmitter(), {
    stdout: new EventEmitter(),
    stderr: new EventEmitter(),
    exitCode: null,
    signalCode: null,
    kill(signal) {
      this.signalCode = signal;
      this.emit("exit", null, signal);
      return true;
    },
  });
  const spawn = t.mock.method(childProcess, "spawn", () => proc);
  syncBuiltinESMExports();
  t.after(() => {
    spawn.mock.restore();
    syncBuiltinESMExports();
  });
  t.mock.timers.enable({ apis: ["setTimeout"] });
  return proc;
}

test("launchChrome accepts a DevTools announcement after a slow cold start", async (t) => {
  const override = process.env.CHROME_STARTUP_TIMEOUT_MS;
  if (override !== undefined) {
    delete process.env.CHROME_STARTUP_TIMEOUT_MS;
    t.after(() => {
      process.env.CHROME_STARTUP_TIMEOUT_MS = override;
    });
  }
  const { launchChrome: launchWithDefaults } = await import("./cdp_driver.mjs?defaults");
  const proc = mockChrome(t);
  const started = launchWithDefaults("profile");
  t.mock.timers.tick(16_000);
  const url = "ws://127.0.0.1:9222/devtools/browser/slow";
  proc.stderr.emit("data", `DevTools listening on ${url}\n`);
  assert.equal((await started).wsUrl, url);
  assert.equal(proc.signalCode, null);
});

test("launchChrome stops a stalled browser at the requested deadline and reports its output", async (t) => {
  const proc = mockChrome(t);
  const started = launchChrome("profile", { startupTimeoutMs: 40 });
  proc.stderr.emit("data", "still starting");
  t.mock.timers.tick(39);
  assert.equal(proc.signalCode, null);
  t.mock.timers.tick(1);
  await assert.rejects(started, /Timed out .* after 40 ms\. Stderr:\nstill starting/);
  assert.equal(proc.signalCode, "SIGTERM");
});

test("launchChrome reports an early exit immediately with the browser error", async (t) => {
  const proc = mockChrome(t);
  const started = launchChrome("profile");
  proc.stderr.emit("data", "profile in use");
  proc.emit("exit", 1, null);
  await assert.rejects(started, /Chrome exited before DevTools started .*code=1.*profile in use/s);
  assert.equal(proc.signalCode, null);
});

test("CdpClient.navigate handles mid-navigation socket close, closed client, errorText, and load timeout without unhandled rejections", async () => {
  const makeFakeWs = () =>
    Object.assign(new EventTarget(), {
      sent: [],
      send(raw) {
        this.sent.push(JSON.parse(raw));
      },
      close() {},
    });

  // 1. WebSocket closes while Page.navigate is still in-flight.
  const ws1 = makeFakeWs();
  const client1 = new CdpClient(ws1);
  const nav1 = client1.navigate("s1", "http://127.0.0.1/close-mid-nav");
  assert.equal(ws1.sent.length, 1);
  assert.equal(ws1.sent[0].method, "Page.navigate");
  ws1.dispatchEvent(new Event("close"));
  await assert.rejects(nav1, /CDP connection closed while waiting for Page\.navigate/);
  assert.equal(client1.activeWaiters.size, 0);

  // 2. Navigate called after connection is already closed.
  await assert.rejects(
    client1.navigate("s1", "http://127.0.0.1/already-closed"),
    /Cannot send Page\.navigate: CDP WebSocket is closed/,
  );
  assert.equal(client1.activeWaiters.size, 0);
  await new Promise((resolve) => setTimeout(resolve, 10));

  // 3. loadWaiter times out before Page.navigate resolves with an errorText.
  const ws3 = makeFakeWs();
  const client3 = new CdpClient(ws3);
  const nav3 = client3.navigate("s3", "http://127.0.0.1/timeout-then-error", 10);
  await new Promise((resolve) => setTimeout(resolve, 25));
  const cmdId = ws3.sent[0].id;
  ws3.dispatchEvent(
    Object.assign(new Event("message"), {
      data: JSON.stringify({ id: cmdId, result: { errorText: "net::ERR_ABORTED" } }),
    }),
  );
  await assert.rejects(nav3, /Navigation to http:\/\/127\.0\.0\.1\/timeout-then-error failed: net::ERR_ABORTED/);
  assert.equal(client3.activeWaiters.size, 0);

  // 4. Page.navigate succeeds, then loadWaiter times out (still rejects loudly, not swallowed).
  const ws4 = makeFakeWs();
  const client4 = new CdpClient(ws4);
  const nav4 = client4.navigate("s4", "http://127.0.0.1/load-timeout", 15);
  ws4.dispatchEvent(
    Object.assign(new Event("message"), {
      data: JSON.stringify({ id: ws4.sent[0].id, result: {} }),
    }),
  );
  await assert.rejects(nav4, /Timed out waiting for CDP event Page\.loadEventFired/);
  assert.equal(client4.activeWaiters.size, 0);
  await new Promise((resolve) => setTimeout(resolve, 20));
});
