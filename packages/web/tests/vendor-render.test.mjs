import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import vm from 'node:vm';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { test } from 'node:test';

import {
  applyXtermPatches,
  syncVendorFromDir,
  verifyVendorDir,
} from '../../../scripts/sync-web-vendor.mjs';
import {
  SVG_POLICY_MARKUP,
  SVG_POLICY_MD_DIAGRAM,
  SVG_POLICY_MD_SVG,
  createDocumentRenderer,
  createSvgDomSink,
  loadClassicScript,
  mountXtermTerminal,
  projectSvgTree,
  sanitizeHtmlMarkup,
  sanitizeSvgMarkup,
} from '../shared/render.js';
import { createMarkdownDom } from '../shared/md-dom.js';

const THIS_DIR = path.dirname(fileURLToPath(import.meta.url));
const REPO_PLATFORM_DIR = path.resolve(THIS_DIR, '../../..');
const REAL_MANIFEST_PATH = path.resolve(THIS_DIR, '../vendor/manifest.json');
const REAL_VENDOR_DIST_DIR = path.resolve(THIS_DIR, '../vendor/dist');
const SYNC_SCRIPT_PATH = path.resolve(REPO_PLATFORM_DIR, 'scripts/sync-web-vendor.mjs');

function sha256(bufOrStr) {
  const buf = Buffer.isBuffer(bufOrStr) ? bufOrStr : Buffer.from(bufOrStr, 'utf8');
  return crypto.createHash('sha256').update(buf).digest('hex');
}

function withTempDir(fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'mp-vendor-render-test-'));
  try {
    return fn(dir);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

function buildSyntheticXtermFixture() {
  const realManifest = JSON.parse(fs.readFileSync(REAL_MANIFEST_PATH, 'utf8'));
  const realPatches = realManifest.assets['xterm.js'].patches;

  // Construct a synthetic upstream string containing every exact P1..P7 needle once.
  const parts = ['/* synthetic xterm 6.0.0 fixture */'];
  for (const patch of realPatches) {
    for (let i = 0; i < patch.edits.length; i++) {
      parts.push(`/* ${patch.id}_${i} */${patch.edits[i].from}/* end_${patch.id}_${i} */`);
    }
  }
  const upstreamText = parts.join('\n');
  const upstreamBuf = Buffer.from(upstreamText, 'utf8');

  let cur = upstreamText;
  let midBuf = null;
  for (const patch of realPatches) {
    for (const edit of patch.edits) {
      cur = cur.replace(edit.from, edit.to);
    }
    if (patch.id === 'P3') {
      midBuf = Buffer.from(cur, 'utf8');
    }
  }
  const finalBuf = Buffer.from(cur, 'utf8');

  const xtermSpec = {
    package: '@xterm/xterm',
    version: '6.0.0',
    bytes: finalBuf.length,
    sha256: sha256(finalBuf),
    upstream: {
      member: 'package/lib/xterm.js',
      bytes: upstreamBuf.length,
      sha256: sha256(upstreamBuf),
    },
    intermediate: {
      throughPatch: 'P3',
      bytes: midBuf.length,
      sha256: sha256(midBuf),
    },
    patches: structuredClone(realPatches),
  };

  return { upstreamText, upstreamBuf, midBuf, finalBuf, xtermSpec };
}

function createFakeScriptDom() {
  const appended = [];
  const view = {};
  const head = {
    appendChild(node) {
      node.parentNode = head;
      appended.push(node);
      return node;
    },
    removeChild(node) {
      const idx = appended.indexOf(node);
      if (idx >= 0) appended.splice(idx, 1);
      node.parentNode = null;
      return node;
    },
  };
  const doc = {
    defaultView: view,
    head,
    createElement(tag) {
      const listeners = new Map();
      const el = {
        tagName: tag.toUpperCase(),
        src: '',
        async: false,
        parentNode: null,
        removed: false,
        addEventListener(type, fn) {
          if (!listeners.has(type)) listeners.set(type, new Set());
          listeners.get(type).add(fn);
        },
        removeEventListener(type, fn) {
          listeners.get(type)?.delete(fn);
        },
        dispatch(type) {
          for (const fn of [...(listeners.get(type) ?? [])]) fn({ type });
        },
        listenerCount(type) {
          return listeners.get(type)?.size ?? 0;
        },
        remove() {
          el.removed = true;
          head.removeChild(el);
        },
      };
      return el;
    },
  };
  return { doc, view, appended };
}

test('applyXtermPatches replays P1..P7 deterministically and verifies intermediate P3 & final P7 digests', () => {
  const { upstreamBuf, finalBuf, xtermSpec } = buildSyntheticXtermFixture();
  const out = applyXtermPatches(upstreamBuf, xtermSpec);
  assert.ok(Buffer.isBuffer(out));
  assert.equal(out.length, finalBuf.length);
  assert.equal(sha256(out), xtermSpec.sha256);

  // Also accepts a wrapper manifest object { assets: { 'xterm.js': spec } }.
  const outFromWrapper = applyXtermPatches(upstreamBuf.toString('utf8'), { assets: { 'xterm.js': xtermSpec } });
  assert.equal(sha256(outFromWrapper), xtermSpec.sha256);
});

test('applyXtermPatches fails closed on upstream SHA mismatch, missing/duplicate/overlapping needle, bad byteDelta, duplicate id, and P3/P7 mismatch', () => {
  const { upstreamText, xtermSpec } = buildSyntheticXtermFixture();

  // Upstream SHA mismatch
  assert.throws(
    () => applyXtermPatches(upstreamText + 'X', xtermSpec),
    /Upstream xterm\.js digest mismatch/,
  );

  // Missing needle (even when upstream digest matches the mutated source)
  const missingNeedleText = upstreamText.replace(xtermSpec.patches[0].edits[0].from, 'MISSING_NEEDLE');
  const missingSpec = structuredClone(xtermSpec);
  missingSpec.upstream.bytes = Buffer.byteLength(missingNeedleText, 'utf8');
  missingSpec.upstream.sha256 = sha256(missingNeedleText);
  assert.throws(
    () => applyXtermPatches(missingNeedleText, missingSpec),
    /expected 1 match, found 0/,
  );

  // Duplicate needle (2 occurrences of P1 edit needle)
  const dupText = upstreamText + '\n' + xtermSpec.patches[0].edits[0].from;
  const dupSpec = structuredClone(xtermSpec);
  dupSpec.upstream.bytes = Buffer.byteLength(dupText, 'utf8');
  dupSpec.upstream.sha256 = sha256(dupText);
  assert.throws(
    () => applyXtermPatches(dupText, dupSpec),
    /expected 1 match, found 2/,
  );

  // Overlapping needle ('aa' inside 'aaa' must count as 2 matches, not 1)
  const overlapSrc = 'aaa';
  const overlapSpec = {
    bytes: 3,
    sha256: sha256('bba'),
    upstream: { bytes: 3, sha256: sha256(overlapSrc) },
    patches: [{ id: 'P1', byteDelta: 0, edits: [{ from: 'aa', to: 'bb' }] }],
  };
  assert.throws(
    () => applyXtermPatches(overlapSrc, overlapSpec),
    /expected 1 match, found 2/,
  );

  // Non-integer byteDelta rejected
  const badDeltaSpec = structuredClone(xtermSpec);
  badDeltaSpec.patches[0].byteDelta = '54';
  assert.throws(
    () => applyXtermPatches(upstreamText, badDeltaSpec),
    /Invalid byteDelta/,
  );

  // Duplicate patch id rejected
  const dupIdSpec = structuredClone(xtermSpec);
  dupIdSpec.patches[1].id = dupIdSpec.patches[0].id;
  assert.throws(
    () => applyXtermPatches(upstreamText, dupIdSpec),
    /Duplicate xterm patch id/,
  );

  // Intermediate P3 digest mismatch
  const badMidSpec = structuredClone(xtermSpec);
  badMidSpec.intermediate.sha256 = '0'.repeat(64);
  assert.throws(
    () => applyXtermPatches(upstreamText, badMidSpec),
    /intermediate digest mismatch after P3/,
  );

  // Final digest mismatch
  const badFinalSpec = structuredClone(xtermSpec);
  badFinalSpec.sha256 = 'f'.repeat(64);
  assert.throws(
    () => applyXtermPatches(upstreamText, badFinalSpec),
    /Patched xterm\.js digest mismatch/,
  );
});

test('syncVendorFromDir and verifyVendorDir enforce manifest schema, extra files, symlink ancestors, case/prefix collisions, and tampering', () => {
  withTempDir((tmpRoot) => {
    const { upstreamBuf, finalBuf, xtermSpec } = buildSyntheticXtermFixture();
    const cssContent = Buffer.from('.xterm { color: #fff; }\n', 'utf8');
    const fontContent = Buffer.from('wOF2-fake-font-bytes', 'utf8');

    const manifest = {
      schemaVersion: 1,
      assets: {
        'xterm.js': xtermSpec,
        'xterm.css': {
          package: '@xterm/xterm',
          version: '6.0.0',
          bytes: cssContent.length,
          sha256: sha256(cssContent),
        },
        'fonts/KaTeX_Main-Regular.woff2': {
          package: 'katex',
          version: '0.18.1',
          bytes: fontContent.length,
          sha256: sha256(fontContent),
        },
      },
    };
    const manifestPath = path.join(tmpRoot, 'manifest.json');
    fs.writeFileSync(manifestPath, JSON.stringify(manifest, null, 2), 'utf8');

    const sourceDir = path.join(tmpRoot, 'src');
    const targetDir = path.join(tmpRoot, 'dist');
    fs.mkdirSync(path.join(sourceDir, 'fonts'), { recursive: true });
    // Put raw upstream xterm.js in sourceDir to verify automatic P1..P7 replay.
    fs.writeFileSync(path.join(sourceDir, 'xterm.js'), upstreamBuf);
    fs.writeFileSync(path.join(sourceDir, 'xterm.css'), cssContent);
    fs.writeFileSync(path.join(sourceDir, 'fonts/KaTeX_Main-Regular.woff2'), fontContent);

    const syncRes = syncVendorFromDir(manifestPath, sourceDir, targetDir);
    assert.equal(syncRes.ok, true);
    assert.equal(syncRes.syncedCount, 3);
    assert.equal(syncRes.verifiedCount, 3);
    assert.equal(syncRes.patchedXterm, true);
    assert.equal(sha256(fs.readFileSync(path.join(targetDir, 'xterm.js'))), sha256(finalBuf));

    const cleanCheck = verifyVendorDir(manifestPath, targetDir);
    assert.deepEqual(cleanCheck, { ok: true, verifiedCount: 3, missing: [], mismatched: [], extra: [] });

    // CLI --check exits 0 when valid
    const cliOut = execFileSync(
      process.execPath,
      [SYNC_SCRIPT_PATH, '--manifest', manifestPath, '--target-dir', targetDir, '--check'],
      { encoding: 'utf8' },
    );
    assert.match(cliOut, /Verified 3 vendor assets/);

    // Unlisted extra file fails verifyVendorDir
    const roguePath = path.join(targetDir, 'rogue.js');
    fs.writeFileSync(roguePath, 'alert(1)\n', 'utf8');
    const withExtra = verifyVendorDir(manifestPath, targetDir);
    assert.equal(withExtra.ok, false);
    assert.deepEqual(withExtra.extra, ['rogue.js']);
    fs.unlinkSync(roguePath);

    // Tampered byte detection
    fs.writeFileSync(path.join(targetDir, 'xterm.css'), Buffer.from('.xterm { color: #000; }\n', 'utf8'));
    const tampered = verifyVendorDir(manifestPath, targetDir);
    assert.equal(tampered.ok, false);
    assert.equal(tampered.verifiedCount, 2);
    assert.equal(tampered.mismatched.length, 1);
    assert.equal(tampered.mismatched[0].asset, 'xterm.css');
    assert.equal(tampered.mismatched[0].reason, 'digest-mismatch');

    // Missing file detection
    fs.unlinkSync(path.join(targetDir, 'fonts/KaTeX_Main-Regular.woff2'));
    const missing = verifyVendorDir(manifestPath, targetDir);
    assert.equal(missing.ok, false);
    assert.deepEqual(missing.missing, ['fonts/KaTeX_Main-Regular.woff2']);

    // Symlink rejection in targetDir during verifyVendorDir
    fs.symlinkSync(path.join(sourceDir, 'fonts/KaTeX_Main-Regular.woff2'), path.join(targetDir, 'fonts/KaTeX_Main-Regular.woff2'));
    const symVerify = verifyVendorDir(manifestPath, targetDir);
    assert.equal(symVerify.ok, false);
    assert.ok(symVerify.mismatched.some((m) => m.asset === 'fonts/KaTeX_Main-Regular.woff2' && m.reason === 'symlink'));

    // Symlink rejection in targetDir during syncVendorFromDir
    assert.throws(
      () => syncVendorFromDir(manifestPath, sourceDir, targetDir),
      /Refusing to overwrite symlink target asset/,
    );

    // Symlink ancestor rejection on sourceDir and targetDir
    const realParent = path.join(tmpRoot, 'real-parent');
    fs.mkdirSync(path.join(realParent, 'nested-src', 'fonts'), { recursive: true });
    fs.writeFileSync(path.join(realParent, 'nested-src', 'xterm.js'), finalBuf);
    fs.writeFileSync(path.join(realParent, 'nested-src', 'xterm.css'), cssContent);
    fs.writeFileSync(path.join(realParent, 'nested-src', 'fonts/KaTeX_Main-Regular.woff2'), fontContent);
    const linkParent = path.join(tmpRoot, 'link-parent');
    fs.symlinkSync(realParent, linkParent);
    assert.throws(
      () => syncVendorFromDir(manifestPath, path.join(linkParent, 'nested-src'), path.join(tmpRoot, 'out1')),
      /symlink ancestor/,
    );
    assert.throws(
      () => syncVendorFromDir(manifestPath, sourceDir, path.join(linkParent, 'new-out')),
      /symlink ancestor/,
    );

    // Symlink rejection in sourceDir (and ensures targetDir is not partially created on error)
    const symSource = path.join(tmpRoot, 'sym-src');
    const untouchedTarget = path.join(tmpRoot, 'untouched-dist');
    fs.mkdirSync(path.join(symSource, 'fonts'), { recursive: true });
    fs.writeFileSync(path.join(symSource, 'xterm.js'), finalBuf);
    fs.symlinkSync(path.join(sourceDir, 'xterm.css'), path.join(symSource, 'xterm.css'));
    fs.writeFileSync(path.join(symSource, 'fonts/KaTeX_Main-Regular.woff2'), fontContent);
    assert.throws(
      () => syncVendorFromDir(manifestPath, symSource, untouchedTarget),
      /Refusing symlink source asset/,
    );
    assert.equal(fs.existsSync(untouchedTarget), false);

    // Reject path traversal asset key in manifest
    const badManifestPath = path.join(tmpRoot, 'bad-manifest.json');
    fs.writeFileSync(
      badManifestPath,
      JSON.stringify({ schemaVersion: 1, assets: { '../escape.js': { bytes: 1, sha256: 'a'.repeat(64) } } }),
      'utf8',
    );
    assert.throws(() => verifyVendorDir(badManifestPath, targetDir), /Unsafe manifest asset key/);

    // Reject unsupported schemaVersion
    const badSchemaPath = path.join(tmpRoot, 'bad-schema.json');
    fs.writeFileSync(
      badSchemaPath,
      JSON.stringify({ schemaVersion: 999, assets: { 'a.js': { bytes: 1, sha256: 'a'.repeat(64) } } }),
      'utf8',
    );
    assert.throws(() => verifyVendorDir(badSchemaPath, targetDir), /expected schemaVersion 1/);

    // Reject case-insensitive duplicate keys
    const dupCasePath = path.join(tmpRoot, 'dup-case.json');
    fs.writeFileSync(
      dupCasePath,
      JSON.stringify({
        schemaVersion: 1,
        assets: {
          'xterm.js': { bytes: 1, sha256: 'a'.repeat(64) },
          'XTerm.js': { bytes: 1, sha256: 'a'.repeat(64) },
        },
      }),
      'utf8',
    );
    assert.throws(() => verifyVendorDir(dupCasePath, targetDir), /Duplicate case-insensitive/);

    // Reject file/directory prefix collision (a.js vs a.js/b.js)
    const prefixCollisionPath = path.join(tmpRoot, 'prefix-collision.json');
    fs.writeFileSync(
      prefixCollisionPath,
      JSON.stringify({
        schemaVersion: 1,
        assets: {
          'a.js': { bytes: 1, sha256: 'a'.repeat(64) },
          'a.js/b.js': { bytes: 1, sha256: 'b'.repeat(64) },
        },
      }),
      'utf8',
    );
    assert.throws(() => verifyVendorDir(prefixCollisionPath, targetDir), /collides with a directory prefix/);
  });
});

test('loadClassicScript enforces strict /static/ URL validation, dotted globals, isolated globalName checks, and retry cleanup', async () => {
  const { doc, view, appended } = createFakeScriptDom();
  const cache = new Map();

  // Negative controls: reject unsafe URLs synchronously.
  for (const badUrl of [
    'https://cdn.example.com/static/xterm.js',
    '//evil.example/static/xterm.js',
    'javascript:alert(1)',
    'data:text/javascript,alert(1)',
    '/static/../secret.js',
    '/static/%2e%2e/secret.js',
    '/static/%00bad.js',
    '/static/%5cbad.js',
    '/static/',
    '/static/xterm.js?bust=1',
    '/static/xterm.js#frag',
    '/api/not-static.js',
    '/static/a\\b.js',
  ]) {
    assert.throws(() => loadClassicScript(badUrl, { document: doc, loadedScripts: cache }), RangeError);
  }
  assert.equal(appended.length, 0);

  // Single-flight deduplication + independent per-caller globalName resolution:
  // Caller A asks for a wrong globalName while Caller B asks for the real dotted global 'FitAddon.FitAddon'.
  // Caller A rejects, while Caller B still resolves cleanly!
  const pWrong = loadClassicScript('/static/vendor/dist/addon-fit.js', {
    document: doc,
    globalName: 'WrongGlobal',
    loadedScripts: cache,
  });
  const pRight = loadClassicScript('/static/vendor/dist/addon-fit.js', {
    document: doc,
    globalName: 'FitAddon.FitAddon',
    loadedScripts: cache,
  });
  assert.equal(appended.length, 1);
  assert.equal(appended[0].src, '/static/vendor/dist/addon-fit.js');

  const FakeFitCtor = function FakeFitAddon() {};
  view.FitAddon = { FitAddon: FakeFitCtor };
  appended[0].dispatch('load');

  await assert.rejects(pWrong, /did not expose global 'WrongGlobal'/);
  assert.equal(await pRight, FakeFitCtor);
  assert.equal(appended[0].listenerCount('load'), 0);
  assert.equal(appended[0].listenerCount('error'), 0);

  // Does not leak globalThis when doc.defaultView is present.
  globalThis.__mpLeakedGlobalTest = 'should-not-read';
  try {
    const pLeak = loadClassicScript('/static/vendor/dist/addon-fit.js', {
      document: doc,
      globalName: '__mpLeakedGlobalTest',
      loadedScripts: cache,
    });
    await assert.rejects(pLeak, /did not expose global '__mpLeakedGlobalTest'/);
  } finally {
    delete globalThis.__mpLeakedGlobalTest;
  }

  // Subsequent call resolves from existing global without appending another script.
  const r3 = await loadClassicScript('/static/vendor/dist/addon-fit.js', {
    document: doc,
    globalName: 'FitAddon.FitAddon',
    loadedScripts: cache,
  });
  assert.equal(r3, FakeFitCtor);
  assert.equal(appended.length, 1);

  // Failed load cleans up script node and cache entry so retry works.
  const failPromise = loadClassicScript('/static/vendor/dist/katex.min.js', {
    document: doc,
    globalName: 'katex',
    loadedScripts: cache,
  });
  assert.equal(appended.length, 2);
  const failedScript = appended[1];
  failedScript.dispatch('error');
  await assert.rejects(failPromise, /Failed to load classic script/);
  assert.equal(failedScript.removed, true);
  assert.equal(cache.has('/static/vendor/dist/katex.min.js'), false);
  assert.equal(appended.length, 1);

  // Retry succeeds cleanly.
  const retryPromise = loadClassicScript('/static/vendor/dist/katex.min.js', {
    document: doc,
    globalName: 'katex',
    loadedScripts: cache,
  });
  assert.equal(appended.length, 2);
  view.katex = { renderToString: () => '<span/>' };
  appended[1].dispatch('load');
  assert.equal(await retryPromise, view.katex);
});

test('mountXtermTerminal unwraps UMD addons, wires OSC 8 linkHandler, toggles disableStdin, handles WebGL fallback safely, and rejects bad addons', () => {
  const events = [];
  const disposedItems = [];
  let capturedLinkHandler = null;
  let capturedContextLossHandler = null;

  class FakeTerminal {
    constructor(opts) {
      this.options = { disableStdin: false, ...opts };
      this.opts = opts;
      this.loadedAddons = [];
      this.unicode = { activeVersion: '6' };
      this.textarea = { readOnly: false, blurCount: 0, blur() { this.blurCount++; } };
      this.buffer = {
        active: {
          length: 2,
          getLine(i) {
            return { translateToString: () => (i === 0 ? 'hello world' : 'prompt$ ') };
          },
        },
      };
      this.dataHandlers = [];
      this.resizeHandlers = [];
      this.disposeCount = 0;
    }
    loadAddon(addon) { this.loadedAddons.push(addon); }
    open(container) { events.push(['open', container]); }
    write(data) { events.push(['write', data]); }
    reset() { events.push(['reset']); }
    focus() { events.push(['focus']); }
    onData(cb) {
      this.dataHandlers.push(cb);
      return { dispose: () => disposedItems.push('onData') };
    }
    onResize(cb) {
      this.resizeHandlers.push(cb);
      return { dispose: () => disposedItems.push('onResize') };
    }
    dispose() { this.disposeCount++; disposedItems.push('terminal'); }
  }

  class FakeFitAddon {
    fit() { events.push(['fit']); return { cols: 80, rows: 24 }; }
    dispose() { disposedItems.push('fit'); }
  }

  class FakeUnicode11Addon {
    dispose() { disposedItems.push('unicode11'); }
  }

  class FakeWebLinksAddon {
    constructor(handler) { capturedLinkHandler = handler; }
    dispose() { disposedItems.push('weblinks'); }
  }

  class FakeWebglAddon {
    onContextLoss(cb) {
      capturedContextLossHandler = cb;
      return { dispose: () => disposedItems.push('webgl-ctx-listener') };
    }
    dispose() { disposedItems.push('webgl'); }
  }

  const activatedLinks = [];
  const dataChunks = [];
  const resizeEvents = [];
  const fallbackErrors = [];
  const container = { id: 'term-box' };

  // Pass UMD namespace objects ({ FitAddon: class ... }, etc.) to verify unwrapping.
  const mounted = mountXtermTerminal({
    container,
    TerminalCtor: FakeTerminal,
    FitAddonCtor: { FitAddon: FakeFitAddon },
    Unicode11AddonCtor: { Unicode11Addon: FakeUnicode11Addon },
    WebLinksAddonCtor: { WebLinksAddon: FakeWebLinksAddon },
    WebglAddonCtor: { WebglAddon: FakeWebglAddon },
    onData: (chunk) => dataChunks.push(chunk),
    onResize: (dims) => resizeEvents.push(dims),
    onLinkActivate: (uri) => activatedLinks.push(uri),
    onWebglFallback: (err) => fallbackErrors.push(err),
    options: { cursorBlink: true },
  });

  assert.equal(mounted.term.unicode.activeVersion, '11');
  assert.equal(mounted.webglActive, true);
  assert.deepEqual(mounted.fit(), { cols: 80, rows: 24 });
  mounted.write('abc');
  mounted.focus();
  mounted.reset();

  // dumpText delegates to dumpScreen(term) from ../terminal/input.js
  assert.equal(mounted.dumpText(), 'hello world\nprompt$ ');

  // Read mode toggles textarea.readOnly + blur only; stdin stays enabled (legacy read mode is not read-only)
  assert.equal(mounted.setReadOnly(true), true);
  assert.equal(mounted.term.options.disableStdin, false);
  assert.equal(mounted.term.textarea.readOnly, true);
  assert.equal(mounted.term.textarea.blurCount, 1);
  assert.equal(mounted.setReadOnly(false), true);
  assert.equal(mounted.term.options.disableStdin, false);
  assert.equal(mounted.term.textarea.readOnly, false);

  // Wire callbacks
  mounted.term.dataHandlers[0]('ls\r');
  mounted.term.resizeHandlers[0]({ cols: 100, rows: 30 });
  assert.deepEqual(dataChunks, ['ls\r']);
  assert.deepEqual(resizeEvents, [{ cols: 100, rows: 30 }]);

  // OSC 8 termOptions.linkHandler wired & scheme-guarded
  assert.equal(typeof mounted.term.opts.linkHandler?.activate, 'function');
  assert.equal(mounted.term.opts.linkHandler.allowNonHttpProtocols, false);
  let prevented = 0;
  const fakeEvent = { preventDefault() { prevented++; } };
  mounted.term.opts.linkHandler.activate(fakeEvent, 'https://osc8.example.org/item');
  mounted.term.opts.linkHandler.activate(fakeEvent, 'javascript:alert(9)');
  mounted.term.opts.linkHandler.activate(fakeEvent, 'file:///etc/hosts');

  // WebLinksAddon scheme guard: allows https/http, blocks javascript:/file:/data:
  capturedLinkHandler(fakeEvent, 'https://example.org/docs');
  capturedLinkHandler(fakeEvent, 'http://localhost:8080/x');
  capturedLinkHandler(fakeEvent, 'javascript:alert(1)');
  capturedLinkHandler(fakeEvent, 'file:///etc/passwd');
  capturedLinkHandler(fakeEvent, 'data:text/html,<script>alert(1)</script>');
  assert.equal(prevented, 8);
  assert.deepEqual(activatedLinks, [
    'https://osc8.example.org/item',
    'https://example.org/docs',
    'http://localhost:8080/x',
  ]);

  // WebGL context loss falls back cleanly and fires onWebglFallback exactly once
  capturedContextLossHandler();
  capturedContextLossHandler();
  assert.equal(mounted.webglActive, false);
  assert.equal(fallbackErrors.length, 1);
  assert.ok(disposedItems.includes('webgl'));

  // Idempotent dispose
  mounted.dispose();
  mounted.dispose();
  // Post-dispose onContextLoss is a strict no-op
  capturedContextLossHandler();
  assert.equal(fallbackErrors.length, 1);
  assert.equal(mounted.term.disposeCount, 1);
  assert.equal(mounted.dumpText(), '');
  assert.equal(mounted.fit(), null);
  assert.ok(disposedItems.includes('fit'));
  assert.ok(disposedItems.includes('unicode11'));
  assert.ok(disposedItems.includes('weblinks'));
  assert.ok(disposedItems.includes('onData'));
  assert.ok(disposedItems.includes('onResize'));

  // onContextLoss where active.dispose() throws still calls onWebglFallback exactly ONCE
  let throwingCtxLoss = null;
  const singleFallbackErrs = [];
  class ThrowingDisposeWebglAddon {
    onContextLoss(cb) { throwingCtxLoss = cb; return { dispose() {} }; }
    dispose() { throw new Error('gl dispose boom'); }
  }
  const singleMount = mountXtermTerminal({
    container,
    TerminalCtor: FakeTerminal,
    WebglAddonCtor: ThrowingDisposeWebglAddon,
    onWebglFallback: (err) => singleFallbackErrs.push(err),
  });
  throwingCtxLoss();
  assert.equal(singleFallbackErrs.length, 1);
  assert.match(singleFallbackErrs[0].message, /gl dispose boom/);
  singleMount.dispose();
  throwingCtxLoss();
  assert.equal(singleFallbackErrs.length, 1);

  // Non-null invalid addon throws TypeError instead of silently skipping
  assert.throws(
    () => mountXtermTerminal({ container, TerminalCtor: FakeTerminal, FitAddonCtor: { WrongKey: 123 } }),
    TypeError,
  );
  assert.throws(
    () => mountXtermTerminal({ container, TerminalCtor: FakeTerminal, WebglAddonCtor: 'not-a-ctor' }),
    TypeError,
  );

  // WebGL constructor failure falls back cleanly to Canvas/DOM without throwing
  class ThrowingWebglAddon {
    constructor() { throw new Error('WebGL2 unsupported'); }
  }
  const ctorFallbackErrors = [];
  const fallbackMount = mountXtermTerminal({
    container,
    TerminalCtor: FakeTerminal,
    WebglAddonCtor: ThrowingWebglAddon,
    onWebglFallback: (err) => ctorFallbackErrors.push(err),
  });
  assert.equal(fallbackMount.webglActive, false);
  assert.equal(ctorFallbackErrors.length, 1);
  assert.match(ctorFallbackErrors[0].message, /WebGL2 unsupported/);
  fallbackMount.dispose();
});

test('sanitizeSvgMarkup blocks parser/regex bypass vectors, namespaced scripts, CSS hex escapes, image/SMIL, and non-SVG roots', () => {
  const dirty = [
    '<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "http://evil.invalid/x.dtd">',
    '<?xml-stylesheet type="text/xsl" href="https://evil.invalid/x.xsl"?>',
    '<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)" viewBox="0 0 100 100">',
    '<script>alert("xss")</script>',
    '<foreignObject width="100" height="100"><body xmlns="http://www.w3.org/1999/xhtml"><img src=x onerror=alert(1)></body></foreignObject>',
    '<iframe src="https://evil.invalid"></iframe>',
    '<object data="javascript:alert(1)"></object>',
    '<embed src="https://evil.invalid/x.swf"/>',
    '<use href="https://evil.invalid/defs.svg#pwn"/>',
    '<use xlink:href="javascript:alert(1)"/>',
    '<use href="#local-marker"/>',
    '<a href="javascript:alert(2)" onclick="steal()"><rect width="10" height="10" fill="#0f0"/></a>',
    '<a xlink:href="&#106;&#97;&#118;&#97;&#115;&#99;&#114;&#105;&#112;&#116;:alert(3)"><text x="5" y="15">Hi</text></a>',
    '<a href="https://example.org/safe" onmouseover="x()"><circle cx="10" cy="10" r="5"/></a>',
    '<style>@import url("https://evil.invalid/a.css");</style>',
    '<style>.node rect { fill: #eef; }</style>',
    '<title><img src="x" onerror="alert(1)"/>Diagram Title</title>',
    '</svg>',
  ].join('');

  const clean = sanitizeSvgMarkup(dirty);
  assert.ok(clean.startsWith('<svg '));
  assert.doesNotMatch(clean, /<script/i);
  assert.doesNotMatch(clean, /<foreignObject/i);
  assert.doesNotMatch(clean, /<iframe/i);
  assert.doesNotMatch(clean, /<object/i);
  assert.doesNotMatch(clean, /<embed/i);
  assert.doesNotMatch(clean, /<img/i);
  assert.doesNotMatch(clean, /\bon(?:load|click|error|mouseover)\s*=/i);
  assert.doesNotMatch(clean, /javascript:/i);
  assert.doesNotMatch(clean, /evil\.invalid/i);
  assert.doesNotMatch(clean, /@import/i);
  assert.match(clean, /<use href="#local-marker"\/>/);
  assert.match(clean, /href="https:\/\/example\.org\/safe"/);
  assert.match(clean, /rel="noopener noreferrer"/);
  assert.match(clean, /\.node rect \{ fill: #eef; \}/);
  assert.match(clean, /<text x="5" y="15">Hi<\/text>/);
  assert.match(clean, /<title>Diagram Title<\/title>/);

  // Regression suite for adversarial SVG sanitizer bypasses:
  const slashBypass = sanitizeSvgMarkup('<svg/onload=alert(1)><rect width="10" height="10"/></svg>');
  assert.doesNotMatch(slashBypass, /onload/i);
  assert.match(slashBypass, /<rect width="10" height="10"\/>/);

  const ltInAttrBypass = sanitizeSvgMarkup('<svg title="<" onload="alert(1)"><rect width="5" height="5"/></svg>');
  assert.doesNotMatch(ltInAttrBypass, /onload/i);
  assert.doesNotMatch(ltInAttrBypass, /alert/);

  const gtInAttrBypass = sanitizeSvgMarkup('<svg><g data-x=">" onload="alert(1)"><rect width="5" height="5"/></g></svg>');
  assert.doesNotMatch(gtInAttrBypass, /onload/i);
  assert.doesNotMatch(gtInAttrBypass, /data-x/);

  const nestedSplitScript = sanitizeSvgMarkup('<svg><scr<iframe/>ipt>alert(1)</scr<iframe/>ipt><rect width="5" height="5"/></svg>');
  assert.doesNotMatch(nestedSplitScript, /<script/i);
  assert.doesNotMatch(nestedSplitScript, /<iframe/i);

  const nsScript = sanitizeSvgMarkup('<svg xmlns:x="http://www.w3.org/2000/svg"><x:script>alert(1)</x:script><rect width="5" height="5"/></svg>');
  assert.doesNotMatch(nsScript, /script/i);
  assert.doesNotMatch(nsScript, /alert/);

  const cssHexUrl = sanitizeSvgMarkup('<svg><style>a{background:\\75rl(https://evil.invalid/a)}</style><rect width="5" height="5"/></svg>');
  assert.doesNotMatch(cssHexUrl, /<style/i);
  assert.doesNotMatch(cssHexUrl, /evil\.invalid/i);

  const cssCommentUrl = sanitizeSvgMarkup('<svg><style>a{background:u/**/rl(https://evil.invalid/a)}</style></svg>');
  assert.doesNotMatch(cssCommentUrl, /<style/i);

  const cssLocalGrad = sanitizeSvgMarkup('<svg><style>a{fill:url(#safe-grad)}</style></svg>');
  assert.match(cssLocalGrad, /url\(#safe-grad\)/);

  const svgImage = sanitizeSvgMarkup('<svg><image href="https://evil.invalid/t.png"/></svg>');
  assert.doesNotMatch(svgImage, /<image/i);
  assert.doesNotMatch(svgImage, /evil\.invalid/i);

  const svgImageSvgData = sanitizeSvgMarkup('<svg><image href="data:image/svg+xml;base64,PHN2Zz48L3N2Zz4="/></svg>');
  assert.doesNotMatch(svgImageSvgData, /<image/i);

  const svgImagePngData = sanitizeSvgMarkup('<svg><image width="10" height="10" xlink:href="data:image/png;base64,iVBORw0KGgo="/></svg>');
  assert.match(svgImagePngData, /<image[^>]*xlink:href="data:image\/png;base64,iVBORw0KGgo="/i);

  const svgSmil = sanitizeSvgMarkup('<svg><animateTransform attributeName="transform" type="rotate" from="0" to="360"/></svg>');
  assert.doesNotMatch(svgSmil, /animate/i);

  // Reject non-SVG markup and leading non-SVG tags fail-closed
  assert.throws(() => sanitizeSvgMarkup('<div>not svg</div>'), RangeError);
  assert.throws(() => sanitizeSvgMarkup('<img src=x><svg></svg>'), RangeError);
});

test('sanitizeHtmlMarkup strips unsafe HTML/URI payloads while preserving benign prose and KaTeX layout', () => {
  const dirtyHtml = [
    '<iframe srcdoc="<script>alert(1)</script>"></iframe>',
    '<a href="&#106;avascript:alert(1)">bad-link</a>',
    '<a href="https://example.org/ok">good-link</a>',
    '<form action="https://evil.invalid/steal"><input type="text" value="x"/><button>go</button></form>',
    '<p>only=true and javascript: The Good Parts and one=1</p>',
    '<span class="katex" style="height:1.2em;top:-0.5em;position:relative;"><span class="mord">x</span></span>',
    '<div style="position:fixed;top:0;left:0">overlay</div>',
    '<div style="position:sticky;top:0">sticky</div>',
    '<span style="background:url(https://evil.invalid/track.png)">stripped-style</span>',
    '<img src="/api/file?path=chart.png" alt="Chart" onerror="alert(1)"/>',
    '<img src="javascript:alert(1)" alt="Bad"/>',
  ].join('');

  const clean = sanitizeHtmlMarkup(dirtyHtml);
  assert.doesNotMatch(clean, /<iframe/i);
  assert.doesNotMatch(clean, /<script/i);
  assert.doesNotMatch(clean, /<form/i);
  assert.doesNotMatch(clean, /<input/i);
  assert.doesNotMatch(clean, /<button/i);
  assert.doesNotMatch(clean, /onerror/i);
  assert.doesNotMatch(clean, /evil\.invalid/i);
  assert.doesNotMatch(clean, /href="[^"]*javascript:/i);
  assert.doesNotMatch(clean, /src="[^"]*javascript:/i);
  assert.doesNotMatch(clean, /position\s*:\s*(?:fixed|sticky)/i);

  // Preserves benign prose untouched
  assert.match(clean, /only=true and javascript: The Good Parts and one=1/);
  // Preserves safe links, KaTeX styles, and safe /api/file images
  assert.match(clean, /<a href="https:\/\/example\.org\/ok" rel="noopener noreferrer">good-link<\/a>/);
  assert.match(clean, /<span class="katex" style="height:1\.2em;top:-0\.5em;position:relative">/);
  assert.match(clean, /<img src="\/api\/file\?path=chart\.png" alt="Chart">/);
});

test('createDocumentRenderer enforces safe upstream options across markdown-it, KaTeX, Mermaid, and PDF.js', async () => {
  // 1. markdown-it factory receives html: false and safe validateLink
  let receivedMdOpts = null;
  let createdMdInstance = null;
  const fakeMdFactory = (opts) => {
    receivedMdOpts = opts;
    createdMdInstance = {
      options: opts,
      render(src) {
        return `<p>${src.replace(/</g, '&lt;').replace(/>/g, '&gt;')}</p>`;
      },
    };
    return createdMdInstance;
  };

  // 2. KaTeX receives trust: false, throwOnError: false, maxSize: 20, maxExpand: 500
  const katexCalls = [];
  const fakeKatex = {
    renderToString(tex, opts) {
      katexCalls.push({ tex, opts });
      return `<span class="katex">${tex}</span>`;
    },
  };
  const fakeMathSplit = (src) => {
    const idx = src.indexOf('$x^2$');
    if (idx === -1) return [{ type: 'text', data: src }];
    return [
      { type: 'text', data: src.slice(0, idx) },
      { type: 'math', data: 'x^2', display: false },
      { type: 'text', data: src.slice(idx + 5) },
    ];
  };

  // 3. Mermaid receives securityLevel: 'strict', htmlLabels: false, and output is sanitized
  const mermaidInitCalls = [];
  const mermaidRenderCalls = [];
  const fakeMermaid = {
    initialize(cfg) { mermaidInitCalls.push(cfg); },
    async render(id, diagram) {
      mermaidRenderCalls.push({ id, diagram });
      return {
        svg: `<svg id="${id}" onload="alert(1)"><script>pwn()</script><a href="javascript:bad()"><g><text>A->B</text></g></a></svg>`,
      };
    },
  };

  // 4. PDF.js sets GlobalWorkerOptions.workerSrc before getDocument and passes isEvalSupported: false
  const pdfCalls = [];
  const fakePdfjs = {
    GlobalWorkerOptions: { workerSrc: '' },
    getDocument(src) {
      pdfCalls.push({ src, workerSrcAtCall: fakePdfjs.GlobalWorkerOptions.workerSrc });
      return { promise: Promise.resolve({ numPages: 3 }) };
    },
  };

  // Unsafe workerSrc rejected at construction time
  assert.throws(
    () => createDocumentRenderer({ pdfjs: fakePdfjs, workerSrc: 'https://evil.invalid/worker.js' }),
    RangeError,
  );
  assert.throws(
    () => createDocumentRenderer({ pdfjs: fakePdfjs, workerSrc: '/static/../worker.js' }),
    RangeError,
  );

  const renderer = createDocumentRenderer({
    markdownIt: fakeMdFactory,
    katex: fakeKatex,
    mathSplit: fakeMathSplit,
    mermaid: fakeMermaid,
    pdfjs: fakePdfjs,
  });

  assert.equal(receivedMdOpts.html, false);
  assert.equal(createdMdInstance.validateLink('https://example.org'), true);
  assert.equal(createdMdInstance.validateLink('#section'), true);
  assert.equal(createdMdInstance.validateLink('javascript:alert(1)'), false);
  assert.equal(createdMdInstance.validateLink('//evil.invalid/x'), false);

  const mdHtml = renderer.renderMarkdown('Hello <b>world</b> $x^2$');
  assert.match(mdHtml, /&lt;b&gt;world&lt;\/b&gt;/);
  assert.match(mdHtml, /<span class="katex">x\^2<\/span>/);
  assert.equal(katexCalls.length, 1);
  assert.equal(katexCalls[0].opts.trust, false);
  assert.equal(katexCalls[0].opts.throwOnError, false);
  assert.equal(katexCalls[0].opts.displayMode, false);
  assert.equal(katexCalls[0].opts.maxSize, 20);
  assert.equal(katexCalls[0].opts.maxExpand, 500);

  // Direct renderMath with displayMode: true and optional output mode
  renderer.renderMath('\\frac{1}{2}', { displayMode: true });
  assert.equal(katexCalls[1].opts.displayMode, true);
  assert.equal(katexCalls[1].opts.trust, false);
  assert.equal('output' in katexCalls[1].opts, false);
  renderer.renderMath('x^2', { displayMode: false, output: 'html' });
  assert.equal(katexCalls[2].opts.output, 'html');
  renderer.renderMath('x^2', { displayMode: false, output: 'bogus' });
  assert.equal('output' in katexCalls[3].opts, false);

  // Mermaid strict + htmlLabels: false + sanitized output
  const svg = await renderer.renderMermaidSvg('graph TD; A-->B;', { id: 'diag_1' });
  assert.equal(mermaidInitCalls.length, 1);
  assert.equal(mermaidInitCalls[0].securityLevel, 'strict');
  assert.equal(mermaidInitCalls[0].startOnLoad, false);
  assert.equal(mermaidInitCalls[0].htmlLabels, false);
  assert.equal(mermaidInitCalls[0].flowchart.htmlLabels, false);
  assert.equal(mermaidRenderCalls[0].id, 'diag_1');
  assert.doesNotMatch(svg, /<script/i);
  assert.doesNotMatch(svg, /onload/i);
  assert.doesNotMatch(svg, /javascript:/i);
  assert.match(svg, /<text>A-&gt;B<\/text>/);

  // PDF.js workerSrc + isEvalSupported: false across object, string URL, and Uint8Array
  const loadingTask = renderer.loadPdfDocument({ url: '/api/raw/sample.pdf' });
  assert.equal(pdfCalls.length, 1);
  assert.equal(pdfCalls[0].workerSrcAtCall, '/static/vendor/dist/pdf.worker.mjs');
  assert.deepEqual(pdfCalls[0].src, { isEvalSupported: false, url: '/api/raw/sample.pdf' });
  assert.deepEqual(await loadingTask.promise, { numPages: 3 });

  renderer.loadPdfDocument('/api/raw/direct.pdf');
  assert.deepEqual(pdfCalls[1].src, { url: '/api/raw/direct.pdf', isEvalSupported: false });

  const pdfBytes = new Uint8Array([0x25, 0x50, 0x44, 0x46]);
  renderer.loadPdfDocument(pdfBytes);
  assert.deepEqual(pdfCalls[2].src, { data: pdfBytes, isEvalSupported: false });

  // Negative controls: markdown-it instance with truthy html (true or 1) and no .set() is rejected fail-closed.
  assert.throws(
    () => createDocumentRenderer({ markdownIt: { options: { html: true }, render: (s) => s } }),
    /Refusing markdownIt instance with html enabled/,
  );
  assert.throws(
    () => createDocumentRenderer({ markdownIt: { options: { html: 1 }, render: (s) => s } }),
    /Refusing markdownIt instance with html enabled/,
  );

  // Instance with html: true and .set() is automatically hardened to html: false.
  const mutableMd = {
    options: { html: true },
    set(next) { Object.assign(this.options, next); },
    render(s) { return s; },
  };
  const hardened = createDocumentRenderer({ markdownIt: mutableMd });
  assert.equal(mutableMd.options.html, false);
  assert.equal(hardened.renderMarkdown('ok'), 'ok');
});

test('createDocumentRenderer with real vendored markdown-it, KaTeX, and MathSplit protects code fences, inline code, links, and enforces maxSize', () => {
  const mdPath = path.join(REAL_VENDOR_DIST_DIR, 'markdown-it.min.js');
  const katexPath = path.join(REAL_VENDOR_DIST_DIR, 'katex.min.js');
  const mathSplitPath = path.join(REAL_VENDOR_DIST_DIR, 'mathsplit.min.js');
  if (!fs.existsSync(mdPath) || !fs.existsSync(katexPath) || !fs.existsSync(mathSplitPath)) {
    return;
  }

  const ctx = vm.createContext({
    console,
    setTimeout,
    clearTimeout,
    URL,
    atob,
    btoa,
    TextDecoder,
    TextEncoder,
  });
  ctx.globalThis = ctx;
  ctx.window = ctx;
  ctx.self = ctx;
  vm.runInContext(fs.readFileSync(mdPath, 'utf8'), ctx);
  vm.runInContext(fs.readFileSync(katexPath, 'utf8'), ctx);
  vm.runInContext(fs.readFileSync(mathSplitPath, 'utf8'), ctx);

  const renderer = createDocumentRenderer({
    markdownIt: ctx.markdownit,
    katex: ctx.katex,
    mathSplit: ctx.MathSplit,
  });

  const md = [
    'Energy is $E=mc^2$.',
    '',
    '```sh',
    'if [ "$a" = "$b" ]; then echo "$a"; fi',
    '```',
    '',
    'Inline code `$y=mx+b$` and link [click](https://example.com/?q=$x$) and bad [x](javascript:alert(1)).',
  ].join('\n');

  const html = renderer.renderMarkdown(md);
  // Real KaTeX output rendered for $E=mc^2$
  assert.match(html, /class="katex"/);
  assert.match(html, /<annotation encoding="application\/x-tex">E=mc\^2<\/annotation>/);
  // Fenced sh block NOT corrupted by math split
  assert.match(html, /<pre><code class="language-sh">if \[ &quot;\$a&quot; = &quot;\$b&quot; \]; then echo &quot;\$a&quot;; fi\n<\/code><\/pre>/);
  // Inline code span NOT corrupted by math split
  assert.match(html, /<code>\$y=mx\+b\$<\/code>/);
  // Link destination containing $x$ NOT broken by math split
  assert.match(html, /<a href="https:\/\/example\.com\/\?q=\$x\$">click<\/a>/);
  // Unsafe javascript: link blocked by validateLink
  assert.doesNotMatch(html, /href="javascript:/i);

  // KaTeX maxSize: 20 caps rendered CSS/MathML dimensions even though <annotation> keeps original TeX source
  const capped = renderer.renderMath('\\rule{999em}{999em}');
  assert.doesNotMatch(capped, /(?:width|height|border-[a-z-]+-width)[=:]"?999em/);
  assert.match(capped, /width="20em" height="20em"/);
  assert.match(capped, /border-right-width:20em;border-top-width:20em;/);

  // Rendered output passes cleanly through sanitizeHtmlMarkup preserving KaTeX and code
  const sanitized = sanitizeHtmlMarkup(html);
  assert.match(sanitized, /class="katex"/);
  assert.match(sanitized, /if \[ "\$a" = "\$b" \]; then echo "\$a"; fi/);
  assert.match(sanitized, /<a href="https:\/\/example\.com\/\?q=\$x\$" rel="noopener noreferrer">click<\/a>/);
});

test('sanitizeSvgMarkup and sanitizeHtmlMarkup exercise DOMParser path when document.defaultView.DOMParser is available', () => {
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const XLINK_NS = 'http://www.w3.org/1999/xlink';

  const makeEl = (localName, namespaceURI, attrs = [], childNodes = [], textContent = '') => ({
    nodeType: 1,
    localName,
    tagName: localName,
    namespaceURI,
    attributes: attrs,
    childNodes,
    textContent,
  });
  const makeText = (nodeValue) => ({ nodeType: 3, nodeValue });

  class FakeDOMParser {
    parseFromString(src, mime) {
      if (mime === 'image/svg+xml') {
        if (src.includes('PARSE_ERROR')) {
          const errRoot = makeEl('parsererror', 'http://www.mozilla.org/newlayout/xml/parsererror.xml');
          return { documentElement: errRoot, getElementsByTagName: (t) => (t === 'parsererror' ? [errRoot] : []) };
        }
        const scriptEl = makeEl('script', SVG_NS, [], [makeText('alert(1)')], 'alert(1)');
        const titleEl = makeEl('title', SVG_NS, [], [makeEl('img', 'http://www.w3.org/1999/xhtml')], 'Safe Title');
        const linkEl = makeEl(
          'a',
          SVG_NS,
          [
            { name: 'xlink:href', localName: 'href', namespaceURI: XLINK_NS, value: 'https://example.org/doc' },
            { name: 'onclick', localName: 'onclick', namespaceURI: null, value: 'alert(1)' },
          ],
          [makeEl('rect', SVG_NS, [{ name: 'width', localName: 'width', namespaceURI: null, value: '10' }])],
        );
        const badUse = makeEl('use', SVG_NS, [{ name: 'href', localName: 'href', namespaceURI: null, value: 'https://evil.invalid/x.svg#a' }]);
        const goodUse = makeEl('use', SVG_NS, [{ name: 'href', localName: 'href', namespaceURI: null, value: '#ok' }]);
        const root = makeEl(
          'svg',
          SVG_NS,
          [
            { name: 'viewBox', localName: 'viewBox', namespaceURI: null, value: '0 0 10 10' },
            { name: 'onload', localName: 'onload', namespaceURI: null, value: 'pwn()' },
          ],
          [scriptEl, titleEl, linkEl, badUse, goodUse],
        );
        return { documentElement: root, getElementsByTagName: () => [] };
      }
      // text/html
      const body = {
        childNodes: [
          makeEl('iframe', 'http://www.w3.org/1999/xhtml', [{ name: 'srcdoc', value: '<script>1</script>' }]),
          makeEl(
            'p',
            'http://www.w3.org/1999/xhtml',
            [{ name: 'onclick', value: 'bad()' }],
            [makeText('only=true and javascript: The Good Parts')],
          ),
        ],
      };
      return { body };
    }
  }

  const fakeDoc = { defaultView: { DOMParser: FakeDOMParser } };

  const cleanSvg = sanitizeSvgMarkup('<svg/>', { document: fakeDoc });
  assert.doesNotMatch(cleanSvg, /script|onload|onclick|evil\.invalid/);
  assert.match(cleanSvg, /<svg viewBox="0 0 10 10">/);
  assert.match(cleanSvg, /<title>Safe Title<\/title>/);
  assert.match(cleanSvg, /xlink:href="https:\/\/example\.org\/doc" rel="noopener noreferrer"/);
  assert.match(cleanSvg, /<use href="#ok"\/>/);
  assert.throws(() => sanitizeSvgMarkup('PARSE_ERROR', { document: fakeDoc }), RangeError);

  const cleanHtml = sanitizeHtmlMarkup('<iframe/><p>only=true</p>', { document: fakeDoc });
  assert.equal(cleanHtml, '<p>only=true and javascript: The Good Parts</p>');
});

test('resolveStaticAssetUrl uses valid ?v= stamped URLs from window.__ASSET_URLS and rejects unsafe overrides', async () => {
  const { resolveStaticAssetUrl } = await import('../shared/render.js');
  const win = {
    __ASSET_URLS: {
      'pdf.mjs': '/static/vendor/dist/pdf.mjs?v=12345',
      'mermaid.min.js': 'https://evil.example/mermaid.min.js',
      'addon-webgl.js': '/static/vendor/dist/addon-webgl.js?foo=1',
    },
  };
  assert.equal(resolveStaticAssetUrl('/static/vendor/dist/pdf.mjs', win), '/static/vendor/dist/pdf.mjs?v=12345');
  assert.equal(resolveStaticAssetUrl('/static/vendor/dist/mermaid.min.js', win), '/static/vendor/dist/mermaid.min.js');
  assert.equal(resolveStaticAssetUrl('/static/vendor/dist/addon-webgl.js', win), '/static/vendor/dist/addon-webgl.js');
  assert.equal(resolveStaticAssetUrl('/static/vendor/dist/pdf.worker.mjs', win), '/static/vendor/dist/pdf.worker.mjs');
});

test('mountXtermTerminal enforces self-hosted CJK 1:2 font defaults, low-DPI sizing, font-load atlas rebuild, and WebGL DPR repair', async () => {
  const {
    mountXtermTerminal,
    DEFAULT_XTERM_OPTIONS,
    TERMINAL_FONT_FAMILY,
    LOW_DPI_XTERM_FONT_SIZE,
    resolveXtermFontSize,
    extractPrimaryFontFamily,
  } = await import('../shared/render.js');
  assert.equal(DEFAULT_XTERM_OPTIONS.fontSize, 11);
  assert.equal(DEFAULT_XTERM_OPTIONS.fontFamily, TERMINAL_FONT_FAMILY);
  assert.match(TERMINAL_FONT_FAMILY, /^'Sarasa Term SC', /);
  assert.equal(DEFAULT_XTERM_OPTIONS.scrollback, 0);
  assert.equal(DEFAULT_XTERM_OPTIONS.cursorBlink, true);
  assert.equal(DEFAULT_XTERM_OPTIONS.customGlyphs, true);
  assert.equal(DEFAULT_XTERM_OPTIONS.rescaleOverlappingGlyphs, true);
  assert.equal(DEFAULT_XTERM_OPTIONS.allowProposedApi, true);
  assert.equal(LOW_DPI_XTERM_FONT_SIZE, 12);
  assert.equal(extractPrimaryFontFamily(TERMINAL_FONT_FAMILY), 'Sarasa Term SC');
  assert.equal(extractPrimaryFontFamily('monospace'), null);
  assert.equal(resolveXtermFontSize({ devicePixelRatio: 1 }), 12);
  assert.equal(resolveXtermFontSize({ devicePixelRatio: 1.25 }), 12);
  assert.equal(resolveXtermFontSize({ devicePixelRatio: 1.5 }), 11);
  assert.equal(resolveXtermFontSize({ devicePixelRatio: 2 }), 11);
  assert.equal(resolveXtermFontSize(null), 11);

  let roCallback = null;
  let roDisconnected = false;
  class FakeRO {
    constructor(cb) { roCallback = cb; }
    observe() {}
    disconnect() { roDisconnected = true; }
  }
  const glCanvas = { width: 384, height: 689, style: { width: '384px', height: '689px' }, clientWidth: 384, clientHeight: 689 };
  const linkCanvas = { width: 767, height: 1378 };
  const container = {
    ownerDocument: { defaultView: { devicePixelRatio: 2, ResizeObserver: FakeRO } },
    querySelector(sel) {
      if (sel.includes(':not(.xterm-link-layer)')) return glCanvas;
      if (sel.includes('.xterm-link-layer')) return linkCanvas;
      return null;
    },
  };
  const refreshes = [];
  let seenOptions = null;
  class FakeTerminal {
    constructor(opts) { seenOptions = opts; this.rows = 53; this.cols = 64; }
    open() {}
    loadAddon() {}
    refresh(start, end) { refreshes.push([start, end]); }
    dispose() {}
  }
  class FakeWebglAddon {
    onContextLoss() { return { dispose() {} }; }
    dispose() {}
  }

  const mounted = mountXtermTerminal({
    container,
    TerminalCtor: FakeTerminal,
    WebglAddonCtor: FakeWebglAddon,
  });
  assert.equal(seenOptions.fontSize, 11);
  assert.equal(seenOptions.customGlyphs, true);
  assert.equal(seenOptions.rescaleOverlappingGlyphs, true);
  assert.equal(glCanvas.width, 767);
  assert.equal(glCanvas.height, 1378);
  assert.deepEqual(refreshes, [[0, 52]]);

  // Simulate addon-webgl's ResizeObserver shrinking glCanvas back to 1x on a subsequent resize.
  glCanvas.width = 384;
  glCanvas.height = 689;
  roCallback?.();
  assert.equal(glCanvas.width, 767);
  assert.equal(glCanvas.height, 1378);
  assert.equal(refreshes.length, 2);

  mounted.dispose();
  assert.equal(roDisconnected, true);

  // Low-DPI (dpr = 1) bumps default fontSize to 12, proactively loads Sarasa Term SC slices,
  // re-measures CharSizeService, clears WebGL texture atlas, refits, and handles lazy loadingdone.
  const loadCalls = [];
  const fontListeners = new Map();
  let resolveCoreLoad;
  const coreLoadPromise = new Promise((res) => { resolveCoreLoad = res; });
  const fakeFontSet = {
    check() { return false; },
    load(spec, sample) {
      loadCalls.push([spec, sample]);
      return coreLoadPromise;
    },
    ready: Promise.resolve(),
    addEventListener(type, fn) { fontListeners.set(type, fn); },
    removeEventListener(type, fn) { if (fontListeners.get(type) === fn) fontListeners.delete(type); },
  };
  const lowDpiEvents = [];
  let lowDpiSeenOpts = null;
  class LowDpiTerminal {
    constructor(opts) {
      lowDpiSeenOpts = opts;
      this.rows = 30;
      this.cols = 100;
      this._core = { _charSizeService: { measure() { lowDpiEvents.push('measure'); } } };
    }
    open() {}
    loadAddon() {}
    clearTextureAtlas() { lowDpiEvents.push('clearAtlas'); }
    refresh(s, e) { lowDpiEvents.push(`refresh:${s}-${e}`); }
    dispose() {}
  }
  class LowDpiFitAddon {
    fit() { lowDpiEvents.push('fit'); }
    dispose() {}
  }
  const lowDpiContainer = {
    ownerDocument: { defaultView: { devicePixelRatio: 1 }, fonts: fakeFontSet },
    querySelector() { return null; },
  };
  const lowMounted = mountXtermTerminal({
    container: lowDpiContainer,
    TerminalCtor: LowDpiTerminal,
    FitAddonCtor: LowDpiFitAddon,
  });
  assert.equal(lowDpiSeenOpts.fontSize, 12);
  assert.deepEqual(loadCalls, [
    ['400 12px "Sarasa Term SC"', 'W'],
    ['400 12px "Sarasa Term SC"', '中'],
    ['700 12px "Sarasa Term SC"', 'W'],
    ['700 12px "Sarasa Term SC"', '中'],
  ]);
  resolveCoreLoad([{ family: "'Sarasa Term SC'" }]);
  await new Promise((r) => setTimeout(r, 0));
  assert.deepEqual(lowDpiEvents.slice(0, 4), ['measure', 'clearAtlas', 'fit', 'refresh:0-29']);

  // Unrelated font family loadingdone must NOT rebuild terminal atlas.
  const countBeforeOther = lowDpiEvents.length;
  fontListeners.get('loadingdone')?.({ fontfaces: [{ family: 'KaTeX_Main' }] });
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(lowDpiEvents.length, countBeforeOther);

  // Lazy cjk-ext slice loadingdone for Sarasa Term SC MUST re-measure & clear atlas.
  fontListeners.get('loadingdone')?.({ fontfaces: [{ family: '"Sarasa Term SC"' }] });
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(lowDpiEvents.length, countBeforeOther + 4);

  // Explicit options.fontSize must override low-DPI default.
  let explicitOpts = null;
  const explicitMounted = mountXtermTerminal({
    container: lowDpiContainer,
    TerminalCtor: class { constructor(o) { explicitOpts = o; } open() {} dispose() {} },
    options: { fontSize: 14 },
  });
  assert.equal(explicitOpts.fontSize, 14);
  explicitMounted.dispose();

  // Disposing unregisters loadingdone listener cleanly and suppresses further refreshes.
  lowMounted.dispose();
  assert.equal(fontListeners.has('loadingdone'), false);
});

test('projectSvgTree enforces separate raw-doc vs diagram policies, namespace/ref/CSS invariants, and zero innerHTML', () => {
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const XLINK_NS = 'http://www.w3.org/1999/xlink';
  const XMLNS_NS = 'http://www.w3.org/2000/xmlns/';
  const HTML_NS = 'http://www.w3.org/1999/xhtml';

  const makeEl = (localName, namespaceURI, attrs = [], childNodes = [], textContent = '') => ({
    nodeType: 1,
    localName,
    tagName: localName,
    namespaceURI,
    attributes: attrs.map((a) => ({ localName: a.name.split(':').pop(), namespaceURI: null, ...a })),
    childNodes,
    textContent,
  });
  const makeText = (nodeValue) => ({ nodeType: 3, nodeValue });

  const makeFakeDoc = () => {
    const mkNode = (ns, tag) => {
      const attrs = new Map();
      const nsAttrs = [];
      let innerHTMLWrites = 0;
      const children = [];
      return {
        nodeType: 1,
        namespaceURI: ns,
        tagName: tag,
        localName: tag,
        attrs,
        nsAttrs,
        childNodes: children,
        textContent: '',
        set innerHTML(_v) { innerHTMLWrites++; },
        get innerHTMLWrites() { return innerHTMLWrites; },
        setAttribute(k, v) { attrs.set(k, String(v)); },
        setAttributeNS(attrNs, k, v) { attrs.set(k, String(v)); nsAttrs.push([attrNs, k, String(v)]); },
        getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
        appendChild(c) { children.push(c); return c; },
      };
    };
    return {
      createElement: (tag) => mkNode(HTML_NS, tag),
      createElementNS: (ns, tag) => mkNode(ns, tag),
      createTextNode: (v) => ({ nodeType: 3, nodeValue: String(v), textContent: String(v) }),
    };
  };

  // Adversarial SVG DOM tree containing XSS vectors + policy-specific elements.
  const buildTree = () => makeEl('svg', SVG_NS, [
    { name: 'viewBox', value: '0 0 100 100' },
    { name: 'xmlns:xlink', namespaceURI: XMLNS_NS, value: XLINK_NS },
    { name: 'onload', value: 'alert(1)' },
  ], [
    makeEl('script', SVG_NS, [], [makeText('alert(1)')], 'alert(1)'),
    makeEl('foreignObject', SVG_NS, [{ name: 'width', value: '10' }], [
      makeEl('div', HTML_NS, [{ name: 'onclick', value: 'pwn()' }], [makeText('html')]),
    ]),
    makeEl('div', HTML_NS, [], [makeText('wrong-ns')]),
    makeEl('style', SVG_NS, [], [], '.node { fill: url(#grad); }'),
    makeEl('style', SVG_NS, [], [], '@import url("https://evil.invalid/x.css");'),
    makeEl('defs', SVG_NS, [], [
      makeEl('filter', SVG_NS, [{ name: 'id', value: 'sh' }], [
        makeEl('feDropShadow', SVG_NS, [
          { name: 'stdDeviation', value: '2' },
          { name: 'flood-opacity', value: '0.3' },
          { name: 'flood-color', value: '#000' },
        ]),
      ]),
    ]),
    makeEl('a', SVG_NS, [{ name: 'href', value: 'javascript:alert(1)' }], [makeText('js-link')]),
    makeEl('a', SVG_NS, [{ name: 'href', value: 'https://example.org/ok' }], [makeText('safe-link')]),
    makeEl('image', SVG_NS, [{ name: 'href', value: 'https://evil.invalid/a.png' }]),
    makeEl('image', SVG_NS, [{ name: 'href', value: 'data:image/png;base64,iVBORw0KGgo=' }]),
    makeEl('use', SVG_NS, [{ name: 'href', value: 'https://evil.invalid/defs.svg#pwn' }]),
    makeEl('use', SVG_NS, [{ name: 'xlink:href', localName: 'href', namespaceURI: XLINK_NS, value: '#local-def' }]),
    makeEl('rect', SVG_NS, [
      { name: 'width', value: '20' },
      { name: 'clip-path', value: 'url(https://evil.invalid/#x)' },
      { name: 'filter', value: 'url(#sh)' },
      { name: 'style', value: 'fill:red;background:url(https://evil.invalid/x)' },
      { name: 'onclick', value: 'steal()' },
    ]),
    makeEl('path', SVG_NS, [
      { name: 'd', value: 'M0 0L10 10' },
      { name: 'clip-path', value: 'url(#clip1)' },
      { name: 'style', value: 'stroke: blue' },
    ]),
  ]);

  const walk = (n, out = []) => {
    out.push(n);
    for (const c of n.childNodes ?? []) walk(c, out);
    return out;
  };

  // 1. Raw document SVG policy (SVG_POLICY_MD_SVG): drops <style>, <filter>/<feDropShadow>, <a>, <image>, XSS vectors.
  const doc1 = makeFakeDoc();
  const mdSvg = projectSvgTree(buildTree(), SVG_POLICY_MD_SVG, createSvgDomSink(doc1), true);
  assert.ok(mdSvg);
  const mdSvgNodes = walk(mdSvg);
  const mdSvgTags = mdSvgNodes.filter((n) => n.nodeType === 1).map((n) => n.tagName);
  assert.deepEqual(mdSvgTags, ['svg', 'defs', 'use', 'rect', 'path']);
  assert.equal(mdSvg.getAttribute('viewBox'), '0 0 100 100');
  assert.equal(mdSvg.getAttribute('onload'), null);
  assert.deepEqual(mdSvg.nsAttrs, [[XMLNS_NS, 'xmlns:xlink', XLINK_NS]]);
  const mdUse = mdSvgNodes.find((n) => n.tagName === 'use');
  assert.deepEqual(mdUse.nsAttrs, [[XLINK_NS, 'xlink:href', '#local-def']]);
  const mdRect = mdSvgNodes.find((n) => n.tagName === 'rect');
  assert.equal(mdRect.getAttribute('clip-path'), null, 'external url() stripped');
  assert.equal(mdRect.getAttribute('filter'), null, 'filter attr not in raw-doc policy');
  assert.equal(mdRect.getAttribute('style'), null, 'unsafe url() style stripped');
  assert.equal(mdRect.getAttribute('onclick'), null);
  const mdPath = mdSvgNodes.find((n) => n.tagName === 'path');
  assert.equal(mdPath.getAttribute('clip-path'), 'url(#clip1)');
  assert.equal(mdPath.getAttribute('style'), 'stroke: blue');
  for (const n of mdSvgNodes) if (n.nodeType === 1) assert.equal(n.innerHTMLWrites, 0);

  // 2. Diagram/Mermaid policy (SVG_POLICY_MD_DIAGRAM): allows safe <style> + <filter>/<feDropShadow> while still dropping unsafe <style>, <a>, <image>, XSS.
  const doc2 = makeFakeDoc();
  const diagSvg = projectSvgTree(buildTree(), SVG_POLICY_MD_DIAGRAM, createSvgDomSink(doc2), true);
  const diagNodes = walk(diagSvg);
  const diagTags = diagNodes.filter((n) => n.nodeType === 1).map((n) => n.tagName);
  assert.deepEqual(diagTags, ['svg', 'style', 'defs', 'filter', 'feDropShadow', 'use', 'rect', 'path']);
  assert.equal(diagNodes.find((n) => n.tagName === 'style').textContent, '.node { fill: url(#grad); }');
  const shadow = diagNodes.find((n) => n.tagName === 'feDropShadow');
  assert.equal(shadow.getAttribute('stdDeviation'), '2');
  assert.equal(shadow.getAttribute('flood-opacity'), '0.3');
  assert.equal(diagNodes.find((n) => n.tagName === 'rect').getAttribute('filter'), 'url(#sh)');
  assert.equal(diagTags.includes('a'), false, 'diagram policy does not union <a> from markup policy');
  assert.equal(diagTags.includes('image'), false, 'diagram policy does not union <image> from markup policy');

  // 3. Markup string policy (SVG_POLICY_MARKUP): keeps <a> (with rel) + safe bitmap <image>, does NOT union <filter>/<feDropShadow>.
  const markupOut = projectSvgTree(buildTree(), SVG_POLICY_MARKUP);
  assert.doesNotMatch(markupOut, /<script|<foreignObject|<filter|<feDropShadow|javascript:|evil\.invalid|onload|onclick/i);
  assert.match(markupOut, /<a href="https:\/\/example\.org\/ok" rel="noopener noreferrer">safe-link<\/a>/);
  assert.match(markupOut, /<image href="data:image\/png;base64,iVBORw0KGgo="\/>/);
  assert.match(markupOut, /<style>\.node \{ fill: url\(#grad\); \}<\/style>/);

  // 4. Non-SVG root / wrong namespace / parser-less md-dom fail-closed checks.
  assert.equal(projectSvgTree(makeEl('div', HTML_NS), SVG_POLICY_MD_SVG, createSvgDomSink(doc1), true), null);
  assert.equal(projectSvgTree(makeEl('svg', HTML_NS), SVG_POLICY_MD_SVG, createSvgDomSink(doc1), true), null);
  const noParserMd = createMarkdownDom({ document: doc1, DOMParser: null });
  assert.equal(noParserMd.svgNodeFromText('<svg><rect width="5"/></svg>'), null);
});

test('sanitizeHtmlMarkup strips <style> inside embedded <svg> while preserving safe SVG shapes', () => {
  const dirty = '<p>ok</p><svg viewBox="0 0 10 10"><style>body{display:none!important}</style><path d="M0 0L5 5"/></svg>';
  const cleanTok = sanitizeHtmlMarkup(dirty);
  assert.doesNotMatch(cleanTok, /<style/i);
  assert.doesNotMatch(cleanTok, /display\s*:\s*none/i);
  assert.match(cleanTok, /<svg viewBox="0 0 10 10"><path d="M0 0L5 5"\/><\/svg>/);

  // DOMParser path also enforces SVG_POLICY_MD_SVG (no <style>).
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const makeNode = (localName, ns, attrs = [], children = []) => ({
    nodeType: 1, localName, tagName: localName, namespaceURI: ns, attributes: attrs, childNodes: children,
    get textContent() { return children.map((c) => c.nodeValue ?? c.textContent ?? '').join(''); },
  });
  const txt = (v) => ({ nodeType: 3, nodeValue: v, textContent: v });
  const fakeDoc = {
    defaultView: {
      DOMParser: class {
        parseFromString() {
          return {
            body: {
              childNodes: [
                makeNode('svg', SVG_NS, [{ name: 'viewBox', value: '0 0 10 10' }], [
                  makeNode('style', SVG_NS, [], [txt('body{display:none}')]),
                  makeNode('path', SVG_NS, [{ name: 'd', value: 'M0 0L5 5' }], []),
                ]),
              ],
            },
          };
        }
      },
    },
  };
  const cleanDom = sanitizeHtmlMarkup(dirty, { document: fakeDoc });
  assert.doesNotMatch(cleanDom, /<style/i);
  assert.match(cleanDom, /<path d="M0 0L5 5"\/>/);
});
