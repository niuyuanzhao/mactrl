import assert from 'node:assert/strict';
import test from 'node:test';
import { alignSentences, splitSentences } from '../translate/sentences.js';

const split = (text, lang) => splitSentences(text, lang).map(({ start, end }) => text.slice(start, end));
const align = (en, zh) => alignSentences(en, zh).map((g) => [en.slice(...g.en), zh.slice(...g.zh)]);

test('splits visible English without breaking abbreviations, initials, or decimals', () => {
  const first = 'A. B. Cole et al. used Fig. 3 and Eq. 6, e.g. at 2.5 rpm (Cole et al., 2022).';
  const second = 'They wrote “It works (even at .5 rpm)!”';
  assert.deepEqual(split(` \n${first}  ${second}\nIt is ready, i.e. usable. `, 'en'), [first, second, 'It is ready, i.e. usable.']);
  assert.deepEqual(split('Cole, A., Lin, X.-Y., and Kim, B. (2025). The field guide.', 'en'), [
    'Cole, A., Lin, X.-Y., and Kim, B.', '(2025).', 'The field guide.',
  ]);
});

test('splits compact Chinese and keeps the nested bracket, punctuation and quote tail', () => {
  const first = '他说：「看（第一项。第二项）就行！」';
  const text = `　${first}😀计数是 3.5.好了吗?再等等；别走`;
  assert.deepEqual(split(text, 'zh'), [first, '😀计数是 3.5.', '好了吗?', '再等等；别走']);
  assert.deepEqual(split('［这是整句。］这是下一句。', 'zh'), ['［这是整句。］', '这是下一句。']);
  assert.deepEqual(split('先看（说明。下行\n仍在括号内', 'zh'), ['先看（说明。下行\n仍在括号内']);
});

test('returns trimmed UTF-16 offsets even around a formula, emoji and newline', () => {
  const text = ' 😀\ufffc.\n X';
  assert.deepEqual(splitSentences(text, 'en'), [{ start: 1, end: 5 }, { start: 7, end: 8 }]);
  assert.deepEqual(alignSentences(text, '  😀\ufffc。\n Y '), [
    { en: [1, 5], zh: [2, 6] }, { en: [7, 8], zh: [8, 9] },
  ]);
  assert.deepEqual(splitSentences('\t\n　', 'zh'), []);
  assert.deepEqual(alignSentences('Some text.', '  '), []);
  assert.deepEqual(alignSentences('', '有文字。'), []);
});

test('uses shared numbers, references, words and formula counts in a many-to-one match', () => {
  const e1 = 'The Orion device holds 85 samples [12].', e2 = 'It is steady at \ufffc.', e3 = 'The Vega monitor has 99 entries [42].';
  const z1 = 'Orion 装置能容纳 85 个样品 [12]，在 \ufffc 时保持稳定。', z2 = 'Vega 监测仪有 99 条记录 [42]。';
  assert.deepEqual(align(`${e1} ${e2} ${e3}`, z1 + z2), [[`${e1} ${e2}`, z1], [e3, z2]]);
});

test('can promote a semicolon only as an alignment boundary', () => {
  const e1 = 'Turn valve 14 [8] counterclockwise.', e2 = 'Keep valve 27 [9] closed.', e3 = 'Check the sensor at \ufffc.';
  const z1 = '逆时针转动 14 号阀门 [8]；', z2 = '让 27 号阀门 [9] 保持关闭。', z3 = '在 \ufffc 处检查传感器。';
  assert.deepEqual(split(z1 + z2 + z3, 'zh'), [z1 + z2, z3]);
  assert.deepEqual(align(`${e1} ${e2} ${e3}`, z1 + z2 + z3), [[e1, z1], [e2, z2], [e3, z3]]);
  const clause = e1.slice(0, -1) + ';';
  const first = z1.slice(0, -1) + '。';
  assert.deepEqual(align(`${clause} ${e2} ${e3}`, first + z2 + z3), [[clause, first], [e2, z2], [e3, z3]]);
});

test('still covers both sides when no bounded sequence of groups can fit', () => {
  const en = 'Open the box.', zh = '打开。然后看。查看标签。拉一下。';
  assert.deepEqual(align(en, zh), [[en, zh]]);
});
