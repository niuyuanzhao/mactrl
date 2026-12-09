#!/usr/bin/env node
// Reproducible vendor asset verifier and syncer for packages/web/vendor/dist.
// Uses Node.js built-ins only; enforces exact byte length and SHA-256 against manifest.json.

import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
const DEFAULT_MANIFEST_PATH = path.resolve(SCRIPT_DIR, '../packages/web/vendor/manifest.json');
const DEFAULT_TARGET_DIR = path.resolve(SCRIPT_DIR, '../packages/web/vendor/dist');

function sha256Hex(buffer) {
  return crypto.createHash('sha256').update(buffer).digest('hex');
}

function isPlainObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function assertPositiveInt(value, label) {
  if (!Number.isSafeInteger(value) || value < 0) {
    throw new TypeError(`Invalid ${label}: expected nonnegative safe integer.`);
  }
}

function assertSha256Hex(value, label) {
  if (typeof value !== 'string' || !/^[0-9a-f]{64}$/.test(value)) {
    throw new TypeError(`Invalid ${label}: expected 64-char lowercase hex SHA-256.`);
  }
}

function normalizeMacOsPrivateRoot(absPath) {
  if (process.platform === 'darwin') {
    if (absPath === '/private/tmp' || absPath.startsWith('/private/tmp/')) {
      return absPath.slice('/private'.length);
    }
    if (absPath === '/private/var' || absPath.startsWith('/private/var/')) {
      return absPath.slice('/private'.length);
    }
    if (absPath === '/private/etc' || absPath.startsWith('/private/etc/')) {
      return absPath.slice('/private'.length);
    }
  }
  return absPath;
}

function assertNoSymlinkAncestors(targetPath, label) {
  const abs = path.resolve(targetPath);
  const real = fs.realpathSync(abs);
  if (normalizeMacOsPrivateRoot(real) !== normalizeMacOsPrivateRoot(abs)) {
    throw new Error(`${label} contains a symlink ancestor component: ${abs}`);
  }
}

function readRegularFileNoFollow(filePath, label = 'File') {
  const flags = fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW ?? 0) | (fs.constants.O_NONBLOCK ?? 0);
  let fd = null;
  try {
    fd = fs.openSync(filePath, flags);
    const st = fs.fstatSync(fd);
    if (!st.isFile()) {
      const err = new Error(`${label} is not a regular file: ${filePath}`);
      err.code = 'ENOTREG';
      throw err;
    }
    return fs.readFileSync(fd);
  } finally {
    if (fd !== null) {
      try { fs.closeSync(fd); } catch { /* Best-effort close. */ }
    }
  }
}

function validateAssetKey(assetKey) {
  if (typeof assetKey !== 'string' || assetKey.length === 0) {
    throw new RangeError('Manifest asset key must be a non-empty string.');
  }
  if (assetKey.includes('\0') || assetKey.includes('\\') || assetKey.startsWith('/') || path.isAbsolute(assetKey)) {
    throw new RangeError(`Unsafe manifest asset key: ${assetKey}`);
  }
  const parts = assetKey.split('/');
  for (const part of parts) {
    if (!part || part === '.' || part === '..') {
      throw new RangeError(`Unsafe manifest asset key segment in: ${assetKey}`);
    }
  }
  return parts;
}

function loadManifest(manifestPath) {
  if (typeof manifestPath !== 'string' || !manifestPath) {
    throw new TypeError('Expected a manifest path string.');
  }
  const absManifest = path.resolve(manifestPath);
  const st = fs.lstatSync(absManifest);
  if (st.isSymbolicLink() || !st.isFile()) {
    throw new Error(`Manifest path must be a regular non-symlink file: ${absManifest}`);
  }
  assertNoSymlinkAncestors(absManifest, 'Manifest path');
  const parsed = JSON.parse(readRegularFileNoFollow(absManifest, 'Manifest path').toString('utf8'));
  if (!isPlainObject(parsed) || parsed.schemaVersion !== 1 || !isPlainObject(parsed.assets)) {
    throw new Error(`Invalid manifest structure in ${absManifest}: expected schemaVersion 1 and assets object.`);
  }
  const entries = Object.entries(parsed.assets);
  if (entries.length === 0) {
    throw new Error(`Manifest contains zero assets: ${absManifest}`);
  }

  const normalizedAssets = Object.create(null);
  const seenLowerKeys = new Set();
  const seenLowerDirPrefixes = new Set();

  for (const [assetKey, spec] of entries) {
    const parts = validateAssetKey(assetKey);
    const lowerKey = assetKey.toLowerCase();
    if (seenLowerKeys.has(lowerKey)) {
      throw new Error(`Duplicate case-insensitive manifest asset key: ${assetKey}`);
    }
    seenLowerKeys.add(lowerKey);

    // Record every ancestor directory prefix so file/directory collisions are caught regardless of key order.
    for (let i = 1; i < parts.length; i++) {
      seenLowerDirPrefixes.add(parts.slice(0, i).join('/').toLowerCase());
    }

    if (!isPlainObject(spec)) {
      throw new Error(`Invalid manifest asset entry for ${assetKey}.`);
    }
    assertPositiveInt(spec.bytes, `${assetKey}.bytes`);
    assertSha256Hex(spec.sha256, `${assetKey}.sha256`);
    normalizedAssets[assetKey] = spec;
  }

  for (const lowerKey of seenLowerKeys) {
    if (seenLowerDirPrefixes.has(lowerKey)) {
      throw new Error(`Manifest asset key collides with a directory prefix: ${lowerKey}`);
    }
  }

  return { ...parsed, assets: normalizedAssets };
}

function assertNoSymlinkDir(dirPath, label) {
  const st = fs.lstatSync(dirPath);
  if (st.isSymbolicLink() || !st.isDirectory()) {
    throw new Error(`${label} must be a regular non-symlink directory: ${dirPath}`);
  }
  assertNoSymlinkAncestors(dirPath, label);
}

function resolveContainedAssetPath(rootDir, assetKey, { requireExists = false, createParents = false } = {}) {
  const parts = validateAssetKey(assetKey);
  const absRoot = path.resolve(rootDir);
  assertNoSymlinkDir(absRoot, 'Root directory');
  const realRoot = fs.realpathSync(absRoot);

  let current = absRoot;
  for (let i = 0; i < parts.length - 1; i++) {
    current = path.join(current, parts[i]);
    let exists = true;
    let st;
    try {
      st = fs.lstatSync(current);
    } catch (err) {
      if (err?.code === 'ENOENT') {
        exists = false;
      } else {
        throw err;
      }
    }
    if (!exists) {
      if (!createParents) {
        return { path: path.join(absRoot, ...parts), exists: false, symlink: false };
      }
      fs.mkdirSync(current);
      st = fs.lstatSync(current);
    }
    if (st.isSymbolicLink() || !st.isDirectory()) {
      return { path: current, exists: true, symlink: st.isSymbolicLink(), nonDirParent: !st.isDirectory() };
    }
  }

  const fullPath = path.join(current, parts[parts.length - 1]);
  let st = null;
  try {
    st = fs.lstatSync(fullPath);
  } catch (err) {
    if (err?.code !== 'ENOENT') throw err;
  }
  if (!st) {
    if (requireExists) {
      return { path: fullPath, exists: false, symlink: false };
    }
    const parentReal = fs.realpathSync(current);
    if (parentReal !== realRoot && !parentReal.startsWith(realRoot + path.sep)) {
      throw new Error(`Resolved parent escapes root directory: ${assetKey}`);
    }
    return { path: fullPath, exists: false, symlink: false };
  }
  if (st.isSymbolicLink()) {
    return { path: fullPath, exists: true, symlink: true };
  }
  if (!st.isFile()) {
    return { path: fullPath, exists: true, symlink: false, notFile: true };
  }
  const realTarget = fs.realpathSync(fullPath);
  if (!realTarget.startsWith(realRoot + path.sep)) {
    throw new Error(`Resolved asset escapes root directory: ${assetKey}`);
  }
  return { path: fullPath, exists: true, symlink: false, size: st.size };
}

function collectUnexpectedEntries(absRoot, expectedAssets) {
  const extra = [];
  const mismatchedExtra = [];
  const expectedSet = new Set(Object.keys(expectedAssets));

  function walk(dirPath, relPrefix) {
    const entries = fs.readdirSync(dirPath);
    entries.sort();
    for (const name of entries) {
      const fullPath = path.join(dirPath, name);
      const relKey = relPrefix ? `${relPrefix}/${name}` : name;
      const st = fs.lstatSync(fullPath);
      if (st.isSymbolicLink()) {
        if (!expectedSet.has(relKey)) {
          mismatchedExtra.push({ asset: relKey, reason: 'symlink' });
          extra.push(relKey);
        }
        continue;
      }
      if (st.isDirectory()) {
        walk(fullPath, relKey);
        continue;
      }
      if (!st.isFile()) {
        if (!expectedSet.has(relKey)) {
          mismatchedExtra.push({ asset: relKey, reason: 'not-a-regular-file' });
          extra.push(relKey);
        }
        continue;
      }
      if (!expectedSet.has(relKey)) {
        extra.push(relKey);
      }
    }
  }

  walk(absRoot, '');
  return { extra, mismatchedExtra };
}

function countOccurrences(haystack, needle) {
  let count = 0;
  let pos = 0;
  while (true) {
    const idx = haystack.indexOf(needle, pos);
    if (idx === -1) break;
    count++;
    if (count > 1) return count;
    pos = idx + 1;
  }
  return count;
}

function resolveXtermSpec(xtermSpec) {
  if (!isPlainObject(xtermSpec)) {
    throw new TypeError('Expected xterm manifest spec object.');
  }
  const spec = isPlainObject(xtermSpec.assets) && isPlainObject(xtermSpec.assets['xterm.js'])
    ? xtermSpec.assets['xterm.js']
    : xtermSpec;
  if (!isPlainObject(spec.upstream) || !Array.isArray(spec.patches) || spec.patches.length === 0) {
    throw new TypeError('Invalid xterm spec: missing upstream metadata or patches array.');
  }
  assertPositiveInt(spec.upstream.bytes, 'xterm.upstream.bytes');
  assertSha256Hex(spec.upstream.sha256, 'xterm.upstream.sha256');
  assertPositiveInt(spec.bytes, 'xterm.bytes');
  assertSha256Hex(spec.sha256, 'xterm.sha256');
  if (spec.intermediate !== undefined) {
    if (!isPlainObject(spec.intermediate) || typeof spec.intermediate.throughPatch !== 'string') {
      throw new TypeError('Invalid xterm.intermediate spec.');
    }
    assertPositiveInt(spec.intermediate.bytes, 'xterm.intermediate.bytes');
    assertSha256Hex(spec.intermediate.sha256, 'xterm.intermediate.sha256');
  }
  return spec;
}

export function applyXtermPatches(upstreamSource, xtermSpec) {
  const spec = resolveXtermSpec(xtermSpec);
  const inputBuffer = Buffer.isBuffer(upstreamSource)
    ? upstreamSource
    : typeof upstreamSource === 'string'
      ? Buffer.from(upstreamSource, 'utf8')
      : null;
  if (!inputBuffer) {
    throw new TypeError('Expected upstreamSource to be a string or Buffer.');
  }

  const upstreamDigest = sha256Hex(inputBuffer);
  if (inputBuffer.length !== spec.upstream.bytes || upstreamDigest !== spec.upstream.sha256) {
    throw new Error(
      `Upstream xterm.js digest mismatch: expected ${spec.upstream.bytes} B (${spec.upstream.sha256}), ` +
      `got ${inputBuffer.length} B (${upstreamDigest}).`,
    );
  }

  let text = inputBuffer.toString('utf8');
  let sawIntermediate = !spec.intermediate;
  const seenPatchIds = new Set();

  for (const patch of spec.patches) {
    if (!isPlainObject(patch) || typeof patch.id !== 'string' || patch.id.length === 0 ||
        !Array.isArray(patch.edits) || patch.edits.length === 0) {
      throw new Error('Malformed xterm patch entry in manifest.');
    }
    if (seenPatchIds.has(patch.id)) {
      throw new Error(`Duplicate xterm patch id in manifest: ${patch.id}.`);
    }
    seenPatchIds.add(patch.id);
    if (patch.byteDelta !== undefined && !Number.isSafeInteger(patch.byteDelta)) {
      throw new TypeError(`Invalid byteDelta for xterm patch ${patch.id}: expected safe integer.`);
    }

    const beforeBytes = Buffer.byteLength(text, 'utf8');
    for (let i = 0; i < patch.edits.length; i++) {
      const edit = patch.edits[i];
      if (!isPlainObject(edit) || typeof edit.from !== 'string' || edit.from.length === 0 || typeof edit.to !== 'string') {
        throw new Error(`Malformed edit ${patch.id}[${i}] in xterm manifest.`);
      }
      const matches = countOccurrences(text, edit.from);
      if (matches !== 1) {
        throw new Error(
          `xterm patch ${patch.id}[${i}] needle occurrence check failed: expected 1 match, found ${matches}.`,
        );
      }
      const idx = text.indexOf(edit.from);
      text = text.slice(0, idx) + edit.to + text.slice(idx + edit.from.length);
    }
    if (patch.byteDelta !== undefined) {
      const actualDelta = Buffer.byteLength(text, 'utf8') - beforeBytes;
      if (actualDelta !== patch.byteDelta) {
        throw new Error(
          `xterm patch ${patch.id} byte delta mismatch: expected ${patch.byteDelta}, got ${actualDelta}.`,
        );
      }
    }
    if (spec.intermediate && patch.id === spec.intermediate.throughPatch) {
      sawIntermediate = true;
      const midBuf = Buffer.from(text, 'utf8');
      const midDigest = sha256Hex(midBuf);
      if (midBuf.length !== spec.intermediate.bytes || midDigest !== spec.intermediate.sha256) {
        throw new Error(
          `xterm intermediate digest mismatch after ${patch.id}: expected ${spec.intermediate.bytes} B ` +
          `(${spec.intermediate.sha256}), got ${midBuf.length} B (${midDigest}).`,
        );
      }
    }
  }

  if (!sawIntermediate) {
    throw new Error(`xterm intermediate patch checkpoint '${spec.intermediate.throughPatch}' was not reached.`);
  }

  const outBuffer = Buffer.from(text, 'utf8');
  const finalDigest = sha256Hex(outBuffer);
  if (outBuffer.length !== spec.bytes || finalDigest !== spec.sha256) {
    throw new Error(
      `Patched xterm.js digest mismatch: expected ${spec.bytes} B (${spec.sha256}), ` +
      `got ${outBuffer.length} B (${finalDigest}).`,
    );
  }
  return outBuffer;
}

export function verifyVendorDir(manifestPath, targetDir) {
  const manifest = loadManifest(manifestPath);
  const absTarget = path.resolve(targetDir);
  const missing = [];
  const mismatched = [];
  let verifiedCount = 0;

  let targetExists = true;
  try {
    assertNoSymlinkDir(absTarget, 'Target directory');
  } catch (err) {
    if (err?.code === 'ENOENT') {
      assertExistingAncestorNoSymlink(absTarget, 'Target directory');
      targetExists = false;
    } else {
      throw err;
    }
  }

  const assetEntries = Object.entries(manifest.assets);
  if (!targetExists) {
    for (const [assetKey] of assetEntries) missing.push(assetKey);
    return { ok: false, verifiedCount: 0, missing, mismatched, extra: [] };
  }

  for (const [assetKey, spec] of assetEntries) {
    const resolved = resolveContainedAssetPath(absTarget, assetKey, { requireExists: true });
    if (resolved.symlink) {
      mismatched.push({ asset: assetKey, reason: 'symlink' });
      continue;
    }
    if (resolved.nonDirParent || resolved.notFile) {
      mismatched.push({ asset: assetKey, reason: 'not-a-regular-file' });
      continue;
    }
    if (!resolved.exists) {
      missing.push(assetKey);
      continue;
    }
    let content;
    try {
      content = readRegularFileNoFollow(resolved.path, `Target asset ${assetKey}`);
    } catch (err) {
      const reason = err?.code === 'ELOOP' ? 'symlink' : 'not-a-regular-file';
      mismatched.push({ asset: assetKey, reason });
      continue;
    }
    const digest = sha256Hex(content);
    if (content.length !== spec.bytes || digest !== spec.sha256) {
      mismatched.push({
        asset: assetKey,
        reason: 'digest-mismatch',
        expectedBytes: spec.bytes,
        actualBytes: content.length,
        expectedSha256: spec.sha256,
        actualSha256: digest,
      });
      continue;
    }
    verifiedCount++;
  }

  const { extra, mismatchedExtra } = collectUnexpectedEntries(absTarget, manifest.assets);
  for (const item of mismatchedExtra) {
    mismatched.push(item);
  }

  return {
    ok: missing.length === 0 && mismatched.length === 0 && extra.length === 0 && verifiedCount === assetEntries.length,
    verifiedCount,
    missing,
    mismatched,
    extra,
  };
}

function writeFileAtomically(destPath, buffer) {
  const parentDir = path.dirname(destPath);
  const baseName = path.basename(destPath);
  const tmpName = `.${baseName}.tmp.${process.pid}.${crypto.randomBytes(6).toString('hex')}`;
  const tmpPath = path.join(parentDir, tmpName);
  let fd = null;
  try {
    fd = fs.openSync(tmpPath, fs.constants.O_CREAT | fs.constants.O_EXCL | fs.constants.O_WRONLY, 0o644);
    fs.writeFileSync(fd, buffer);
    fs.fsyncSync(fd);
    fs.closeSync(fd);
    fd = null;
    fs.renameSync(tmpPath, destPath);
  } catch (err) {
    if (fd !== null) {
      try { fs.closeSync(fd); } catch { /* Best-effort close on failure. */ }
    }
    try { fs.unlinkSync(tmpPath); } catch { /* Best-effort temp cleanup. */ }
    throw err;
  }
}

function assertExistingAncestorNoSymlink(targetPath, label) {
  let cur = path.resolve(targetPath);
  while (true) {
    try {
      const st = fs.lstatSync(cur);
      if (st.isSymbolicLink()) {
        throw new Error(`${label} contains a symlink ancestor component: ${cur}`);
      }
      assertNoSymlinkAncestors(cur, label);
      return;
    } catch (err) {
      if (err?.code !== 'ENOENT') throw err;
    }
    const parent = path.dirname(cur);
    if (parent === cur) return;
    cur = parent;
  }
}

export function syncVendorFromDir(manifestPath, sourceDir, targetDir) {
  const manifest = loadManifest(manifestPath);
  const absSource = path.resolve(sourceDir);
  const absTarget = path.resolve(targetDir);
  assertNoSymlinkDir(absSource, 'Source directory');
  assertExistingAncestorNoSymlink(absTarget, 'Target directory');

  // Stage and verify EVERY asset in memory before creating or mutating anything in targetDir.
  const staged = [];
  for (const [assetKey, spec] of Object.entries(manifest.assets)) {
    const sourceInfo = resolveContainedAssetPath(absSource, assetKey, { requireExists: true });
    if (sourceInfo.symlink) {
      throw new Error(`Refusing symlink source asset: ${assetKey}`);
    }
    if (sourceInfo.nonDirParent || sourceInfo.notFile) {
      throw new Error(`Source asset is not a regular file: ${assetKey}`);
    }
    if (!sourceInfo.exists) {
      throw new Error(`Missing required source asset: ${assetKey}`);
    }
    const rawBuffer = readRegularFileNoFollow(sourceInfo.path, `Source asset ${assetKey}`);
    const rawDigest = sha256Hex(rawBuffer);

    let publishBuffer;
    let mode = 'copied';
    if (rawBuffer.length === spec.bytes && rawDigest === spec.sha256) {
      publishBuffer = rawBuffer;
    } else if (
      assetKey === 'xterm.js' &&
      isPlainObject(spec.upstream) &&
      rawBuffer.length === spec.upstream.bytes &&
      rawDigest === spec.upstream.sha256
    ) {
      publishBuffer = applyXtermPatches(rawBuffer, spec);
      mode = 'patched-upstream';
    } else {
      throw new Error(
        `Source asset digest mismatch for ${assetKey}: expected ${spec.bytes} B (${spec.sha256}), ` +
        `got ${rawBuffer.length} B (${rawDigest}).`,
      );
    }
    staged.push({ assetKey, publishBuffer, mode });
  }

  // Ensure target root exists as a non-symlink directory and pre-validate target paths.
  let targetExists = true;
  try {
    fs.lstatSync(absTarget);
  } catch (err) {
    if (err?.code === 'ENOENT') targetExists = false;
    else throw err;
  }
  if (!targetExists) {
    fs.mkdirSync(absTarget, { recursive: true });
  }
  assertNoSymlinkDir(absTarget, 'Target directory');

  for (const item of staged) {
    const existing = resolveContainedAssetPath(absTarget, item.assetKey, { requireExists: false, createParents: false });
    if (existing.symlink) {
      throw new Error(`Refusing to overwrite symlink target asset: ${item.assetKey}`);
    }
    if (existing.nonDirParent || existing.notFile) {
      throw new Error(`Target path collision with non-regular entry: ${item.assetKey}`);
    }
  }

  let patchedXterm = false;
  for (const item of staged) {
    const targetInfo = resolveContainedAssetPath(absTarget, item.assetKey, { requireExists: false, createParents: true });
    if (targetInfo.symlink || targetInfo.nonDirParent || targetInfo.notFile) {
      throw new Error(`Unsafe target destination for ${item.assetKey}`);
    }
    writeFileAtomically(targetInfo.path, item.publishBuffer);
    if (item.mode === 'patched-upstream') patchedXterm = true;
  }

  const verification = verifyVendorDir(manifestPath, absTarget);
  if (!verification.ok) {
    throw new Error(
      `Post-sync verification failed: missing=${verification.missing.length}, ` +
      `mismatched=${verification.mismatched.length}, extra=${verification.extra.length}.`,
    );
  }
  return {
    ok: true,
    syncedCount: staged.length,
    verifiedCount: verification.verifiedCount,
    patchedXterm,
    targetDir: absTarget,
  };
}

function parseCliArgs(argv) {
  const opts = {
    manifestPath: DEFAULT_MANIFEST_PATH,
    sourceDir: null,
    targetDir: DEFAULT_TARGET_DIR,
    check: false,
  };
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === '--check') {
      opts.check = true;
    } else if (arg === '--source-dir') {
      if (i + 1 >= argv.length) throw new Error('--source-dir requires a directory path.');
      opts.sourceDir = argv[++i];
    } else if (arg === '--target-dir') {
      if (i + 1 >= argv.length) throw new Error('--target-dir requires a directory path.');
      opts.targetDir = argv[++i];
    } else if (arg === '--manifest') {
      if (i + 1 >= argv.length) throw new Error('--manifest requires a file path.');
      opts.manifestPath = argv[++i];
    } else if (arg === '--help' || arg === '-h') {
      opts.help = true;
    } else {
      throw new Error(`Unknown CLI argument: ${arg}`);
    }
  }
  return opts;
}

function runCli(argv) {
  const opts = parseCliArgs(argv);
  if (opts.help) {
    process.stdout.write(
      'Usage: sync-web-vendor.mjs [--source-dir <dir>] [--target-dir <dir>] [--manifest <file>] [--check]\n',
    );
    return 0;
  }
  if (opts.sourceDir) {
    const syncResult = syncVendorFromDir(opts.manifestPath, opts.sourceDir, opts.targetDir);
    process.stdout.write(
      `Synced and verified ${syncResult.verifiedCount}/${syncResult.syncedCount} vendor assets ` +
      `into ${syncResult.targetDir}${syncResult.patchedXterm ? ' (replayed xterm P1-P7 patches)' : ''}.\n`,
    );
  }
  if (opts.check || !opts.sourceDir) {
    const checkResult = verifyVendorDir(opts.manifestPath, opts.targetDir);
    if (!checkResult.ok) {
      process.stderr.write(
        `Vendor verification FAILED: verified=${checkResult.verifiedCount}, ` +
        `missing=${checkResult.missing.length}, mismatched=${checkResult.mismatched.length}, ` +
        `extra=${checkResult.extra.length}\n`,
      );
      if (checkResult.missing.length > 0) {
        process.stderr.write(`Missing: ${checkResult.missing.join(', ')}\n`);
      }
      if (checkResult.mismatched.length > 0) {
        process.stderr.write(
          `Mismatched: ${checkResult.mismatched.map((m) => `${m.asset}(${m.reason})`).join(', ')}\n`,
        );
      }
      if (checkResult.extra.length > 0) {
        process.stderr.write(`Extra: ${checkResult.extra.join(', ')}\n`);
      }
      return 1;
    }
    if (!opts.sourceDir) {
      process.stdout.write(
        `Verified ${checkResult.verifiedCount} vendor assets (0 extra) in ${path.resolve(opts.targetDir)}.\n`,
      );
    }
  }
  return 0;
}

const isMain = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isMain) {
  try {
    process.exitCode = runCli(process.argv.slice(2));
  } catch (err) {
    process.stderr.write(`${err?.message || err}\n`);
    process.exitCode = 1;
  }
}
