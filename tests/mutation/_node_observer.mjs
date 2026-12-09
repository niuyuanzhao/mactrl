// Observe loaded files and classify structured node:test results (Node 22.15+).
import { existsSync, realpathSync, writeFileSync } from 'node:fs';
import { registerHooks } from 'node:module';
import { isAbsolute, relative } from 'node:path';
import { tap } from 'node:test/reporters';
import { fileURLToPath } from 'node:url';

const target = process.env.MUTATION_TARGET;
const live = process.env.MUTATION_LIVE;
const report = process.env.MUTATION_REPORT;

registerHooks({
  load(url, context, nextLoad) {
    if (!url.startsWith('file:')) return nextLoad(url, context);
    const filename = realpathSync(fileURLToPath(url));
    const rel = relative(live, filename);
    if (rel === '' || (rel !== '..' && !rel.startsWith('../') && !isAbsolute(rel))) {
      throw new Error('node:test attempted to load from the live source tree');
    }
    const loaded = nextLoad(url, context);
    if (filename === target) writeFileSync(`${report}.loaded`, '1', { flag: 'a' });
    return loaded;
  },
});

async function* classify(source) {
  const result = { assertions: 0, passed: 0, invalid: false, provenance: false };
  for await (const event of source) {
    if (event.type === 'test:pass' && !event.data.skip && !event.data.todo) result.passed++;
    if (event.type === 'test:fail' && !event.data.todo) {
      const error = event.data.details.error;
      if (error.failureType === 'testCodeFailure' && error.cause?.code === 'ERR_ASSERTION') result.assertions++;
      else if (error.failureType !== 'subtestsFailed') result.invalid = true;
    }
    yield event;
  }
  result.provenance = existsSync(`${report}.loaded`);
  writeFileSync(report, JSON.stringify(result));
}

export default async function* observe(source) {
  yield* tap(classify(source));
}
